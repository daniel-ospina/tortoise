# [REVIEW] PR #15564 — docs-only, 4 files, 221 insertions

You are a FRESH-CONTEXT code reviewer. You have no memory of prior review rounds and no investment in
any prior fix. Review the ACTUAL diff and return a verdict.

## RESEARCH FIRST — before you decide anything (agent-infra#2258)

INTERNAL: read what the repo and tracker ALREADY hold before judging: `gh pr view 15564`, its comments
(the root-cause corrections live there), `git log --all --grep`, and the files themselves in the
worktree. This PR is #15564 replacing a closed #15552. Issue is #15537.
EXTERNAL: not required for a docs-citation review unless a numeric/factual claim needs a primary
source; if it does, use `web_fetch` (rung 3) on the primary source rather than training memory.
RUNG: 3 — `web_fetch` on a primary source (only if a claim genuinely needs it).

CONTRADICTION TEST: the governing recorded decision is the owner ruling that a PENDING 500-Q row must
be ANNOTATED with the committed 50-Q pilot beside it, not filled from the pilot (this is what #15537
asks for). No recorded decision reaches the citation-form choices; if you find the diff contradicting
that ruling, say so.

## What to review

- Repo: `daniel-ospina/tortoise`
- Worktree (your cwd): `/home/cmux/tortoise/.worktrees/prd-15564`
- Head under review: `e4922523a91ca7f744365ebf0bf22c359a082e24`
- Base: `origin/main`
- Get the diff with: `git diff origin/main...HEAD`

Files changed (docs only — nothing under `tortoise/`, `tools/`, `tests/`, `config/`):
- `docs/benchmarks/comparison-systems.md`
- `docs/benchmarks/longmemeval-500q/run-report.md`
- `docs/benchmarks/w7a-comparison-rows-for-2106.md`
- `docs/evidence/2026-10-25-longmemeval-pilot-s/README.md`

## What to check — and ONLY these

1. **Numbers must re-derive from a committed artifact.** Every figure the diff states (counts of
   questions, commits, files, scores, percentages) must be traceable to a file in the repo or to the
   pilot evidence directory `docs/evidence/2026-10-25-longmemeval-pilot-s/`. A number with no artifact
   behind it is a P0. Say which file proves each number you accept, or name the number you could not
   verify.
2. **Direction and scope of every claim.** Watch for a claim that overstates what was measured — e.g.
   presenting the 50-Q pilot's result as the 500-Q row's result, or claiming a "PENDING" row is
   complete. The PR's whole purpose is to annotate, not to fill.
3. **Internal consistency across the four files.** The same fact must not be stated two different ways
   in two files (the predecessor's history shows this class of bug repeatedly).
4. **No deleted disavowal.** A prior round deleted a disavowal and had to restore it. Confirm every
   caveat/footnote that scopes a number is still present.
5. **Markdown lint.** If `markdownlint` is available in the worktree, run it on the four files; report
   real violations only, not style preferences.

Do NOT review test coverage, CI config, or anything outside the four files — there is nothing else in
this diff.

## Verdict format — REQUIRED

Return EXACTLY one of:

- `NO ISSUES FOUND` — verbatim, alone, if and only if you found nothing that needs changing.
- Otherwise: a numbered list of issues, each with:
  - severity (P0 blocking / P1 should-fix / P2 nit)
  - `file:line`
  - what is wrong, **with the evidence you actually read** (quote the artifact)
  - the specific fix

Do not soften. Do not invent issues to look thorough. A false finding is worse than a missed nit
because it changes a correct artifact and marks the change as an improvement.
