# Run artifacts — #14936

**19 committed JSON files**, copied out of the gitignored `.worktree-report/` so the measured numbers have durable
per-run backing.

⛔ **What that covers, and what it does not (#15666 review P2-1).** The table below is the complete list. It backs every
figure in `learnings.md` that names a run file. It does **not** back these three claims, listed here so the gap is
visible instead of implied by a sentence that overstated it:

- §2's baseline repeats — **five runs** of one unchanged prompt, **0.08 / 0.16 / 0.16 / 0.20 / 0.24** — only **0.08**
  has a committed artifact (`baseline.json`). `baseline@cap3000.json` is a different CAP ARM (0.16), and `keep_bias` /
  `positive_kinds` / `no_rule` are the committed VARIANT runs that happen to score 0.20 / 0.20 / 0.24, so a repeat landing
  on them cannot be separated from them here. The other four repeats have **no committed per-run artifact**; their
  provenance is issue comment **7515904551** (the experiment sweep).
- §2's rewrite arm (**0.52**, and its *"3,272 vs 8,413 chars"*) — **no committed artifact**. Provenance: issue comment
  **7515253218**, which is also where the 0.24 BEFORE-row it is compared against comes from.
- The operating-model probe (**33 points / 23 entities / 4 operators**) — **no committed artifact**. The committed
  `probe.json` / `narrative.json` are the `narrative` arm and record **31 / 36 / 7**. The figures are quoted in
  `learnings.md`'s *"Applied: relation vocabulary + outcome"* section and in `ONTOLOGY.md` §8, and their provenance is
  issue comment **7517828282**; the `om-probe` run was never copied out of the lane's scratch directory, so it cannot be
  re-derived from this repository — which is why that figure is a claim about a run that is no longer reproducible here,
  not a number with backing.

**Why they were gitignored, and why that was wrong:** `.worktree-report/` is ignored by the repo's own rule (line 161 of
`.gitignore`), which is right for a lane's scratch state — but these files are not scratch. They are the evidence for
claims in a merged document. A number whose raw artifact is ignored is a number nobody can re-derive.

| file | what it holds | referenced by |
|---|---|---|
| `baseline.json`, `baseline@cap3000.json`, `no_rule.json`, `no_rule_examples.json`, `keep_bias.json`, `positive_kinds.json`, `completeness_floor.json`, `completeness_floor@cap3000.json`, `pointer_only.json`, `sweep.json` | the **7-variant S1 prompt sweep** and the two cap arms — per-item overlap ratios, per-lane tallies, the narrative each produced | `learnings.md` §2 |
| `kind-menu.json` | the **six-arm menu experiment** — same points, six menus, per-row gold/assigned/overlap | `learnings.md` §4 |
| `kind-oracle.json`, `kind-oracle-nodup.json` | the **oracle** (gold sentence, no extraction) with and without the duplicated kind removed | `learnings.md` §1 |
| `kind-arm.json`, `kind-arm-forced.json`, `kind-arm-nosim.json`, `kind-arm-fixed.json` | the **two-stage classifier** through its four configurations (baseline tail, forced adjudication, no similarity, with descriptions+widening) | `learnings.md` §6 |
| `probe.json`, `narrative.json` | the **operating-model probe**, `narrative` arm — 31 points / 36 entities / 7 operators at threshold 0.45, per-row kind match. ⚠️ The separate `om-probe` run (33 / 23 / 4) that §8 and `ONTOLOGY.md` §8 quote is **NOT** among these files | `learnings.md` §8 |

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
