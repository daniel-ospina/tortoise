---
title: "Repo Safety, Git Workflow, and the Public/Private Boundary"
type: engineering
domain: platform
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: public repo boundary, git worktree safety, lane-scoped stash, public repo hygiene
aboutObjects: "tools/public_repo_hygiene.py, tools/lane_wip.py, tools/lane_stash.py, CONTRIBUTING.md, #8051, #10812, #15919"
---

# Repo Safety, Git Workflow, and the Public/Private Boundary

Operational reference moved out of `AGENTS.md`.

## Public vs. Private Repository Boundary

**This repository is PUBLIC. Write private company material into the private repo
(`daniel-ospina/premise-labs`) from the start — do not write it here and plan to move it.** The rule
it applies is `CONTRIBUTING.md` → *"May this be committed to a public repo?"*.

**Goes to `premise-labs`, never here:** company strategy and sequencing · competitive intelligence
(profiles, moats, weakness analysis, attack plans) · GTM, sales and SEO playbooks · unit economics,
cost basis, margins, per-tier COGS · investor, board and legal/counterparty documents · proprietary
eval suites/datasets. Public `tortoise` may reference evals without publishing them.

**Stays here:** the published offer (`product/pricing.json`) · how the product behaves ·
measurements of the product's own behaviour · mechanism-named technical comparisons of other
systems (`docs/research/2026-09-09-competitor-memory-architecture.md`,
`docs/benchmarks/comparison-systems.md`). The difference is the **audience**, not the topic: "is
this a mechanism we would explain to a customer, or is it what we think about a rival?"

**Why the directory is the whole problem:** a public repo is a publication. A file committed here is
published in that moment and **stays readable in git history after a later commit deletes it** —
`#15919` retired 22 such files from `main` rather than reorganising them.

### The guard and what to do when it refuses you

```bash
uv run python tools/public_repo_hygiene.py --all          # CI: the whole tracked tree
uv run python tools/public_repo_hygiene.py --staged       # .husky/pre-commit (also a .pre-commit hook)
uv run python tools/public_repo_hygiene.py --diff origin/main --semantic   # .husky/pre-push
```

A refusal prints **why** (the rule), **where the content belongs** (`premise-labs/<path>`), and
**how to override** it.

⚠️ **The two hooks run only once husky is installed** — `core.hooksPath` is unset in a fresh
checkout (`#672`), so on a bare clone `.husky/pre-commit` and `.husky/pre-push` are inert and CI is
the only enforcement, which is *after* the push — and only over the tree a merge would publish, so a
document added and then deleted on the same branch is invisible to it. Until the hooks are live,
**run the command yourself as the last step before pushing**: `--diff origin/main` (`--staged`
belongs *before* the commit — it is empty after one, and reports `0 file(s) checked`). Do not read
"the hook is in the repo" as "the hook ran".

The override is deliberate and takes one of two forms, in the file itself: `audience: public` in YAML
frontmatter, or a `# public-repo-ok: <reason>` line among the first 20. ⛔ Both LOSE to an
`audience: private` / `confidential: true` in the same file, and neither is a substitute for asking
whether the document should be public at all. `--semantic` (Layer 1.5) asks the `jev` model the
question a path rule cannot answer; it runs **locally only** and **fails open** (a missing key, an
offline laptop or a timeout prints one warning and never blocks a push).

## Git Workflow

- **Before any commit:** invoke the `commit-workflow` skill. Branch prefixes: `feat/`, `fix/`,
  `chore/`. PRs auto-merge by default (no staging hold unless labeled `deploy:staging`).
- **Pre-commit hook enforces agent-infra version sync** via `.husky/pre-commit`.
- Always work in an isolated worktree (never edit or reset a dirty shared root checkout). Commit
  with `git commit -F <unique-file>` — never `-m`, heredocs, or a bare `git stash`.

### ⛔ Never `git worktree remove --force` a dirty worktree — pin the work first

`worktree remove --force` on a worktree with uncommitted changes returns **0** and destroys the
content **irrecoverably**: an uncommitted line was never in the object DB, so there is no reflog
entry, no `git fsck --unreachable` commit, and no repair recipe — measured on a lane carrying
~4,500 uncommitted lines when its worktree vanished under a live reviewer process (`#10812`).

Run `uv run python tools/lane_wip.py pin` first — before a long step, a reviewer hand-off, or any
`remove`/`rm -rf`/reaper window. It snapshots BOTH views (`lane_wip`'s scratch-index tree of tracked
modifications + untracked non-ignored files + deletions, and the real index tree) into
`refs/pi-lane-wip/<lane-key>/<n>` **without touching HEAD, the index, or the working tree**, so a
pin is safe to take. `... list` shows the lane's pins, `... recover <ref> --into <path>` puts one
back (the positional is the pin ref or its sha, NOT an index), and `... recipe` prints the recovery
path.

### ⛔ Never run a bare `git stash pop` / `apply` / `drop` in a worktree lane

`refs/stash` and its reflog live in the **common** git dir, so the stack is repo-GLOBAL: a peer
lane's `git stash push` renumbers YOUR entry, and your unqualified `git stash pop` then applies and
**drops the PEER's entry** into your worktree (`#2654`, `#3539`, `#8051` — three recorded incidents).
It presents as a *successful* pop: no conflict, no warning, no different exit status.

Use `python tools/lane_stash.py push|pop|list` instead — it pins every entry to
`refs/lane/<lane-key>/stash/<n>` and restores **by sha**, so a peer's entry is unreachable in either
direction. `python tools/lane_stash.py check` is the executable detector (exit 1 = a bare
`git stash pop` here would take work that is not provably this lane's; exit 2 = a state error, so
treat ANY non-zero as "do not run a bare `git stash pop`").

- `python tools/lane_stash.py recover <sha>` restores THIS lane's own dropped entry; it refuses an
  entry another lane's ref or `[<lane-key>]` marker names, or one not provably this lane's — pass
  `-m` to assert ownership deliberately.
- `python tools/lane_stash.py discover` lists unreachable stash commits that no lane ref pins and the
  register no longer enumerates, with the exact `recover` invocation (or `restore: NONE` when
  parents are pruned).
- To restore a *peer's* dropped entry, use `git stash store -m "<original subject>" <sha>` (the commit
  survives in the object DB), or let that lane recover it from its own worktree.
- The lane rule also exists one repo up in agent-infra (skills + guard extension) as
  agent-infra `#1264`. `tests/test_lane_stash.py` carries the 2-worktree reproduction.
