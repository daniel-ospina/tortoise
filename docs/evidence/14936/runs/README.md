# Run artifacts — #14936

**31 committed JSON files, from 24 distinct runs.** Copied out of the gitignored `.worktree-report/` so the
measured numbers have durable per-run backing.

⛔ **FILES ≠ RUNS, and a file count is not a run count.** SEVEN runs are committed as a wrapper PLUS its payload:
`probe.json` is `{"narrative": <run>}` and `narrative.json` IS that same `<run>` object; that holds for
`probe.json`/`narrative.json`, for `om-probe/probe.json`/`om-probe/narrative.json`, and for each of the five
2026-12-16 repeats (`2026-12-16/rep1` … `rep5`; verified: each payload compares equal). So the files number
**31** and the distinct runs number **24** — the seven pairs are not byte-identical FILES, they are the same RUN.

⛔ **What that covers, and what it does not (#15666 review P2-1).** The table below is the complete list. It backs
every figure in `learnings.md` that names a run file — including the operating-model probe, BOTH of whose runs are
here as `narrative.json` (run A) and `om-probe/narrative.json` (run B), so `learnings.md` §8's 4/33 goal-metric
figure and `ONTOLOGY.md` §8's citation of it ARE backed and can be re-derived from this repository. It does **not**
back these two claims, listed here so the gap is visible instead of implied by a sentence that overstated it:

- §2's baseline repeats — **five runs** of one unchanged prompt, **0.08 / 0.16 / 0.16 / 0.20 / 0.24** — only **0.08**
  has a committed artifact (`baseline.json`). `baseline@cap3000.json` is a different CAP ARM (0.16), and `keep_bias` /
  `positive_kinds` / `no_rule` are the committed VARIANT runs that happen to score 0.20 / 0.20 / 0.24, so a repeat landing
  on them cannot be separated from them here. The other four repeats have **no committed per-run artifact**; their
  provenance is issue comment **7515904551** (the experiment sweep).
- §2's rewrite arm (**0.52**, and its *"3,272 vs 8,413 chars"*) — **no committed artifact**. Provenance: issue comment
  **7515253218**, which is also where the 0.24 BEFORE-row it is compared against comes from.

**Why they were gitignored, and why that was wrong:** `.worktree-report/` is ignored by the repo's own rule (line 161 of
`.gitignore`), which is right for a lane's scratch state — but these files are not scratch. They are the evidence for
claims in a merged document. A number whose raw artifact is ignored is a number nobody can re-derive.

| file | what it holds | referenced by |
|---|---|---|
| `baseline.json`, `baseline@cap3000.json`, `no_rule.json`, `no_rule_examples.json`, `keep_bias.json`, `positive_kinds.json`, `completeness_floor.json`, `completeness_floor@cap3000.json`, `pointer_only.json`, `sweep.json` | the **7-variant S1 prompt sweep** and the two cap arms — per-item overlap ratios, per-lane tallies, the narrative each produced | `learnings.md` §2 |
| `kind-menu.json` | the **six-arm menu experiment** — same points, six menus, per-row gold/assigned/overlap | `learnings.md` §4 |
| `kind-oracle.json`, `kind-oracle-nodup.json` | the **oracle** (gold sentence, no extraction) with and without the duplicated kind removed | `learnings.md` §1 |
| `kind-arm.json`, `kind-arm-forced.json`, `kind-arm-nosim.json`, `kind-arm-fixed.json` | the **two-stage classifier** through its four configurations (baseline tail, forced adjudication, no similarity, with descriptions+widening) | `learnings.md` §6 |
| `narrative.json` (+ its wrapper `probe.json`) | **operating-model probe run A** — arm `narrative`, threshold 0.45: **31 points / 36 entities / 7 operators**; gated 8/25 matched, all 15/45, kind-match 0 | `learnings.md` §8 (the comparison run) |
| `om-probe/narrative.json` (+ its wrapper `om-probe/probe.json`) | **operating-model probe run B** — the same arm and threshold: **33 points / 23 entities / 4 operators**; gated 11/25 matched, all 16/45, kind-match 0 | `learnings.md` §8 and `ONTOLOGY.md` §8 — **the 4/33 goal-metric figure is THIS run** |
| `2026-12-16/rep1/narrative.json` (+ its wrapper `probe.json`) | **operating-model probe re-measurement repeat 1** — arm `narrative`, threshold 0.45: **12 points / 17 entities / 12 operators**; gated 10/25 matched, 3/25 kind agreement, 10/25 matched-and-linked; all 14/45 matched, 3/45 kind agreement, 14/45 matched-and-linked | `learnings.md` “Re-measurement: 2026-12-16” |
| `2026-12-16/rep2/narrative.json` (+ its wrapper `probe.json`) | **operating-model probe re-measurement repeat 2** — same arm and threshold: **6 points / 24 entities / 0 operators**; gated 6/25 matched, 2/25 kind agreement, 1/25 matched-and-linked; all 8/45 matched, 3/45 kind agreement, 3/45 matched-and-linked | `learnings.md` “Re-measurement: 2026-12-16” |
| `2026-12-16/rep3/narrative.json` (+ its wrapper `probe.json`) | **operating-model probe re-measurement repeat 3** — same arm and threshold: **26 points / 26 entities / 0 operators**; gated 6/25 matched, 2/25 kind agreement, 3/25 matched-and-linked; all 11/45 matched, 3/45 kind agreement, 8/45 matched-and-linked | `learnings.md` “Re-measurement: 2026-12-16” |
| `2026-12-16/rep4/narrative.json` (+ its wrapper `probe.json`) | **operating-model probe re-measurement repeat 4** — same arm and threshold: **13 points / 21 entities / 0 operators**; gated 4/25 matched, 1/25 kind agreement, 4/25 matched-and-linked; all 10/45 matched, 2/45 kind agreement, 5/45 matched-and-linked | `learnings.md` “Re-measurement: 2026-12-16” |
| `2026-12-16/rep5/narrative.json` (+ its wrapper `probe.json`) | **operating-model probe re-measurement repeat 5** — same arm and threshold: **10 points / 23 entities / 0 operators**; gated 5/25 matched, 1/25 kind agreement, 0/25 matched-and-linked; all 10/45 matched, 2/45 kind agreement, 2/45 matched-and-linked | `learnings.md` “Re-measurement: 2026-12-16” |

## The two operating-model probes, and the difference between them

Both are the `narrative` arm at `threshold: 0.45`, scored against the SAME 45-item gold set, on the same code.
What differed is the EXTRACTION, and the artifacts record only its output (the probe stores emitted
points/entities/operators and per-row match; it does not store the document or the prompt), so the cause of the
difference is **not established** here — only its shape:

| | run A (`narrative.json`) | run B (`om-probe/narrative.json`) |
|---|---|---|
| emitted points | 31 | 33 |
| emitted entities | 36 | 23 |
| emitted operators | **7** → 7/31 ≈ 23 % | **4** → 4/33 ≈ 12 % |
| gated (25) matched | 8 | 11 |
| all (45) matched | 15 | 16 |
| kind-match | 0 | 0 |

**Both are quoted, and neither is the "real" one.** The ruling in `ONTOLOGY.md` §8 cites run B because that is
the observation that motivated it (4 operators over 33 points). Run A prices the same structure at 7/31, so the
finding is not a one-off artifact of a single run — and it is stated this way rather than by replacing 4/33 with
7/31, because that would silently drop the observation the decision was actually taken on.

## The 2026-12-16 re-measurement (5 repeats, main `d2840308f2`)

Run on 2026-12-16 against the same ladder (`granularity-ladder.md`, `--only-doc S1`, 45 rows), the same source
(`product/2026-07-10-agent-coordination-layer-plan.md`), the same arm (`narrative`) and threshold (`0.45`), with
the production extractor model. The command was `uv run python tools/operating_model_probe.py --ladder
… --source … --only-doc S1 --threshold 0.45 --arms narrative --out-dir docs/evidence/14936/runs/2026-12-16/repN`,
five separate invocations; all five exited 0 and none was discarded. The provider reported serving `deepseek-flash`
when `deepseek-v4-flash` was requested (the probe's model-substitution warning); no baseline artifact records the
model that produced it.

| run | points | entities | operators | operators / point | gated matched (25) | gated kind agreement (25) | all matched (45) | all kind agreement (45) |
|---|---|---|---|---|---|---|---|---|
| `rep1` | 12 | 17 | 12 | 1.00 | 10 | 3 | 14 | 3 |
| `rep2` | 6 | 24 | 0 | 0.00 | 6 | 2 | 8 | 3 |
| `rep3` | 26 | 26 | 0 | 0.00 | 6 | 2 | 11 | 3 |
| `rep4` | 13 | 21 | 0 | 0.00 | 4 | 1 | 10 | 2 |
| `rep5` | 10 | 23 | 0 | 0.00 | 5 | 1 | 10 | 2 |
| **spread** | 6–26 (median 12) | 17–26 (median 23) | 0–12 (median 0) | 0.00–1.00 (median 0.00) | 4–10 (median 6) | 1–3 (median 2) | 8–14 (median 10) | 2–3 (median 3) |

**`kind agreement` is agreement with the ladder's `likely kind` column — an estimate, not a correctness label.**
The pre-2026-12-16 baseline figures record `kind_match: 0`, but that was produced by the pre-#15960 exact-string
comparison against backticked gold cells (`learnings.md` §7 item 1 separately records the namespace mismatch); it is
not a comparable kind number.

## How to re-derive a figure

```bash
# the menu arms, from the committed artifact only — no model calls
python3 - <<'EOF'
import json, collections
d = json.load(open("docs/evidence/14936/runs/kind-menu.json"))
for arm, r in d.items():
    print(f"{arm:26s} menu={r['menu_size']:>3}  match={r['kind_match_all']}/{r['matched_rows']}")
EOF

# the goal metric, from the two baseline runs AND the five 2026-12-16 repeats, no model calls
python3 - <<'EOF'
import json
paths = ["docs/evidence/14936/runs/narrative.json",
         "docs/evidence/14936/runs/om-probe/narrative.json"]
paths += [f"docs/evidence/14936/runs/2026-12-16/rep{i}/narrative.json" for i in range(1, 6)]
for p in paths:
    r = json.load(open(p))
    print(f"{p}: {r['emitted_operators']} operators / {r['emitted_points']} points")
EOF
```

## What is NOT here, and why

- **The narratives** are included only for the sweep arms; the per-arm adjudication payloads are not kept (they are
  reconstructible from the points and the menu).
- **The `--legacy-prompt` / raw-arm runs**: the raw arm never completed — `chunk_transcript` counts EDUs so it does not
  split a one-turn document (an 81,145-char piece overran S2's 32 k-token output cap), and the length-bounded retry hit
  `HTTP 402` on the fallback provider. Recorded as a blocker in `learnings.md` §8, not as a result.
- **The documents that were classified** are repo files at a known commit, named in
  `docs/evidence/14936/granularity-ladder.md`; they are not copied here.
