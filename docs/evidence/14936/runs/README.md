# Run artifacts — #14936

**19 committed JSON files**, copied out of the gitignored `.worktree-report/` so the measured numbers have durable
per-run backing. Every figure quoted in `learnings.md` resolves to one of these.

**Why they were gitignored, and why that was wrong:** `.worktree-report/` is ignored by the repo's own rule (line 161 of
`.gitignore`), which is right for a lane's scratch state — but these files are not scratch. They are the evidence for
claims in a merged document. A number whose raw artifact is ignored is a number nobody can re-derive.

| file | what it holds | referenced by |
|---|---|---|
| `baseline.json`, `baseline@cap3000.json`, `no_rule.json`, `no_rule_examples.json`, `keep_bias.json`, `positive_kinds.json`, `completeness_floor.json`, `completeness_floor@cap3000.json`, `pointer_only.json`, `sweep.json`, `*@cap*.narrative.md` | the **7-variant S1 prompt sweep** and the two cap arms — per-item overlap ratios, per-lane tallies, the narrative each produced | `learnings.md` §2 |
| `kind-menu.json` | the **six-arm menu experiment** — same points, six menus, per-row gold/assigned/overlap | `learnings.md` §4 |
| `kind-oracle.json`, `kind-oracle-nodup.json` | the **oracle** (gold sentence, no extraction) with and without the duplicated kind removed | `learnings.md` §1 |
| `kind-arm.json`, `kind-arm-forced.json`, `kind-arm-nosim.json`, `kind-arm-fixed.json` | the **two-stage classifier** through its four configurations (baseline tail, forced adjudication, no similarity, with descriptions+widening) | `learnings.md` §6 |
| `probe.json`, `narrative.json`, `om-probe*/` | the **operating-model probe** — emitted points/entities/operators and per-row kind match | `learnings.md` §8 |

## How to re-derive a figure

```bash
# the menu arms, from the committed artifact only — no model calls
python3 - <<'EOF'
import json, collections
d = json.load(open("docs/evidence/14936/runs/kind-menu.json"))
for arm, r in d.items():
    print(f"{arm:26s} menu={r['menu_size']:>3}  match={r['kind_match_all']}/{r['matched_rows']}")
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
