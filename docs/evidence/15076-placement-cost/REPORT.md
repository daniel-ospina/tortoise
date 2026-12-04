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
hermetic) grew 15 → **28** cases; no new file, so no registration home is needed.
**Evidence script:** `docs/evidence/15076-placement-cost/measure.py` — re-runs every claim below.

---

## 1. The defect, at file:line (shipped body, `ranking.py:930-940` at 6da99c4b8)

Per placement, the shipped loop re-derived the id list **twice** and scanned it **three times**:

```python
now = [_row_id(r) for r in order]        # ranking.py:930  <- O(n) per placement
here = now.index(ids[k])                 # :931
there = now.index(succ_of[k])            # :932
row = order.pop(here)                    # :936
order.insert([_row_id(r) for r in order].index(succ_of[k]) + 1, row)   # :938
```

`n` rows with `n-1` violations ⇒ `n + (n−1)(2n−1)` `_row_id` calls (19 801 at `n = 100`, measured)
and three positional scans per placement. The width is reachable: `_recall_state` reads a pool of
`max(limit * 3, 30)` (`sdk.py:51205`) with `limit <= 10000` (`:51175`), i.e. **30 000 rows**, where a
single chain spent **160.96 s** against #3834's 10 s wait bound. The previous pin stopped at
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
| **`±inf` normalised with `ceil` before the bounds** (`page_limit = math.ceil(page_limit)`) | **1 red:** the infinite-`page_limit` pin (`math.ceil(inf)` raises `OverflowError` where the shipped guard served the whole page for `inf` and nothing for `-inf`). The beyond-float-range pin stays GREEN because `math.ceil(10**400)` returns the SAME `int` — the answer the fix gives. |
| **`±inf` / huge-int normalised through a float before the bounds** (`page_limit = float(page_limit)`, or an `isinf`/`isfinite()` arm, applied to every real before the bounds) | **1 red:** the beyond-float-range pin (the round-5 regression, one value class over: `float(10**400)` raises `OverflowError` where the pre-#15113 body's int↔int comparison answered); `±inf` stays green. |
| **`nan` given a meaning** (mapped to `None`, i.e. the whole page) | **1 red:** the unordered-limit refusal pin. The pre-#15076 reference serves the whole page for `nan` — an accident of an unordered comparison — so the refusal is a decision that needs its own pin or it drifts back. |
| **tail branch deleted, successor LAST** | reds the fan-in key pin — this arm did not exist before the code-review round (the mid-page fixture never reached the tail branch at all: 0 of 101 `_tag_between` calls). |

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
   tail branch WAS entered — measured: the tail mutant now reds it.
3. **P2 — a real-valued `page_limit` raised** `TypeError: list indices must be integers or slices, not
   float` where the shipped loop answered: `edge = page_limit - 1` was used as an index, while the
   shipped guard compared a POSITION against it (`there >= page_limit`) and accepted any real. The route
   is the IN-PROCESS one, not JSON-RPC — `tortoise_recall` annotates `limit: int | None` and
   `FunctionTool.from_function` validates with pydantic, which coerces `2.0` to `2` and refuses `2.5`
   (`int_from_float`); it is `_recall_state(limit=…)`, whose only gate is the `1 … 10000` range check
   (that admits `2.5`), or a direct `StateRanker.rerank(page_limit=…)` caller. Fixed by answering the
   two BOUNDS natively first (`page_limit > n - 1` → whole page; `page_limit <= 0` → nothing served) and
   only then normalising the remainder with `math.ceil(page_limit) - 1`. Comparing the bounds before any
   conversion is what makes `n - 1` unreachable as an `edge`: leaving `edge` at `n - 1` lets the
   pop-step walk it to `-1` and alias `tag[-1]`, so "the whole page is served" must be `None`, and
   `page_limit > n - 1` is exactly that condition for every numeric type. Pinned against the shipped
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
   ⚠️ `math.ceil()` is NOT on that list — it returns an `int` argument UNCHANGED, so a `ceil`-only
   mutant answers the huge int exactly like the fix and leaves this pin green; the converting calls
   (`float()`/`isinf()`/`isfinite()`) are the ones that raise.

6. **P2 — the round-5 mechanism claim was FALSE, and the mutant count followed from it** (round 6, no
   code change). Five artifacts said `math.isinf()` **and** `math.ceil()` convert via
   `PyFloat_AsDouble`. `math.ceil` does not: it returns an `int` argument unchanged (`math.ceil(10**400)
   == 10**400`, measured on the repo's 3.12.3), so the `ceil`-only mutant the docstrings named answers
   the huge int exactly like the fix and leaves the beyond-float-range pin GREEN while reddening only
   the infinite-`page_limit` pin — a different pin from the one the shared `2 red` row implied. Measured
   in a throwaway worktree, one mutant at a time: `page_limit = math.ceil(page_limit)` before the
   bounds → **1 red** (`test_an_infinite_page_limit_is_served_like_the_shipped_guard` FAILED,
   `test_a_page_limit_beyond_float_range_is_served_like_the_shipped_guard` PASSED);
   `page_limit = float(page_limit)` before the bounds → the **mirror image**, 1 red the other way. The
   row is now split into those two mutants. The same round corrected `origin/main` used for the
   pre-#15113 body: `origin/main` after #15113 raises `OverflowError` for `±10**400` and `ValueError`
   for `nan` — re-measured by running this file's big-int pin against `origin/main`'s own
   `ranking.py`, where it FAILS at `ranking.py:997` (`math.isinf(page_limit)`) — so the "answered"
   behaviour is cited to `0e99134287d` (#15107's placement, the pre-#15113 body) instead.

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
