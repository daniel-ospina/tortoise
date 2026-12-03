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
hermetic) grew 15 → 26 cases; no new file, so no registration home is needed. The float-`limit` door
pins (item 4 of §5) live in `tests/test_recall_state.py`, also already registered and already
embedded-lane, so again no new file.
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
`max(limit * 3, 30)` (`sdk.py:51229`) with `limit <= 10000` (`:51199`), i.e. **30 000 rows**, where a
single chain spent **160.96 s** against #3834's 10 s wait bound. The previous pin stopped at
`n = 300`, where the quadratic term cannot be seen — which is why the cost shipped twice.

## 2. The fix

A doubly linked list over the same row indices (`nxt`/`prv`/`head`), an integer order tag per node
(`tag`, spaced `_TAG_SPACE = 1<<64`), and the page edge tracked as a **ROW** (`edge` = the node at
position `ceil(page_limit) - 1` — which for an integer `page_limit` is `page_limit - 1`, and for a real
is the last SERVED position: `2.5` → 2, never `1.5`), never as a constant position. Both order guards
become tag comparisons:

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
| **shipped body** (Task 1 reverted) | **8 red / 18 green.** Red are exactly the new mechanism pins: fan-in key uniqueness, relabel count, relabel list-order, `_tag_between` tail, `_tag_between` bisection, 30 000-row timing (160.96 s chain), `_row_id` count (19 801 > 300), positional count (995 > 5). Green include the **14 pre-existing behavioural pins**, the differential (trivially green when shipped == reference), the float-`page_limit` pin and the infinite-`page_limit` pin (both sides are then the shipped body, which accepted reals — and `±inf` — natively), and the evidence-probe test. |
| **relabel branch neutralised** (duplicate key, no relabel, no retry) | **2 red:** relabel-call-count pin and fan-in key-uniqueness pin. **Differential GREEN on all 20 000 pages** — the defect is order-silent, which is why the call count exists. |
| **tail branch deleted** | **15 red** (re-measured at this head): 0 order mismatches over 2 000 generated pages, but **386/2 000 raise** (the exhausted retry trips a fail-closed guard), plus this round's fan-in tail arm, the real-valued `page_limit` pin, and the infinite-`page_limit` pin (that pin post-dates the 14-red measurement). So the tail unit pin is written on the fixture where the mutant's value is provably wrong (measured), not merely `> tag[s]`. |
| **hoist-only variant** (synced id list, positional moves kept) | **4 red at the pre-review head:** positional count **1 393** ≠ 0 (the intended discriminator), 30 000-chain timing **24.2 s**, plus the two helper-dependent pins that shape does not have. ⛔ **Not re-executed since**, and the arithmetic has moved: the round-2 round added a THIRD helper-dependent pin (`_relabel_tags` list-order), which this shape also lacks, so this row would be **5 red** — stated as the row's own arithmetic, not as a measurement. ⛔ The `_row_id` count pin is **GREEN** on it (100 ≤ 300) — measured, and exactly why the c_call bound was added. |
| **array-order relabel** (`for i in range(len(tag))`, not `nxt` from `head`) | **2 red** after the code-review round: the new `_relabel_tags` list-order unit pin and the fan-in key-uniqueness pin (the relabel leaves duplicate keys once `head` has moved). Before that round it red **none** — see §5. |
| **truncation** (`int(page_limit) - 1` instead of `ceil`) | **1 red:** the real-valued `page_limit` pin (`2.5` serves positions 0..2, so the edge is 2, not 1). |
| **`±inf` normalised instead of answered** (`ceil` applied to every real — what this branch's round-2 head shipped) | **1 red:** the infinite-`page_limit` pin. The exact regression the round-3 review measured against `origin/main`: the shipped guard served the whole page for `inf` and nothing for `-inf`, while `math.ceil(inf)` raises `OverflowError`. |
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
   (that admits `2.5`), or a direct `StateRanker.rerank(page_limit=…)` caller. Fixed with
   `last_served = math.ceil(page_limit) - 1`, and the
   "whole page served" arm now compares the CEILING against `n` (leaving `edge` at `n - 1` lets the
   pop-step walk it to `-1` and alias `tag[-1]`). Pinned against the shipped body for
   `0.5 / 2.0 / 2.5 / 3.0 / 5.5`; the truncation mutant reds it.
4. **P2 (#15109's own review) — the float `limit` still failed the WHOLE read one line later.** Fixing
   the placement was necessary and not sufficient: `limit` reaches `_recall_state` unvalidated and
   uncoerced (`check_confidence(recall=True, limit=2.0)` is a PUBLIC door that passes it verbatim),
   and after the placement the same float was a **slice bound** at
   `[...][:limit]` → `TypeError: slice indices must be integers or None or have an __index__ method`.
   Fixed at the DOOR instead of at each site: `_whole_limit(limit, door=…)` normalises once in
   `_recall_state` and `_recall_gaps` (which has the identical `[:limit]` cut), so `pool`,
   `page_limit=limit` and the slice all receive a real `int` by construction. A **non-integral** value
   is refused rather than truncated (`limit=2.5` asks for two-and-a-half rows and no rounding of it is
   that page). Pinned by `tests/test_recall_state.py::test_a_float_limit_serves_its_page_at_the_recall_state_door`
   — measured to red with the door normalisation removed.
5. **P2 — that fix then narrowed `±inf`, a real the shipped guard ANSWERED** (round 3). `math.ceil(inf)`
   raises `OverflowError` where `main` served all of `inf` (`inf >= n` → no page cut) and none of
   `-inf` (`-inf <= 0` → nothing served), so the hunk that exists to accept any real regressed two of
   them. `isinf` is now answered explicitly before the ceiling, and
   `test_an_infinite_page_limit_is_served_like_the_shipped_guard` pins both arms against the shipped
   body — measured **1 red** when the arm is removed. `nan` is unordered and is REFUSED before and
   after: `origin/main` raised `TypeError` (`tag[nan]`), this branch raises `ValueError`. That is a
   deliberate deviation from the pre-#15076 shipped body (the test file's reference), whose SINGLE
   `there >= page_limit` guard falls through for `nan` and serves the whole page, identically to
   `page_limit=None` (measured) — an accident of an unordered comparison, not a meaning anyone pinned.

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
