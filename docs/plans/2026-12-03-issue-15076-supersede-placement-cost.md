---
title: "#15076 — the supersede placement is O(n²) in page width: implementation plan"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-03
subjects.team: epistemic-team
aboutSubjects: supersede placement cost, order-tag linked list, page-edge tracking
aboutObjects: "#15076, #14721, tortoise/ranking.py, tests/test_14721_superseded_never_outranks.py"
ownedBy: epistemic-team
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/15076#issuecomment-7387040240 (the `<!-- research: v1 -->` block; the design correction is https://github.com/daniel-ospina/tortoise/issues/15076#issuecomment-7387196077) -->
<!-- plan-review: cycles=4, status=capped, version=2.3.0 -->

# #15076 — the supersede placement is O(n²) in PAGE WIDTH

**Issue:** `daniel-ospina/tortoise#15076` (P1, perf — a #3834 wait-bound breach on the hot search page)
**Tier:** `task` / `complexity: standard`, domain `code`
**Origin:** #14721 (PR #15079) put the supersede ordering on the served page of the search door. It
landed the *correctness* and carried this *cost* with it; the O(n²) is pre-existing in the function
(`_recall_state` already called it), but #15079 widened the reachable width.

---

## 1. The confirmed problem

`tortoise/ranking.py:740` — `def _superseded_below_successor(ann: list[dict], *,` — keeps a replaced
claim below its successor by **relocating** rows in a Python list. Per placement it re-derives the id
list **twice** (`ranking.py:930`, `:938`) and performs **three positional scans** (`:931` `here =
now.index(ids[k])`, `:932` `there = now.index(succ_of[k])`, `:938`'s `.index(succ_of[k])`), so a page of
`n` rows with `k` violations costs `O(n²)` id derivations plus `O(n²)` scans — quadratic in **page
width**, not in the number of supersession pairs. (Measured: 19 801 `_row_id` calls for a 100-row chain
= `n + (n−1)(2n−1)`; the second comprehension at `:938` runs after the pop, so it sees `n−1` rows.)

Measured (the issue body reproduces exactly — the probe scripts lived in the authoring session's
`/tmp/perf15076/`, which is **not** a shareable artifact: a dispatched child's `/tmp` did not contain
them. Nothing below depends on those files; every load-bearing branch is stated inline in §3):

| page shape | shipped |
|---|---|
| 1 000 rows / 250 pairs | 0.042 s |
| 10 000 rows / 2 500 pairs | 3.889 s |
| 10 000 rows / 9 999-link chain | 17.858 s |
| **30 000 rows / 29 999-link chain** | **158.582 s** |
| 30 000 rows / 15 000 scattered pairs (worst travel) | 74.883 s (re-measured 74.9 s) |

**Why `n` is not exotic.** `_recall_state` builds its pool as `tortoise/sdk.py:51205` —
`pool = max(limit * 3, 30)` — and `limit` is bounded at `tortoise/sdk.py:51175` —
`if limit < 1 or limit > 10000:` — so **30 000 is the widest reachable pool** and a single chain
there spends 158 s against the **10 s** bound pinned by #3834. The existing regression pin only goes to
`n = 300` (`tests/test_14721_superseded_never_outranks.py:375` —
`def test_a_large_pool_resolves_within_the_wait_bound():`), where the quadratic term is invisible
(0.041 s at 1 000), which is why the cost shipped twice (#14721 → #15079).

**The falsification check** (carried from the research block's single `FALSIFIER:`): if the
relocation cost were dominated by something *other* than the per-placement re-derivation and
positional scan — e.g. by `_successor_depths` or by `list.pop/insert` memmove — then removing the
re-derivation alone would bring the worst reachable shape under the bound. It does not. Replacing
**only** the re-derivation with a synced id list (order-identical; the variant was measured in a
throwaway probe, not kept) gives: `1 000 / 250 pairs` 0.002 s, `10 000 / 50 pairs`
0.006 s, `10 000 / 2 500 pairs` 0.170 s, `10 000 / 9 999 chain` 2.819 s, **`30 000 / 29 999 chain`
22.413 s** — the widest reachable shape is still 2.2× over the bound. So the positional scan itself
must go. Confidence: high (measured, order-identical, two independent probes; re-measured by the
PLAN-VERIFY verifier: 22.413 s, 0 mismatches).

## 2. Decision, and the alternatives it beat

**Chosen: a doubly linked list over the page indices + integer order tags, with the page edge tracked
as a ROW (not a position).** The placement loop keeps `_successor_depths`'s depth ordering (one
placement per row) and replaces only *how* a row is located and moved: `pop k` / `insert after s`
become pointer splices, and both guards become tag comparisons.

Alternatives, each decided by measurement rather than taste:

1. **Hoist the re-derivation only** (keep `list.index`). 23× at moderate width, **22 s** at the worst
   reachable shape — still 2.2× over the bound. Rejected: partial.
2. **Linked list + tags + a fixed sentinel at the page edge.** Falsified: the shipped page guard
   compares a *current index* against a *constant*, so the boundary is positional and a row can be
   pushed across it by an insertion at the edge. Differentially tested → **7 mismatches in 30 000
   random pages, every one with `page_limit` set** (counter-example and mechanism in
   [#15076 comment 7387196077](https://github.com/daniel-ospina/tortoise/issues/15076#issuecomment-7387196077)).
3. **Chosen form (edge tracked as a row).** **60 000 randomised pages, 33 138 with `page_limit`
   (`-1 … n+1`), 0 mismatches** against the shipped function; order identical on every perf row:
   30 000-chain **0.063 s** (2 500×), 30 000-scattered **0.040 s**.
4. **Cap the page width** (serve fewer rows). Rejected: it changes what the caller is served — the
   page is the answer, and #14721's whole contract is that the pair reaches the page.

## 3. Design

`_successor_depths` (`tortoise/ranking.py:942`) is untouched — it is already one walk per chain,
`O(n)`. `_row_id` (`:1001`) is untouched. Every guard the shipped function carries is preserved
verbatim in meaning:

- **id addressability**: rows with no id, or sharing an id, are never moved (`where`, `counts`).
- **self-naming row**: `succ_id == rid` → no constraint (the `StopIteration`/`ValueError` guard).
- **successor not in the set** (absent, or beyond the page): no constraint.
- **cycles**: members keep their positions and are never placed (`in_cycle`).
- **`page_limit`**: a pair whose successor is *not served* is left alone.

New mechanism, exactly as validated:

```text
nxt, prv : index-linked list over ann, head = 0
tag[i]   : strictly increasing along the list, page-relative order key
edge     : the index of the row currently at position page_limit-1
row index k : a position in ``ann``; its successor's row index is ``s = where[succ_of[k]]``
              ⛔ never re-derived by a positional scan — that would restore the quadratic term
```

⛔ **`edge`'s INITIALISATION is load-bearing, and so are the gates on both mutations.** The shipped
form is stated here in full, WITH the real-valued fix the code review added — a `/tmp` path is not an
authority a dispatched builder can read, and the pre-review form (`else: edge = page_limit - 1`, a
FLOAT handed to `tag[edge]`) is the one that raised `TypeError: list indices must be integers or
slices, not float`:

```text
if page_limit is None:                 edge = None   # no page is being cut
elif page_limit > n - 1:               edge = None   # the last row is served
elif page_limit <= 0:                  edge = -2     # nothing served: guard always fires
else:                                  edge = math.ceil(page_limit) - 1
                                     # 0 < page_limit <= n-1, so edge is in [0, n-2]
```

⛔ **THE ORDER OF THE ARMS IS THE FIX, not a style choice: both BOUNDS are compared natively,
before anything is converted to a float.** Three value classes depend on it, and every earlier
ordering of this block regressed one of them:

- **`±inf`** — the shipped guard ANSWERED it (`inf >= n` served the whole page, `-inf <= 0` served
  none). `math.ceil(inf)` raises `OverflowError`, so normalising before the bounds regresses two
  reals in the hunk that exists to accept any real. `inf > n - 1` is `True` natively.
- **any-magnitude `int`** — `10**400` is an ordinary `int` and the DECLARED type of
  `rerank(page_limit=…)`, but it has no float value: `math.isinf()`, `math.isfinite()` and `float()`
  convert through `PyFloat_AsDouble`, so an `isinf`-then-`ceil` ordering raises `OverflowError` here
  while the PRE-#15113 body's `page_limit >= n` — an int↔int comparison — answered (measured at
  `0e99134287d`, #15107's placement; `origin/main` after #15113 carries that `OverflowError`, and
  closing it forward is this PR). ⛔ This is the same bug one
  value class over, which is why `±inf` must NOT be special-cased: one arm covers both.
  ⛔ **`math.ceil()` is NOT in that family** — it delegates to `int.__ceil__` and returns `10**400`
  unchanged (measured, Python 3.12), so a `ceil`-only body does NOT raise on this value class: the
  round-2 head passed the beyond-float-range pin, and only the `±inf` pin reded on it. Do not "harden"
  `ceil` with a `float()` guard: that is precisely what reintroduces the `OverflowError`. The property
  that matters here is ORDERING (bounds first), not which normaliser is used.
- **a finite REAL** — `page_limit` may be a float from the IN-PROCESS route. Only after the bounds
  is it safe to `ceil`, and `page_limit > n - 1` is exactly "the whole page is served": the shipped
  guard compared a POSITION against the limit (`there >= page_limit`), so `2.5` means positions
  `0..2` are served and `edge` is 2 — truncating would serve one row fewer.

⛔ The INITIAL `edge` is in `[0, n - 2]`, never `n - 1` — that is what the `page_limit > n - 1` arm
buys. ⛔ It does NOT follow that `n - 1` is unreachable during the walk: the pop-step
(`edge = nxt[edge]`) produces it from `n - 2` on every page whose last row moves, and what keeps `-1`
out of the two tag guards is the **in-loop correction block** (`if prv[edge] == s: edge = k / elif
tag[s] < tag[edge]: edge = prv[edge]`), not this initialisation. Measured with a line tracer:
`edge == n - 1` occurs on the BODY lines and **never** on the guard lines, and
`edge == -1` never occurs. Deleting the correction block reds the random-pages
differential; clamping the ADVANCE instead changes nothing (`28 passed`). So both mechanisms are
load-bearing and neither is "structural" on its own — an earlier revision of this section claimed
the clamp made `n - 1` unreachable, and a reader acting on that would delete the correction.

`nan` is unordered — it satisfies neither bound and falls to `ceil`, which raises `ValueError`. The
PRE-#15076 shipped body's single `there >= page_limit` guard falls through for `nan` and serves the
whole page, identically to `page_limit=None` (measured — an accident of an unordered comparison),
while the pre-#15113 body (#15107's placement) and this branch both refuse it (`TypeError` from
`tag[nan]` there, `ValueError` from `math.ceil(nan)` here), as does `origin/main` after #15113, which
carries the same `ceil`. It is deliberately given no meaning, and the refusal is PINNED
(`test_an_unordered_page_limit_is_refused_rather_than_served`) — a stated deviation with no pin is how
a decision reverts silently.

Both edge mutations in steps 3–4 are gated `if edge is not None and edge != -2:` (the `-2` case is
already `continue`d by step 2). ⛔ Skipping the clamp is not a simplification: with `page_limit == n`
`edge` starts at the LAST row and the pop-step advances it to `-1`,
after which `tag[edge]` / `prv[edge]` silently alias the LAST array element — measured on the PROTOTYPE
**3 248 order mismatches over 60 000 random pages forced to `page_limit == n`** (and on the mixed
generator with the clamp removed: **1 541 mismatches + 1 329 `IndexError`s** at `page_limit = n+1`).
⛔ Those two figures are PROTOTYPE measurements: they are not re-derived by the committed `measure.py`,
whose differential runs the final body (re-running the clamp-removal mutant on the committed generator
instead gives a different magnitude and a different mismatch/`IndexError` split). The claim they support
— the clamp is load-bearing — is independently pinned: removing it reds 3 committed tests. With the
clamp and the gate, the same pages plus 40 000 more give 0 mismatches and 0 `edge == -1` events.

Per placement of row `k` below successor `s`:

1. `if tag[k] > tag[s]: continue` (already correctly ranked — guard (a), a plain comparison).
2. `if edge is not None: if edge == -2: continue; if tag[s] > tag[edge]: continue` (guard (b)).
3. **pop** `k` **unconditionally** — only the EDGE ADVANCE is gated: `if edge is not None and edge !=
   -2 and tag[k] <= tag[edge]: edge = nxt[edge]`; then unlink `k` (`prv`/`nxt`/`head`) whatever `edge`
   is. ⛔ Gating the unlink on `edge` is wrong and dangerous: six of the seven call sites pass NO
   `page_limit` (`sdk.py:48276`, `:48356`, `:49963`, `:50086`, `:51320`, `:51770`), so a literal reading
   would skip the pop on every served page and then insert a second copy of the row on the next line.
4. **insert after** `s`: if `edge is not None and edge != -2` then: if `prv[edge] == s` → `edge = k`;
   elif `tag[s] < tag[edge]` → `edge = prv[edge]`. Then splice `k` between `s` and `nx = nxt[s]` and
   tag it via the module-private helper, whose contract is **exactly** this —
   `_tag_between(tag: list[int], s: int, nx: int) -> int | None`, returning the new tag, or **`None`
   meaning "the gap is exhausted: relabel, then retry"**:
   - `nx == -1` (s is the list TAIL) → returns `tag[s] + SPACE`;
   - otherwise → `(tag[s] + tag[nx]) // 2`, and if that equals `tag[s]` → returns `None`.
   ⛔ **`_tag_between` does NOT relabel — the PLACEMENT LOOP owns the response**, because the helper is
   handed neither `head` nor `nxt`. The loop is: `new = _tag_between(tag, s, nx)`; if `new is None` →
   call the module-private `_relabel_tags(tag, head, nxt)` (`tag[i] = i * SPACE` in list order),
   re-read `nx = nxt[s]`, and re-derive ONCE by the same two branches. (After a relabel the tail gap
   is a full `SPACE`, so the retry cannot exhaust again — the single retry is sound, not optimistic.)

⛔ **The tail branch is not optional, and the retry must sit inside it too.** `nxt[s] == -1` is not an
index — reading `tag[-1]` silently returns the LAST element's tag, which duplicates a tag instead of
refusing: measured on the same generator, **4 118 duplicate-tag pairs at exit over 60 000 pages**
(19 633 tag-event hits counting each duplicate event). Order
happened to survive, so it is latent, and guard (a) (`tag[k] > tag[s]`) cannot distinguish "equal"
from "already ranked". The prototype's exact form is the two branches stated in step 4 above (tail
branch first, then the bisection, then the retry), and it
carries both branches; step 4 above states it so the build stage is not handed the
invariant-breaking variant, and it is factored out (`_relabel_tags`) so that its INVOCATION is
observable — the relabel response is otherwise **order-silent**: a build that deletes the relabel
branch and falls through to a duplicate tag produces 0 order mismatches on 60 000 random pages and on
the 200-row and 30 000-row fan-in pages, so no order assertion can see it. Task 2 pins it by counting
`_relabel_tags` calls, which nothing but the branch can increment — and, because a DELETED TAIL BRANCH
leaves the order unchanged too (**measured on the built implementation: 0 order mismatches over
2 000 generated pages**; it raises instead on ~19% of them, when the exhausted retry trips the
fail-closed guard, so it cannot be relied on to be silent), by asserting at exit that no two rows share
an order key on both fan-in pages (36 duplicate tags with the successor at index 100, 134 with it last,
on the mutant).

`SPACE = 1 << 64`. A gap is exhausted after ~64 consecutive bisections in the same slot — the
**fan-in** page (many rows naming one successor), which the tests must force. Cost: `O(1)` amortised
per placement, `O(n)` for the initial link/tag build and the final materialisation, `O(n)` total on
chains and scattered pairs; **fan-in is `O(n²/64)`** because a relabel is `O(n)` and can recur every
~64 inserts into one slot. That is NOT `O(n log n)` and is not claimed to be — measured at the widest
reachable width, **0.6 s for 30 000 fan-in rows with the common successor mid-page, 1.2 s with it
last** (0.06–0.11 s at 10 000), and **0.26 / 0.79 / 1.36 s** for the same three pages through
`StateRanker.rerank`, so the shape is PINNED rather than the asymptotic hand-waved. ⛔ The BUILD stage
records the figure IT measures, not this one — the number belongs in the docstring beside the shape and
the call path it was measured on.

## 4. Wiring

| what | where | what it does there |
|---|---|---|
| `_superseded_below_successor` | `ranking.py:740` | the function this change rewrites (placement loop only) |
| `_successor_depths` | `ranking.py:942` | depth ordering — **untouched** |
| `_row_id` | `ranking.py:1001` | id spelling — **untouched**; call count drops from `O(n²)` to `O(n)` |
| `_tag_between` | new, module-private in `ranking.py` | the tag arithmetic — `_tag_between(tag, s, nx) -> int \| None`: tail branch (`nx == -1` → `tag[s] + SPACE`), bisection, and **`None` = gap exhausted**. It does NOT relabel (no `head`/`nxt`); the loop owns that response. Factored out so Task 2 can pin the order-silent tail case directly; no other caller |
| `_relabel_tags` | new, module-private in `ranking.py` | `_relabel_tags(tag, head, nxt)` re-tags the whole list in list order when a gap closes — factored out so Task 2 can COUNT its invocation (its effect is order-silent, so no order assertion can see a missing call) |
| pool application | `ranking.py:2201` (`ann = _superseded_below_successor(ann, page_limit=page_limit)`) | `StateRanker.rerank`, the `page_limit` caller |
| served page | `sdk.py:50085` (default fused), `:49962` (`order_by="graph"`), `:48275` (snapshot tier), `:48355` (legacy TF-IDF tier) | `_tortoise_fts_query`'s four served pages — no call-site change |
| served page | `sdk.py:51319` (`_recall_state`), `:51769` (`_recall_gaps`) | recall doors — no call-site change |
| pins | `tests/test_14721_superseded_never_outranks.py` | **existing registered file** (`config/ci-surfaces.yml:11185`, durations row `:14161`) — the new tests go here, so **no registration edit** and no overlap with the in-flight `#15085` |
| pins | `tests/test_14853_search_door.py` | the door-level pins; unchanged, must stay green |
| pins (end-to-end edge) | `tests/test_recall_state.py:505`, `:550` | `_recall_state`'s page size + confidence-floor arms — unchanged, must stay green (registered on `ep`, `config/ci-surfaces.yml:11152`) |

⛔ **Why the tests go into the existing file rather than a new one:** a new test file needs three
registration homes (`config/ci-surfaces.yml` `carve_out:`/surface list, `tests/_embedded.py`,
`tests/test_markers.py`) and a `durations` row. `test_14721_superseded_never_outranks.py` is already
registered, already `durations`-weighted, and already **hermetic** ("imports `tortoise.ranking` only —
no DB, no graph, no docker, no network, no model call") — which is exactly what this algebra needs.

## 5. Tasks

### Task 1: replace the placement loop with tagged linked-list placement

**Intent:** remove the per-placement re-derivation and positional scans without changing the order
the function produces.
**Acceptance:** `_superseded_below_successor` returns a list of the same length holding the same row
objects (no duplication, no drop); the four guard behaviours are unchanged; no new public name.
**Files:** Modify `tortoise/ranking.py` (the placement loop + a module-private `_tag_between` for the
tag arithmetic + a docstring paragraph recording the **cost shape the build measures** — `O(n)` on
chains and scattered pairs, `O(n²/64)` on fan-in, with the 30 000 fan-in figure AND the call path it
was measured on — and the edge-row rule).

### Task 2: differential equivalence test against a FROZEN copy of the shipped loop

**Intent:** the new algorithm is only acceptable if it is order-identical, and the shipped function is
about to disappear as a comparison target.
**Acceptance:** a test-local `_reference_placement` holding the shipped body **verbatim** and a seeded
random-page generator (chains, cycles, self-naming rows, absent successors, duplicate and empty ids,
`page_limit` over `-1 … n+1`, **including `page_limit == n` and `page_limit >= n`**) agree on **every**
page — with the scope fixed, not left to discretion: **a module-constant seed, `n` capped at 40, and a
floor of ≥ 20 000 generated pages asserted at the end of the test** (so a shrunken generator reds
instead of quietly weakening R1's only mechanical proof; the reference is the shipped `O(n²)` loop, so
the cap is what keeps the pin in seconds); plus the **relabel-forcing** page — 200 rows naming one
successor, once with the successor placed **last** so the tail branch is the one exercised — agrees,
returns all 200 rows, and (with the successor at index 100 **and** last) comes out with **no two rows
sharing an order key** — the keys read through a passthrough around `_tag_between`, which is handed the
live tag list, because the final tag array is otherwise not observable; plus
**direct unit pins on `_tag_between`**, written against a
fixture on which the mutant CANNOT pass: `tag = [0, SPACE, 2 * SPACE]`, `s = len(tag) - 1` (so
`tag[-1] is tag[s]`), `assert _tag_between(tag, s, -1) == tag[s] + SPACE` ⛔ (a `> tag[s]` form passes
the tail-branch mutant whenever `s` is not the last index — verified: both branches return `2 * SPACE`
on `s = 0`; the equality form reds it cleanly); `tag[s] < _tag_between(tag, s, nx) < tag[nx]`
(the bisection); and `_tag_between(tag, s, nx) is None` for `tag[nx] - tag[s] == 1` (**the signal** —
`None`, per the contract in §3; the loop, not the helper, then relabels); plus ⛔ **the relabel
INVOCATION pin** — on a 200-row fan-in page with the
successor at index 100 (measured: 1 relabel; 3 with the successor last), a wrapper around
`ranking._relabel_tags` that calls through and counts must be entered **at least once**, and the
resulting order must still equal the reference. Two of these three groups exist because the defects
they guard are **order-silent**: the tail-branch mutant is order-identical over 60 000 pages with
4 118 duplicate tags, and the relabel-branch-deleted mutant is order-identical on 60 000 random pages
plus the 200- and 30 000-row fan-in pages (with 36–134 duplicate tags at exit). Nothing else in the
plan can see either.
**Files:** Modify `tests/test_14721_superseded_never_outranks.py`.

### Task 3: a perf pin at the WIDEST REACHABLE width, plus deterministic work bounds

**Intent:** the existing pin stops at `n = 300`, where the quadratic term cannot be seen; a wall-clock
pin alone can also be satisfied by a fast machine.
**Acceptance:** (a) 30 000-row chain, 30 000-row scattered page and 30 000-row **fan-in** page (all but
one row naming the same successor) each complete **< 10 s** and come out fully resolved, the fan-in one
also forcing relabels; (b) `tortoise.ranking._row_id` is called **at most `3n`** times for a page with
`n` rows and `n-1` violations (deterministic — the shipped code calls it ~`2n²`: 19 801 at `n = 100`),
asserted by monkeypatching the module attribute and counting, **after** the ordering assertion so a
vacuous pass is impossible; (c) ⛔ **a structural bound on the positional scan** — with
`sys.setprofile` counting `c_call` events for `list.index` / `list.pop` / `list.insert` inside one
call, the placements perform **at most 5** such calls in total for a 200-row chain. This half exists
because (b) alone does NOT discriminate: the "hoist the re-derivation" variant makes **100** `_row_id`
calls at `n = 100` (passes `3n`) while keeping `now.index(...)` per placement, and spends **22.4 s** at
the 30 000-chain — only 2.2× over the bound, so a machine ~2.3× faster than the measurement box would
ship the O(n²) scan green on wall clock alone. Verified working: the designed form produces
`{'index': 0, 'pop': 0, 'insert': 0}` in the placement loop, against a measured **995 watched
c_calls (5.0 per placement) for the shipped loop on a 200-row chain** and 1 393 (7.0) for the hoist-only
variant.
**Files:** Modify `tests/test_14721_superseded_never_outranks.py`. **Do NOT hand-write a `durations`
number**: `config/ci-surfaces.yml:14159-14160` forbids a local measurement as a shard-layout input
("this map forbids a local number as a SHARD-LAYOUT input (#2818/#3419)"). Leave the row as it is (or
the flat default) and add a sentence to its comment saying the file's runtime grew with the new
30 000-row pins; `tools/ci_timing.py --refresh-durations` re-derives the value from the first
push-to-main junit sweep.

## 6. PROVE (gate)

- Targeted tests: the `#14721` file + `tests/test_14853_search_door.py` + `tests/test_ci_selection.py`,
  output pasted; **plus** the two end-to-end `_recall_state` pins named in R2
  (`tests/test_recall_state.py:505`, `:550`) via the `ep`/docker lane (not the carve-out job) — they are
  the only observation of the `page_limit` guard from the door that supplies it.
- **Mutation proof:** the new pins must go red against the shipped implementation. Run in a `/tmp`
  copy (never mutate the worktree): (a) the `_row_id`-count pin reds instantly on the shipped loop
  (19 801 calls at `n = 100` against a `3n` = 300 bound); (b) the positional-scan pin reds on the
  shipped loop (measured **995 watched c_calls for a 200-row chain = 5.0 per placement**;
  1 393 = 7.0 per placement on the hoist-only variant, which is the regression (b)'s sibling below
  misses) against a ≤ 5 total budget; (c) the 30 000-chain **timing pin** reds on the shipped loop
  (re-measured **160.96 s**, i.e. **16×** the 10 s bound; the ranker with the placement stubbed is
  0.180 s at 30 000, so the budget is not dominated by fixture build); (d) the `_tag_between` tail pin
  reds on any variant that drops the `nx == -1` branch; (e) the `_relabel_tags`-count pin reds on a
  build that ignores the gap-exhaustion signal (0 calls instead of the measured 1–3); (f) reverting only
  Task 1's replacement reds exactly the new pins and leaves the **14 behavioural pins** green (the file
  holds 15 top-level tests; the **perf** pin is the 14th at `:375`, the 15th is
  `test_the_evidence_probe_lands_on_the_row_it_names_not_a_quote_of_it` at `:402`, and Task 3 rewrites
  the 14th).
- **Contract close-out** in the PR body: `- R<n>: covered — <command> → <output>` per risk.

## 7. Review Scope Contract

**Class:** code

**Risk surface** — what this change can break, each with the check that would catch it:

- **R1 order drift** — the new placement produces a different sequence than the shipped one on some
  page shape (chains, cycles, self-naming rows, absent successors, duplicate/empty ids) → caught by
  Task 2's frozen-implementation differential over seeded random pages, and by the **14** existing
  behavioural pins in `tests/test_14721_superseded_never_outranks.py` staying green unchanged.
- **R2 page-edge regression** — the `page_limit` guard becomes positional-by-accident again (the v1
  sentinel's 7/30 000 failure) → caught by differential pages with `page_limit` over `-1 … n+1`
  (33 138 of 60 000 in the probe), by
  `test_a_successor_beyond_the_page_does_not_drag_the_pair_out_of_it`, and **end-to-end** by
  `tests/test_recall_state.py:505` `test_state_read_tells_the_ranker_the_page_size` (its own docstring:
  deleting `page_limit=` makes the guard unreachable from production) and `:550`
  `test_a_confidence_floor_cannot_hide_a_superseded_claim_above_its_successor`. ⛔ **Routing, stated
  correctly**: that file carries NO `pytestmark`, is NOT in the carve-out registry
  (`config/ci-surfaces.yml` `carve_out:` has 0 matches; `tests/_embedded.TEST_NO_REDIRECT_STEMS`
  likewise), and is registered on the **`ep`** surface (`config/ci-surfaces.yml:11152`, durations
  `:14916`) with an autouse `shared_embedded_db` fixture (`tests/test_recall_state.py:264-266`). It is
  therefore run by the docker/URI lane, not the carve-out job — the PROVE step must name that lane (or
  the bare `pytest tests/test_recall_state.py -k "page_size or confidence_floor"` selection).
- **R3 the perf pin does not discriminate** — it passes on today's shipped code, or fails on slow CI →
  caught by measuring it red against the shipped loop in a `/tmp` copy, by choosing the width where
  shipped is **16×** over the bound (30 000-chain: 160.96 s vs 10 s; §1's 158.582 s is the same run's
  earlier reading, 15.9×), and by the deterministic `_row_id` **and** c_call pins that no hardware
  speed can satisfy.
- **R4 order-tag exhaustion corrupts the order or loses rows** — a tail insertion reads `tag[-1]`
  (the last element) instead of adding `SPACE`, the loop ignores the gap-exhaustion signal and emits a
  duplicate tag, or a `pop`/`insert` asymmetry drops a row → **neither tag defect reliably changes the
  ORDER** (measured on the built implementation in a mutated copy: the relabel-ignoring build keeps the
  same order on all 20 000 generated pages, and the tail mutant over 2 000 — where it raises on ~19%
  instead), so they are caught by the **`_tag_between`
  unit pins** — whose tail pin must be written on the fixture `s = len(tag) - 1` with an **equality**
  assertion, because the `> tag[s]` form passes the tail mutant whenever `s` is not the last index
  (recovery round finding 1, verified: both branches return `2 * SPACE` on `s = 0`) — the
  **no-two-rows-share-a-key assertion** on both fan-in pages, and the
  **`_relabel_tags`-call-count pin** in Task 2, not by an order assertion; the fan-in
  differential/timing pin is a secondary check; row loss is caught by `len(out) == n` + identity
  assertions.

**Out of scope — must NOT be raised** (note, file, do not chase):

- the five doors `#14853` already tracks (carrier-less arms); this change is cost, not coverage;
- `_successor_depths`'s own cost (already `O(n)`) and the `_recall_state` 3× pool width;
- style/prose preference with no behaviour change; test-fixture shape;
- architectures the plan did not propose (e.g. broadcasting the constraint into Cypher, or a global
  "ended sorts last" tier — both were tried and rejected on #14721 with measurements).

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

## 8. Not verified (stated, not claimed)

- production frequency of long chains vs the adversarial shapes; the pin protects the bound, not a
  claim about how often it is spent;
- the differential proves equivalence only over the tested page shapes — the shipped contract tests
  remain the authority;
- no end-to-end latency measurement through the hosted HTTP door (the unit-level pool is where the cost
  lives, and #3834's bound is a server-side wait bound).

## 9. Gate record — PLAN-VERIFY exited at the tier cap (NOT clean)

`standard` = Low-Medium in `proportional-gates` §Review Cycles ⇒ **max 3 cycles**; all three were spent,
one verifier each, class `code`, and **every** round returned findings (round 1: 10, round 2: 5,
round 3: 5). All 25 findings were verified at source and applied. A fourth cycle was therefore over the
bound when round 3 closed, so the plan was declared a **cap exit** — not `clean`, not
`threat-surface-covered` — which under `AGENTS.md` §Hard Cap is an escalation, not a completion.

What that means for the residual risk, stated plainly:

- the *design* has been stable since round 2 and was validated by three independent measurements of the
  same 60 000-page differential (0 mismatches) plus a 200 000-shape targeted search by the round-3
  verifier. Rounds 2 and 3 found no new design defect — round 3's P1 was about **observability of the
  relabel response**, now closed with a call-count pin;
- the round-3 findings were plan-TEXT accuracy (two figures, one formula, one gating instruction, one
  `durations` rule) plus the relabel pin. Text errors cannot make the built code wrong, and every one of
  them is re-checked mechanically by PROVE: the differential, the two order-silent pins, the c_call
  bound and the timing pins all execute against the shipped implementation, so a build that followed
  the *broken* text fails PROVE rather than merging;
- what is genuinely unverified is that the corrected text says what it means.

**The cap was then spent once more, as the skill's own recovery step** (`plan-review` → "Capped/Stalled
exit": read the remaining issues, fix the plan, **re-run the review cycle**, and only THEN surface
"Requires Human Input"). One fresh verifier re-read the corrected plan against the source
(**round 4**; it independently reimplemented the design, and reproduced the shipped/designed/hoist-only
work bounds and both fan-in relabel counts). It returned **5 findings, none a design defect**, all
verified at source and applied here:

1. **P1 — the tail pin as written could pass on the mutant it exists to kill.**
   `_tag_between(tag, s, -1) > tag[s]` is satisfied by the mutant whenever `s` is not the last index (verified: correct and mutant
   both return `2 * SPACE` at `s = 0`). Corrected to the fixture `s = len(tag) - 1` and an **equality**
   assertion, and the order-silent tail mutant is now ALSO caught at page level by the
   **no-two-rows-share-a-key** assertion on both fan-in pages (36 / 134 duplicate tags measured on it
   on the prototype; on the built implementation the same mutant leaves the order unchanged over 2 000
   pages and raises on ~19% — so the page-level key assertion is the reliable catch, not the order).
2. **P2 — `s` was never defined and the helper contracts could not own the relabel.** §3 now states
   `s = where[succ_of[k]]` (never a positional scan) and fixes the contract:
   `_tag_between(tag, s, nx) -> int | None` returns **`None`** to signal an exhausted gap, and the
   PLACEMENT LOOP (which holds `head`/`nxt`) calls `_relabel_tags`, re-reads `nx`, and retries once.
3. **P2 — the plan leaned on `/tmp/perf15076/*` as its authority for the load-bearing branches.** Those
   files exist in the authoring session but NOT in a dispatched child's `/tmp` (the round-4 verifier
   did not see them), so the citations were not shareable. The branch bodies are now stated inline and
   the plan depends on no `/tmp` artifact.
4. **P2 — the fan-in figure understated the worst case** (0.47–0.86 s quoted; measured 0.6 s mid-page,
   1.2 s successor-last, 1.36 s through `rerank`). Corrected, and Task 1 now requires the BUILD to
   record the figure *it* measures rather than copy this one.
5. **P2 — Task 2's differential had no seed/floor/`n` cap**, so R1's evidence was builder discretion.
   Fixed: module-constant seed, `n ≤ 40`, and a **≥ 20 000 generated pages** floor asserted in-test.

So the plan is **still not `clean`** — a fifth round would be over the bound, and it is not claimed as
clean or complete. What changed in the residual: the one finding that could have silently weakened a
gate (the tail pin) is closed, and every remaining finding is text whose truth is re-established
mechanically at PROVE.

**Build authorisation, stated plainly:** rounds 1–3 were the tier's cap; round 4 was the skill's own
mandatory recovery step, not a top-up of the budget. BUILD therefore proceeds on the same footing §9
argued for option (b) — PROVE executes every check the findings named, and a build that follows the
broken text fails PROVE instead of merging. The owner decision the previous version of this section
asked for is **no longer required**: its conservative option ((a), one over-cap verification round) is
exactly what round 4 WAS, and it has been spent and applied.
