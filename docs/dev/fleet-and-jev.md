---
title: "Fleet Orchestration, Worktree Reports, and JEV Decision Seam"
type: engineering
domain: developer-experience
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
---

# Fleet Orchestration, Worktree Reports, and JEV Decision Seam

Operational reference moved out of `AGENTS.md`.

## Prefer `orchestrator` MCP Tools

When coordinating lanes, checking claims, or inspecting PR queues, prefer the typed `orchestrator` MCP tools over hand-rolled shell commands:

- `claim_check` — check the ref-claim registry for an issue, PR, or head SHA before dispatching (treat absence as transient, and `readable: false` as unknown, never "free").
- `lane_dispatch` — launch a lane through the harness launcher with typed refusal codes (`80` brief, `73` fork, `77` disk, `75` load, `74` land backlog, `78` cannot-verify, `72` repo target).
- `lane_list` / `lane_show` / `lane_artifact` — inspect active lanes and their last assistant turn / artifacts.
- `pr_queue` — view PR queue actions and head-bound attestation status.
- `pr_review_record` — inspect whether a PR's review record is `current`, `stale`, or `absent` (never a substitute for running the review).
- `pr_closure_audit` — confirm which issues a merged PR actually closed vs. merely mentioned.
- `box_exec` — run an allowlisted argv command on a cloud cell (no shell string).

For remote dispatches over `cmux send`, always verify delivery by checking that the target session actually received and started the prompt rather than trusting exit code 0 alone.

## `WORKTREE-REPORT.md`

When an autonomous lane finishes (or stops blocked) inside a worktree, leave a concise `WORKTREE-REPORT.md` at the worktree root covering:

1. Outcome (`DONE`, `BLOCKED`, or `PARTIAL`) and branch/PR/SHA.
2. What changed and why.
3. Exact verification commands run and their results.
4. Remaining risks, follow-up issues filed, or decisions needed.

## JEV (Decision-Only Model)

JEV (TypeSafe's closed-schema decision model returning calibrated `Choice`, `Score`, or `Noul` probabilities) is used when a decision is about **meaning** inside a fixed set of options — letting the model label while calling code owns pre-filtering, thresholds, caching, and fail-closed degradation.

- In-repo use: `tortoise/s2_decision_seam.py` (off by default, controlled by `TORTOISE_S2_DECISION_SEAM`). Full architecture and measured costs live in [S2-DECISION-SEAM.md](../architecture/S2-DECISION-SEAM.md). Do not rebuild it.
- Fleet callers under `~/.pi/agent/scripts/` (`turn-classify.py`, `ask-owner.py`, `lane-actions.py`) and `~/.pi/agent/state/lane-verdict.py` should track the `jev-latest` alias; after bootstrapping from an older checkout, verify with:

```bash
grep -rn 'JEV_MODEL =' ~/.pi/agent/scripts/turn-classify.py ~/.pi/agent/scripts/ask-owner.py ~/.pi/agent/state/lane-verdict.py
```
