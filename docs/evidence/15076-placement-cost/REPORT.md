---
title: "#15076 — the supersede placement is O(1) per move: what was built and what was proved"
type: evidence
domain: platform
doc_status: live
created: 2026-12-03
subjects.team: epistemic-team
aboutSubjects: supersede placement cost, order-tag linked list, page-edge tracking, search page latency
aboutObjects: "#15076, #14721, #15079, docs/evidence/15076-placement-cost/, tortoise/ranking.py"
ownedBy: epistemic-team
---

# #15076 — the supersede placement is O(n²) in PAGE WIDTH: what was built and what was proved

**Change:** `tortoise/ranking.py` — `_superseded_below_successor`'s placement loop, plus two new
module-private helpers (`_tag_between`, `_relabel_tags`) and one module constant (`_TAG_SPACE`).
**Behaviour:** unchanged order. **Cost:** `O(1)` per placement (`O(n²/64)` only on fan-in, where a
relabel re-spaces the list).
**Tests:** `tests/test_14721_superseded_never_outranks.py` (already registered on `ep`, already
hermetic) grew 15 → **28** cases — the rebase absorbed the pins main landed in `#15112`/`#15113`,
and `#15140`'s two followed (beyond-float-range, unordered-refusal); no new file, so no registration
home is needed. The float-`limit` DOOR pins live in `tests/test_recall_state.py` (also already
registered, also already embedded-lane), so no new file there either.
**Evidence script:** `docs/evidence/15076-placement-cost/measure.py` — re-runs every claim below.

---

## 1. The defect, at file:line (shipped body, `ranking.py:930-938` at 6da99c4b8)

Per placement, the shipped loop re-derived the id list **twice** and scanned it **three times**:

```python
now = [_row_id(r) for r in order]        # ranking.py:930  <- O(n) per placement
here = now.index(ids[k])                 # :931
there = now.index(succ_of[k])            # :932
row = order.pop(here)                    # :937
order.insert([_row_id(r) for r in order].index(succ_of[k]) + 1, row)   # :938
```

`n` rows with `n-1` violations ⇒ `n + (n−1)(2n−1)` `_row_id` calls (19 801 at `n = 100`, measured)
and three positional scans per placement. The width is reachable: `_recall_state` reads a pool of
`max(limit * 3, 30)` (`sdk.py:51427` at this head, `:51205` at `6da99c4b8`, the commit this section is
about) with `limit <= 10000` (`:51393` here, `:51175` at that same commit), i.e. **30 000 rows**, where a
single chain spent **160.96 s** against #3834's 10 s wait bound. ⚠️ **Both anchors are named because a
reader checking one will meet the other**: the same two statements sit at `sdk.py:51267` and `:51233` at
`1b1ca93e` (the reviewed #15109 head) and at `:51351`/`:51317` once `origin/main` was integrated there
(`90b39cea`). Each of those is an immutable commit rather than "the head", because a base merge moves
every line number in this file — the branch's `_whole_limit` header above the SDK class plus `main`'s own
`sdk.py` additions keep pushing them down — so a head-relative number is true only until the next
integration. The two greps that read them, at whatever head you are on:
`grep -n 'pool = max(limit \* 3, 30)' tortoise/sdk.py` and
`grep -n 'if limit < 1 or limit > 10000:' tortoise/sdk.py` (three doors match the second — the
`_recall_state` one is the line inside `def _recall_state(`, `:51283` here). The previous pin stopped at
`n = 300`, where the quadratic term cannot be seen — which is why the cost shipped twice.

## 2. The fix

A doubly linked list over the same row indices (`nxt`/`prv`/`head`), an integer order tag per node
(`tag`, spaced `_TAG_SPACE = 1<<64`), and the page edge tracked as a **ROW** (`edge` = the node at
position `page_limit - 1`), never as a constant position. Both order guards become tag comparisons:

| shipped | now |
|---|---|
| `if here > there: continue` | `if tag[k] > tag[s]: continue` |
| `if page_limit is not None and there >= page_limit: continue` | `if tag[s] > tag[edge]: continue` |
| `order.pop(here)` + `insert(...index...)` | pointer splice (`prv`/`nxt`) |
| re-derive the id list per placement | `ids`/`where` derived ONCE, `s = where[succ_of[k]]` |

The page edge tracked as a **ROW** — `edge` = the node at position `ceil(page_limit) - 1`, which for an
integer `page_limit` **is** `page_limit - 1`, and for a real is the last SERVED position (`2.5` → 2,
never `1.5`) — not as a constant position.

The edge rule is the part a first design got **wrong**: a sentinel at the edge is positional, and a row
pushed across the boundary by an insertion at it produced **7 order mismatches in 30 000 random pages**
(all with `page_limit` set). Tracking the edge ROW removes it — 60 000 pages, 0 mismatches, and my own
re-measurement through the committed code is in §3.

The two tag helpers exist to make two **order-invisible** defects pinnable:

- `_tag_between(tag, s, nx) -> int | None` — the tail branch (`nx == -1` ⇒ `tag[s] + SPACE`, never
  `tag[-1]`), the bisection, and `None` = gap exhausted. It owns no state, so a relabel cannot be
  hidden inside it;
- `_relabel_tags(tag, head, nxt)` — re-spaces the list; the LOOP calls it, so the call count is
  observable.

## 3. The proof (re-runnable: `measure.py`, `--pages`, `--width`)

```text
differential: 20000 seeded random pages
  mismatches=0 (pages with page_limit=10961) in 1.9s

cost at the widest reachable pool (n=30000), via StateRanker.rerank:
  chain        0.298s  ok  (bound 10s)
  scattered    0.230s  ok  (bound 10s)
  fan_in (hub mid-page)   0.965s  ok  (bound 10s)
  fan_in (hub last)   0.979s  ok  (bound 10s)

deterministic work bounds (n=100 / n=200):
  _row_id calls: 100 (bound 3n = 300; shipped was 19 801)
  positional calls: 0 {'index': 0, 'pop': 0, 'insert': 0} (bound 5; shipped was 995)

ALL CLAIMS HOLD
```

Pasted literally, including the script's own column widths, from a clean run of the committed
`measure.py` in this directory — those columns are what a reader diffing their own run will see.

The generator is fixed (module-constant seed, `n <= 40`, `>= 20 000` pages asserted in-test) and covers
chains, cycles, self-naming rows, absent successors, duplicate and empty ids, and
`page_limit` over `-1 … n+1` including `== n` and `> n` — with floors on the two `page_limit` cases the
first design got wrong.

## 4. Mutation matrix — measured in throwaway copies (`/tmp`, never the worktree)

| mutant | result |
|---|---|
| **shipped body** (Task 1 reverted) | **8 red / 20 green.** Red are exactly the new mechanism pins: fan-in key uniqueness, relabel count, relabel list-order, `_tag_between` tail, `_tag_between` bisection, 30 000-row timing (160.96 s chain), `_row_id` count (19 801 > 300), positional count (995 > 5). Green include the **14 pre-existing behavioural pins**, the differential (trivially green when shipped == reference), the float-`page_limit` pin, the infinite-`page_limit` pin and the beyond-float-range pin (all three compare production against this very reference, which accepted reals, `±inf` AND any-magnitude ints natively), and the evidence-probe test. ⛔ The `20` is **arithmetic on the current file, not a re-execution** of this mutant at this head: the two round-5 pins were added after the `8/18` run, and each compares production against the reference implementation, which under this mutant *is* production — so both are green by construction. |
| **relabel branch neutralised** (duplicate key, no relabel, no retry) | **2 red:** relabel-call-count pin and fan-in key-uniqueness pin. **Differential GREEN on all 20 000 pages** — the defect is order-silent, which is why the call count exists. |
| **tail branch deleted** | **15 red** (re-measured at this head): 0 order mismatches over 2 000 generated pages, but **386/2 000 raise** (the exhausted retry trips a fail-closed guard), plus this round's fan-in tail arm, the real-valued `page_limit` pin, and the infinite-`page_limit` pin (that pin post-dates the 14-red measurement). So the tail unit pin is written on the fixture where the mutant's value is provably wrong (measured), not merely `> tag[s]`. |
| **hoist-only variant** (synced id list, positional moves kept) | **4 red at the pre-review head:** positional count **1 393** ≠ 0 (the intended discriminator), 30 000-chain timing **24.2 s**, plus the two helper-dependent pins that shape does not have. ⛔ **Not re-executed since**, and the arithmetic has moved: the round-2 round added a THIRD helper-dependent pin (`_relabel_tags` list-order), which this shape also lacks, so this row would be **5 red** — stated as the row's own arithmetic, not as a measurement. ⛔ The `_row_id` count pin is **GREEN** on it (100 ≤ 300) — measured, and exactly why the c_call bound was added. |
| **array-order relabel** (`for i in range(len(tag))`, not `nxt` from `head`) | **2 red** after the code-review round: the new `_relabel_tags` list-order unit pin and the fan-in key-uniqueness pin (the relabel leaves duplicate keys once `head` has moved). Before that round it red **none** — see §5. |
| **truncation** (`int(page_limit) - 1` instead of `ceil`) | **1 red:** the real-valued `page_limit` pin (`2.5` serves positions 0..2, so the edge is 2, not 1). |
| **`±inf` / huge-int normalised instead of answered** (`isinf()`, or a `float()` conversion, applied to every real before the bounds — what this branch's round-2/round-3 heads shipped) | **1 red each, and they are DIFFERENT pins.** A `ceil`-only body (round 2) reds **1**: the infinite-`page_limit` pin (the shipped guard served the whole page for `inf` and nothing for `-inf`, while `math.ceil(inf)` raises `OverflowError`). An `isinf`-then-`ceil` body (round 3) reds **1**: the beyond-float-range pin (`math.isinf(10**400)` raises `OverflowError` where the shipped guard's int↔int comparison answered). ⛔ `ceil` itself is NOT the culprit and a `ceil`-only body does **not** raise on `10**400` — it returns the int via `int.__ceil__` (measured), which is why the round-2 head PASSED the beyond-float-range pin. An earlier revision of this row said `2 red` for one mutant; that count is only reachable by a body doing both, which neither head shipped. |
| **`nan` given a meaning** (mapped to `None`, i.e. the whole page) | **1 red:** the unordered-limit refusal pin. The pre-#15076 reference serves the whole page for `nan` — an accident of an unordered comparison — so the refusal is a decision that needs its own pin or it drifts back. |
| **tail branch deleted, successor LAST** | reds the fan-in fixture — no longer via an assertion nested inside `if hub_at == n - 1:`, which a `for hub_at in (n // 2,)` edit removes together with the arm it guards (that edit left the suite GREEN and reds it now, measured `1 failed`); the literal `tag[-1]` mutant is caught by the PRE-EXISTING unit pin alone. This arm did not exist before the code-review round (the mid-page fixture never reached the tail branch at all: 0 of 101 `_tag_between` calls). |

## 5. What the code-review round found (all applied, all re-measured)

1. **P1 — the differential never reached the relabel branch**, and `_relabel_tags`'s defining property
   was unpinned: an **array-order** relabel passed all 23 pins while corrupting the invariant it exists
   to protect (measured by the reviewer on a 171-row fan-in page: the replaced row ended ABOVE its own
   successor). Cause: the generator caps `n` at 40 and a gap needs ~64 same-slot inserts. Fixed with a
   direct unit pin on a fixture whose list order is deliberately not its array order —
   `_relabel_tags([0,0,0,0], head=2, nxt=[3,-1,0,1]) == [SPACE, 3*SPACE, 0, 2*SPACE]` — which now reds
   the array-order mutant (measured), together with the fan-in key pin.
2. **P2 — the fan-in key pin was VACUOUS for the tail defect its name is about.** With the successor
   mid-page, `nx == -1` is never reached (measured 0 of 101 calls), so the tail mutant passed it. The
   fixture is now parameterised over the successor mid-page AND last, and the last-page arm asserts the
   tail branch WAS entered — accumulated across BOTH arms and asserted AFTER the loop, because an
   assertion nested inside `if hub_at == n - 1:` is removed together with the arm it guards: a
   `for hub_at in (n // 2,)` edit left the suite GREEN (#15109 review F2, measured; it reds now).
   Measured: the tail mutant reds it.
3. **P2 — a real-valued `page_limit` raised** `TypeError: list indices must be integers or slices, not
   float` where the shipped loop answered: `edge = page_limit - 1` was used as an index, while the
   shipped guard compared a POSITION against it (`there >= page_limit`) and accepted any real. The route
   is the IN-PROCESS one, not JSON-RPC — `tortoise_recall` annotates `limit: int | None` and
   `FunctionTool.from_function` validates with pydantic, which coerces `2.0` to `2` and refuses `2.5`
   (`int_from_float`); the `_recall_state`/`_recall_gaps` doors also refuse a non-integral limit now,
   in `_whole_limit` (`sdk.py`), so the remaining route is a direct `StateRanker.rerank(page_limit=…)`
   caller, pinned by three tests in `tests/test_recall_state.py`. Fixed by answering the
   two BOUNDS natively first (`page_limit > n - 1` → whole page; `page_limit <= 0` → nothing served) and
   only then normalising the remainder with `math.ceil(page_limit) - 1`. Comparing the bounds before any
   conversion is what keeps the INITIAL `edge` in `[0, n - 2]`: initialising it at `n - 1` is what let the
   pop-step walk it to `-1` and alias `tag[-1]`, so "the whole page is served" must be `None`, and
   `page_limit > n - 1` is exactly that condition for every numeric type. ⛔ `n - 1` is NOT unreachable
   during the walk — the pop-step produces it from `n - 2`, and the in-loop correction block is what keeps
   `-1` out of the tag guards (measured with a line tracer: `edge == n - 1` occurs on the BODY lines and
   never on the guard lines, and `edge == -1` never occurs). Pinned against the shipped
   body for `0.5 / 2.0 / 2.5 / 3.0 / 5.5`; the truncation mutant reds it.
4. **P2 — that fix then narrowed `±inf`, a real the shipped guard ANSWERED** (round 3). `math.ceil(inf)`
   raises `OverflowError` where `main` served all of `inf` (`inf >= n` → no page cut) and none of
   `-inf` (`-inf <= 0` → nothing served), so the hunk that exists to accept any real regressed two of
   them. The bounds are now compared natively BEFORE any conversion, so `±inf` is answered by the same
   two arms as every other value;
   `test_an_infinite_page_limit_is_served_like_the_shipped_guard` pins both arms against the shipped
   body — measured **1 red** when the bounds are moved after the conversion.
5. **P2 — the `±inf` fix re-opened the SAME bug one value class over** (round 5). That head answered
   `±inf` with an explicit `math.isinf()` before the ceiling — but `math.isinf()` converts through
   `PyFloat_AsDouble`, so `10**400` (an ordinary `int`, and the declared type of
   `rerank(page_limit=…)`) raised `OverflowError` where the pre-#15113 body's `page_limit >= n` — an
   int↔int comparison — answered (measured at `0e99134287d`, #15107's placement; `origin/main` after
   #15113 carries that `OverflowError`, which is the regression this branch closes). This is why the
   bounds are compared natively instead: `±inf` and any-magnitude
   ints are then the SAME arm rather than a special case that can be forgotten.
   `test_a_page_limit_beyond_float_range_is_served_like_the_shipped_guard` pins it, and it is the ONLY
   test that reds when the bounds are moved after a `float()`/`isinf` conversion (measured, 1 red).
6. **P2 — the round-5 write-up blamed `math.ceil()` for a bug it does not have** (round 6). The first
   revision of §5 and of `ranking.py`'s comment said `math.ceil()` converts through `PyFloat_AsDouble`
   and therefore raises on `10**400`. Measured (Python 3.12): `math.ceil(10**400)` returns the int
   unchanged via `int.__ceil__`; only `math.isinf()` and `float()` raise. Corrected in all five files
   that repeated it (`ranking.py`, this report, the plan, the test docstring, `MEMORY.md`). ⛔ This was
   not cosmetic: the false version points a reader at `ceil` as the danger and invites a `float()`
   pre-guard, which is the exact way to reintroduce the `OverflowError` — the property that matters is
   ORDERING (bounds first), not the choice of normaliser. Verified: the round-2 `ceil`-only body PASSES
   the beyond-float-range pin and reds only the `±inf` pin.
   Measured, one mutant at a time, in a throwaway worktree: `page_limit = math.ceil(page_limit)`
   before the bounds → **1 red**, the infinite-`page_limit` pin (FAILED), with the
   beyond-float-range pin PASSING; `page_limit = float(page_limit)` → the **mirror image**, 1 red
   the other way. That is why §4's mutation row now states **1 red each, and they are DIFFERENT
   pins** instead of a shared `2 red` count.
   The same round corrected a SECOND claim: `origin/main` was used for the body that ANSWERED
   `±10**400` and raised `TypeError` for `nan`, but `origin/main` after #15113 raises
   `OverflowError` for the former and `ValueError` for the latter — re-measured by running the
   beyond-float-range pin against `origin/main`'s own `ranking.py`, where it FAILS at
   `ranking.py:997` (`math.isinf(page_limit)`). The answered behaviour belongs to
   `0e99134287d` (#15107's placement, the pre-#15113 body), which is what the plan, the pin's
   docstring and the `nan` note now cite.

`nan` is unordered and is REFUSED before and after: the pre-#15113 body raised `TypeError` (`tag[nan]`),
`origin/main` after #15113 and this branch both raise `ValueError` from `math.ceil(nan)`. That is a
deliberate deviation from the pre-#15076 shipped body (the test
file's reference), whose SINGLE `there >= page_limit` guard falls through for `nan` and serves the whole
page, identically to `page_limit=None` (measured) — an accident of an unordered comparison, not a
meaning anyone chose. Round 5 found the deviation stated in four places and pinned in none, which is how
a decision reverts silently; `test_an_unordered_page_limit_is_refused_rather_than_served` now pins the
refusal (measured: 1 red when `nan` is instead mapped to the whole page).

Two false-PASS shapes were found and closed **during** PROVE, not assumed:

1. the first c_call pin matched `arg` against a set of `list.index`/`list.pop`/`list.insert`
   descriptors. A **bound** method call reports the BOUND METHOD object, so the set matched nothing and
   the pin passed on the shipped loop (995 calls, 0 counted). Fixed by matching name + a `list` owner.
2. the plan's original tail pin (`> tag[s]`, fixture unspecified) passes the tail mutant whenever `s`
   is not the last index — verified numerically and corrected to an equality on `s = len(tag) - 1`.

## 6. Not verified (stated, not claimed)

- production frequency of long chains and of fan-in pages: the pins protect the BOUND, not a claim about
  how often it is spent;
- equivalence is proven only over the generated page shapes (`n <= 40`); the pre-existing contract tests
  remain the authority for `n > 40` shapes they cover;
- no end-to-end HTTP latency measurement — the cost lives in the unit-level pool, and #3834's bound is a
  server-side wait bound;
- the `durations` row for the test file is **deliberately not hand-written** (`config/ci-surfaces.yml`
  forbids a local measurement as a shard-layout input, #2818/#3419); `tools/ci_timing.py
  --refresh-durations` re-derives it from the first junit sweep, and the row's comment says the runtime
  grew.
