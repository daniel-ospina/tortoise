---
title: "#14911 re-run — the artifact bundle for the stages 1–4 measurement"
type: evidence
domain: platform
doc_status: live
created: 2026-12-01
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, mechanism conformance
aboutObjects: "#14911, #14910, #14912, #14913"
ownedBy: epistemic-team
---

# #14911 re-run — the artifact bundle

The **same** instrument from `docs/evidence/14911-layered-eval/` (corpus, two pack profiles,
`run_tiers.py`, `score_tiers.py`, 42 pre-registered thresholds — byte-identical to `#14913`, see
`git diff origin/main -- docs/evidence/14911-layered-eval/`), run against the PR head for `#14912`.

- **What it found, per tier:** [`REPORT.md`](REPORT.md).
- **Every number, generated:** [`TABLES.md`](TABLES.md) — the 42 rows per sample, the stability
  table, per-tier counts, every metric, the cost.
- **How those tables are produced:** [`compare_runs.py`](compare_runs.py) — a pure function of the
  committed `scores.json` bundles: no graph, no socket, no model call.

| directory | what it is |
|---|---|
| `baseline-committed/` | `#14913`'s recorded run — the two files the comparison reads, `scores.json` and `run-index.json`, copied from `docs/evidence/14911-layered-eval/out/` (that run's 26 `tier-*.json` artifacts stay in their own bundle; they are the same run) — the before the issue cites (**14 PASS / 20 FAIL / 8 UNMEASURED**, whatever the PR title said) |
| `before/` | a **fresh** run of `origin/main` @ `5aa5ea49506` (the PR's own branch point) on this lane's container |
| `after-run1/`, `after-run2/` | two fresh runs of `origin/feat/14910-integration-12` @ `c0a8cd02ada` |
| *(each fresh run)* | `scores.json`, `run-index.json`, `run.log.stderr`, and the 26 `tier-*.json` artifacts so the score can be re-derived offline. ⛔ **No `run.log`:** the three committed `run.log` files were byte-identical to the pre-existing `#14913` log (one md5, and a last line naming a worktree neither arm ran in), so they were not this lane's runs — deleted rather than shipped misleading. `run.log.stderr` **is** per-arm (three distinct digests) and is committed |

`events.jsonl` is not committed (raw SDK journal, see `.gitignore`) — the same rule the instrument's
own bundle carries.

**Two samples per arm on purpose.** The extractor is an LLM call, so the same code does not produce
the same numbers twice: 4 of 42 verdicts flip between two runs of the BEFORE arm, 3 between two runs
of the AFTER arm. Without that measurement, a single-sample before→after cannot be told from noise.

Nothing here changes product code, a threshold or a ground truth. `t14911_*` graphs only, on private
lane containers; `live-v5` is never addressed.
