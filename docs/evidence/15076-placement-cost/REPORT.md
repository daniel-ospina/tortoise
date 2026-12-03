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
hermetic) grew 15 → 23 cases; no new file, so no registration home is needed.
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
  mismatches=0 (pages with page_limit=10961) in 2.2s

cost at the widest reachable pool (n=30000), via StateRanker.rerank:
  chain        0.291s  ok  (bound 10s)
  scattered    0.265s  ok  (bound 10s)
  fan_in       1.037s  ok  (bound 10s)

deterministic work bounds (n=100 / n=200):
  _row_id calls: 100 (bound 3n = 300; shipped was 19 801)
  positional calls: 0 {'index': 0, 'pop': 0, 'insert': 0} (bound 5; shipped was 995)
ALL CLAIMS HOLD
```

The generator is fixed (module-constant seed, `n <= 40`, `>= 20 000` pages asserted in-test) and covers
chains, cycles, self-naming rows, absent successors, duplicate and empty ids, and
`page_limit` over `-1 … n+1` including `== n` and `> n` — with floors on the two `page_limit` cases the
first design got wrong.

## 4. Mutation matrix — measured in throwaway copies (`/tmp`, never the worktree)

| mutant | result |
|---|---|
| **shipped body** (Task 1 reverted) | **7 red / 16 green.** Red are exactly the new mechanism pins: fan-in key uniqueness, relabel count, `_tag_between` tail, `_tag_between` bisection, 30 000-row timing (160.96 s chain), `_row_id` count (19 801 > 300), positional count (995 > 5). Green include the **14 pre-existing behavioural pins** and the differential (which is trivially green when shipped == reference). |
| **relabel branch neutralised** (duplicate key, no relabel, no retry) | **2 red:** relabel-call-count pin and fan-in key-uniqueness pin. **Differential GREEN on all 20 000 pages** — the defect is order-silent, which is why the call count exists. |
| **tail branch deleted** | **12 red.** It is *not* order-silent in this build: 0 order mismatches over 2 000 generated pages, but **386/2 000 raise** (the exhausted retry trips a fail-closed guard). So the tail unit pin is written on the fixture where the mutant's value is provably wrong (measured), not merely `> tag[s]`. |
| **hoist-only variant** (synced id list, positional moves kept) | **4 red:** positional count **1 393** ≠ 0 (the intended discriminator), 30 000-chain timing **24.2 s**, plus the two pins whose helpers that shape does not have. ⛔ The `_row_id` count pin is **GREEN** on it (100 ≤ 300) — measured, and exactly why the c_call bound was added. |

Two false-PASS shapes were found and closed **during** PROVE, not assumed:

1. the first c_call pin matched `arg` against a set of `list.index`/`list.pop`/`list.insert`
   descriptors. A **bound** method call reports the BOUND METHOD object, so the set matched nothing and
   the pin passed on the shipped loop (995 calls, 0 counted). Fixed by matching name + a `list` owner.
2. the plan's original tail pin (`> tag[s]`, fixture unspecified) passes the tail mutant whenever `s`
   is not the last index — verified numerically and corrected to an equality on `s = len(tag) - 1`.

## 5. Not verified (stated, not claimed)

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
