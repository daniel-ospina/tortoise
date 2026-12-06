---
title: "#15452 — the write door's NAND announcement, measured (probe + per-class rate)"
type: evidence
domain: platform
doc_status: live
created: 2026-12-06
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, write door, NAND operators, lexical contradiction rule
aboutObjects: "#15452, #14924, connections.stored.contradicts, docs/evidence/14911-nand-audit/nand-classification.json"
ownedBy: epistemic-team
---

# #15452 — the write door's NAND announcement, measured

Two numbers, two directions, one population. Everything here is a re-run of a
shipped rule — no model, no fixture, no new guard (the owner's ruling is against
enforcement bloat, so the proof is the probe and a re-measured rate).

## 1. The probe, through the door (the issue's own reproduction)

`probe.py` seeds four stored claims that share the probe's vocabulary — one of
them (`"…was not written to the Postgres record"`) marked negative — then writes
the issue's probe, then writes a genuine stated opposition.

```bash
uri="$(uv run python tools/test_lane.py uri)" && eval "$uri"
uv run python docs/evidence/15452-write-door-nand/probe.py --namespace after-1
```

`--namespace` is load-bearing: the door scans `:Point` rows in the graph, so two
runs sharing a namespace scan each other's seeds and the second run's counts
describe a different population. Both legs below ran on a namespace of their own
(`rows_scanned=4` in both).

**Before** (`HEAD~1`, i.e. the tree the issue was filed against):

```
namespace=before-…  rows_scanned=4
PROBE responds with contradicts = [{"candidate": "1a24c59ac26-…", "score": 2,
  "matched_input": "written",
  "reason": "2 shared term(s) with 'written'; one side is marked negative and the other is not",
  "relation": "NAND"}]
PROBE supports = [["IMPL", "2 shared term(s) with 'written'"]]
STATED OPPOSITION contradicts = [{"candidate": "…", "score": 3,
  "reason": "3 shared term(s) with 'written'; one side is marked negative and the other is not",
  "relation": "NAND"}]
```

**After** (this tree):

```
namespace=after-…  rows_scanned=4
PROBE responds with contradicts = []
PROBE supports = [["IMPL", "2 shared term(s) with 'written'; a shared-term candidate only — no relation is asserted by either side"], …]
STATED OPPOSITION contradicts = [{"candidate": "…", "score": 3,
  "reason": "3 shared term(s) with 'written'; one side refutes the other with the SAME remaining claim",
  "relation": "NAND"}]
```

The issue's hosted run reported **three** such rows because its graph held three
rows that happened to carry a marker; this reproduction holds one. The
mechanism, the reason string and the `relation: "NAND"` are the same.

## 2. The rate on #14924's population, per class

The audit population is `docs/evidence/14911-nand-audit/nand-classification.json`
(94 counted NAND operators, `source=dispatch`, both runs, carrying the audit's
own class per row). Each row's `(a, b)` was fed to `TortoiseSDK._connection_report`
with `b` as the stored row, and counted when the door announced `relation: NAND`:

| class | before | after |
|---|---|---|
| (a) stated alternative | 3 / 4 | 0 / 4 |
| (c) spurious | 49 / 90 | **0 / 90** |
| **total** | **52 / 94** | **0 / 94** |

Per tier, before → after: `T-mitigation` 9/10 → 0/10, `T-cross-document` 9/15 → 0/15,
`T-alias` 3/8 → 0/8, `T-cross-paragraph` 7/11 → 0/11, `T-portfolio-reuse` 4/5 → 0/5,
`T-same-name-different-parent` 4/6 → 0/6, `T-nand` 8/20 → 0/20, `T-easy` 2/3 → 0/3,
`T-cross-sentence` 3/6 → 0/6, `T-enrich` 3/9 → 0/9, `T-evidence-ordering` 0/1 → 0/1.

⛔ **The `0/4` on class (a) is not a recall regression this change invents.** #14924
§0(b) replayed the same 94 rows through `main`'s triage arm
(`question_scope` → `triage_pairs`) and got `held` for **all 94**, including all 20
`T-nand` rows — the deterministic band has recall 0 on the corpus's own declared
contradictions, and the model rung that would decide them is landed **off**
(`TORTOISE_S3_DISPATCH_JEV`). The write door now applies the **same** rule as the
shipped seam instead of a second, lexical one; the recall gap is the seam's,
recorded at `#14924`, not this change's to close.

The audit's classifier has no class `(d)` (`constraint_derived`) populated in this
artifact, so nothing here says anything about constraint-derived incompatibility —
that class is declared in `classify_nand.py` and waits on a corpus tier that
declares a constraint (`#14924` §7 Q6).
