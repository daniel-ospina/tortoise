---
title: "Fleet Orchestration, Worktree Reports, and JEV Decision Seam"
type: engineering
domain: platform
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: fleet orchestration, worktree report, dispatch delivery, JEV decision seam
aboutObjects: "orchestrator MCP tools, tools/worktree_report.py, tools/cmux_dispatch.py, tortoise/s2_decision_seam.py, docs/architecture/S2-DECISION-SEAM.md"
---

# Fleet Orchestration, Worktree Reports, and JEV Decision Seam

Operational reference moved out of `AGENTS.md`.

## Prefer `orchestrator` MCP Tools

When coordinating lanes, checking claims, or inspecting PR queues, prefer the typed `orchestrator` MCP tools over hand-rolled shell commands. The `orchestrator` MCP entry is **lazy**: run `mcp_load orchestrator` once before calling these tools.

- `claim_check` — check the ref-claim registry for an issue, PR, or head SHA before dispatching (treat absence as transient, and `readable: false` as unknown, never "free").
- `lane_dispatch` — launch a lane through the harness launcher with typed refusal codes (`80` brief, `73` fork, `77` disk, `75` load, `74` land backlog, `78` cannot-verify, `72` repo target).
- `lane_list` / `lane_show` / `lane_artifact` — inspect active lanes and their last assistant turn / artifacts.
- `pr_queue` — view PR queue actions and head-bound attestation status.
- `pr_review_record` — inspect whether a PR's review record is `current`, `stale`, or `absent` (never a substitute for running the review).
- `pr_closure_audit` — confirm which issues a merged PR actually closed vs. merely mentioned.
- `box_exec` — run an allowlisted argv command on a cloud cell (no shell string).

For remote dispatches over `cmux send`, always verify delivery by checking that the target session actually received and started the prompt rather than trusting exit code 0 alone.

## `WORKTREE-REPORT.md`

**Owner ruling, 2026-10-28 (`#10220`):** every lane writes `WORKTREE-REPORT.md` before it exits — worktree + branch, files changed, each suite run with pass/fail/skip counts, the commands used, and anything it could not do. A file on disk survives a truncated reply; a message does not (two measured lanes finished complete and green and returned nothing — `#8933`, `#10122`).

```bash
uv run python tools/worktree_report.py init --issue <N>          # FIRST, before any test run
uv run python tools/worktree_report.py run --cmd '<the exact command you would type>'
uv run python tools/worktree_report.py note --not-done '<what you could not do, and why>'
uv run python tools/worktree_report.py check                     # 0 green · 3 red-but-valid · 1 invalid
```

- ⛔ **Never hand-write the report, and never assert a count.** The tool derives pass/fail/skip from the output it captured and has no flag that accepts a number from you — `check` re-parses the log to enforce it. A hand-written report fails `state-missing`.
- `init` is written BEFORE the first suite, so a lane killed mid-run still leaves its worktree, branch, and file list behind.
- A **red** suite is recorded honestly and is valid evidence (`check` exits `3`, never `0`); never drop a failing suite to look green.
- Its files (`WORKTREE-REPORT.md`, `.worktree-report/`) are gitignored and never committed.

**Scope:** this rule is the *producer*. The merge-path refusal to merge a lane whose report is missing/empty/unevidenced is `agent-infra#2977` (`merge-one.sh`), which calls `worktree_report.py check`.

## Confirming a `cmux` Dispatch Landed

Never dispatch to a cmux pane with a bare `cmux send` — exit 0 means *bytes were written to the terminal*, not *the message became a conversation message*. Use `tools/cmux_dispatch.py`, the only dispatch path that confirms the ARTIFACT:

```bash
uv run python tools/cmux_dispatch.py send --workspace <ws> --surface <surf> \
    --label <lane> --file <brief.txt>        # 0 consumed · 4 queued (delivered) · 1 not consumed · 2 usage · 3 transport
```

Two live failure modes are invisible to `cmux send`'s exit code (`#4292`): a **send-during-boot race** (bytes written before pi's TUI takes stdin sit unsent or are discarded), and the **boot-block prompt** (`Press any key to continue...`), which eats the pointer or truncates the turn. The dispatcher waits for the pane to be safe, sends text + bare Enter, then confirms on positive evidence pi took the message (`latest_submitted_message` or the pending-turn `Steering:` / `Follow-up:` display), and recovers automatically (releases the composer or dismiss-and-re-sends).

A message pi ACCEPTS into its pending queue (`Steering:` / `Follow-up:`) is **delivered but not consumed** — it exits **4**, not 0 (`#7743`). `--json` carries `delivered` (true — do not re-send; that would duplicate) and `ok` (false — the turn has not started). It exits non-zero `sent-but-not-consumed` when the message appears in neither; text still in the composer is the UNSENT state.

One-line check until every caller is migrated: after dispatching, confirm the pane shows a `Working` spinner (`cmux read-screen --workspace <ws> --lines 6`) before assuming it started.

## JEV (Decision-Only Model)

JEV (TypeSafe's closed-schema decision model returning calibrated `Choice`, `Score`, or `Noul` probabilities) is used when a decision is about **meaning** inside a fixed set of options — letting the model label while calling code owns pre-filtering, thresholds, caching, and fail-closed degradation. It cannot invent a name or label that was not offered.

- In-repo use: `tortoise/s2_decision_seam.py` (off by default, controlled by `TORTOISE_S2_DECISION_SEAM`). Full architecture and measured costs live in [S2-DECISION-SEAM.md](../architecture/S2-DECISION-SEAM.md). Do not rebuild it.
- The fleet's model constant is `jev-latest` (owner ruling 2026-10-27; landed in `agent-infra#2914`). Fleet callers under `~/.pi/agent/scripts/` (`turn-classify.py`, `ask-owner.py`, `lane-actions.py`) and `~/.pi/agent/state/lane-verdict.py` should track the alias; after bootstrapping from an older checkout, verify with:

```bash
grep -rn 'JEV_MODEL =' ~/.pi/agent/scripts/turn-classify.py ~/.pi/agent/scripts/ask-owner.py ~/.pi/agent/state/lane-verdict.py
```

- **The model labels; calling code does only mechanics** — pre-filter, batching, thresholds, caching, fail-closed degradation. A caller may not let the model's probability *be* the verdict.
- **When a caller does wire it:** the request shape is pinned by the caller and verified against the live endpoint — it is deliberately NOT restated in prose. A shape copied out of prose is how the next caller gets a 400 that blames its own code; copy the working construction in the caller instead (`#7866` is the open finding on that shape).
- The previous use in `tools/collision_preflight.py` is deliberately gone (`#8175`): the claim gate now decides mechanically from the **holder** — the fleet board's (`tools/fleet_state.py`) mechanical attribution (branch slug, worktree path, the lane's own first user message) plus that lane's own `pid_alive` — never from comment prose; there is no `COLLISION_PREFLIGHT_JEV*` seam.

## Recover a stored hosted session

Run this internal job **inside the hosted worker that owns the graph**, one session at a time. Admission is process-local. If several workers serve the graph, first quiesce other writers and intake drainers. Do not start a separate process against a live writer.

Use the stable organization, graph and session IDs from the incident. Check that the original request intended extraction and failed because of a server fault. For an unknown outcome, verify the original request and worker logs before setting `confirmed_server_fault`. A missing Postgres status alone cannot establish this. Keep all identifiers and transcripts out of public reports.

```python
from tortoise.capture_backfill import run_job

target = dict(org_id=org_id, graph_id=graph_id, session_id=session_id)
preview = await run_job(**target, confirmed_server_fault=True)
if preview == "eligible":
    result = await run_job(**target, confirmed_server_fault=True, execute=True)
```

Omitting `execute` previews the candidate. Execution rechecks eligibility, recording policy, provider availability and capacity. It uses the existing v2 extractor, preserves raw turns and measures cost without another customer extraction debit. Only `recovered` confirms a new successful extraction. A repeat returns `succeeded`. A pre-existing dashboard error without an owner can be cleared by passing `legacy_error_ref` on execution **only after** correlating its exact `err_` reference with this session in the server logs; the match requires the `(ref: err_…)` text an extraction failure stores, so refusal text cannot be cleared this way. Unmatched errors stay visible.

Returned statuses:

- `eligible` — preview passed; run again with `execute=True`.
- `recovered` / `succeeded` — extraction completed now / the session was already captured.
- `busy` — a live capture, queued intake item or extraction phase owns the session (an in-flight same-session 409 is mapped here). Let it finish; investigate a stranded phase before retrying. A parked `failed` intake row is not treated as busy.
- `failed` — the attempt ran but receipt, readback, provenance or journal checks did not confirm it. Check the worker outcome and journal before another preview. Do not reset capture status or remove stored turns to force a retry. A repeat after a journal failure returns `succeeded` and clears an error owned by this session, but it does not re-emit the missing journal record — repair the journal before relying on a rebuild.
- `missing`, `unscoped`, `incomplete`, `invalid_reference` — verify ownership, the graph Session, the contiguous turn range across Record and graph, and the identifier format. A record-read failure is reported as `incomplete`. The job requires the Session's end index even if every raw turn lives in Record.
- `derived` — existing extracted work (including a partial commit) is present. Use the regular saved-backlog flow for deliberate deferrals.
- `ineligible`, `unconfirmed`, `disabled` — the session is not a stored server-fault failure, the server-fault confirmation is missing, or extraction is disabled/unavailable. Verify the original request intent and policy before retrying.

A capacity, quota or other admission refusal surfaces as an HTTPException from the gate, not as a returned status.
