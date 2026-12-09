# Run artifacts — #14936

**19 committed JSON files, from 18 distinct runs.** Copied out of the gitignored `.worktree-report/` so the
measured numbers have durable per-run backing. Every figure quoted in `learnings.md` resolves to one (or, for the
goal metric, BOTH) of these — see the two probe runs below.

⛔ **FILES ≠ RUNS, and the count said 19 before this was checked.** `probe.json` is `{"narrative": <run>}` and
`narrative.json` IS that same `<run>` object — one run committed as a wrapper plus its payload — so the files
number 19 and the runs number 18. (They are not byte-identical FILES: one is wrapped. They are the same RUN.)
The goal metric quoted in `learnings.md` §8 and `ONTOLOGY.md` §8 came from the OTHER probe, which was measured
in a gitignored directory and never copied — see `om-probe/` below.

**Why they were gitignored, and why that was wrong:** `.worktree-report/` is ignored by the repo's own rule (line 161 of
`.gitignore`), which is right for a lane's scratch state — but these files are not scratch. They are the evidence for
claims in a merged document. A number whose raw artifact is ignored is a number nobody can re-derive.

| file | what it holds | referenced by |
|---|---|---|
| `baseline.json`, `baseline@cap3000.json`, `no_rule.json`, `no_rule_examples.json`, `keep_bias.json`, `positive_kinds.json`, `completeness_floor.json`, `completeness_floor@cap3000.json`, `pointer_only.json`, `sweep.json`, `*@cap*.narrative.md` | the **7-variant S1 prompt sweep** and the two cap arms — per-item overlap ratios, per-lane tallies, the narrative each produced | `learnings.md` §2 |
| `kind-menu.json` | the **six-arm menu experiment** — same points, six menus, per-row gold/assigned/overlap | `learnings.md` §4 |
| `kind-oracle.json`, `kind-oracle-nodup.json` | the **oracle** (gold sentence, no extraction) with and without the duplicated kind removed | `learnings.md` §1 |
| `kind-arm.json`, `kind-arm-forced.json`, `kind-arm-nosim.json`, `kind-arm-fixed.json` | the **two-stage classifier** through its four configurations (baseline tail, forced adjudication, no similarity, with descriptions+widening) | `learnings.md` §6 |
| `narrative.json` (+ its wrapper `probe.json`) | **operating-model probe run A** — arm `narrative`, threshold 0.45: **31 points / 36 entities / 7 operators**; gated 8/25 matched, all 15/45, kind-match 0 | `learnings.md` §8 (the comparison run) |
| `om-probe/narrative.json` (+ its wrapper `om-probe/probe.json`) | **operating-model probe run B** — the same arm and threshold: **33 points / 23 entities / 4 operators**; gated 11/25 matched, all 16/45, kind-match 0 | `learnings.md` §8 and `ONTOLOGY.md` §8 — **the 4/33 goal-metric figure is THIS run** |

### The two operating-model probes, and the difference between them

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

## How to re-derive a figure

```bash
# the menu arms, from the committed artifact only — no model calls
python3 - <<'EOF'
import json, collections
d = json.load(open("docs/evidence/14936/runs/kind-menu.json"))
for arm, r in d.items():
    print(f"{arm:26s} menu={r['menu_size']:>3}  match={r['kind_match_all']}/{r['matched_rows']}")
EOF

# the goal metric, from BOTH probe runs, no model calls
python3 - <<'EOF'
import json
for p in ("docs/evidence/14936/runs/narrative.json",
          "docs/evidence/14936/runs/om-probe/narrative.json"):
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
