# Shared agent instructions
<!-- Generated from agent-infra/templates/AGENTS.base.md. Change shared rules there. -->

Keep this shared section identical in every repo. Before work, read the full project section after `AGENTS-BASE-END` for commands, product boundaries and safety checks. Open the file directly if context was truncated. Resolve shared skills and scripts from `$AGENT_INFRA_PATH` (required in the shell profile).

## ⛔ HARD RULE: Auto-Continue — NEVER PAUSE WITHOUT A REASON

Carry authorized work through verification. Skip routine permission questions. Pause for an explicit human gate, P0 consequences (data loss, security or irreversible cost over $10/month), or genuine ambiguity after research (under 50% confidence). Continue independent work. Stop when only unassigned process improvements remain.

## ⛔ HARD RULE: Process Problems Are Yours To Fix

Repair stale claims, flags and faulty checks. Respect P0 and approval gates. Reversing a recorded decision is a **reopen** under the contradiction test below.

**When the owner approves the content of an exact change, apply it.** A changed proposal needs fresh approval. **Unsure which diff was approved**? Show that exact diff, ask for the one-line confirmation and never apply it until confirmed.

## ⛔ USER QUESTIONS PROTOCOL

Use these steps on every turn, including background work, recovery and resumed sessions. Never present a bare choice or issue number. Keep the full decision understandable on a phone.

1. **Contradiction test first.** Check prior owner decisions in Tortoise, plans and issues before
   adopting findings. Existing practice alone is insufficient. If evidence changes, reopen the decision
   in its original home with the new evidence and seek approval before reversal. Record deliberate
   departures from common practice with `OVERRIDES:`, the default and reason on the issue and in the
   decision record.
2. Before asking, call `orchestrator:owner_question` with `action=triage`. For `AUTO_DO`, deduplicate and
   dispatch routine bugs, filing and repairs. Preserve human approval for UX/copy, ontology, public
   surface changes and irreversible risks. Use `tortoise-decide` for reopens. For secrets use
   `request_secret` or the external-store credential gate.
3. For each human decision, use `action=submit_brief` with the relevant `tortoise_decision_id`. Ranking
   alone never delivers it. State the question, context, prior decision check, completed relevant
   research with sources and findings, options and consequences, recommendation and reason, why human
   judgment remains and exact replies. For criteria checks give criteria and validation plan alongside
   evidence. For UX/UI first show an interactive phone-width prototype inline via `html_preview` then
   `html_render`. Set `prototype_shown=true` only after rendering. Preview interactions confer no
   approval.
4. Repair refused briefs before asking. If saved with `native_action_required`, never resubmit. Run the
   listed `t3_thread_organize` actions once and verify `pinned=true` with the targeted `t3_thread_list`. Show the accepted
   brief verbatim in its owning thread without changing labels. Keep internal instructions out of user text.
5. Keep status updates separate. On any follow-up, wake or resumed turn omit unrelated asks. For a
   pending decision use `action=remind` and present the complete message unchanged, including reply
   labels. Never infer an answer. On resolution call `action=status` with the original `receipt_id`
   and `state=ANSWERED` or `state=WITHDRAWN`. Even on a tool error, inspect the saved result. For
   `updated=true` with `t3_surface.action=unpin` and `t3_surface.native_action_required`, or
   `transitioned_pending_native_unpin`, never repeat the transition. Only after the last open
   question, perform each requested native unpin once and verify `pinned=false` via `t3_thread_list`.
   See `docs/ops/owner-question.md` in agent-infra.

## Research Discipline

Use `research` for investigations, comparisons and decisions, including delegated work. Direct `web_search` is limited to trivial single facts. Check the hosted Tortoise graph first (load lazy MCP with `mcp_load tortoise`). Confirm direction with a recent linked point or create one before building or dispatch. Read `how-to-use-tortoise` before writing. Record findings and refutations with a source or number, one claim per point, linked to goals, prior decisions and outcomes.

## ⛔ HARD RULE: Process Discipline

Follow applicable skills and workflows. Fix failures or obtain explicit authorization before deviating. Protect unrelated edits, evidence and permissions.

## Debugging Discipline

At the first unexpected behavior invoke `debug-workflow` before investigating. Reproduce the problem and verify the cause.

## ⛔ HARD RULE: Fix Broken Infrastructure

Repair the original dependency. Never silently switch backends, disable checks or change architecture. If blocked, research the cause, present evidence and obtain approval for any alternative.

## ⛔ DESIGN PRINCIPLE: Good > Easy

When choosing between two approaches, prefer the one that produces the better outcome. Favor lean designs. For infrastructure, category A covers silent loss, false passes, bypasses, inert or no-op enforcement. File and fix these. For category B (friction or bureaucracy) state the user consequence. Skip time-only costs and keep other B findings as notes. Resolve blockers on active work.

## File Pre-Existing Bugs

Symptom check — search for the root cause before filing.

**Unless the symptom check above shows it is a symptom of an existing issue**, file each new or pre-existing product defect promptly. Add evidence to existing issues without duplicating them. File a retirement issue for a tool needing multiple manual repairs per use. Prioritize by customer impact. Dispatch P0/P1 by priority, P2 only with operator-set `queue-accelerator`. Never inflate priority or bypass assignments or standing constraints.

## ⛔ HARD RULE: Skill Compliance

Read each applicable SKILL.md and its required workflow files in full before acting. Respect human gates. Pi restores tracked reads across sessions with a 24-hour idle limit. Recheck changed instructions.

Resolve these paths from agent-infra.

| Operation | Required skill |
|---|---|
| Git and PR delivery | `skills/commit-workflow/SKILL.md` |
| Add or remove a worktree | `skills/using-git-worktrees/SKILL.md` |
| Supabase, migrations and row policies | `skills/supabase/SKILL.md` |
| Tortoise graph writes | `skills/how-to-use-tortoise/SKILL.md` |

### Review Loop Protocol

Use the skill's fresh-context reviewer every round. Run to a clean verdict or a documented exit. Check findings against source before changing anything. Mark disproved findings `DO NOT APPLY` in the review record. After fixes, re-review and log findings, fixes and evidence. Only a fresh `NO ISSUES FOUND` or the skill's defined clean verdict counts. Never self-attest. Keep review evidence tied to the reviewed commit.

#### Hard Cap

Follow the skill's bound and `proportional-gates`. Default to 10 cycles only when unspecified. Respect explicitly uncapped workflows. For adversarial review declare the threat surface, test every class, require green CI and a fresh verdict within two cycles. File residuals from round one. Report `THREAT SURFACE COVERED` with the prescribed evidence. <!-- adversarial-bound: cap=2 -->

This is a **runaway guard**. Use `research` each code-review cycle. At ten and each subsequent High cycle reassess and continue only with verified behavioral progress. Respect tighter caps. Simplify commentary and rethink repeated fixes. For unresolved stalls, caps, convergence or aborts, follow the skill's recovery, exact markers and escalation path. Never call unresolved work clean.

## Delivery and coordination

- Before edits check prior work, claims, branches, worktrees and rescued WIP. In T3 use `orchestrator:claim.acquire` for the issue or PR with `T3CODE_THREAD_ID`. Stop on contention. Renew and release with the latest commit while owner. Respect publisher takeover.
- Parallelize independent work, respecting dependencies. Use Pi `task` with the configured default. Only prescribed second-model gates can use `$SECOND_MODEL`. Label any permitted stand-in. Include `RESEARCH FIRST`, `CONTRADICTION TEST` and `PREVIOUS WORK` from `scripts/orchestrator-harness/brief-gate.sh --section`. Verify liveness from the actual worktree and multiple signals. Missing data means unknown. Before killing, rebuilding or resetting, enumerate all matches, verify the target and owner and recheck live state immediately before acting. Never use a first match alone.
- Snooze headed cloud work for 24h at startup. Keep reviewers internal. Unsnooze and pin only for an accepted question, marking unread when supported. After the last reply, unpin and snooze for another 24h when work resumes. Stay snoozed on quiet completion. Never archive mid-turn. Settle finished reviewers and completed goals only.
- Run `commit-workflow` before committing, pushing or merging. Never use a bare shared stash. Use durable repo worktrees under `.worktrees/`, cell storage under the durable cell roots. Keep plans and work out of temporary storage. Inspect the full state, ignored files and ownership before removal. Never discard work from a single status, missing signal or wedge report. Never run bare `git worktree prune`. Stage named paths only, avoid multiline sed edits and commit via `git commit -F` with a worktree-unique message file. Preserve hooks. Regenerate conflicted generated files. Restrict any history repair to your own branch with a lease.
- **Harness-owned PR review & merge**. For watched repos with `auto_merge_conditions`, test locally and hand a ready non-draft PR to the harness. Ignore queue boilerplate. Use `--draft` to hold outside auto-ready branch patterns. Follow through manually if deployment blocks further work or `orchestrator:fleet_census` confirms an outage. Otherwise let the controller drive review, repairs and merge. Record blockers in comments. Leave attested PR bodies intact.
- Test observable behavior at the coarsest useful level. Verify CI on the current fetched SHA using all pages and the newest run per app, workflow and job. Any failed or unknown completed conclusion is red. Only success, skipped and neutral pass. Empty, incomplete or still-running results without a known failure are unknown. Use the repo merge rail. Only for queue-only outages under #2936, reproduce the actual steps locally, post the output and disclose the exceptional merge path. Require head-bound review and every check the change could fail. Preserve independent safety gates.

## Search

### Use

Search tracked files or a bounded directory. Include untracked files when relevant.

```bash
rg -n 'pattern' -g '*.py'
git grep -n -e 'pattern' -- '*.py'
find src/ -name '*.ts'
```

### Avoid

Avoid unbounded scans of dependencies, worktrees and build outputs.

```bash
grep -rn 'pattern' .
find . -name '*.ts'
```

## Privacy and editing

Keep code comments to the reason behind a choice. Remove stale commentary. Skip standalone cosmetic review commits. Review instructions, executable examples and public contracts as behavior. Never expose secrets. Keep private strategy, competitor and GTM documents in `premise-labs`. Honor public-repo hygiene checks.

## Documentation and communication

Extend the existing documentation and register new documents where indexed. Include entity metadata from the owning team and governing agreement. Keep MEMORY.md under 150 lines for raw coding traps. Append verified lessons to their proper home and flag contradictions.

Begin responses with local `[HH:MM AM/PM]`. Announce skills and delegation. Before external, sensitive or outside-project reads say `📡 source — what — why`. Summarize outcomes, evidence, remaining risks and decisions in plain language.

<!-- AGENTS-BASE-END -->

## Repo-Specific Conventions — Tortoise

### Project Identity

Public repository that houses:

- **Tortoise:** Python graph engine for semantic/epistemic/episodic agent memory and reasoning (SDK, MCP server, EP belief propagation)
- **Strategy docs:** product strategy, competitive analysis, pricing research
- **Internal operations:** agent skills, CI/CD, coordination scripts (shared with premise-labs lineage)
- **Web presence:** company `premiselabs.co`, product marketing `tortoise.premiselabs.co`, dashboard `app.premiselabs.co`

### Working With Daniel (Owner UX)

- **Auto-continue by default.** Keep moving through research, edits, tests, and PRs without pausing for "Ready?", "Proceed?", or "Should I continue?". Stop **only** at a real gate: (1) an explicit decision/approval gate below, (2) high consequence risk (data loss, security, unrecoverable recurring cost >$10/mo), (3) genuine ambiguity after research (<50% confidence), or (4) another agent live-working on the same target.
- **Auto-file gaps.** When you hit a bug, workflow gap, or pre-existing defect, check for an existing GitHub issue and add to it — or file a new one — without asking permission first.
- **Research first, then ask clearly (owner rulings 2026-12-20, Tortoise `1a294e94198-1c6a5c82d098`, `daniel-ospina/agent-infra#4897`).** When `orchestrator:owner_question` is available, route every candidate owner question through `action="triage"` first, and call `action="submit_brief"` only if triage routes it to Daniel (never post bare `"issue 1234 blocked, recommend option B"` asks). Match effort to complexity and domain:
  - **Trivial / internal process glitches** → execute or fix the tooling root cause automatically (never ask Daniel).
  - **Simple local choices** → decide locally and move on.
  - **Medium standard questions** → check Tortoise/issues and research comparable practices / SOTA; adopt if consensus holds and no guarded domain is hit.
  - **Moderate trade-offs** → run Light `tortoise-decide` (one pass, 3–5 criteria/findings from Tortoise).
  - **Complex / multi-priority trade-offs** → run Full `tortoise-decide` pulling existing org priorities from Tortoise as criteria.
  - **Deep technical / architecture trade-offs** → do **not** ask Daniel to pick low-level technical options; use `tortoise-decide` + empirical technical validation/evals, pausing for a brief **Criteria Check** (confirm the criteria before wiring edges) only when crossing multiple org priorities or when Tortoise has low coverage.
  - **Revisiting prior recorded decisions is allowed via Tortoise.** Old decisions were made in an older context; pull the *WHY* (criteria, findings, context, and relevance modifiers) behind the prior decision from Tortoise, add the new context/evidence, and re-rank via `tortoise-decide`. Record the updated decision logic in Tortoise (and relay to the issue); escalate to Daniel only if it lands in a guarded domain or requires strategic re-weighting of company priorities. *(Note: this 2026-12-20 ruling supersedes the stricter blanket reopen language in upstream `AGENTS.base.md` above until synced via `daniel-ospina/agent-infra#4897`.)*
  - **Classifier outage fallback.** Never silently drop or strand a candidate owner question if the primary triage classifier is unavailable (e.g., unkeyed or returning errors): use the multi-tier fallback ending in a loud `DEGRADED_UNSCORED` state (the question is recorded as explicitly un-scored rather than dropped) with a receipt.
- **Plain, canonical language.** Use canonical terms from `docs/ONTOLOGY.md` and product docs. Technical jargon is fine **when you explain it briefly in plain words**. Every internal reference (issue/PR numbers, env flags, internal scripts/tools, or acronyms) **must be explained** so a reader does not have to look it up. When a real decision is needed, give concise context, options, tradeoffs, and a recommendation.
- **Short recaps.** End turns with current state, key decisions/changes, and any genuine next gate or action — never blow-by-blow debugging trivia unless it changed scope or architecture.

### Dogfood Tortoise for Decisions

- **Read the mandatory skills before any graph write:** read `plugins/tortoise/skills/how-to-use-tortoise/SKILL.md` in full before **any** graph write, and `plugins/tortoise/skills/tortoise-decide/SKILL.md` when recording or comparing decisions.
- **Record decisions using the canonical state-centric model (`docs/ONTOLOGY.md` §2)** instead of bare prose "user rulings" with no rationale:
  - A **decision** is an `:Event` (`eventKind: "decision"`), never a `:Point` — it holds the candidate menu (`consideredIn`, and `tortoise_choices` for mutually exclusive option sets), the selection (`selectedIn`), and its lifecycle (`startedAt`/`endedAt`).
  - **Options** are ordinary entities (`draft` `:Object` if new, or existing entity ID) — never `pointKind: "option"`.
  - **Criteria and findings** are `statement` `:Point`s (with `credibility` and `:Source` provenance via the `extractedFrom` prop, never `"criterion"` or `"evidence"` kinds) and attach to the **options** via `IMPL`/`NAND` operators (`tortoise_link_entities(..., operator=True)`), never to the decision Event (*"this state is based on these reasons"*).
  - Express fit, caveats, or source strength using **relevance modifiers** (`tortoise_adjust_relationship` with `reason`, `magnitude`, `charge="decrease"|"increase"`) or **operator ratings** (`bias`, `precision`, `consistency`, `directness`) on the operator — never `NAND` an option or criterion for bad fit.
  - Rank read-only with `tortoise_rank_options(decision=<decision_id>)`; close a decision with TWO calls — the selection edge via `tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)` (`selectedIn` is a structural edge, not a property; `tortoise_update_knowledge`'s `props` arm cannot write it) and `endedAt` via `tortoise_update_knowledge(id=<decision_id>, props={"endedAt": <iso_utc>})` (`tortoise_record_decision` is only for human artifact-approval `approvedBy` records). Link back to relevant GitHub issues and graph objects.
- **File product friction.** If Tortoise itself blocks, times out, or forces awkward steps during dogfooding, file or update a GitHub issue with the exact tool output rather than silently routing around it.
- *(See the managed `tortoise:mcp-first` block at the bottom of this file for the read-via-MCP rule.)*

### DECISION RELAY: the answer is recorded where the work is gated

When the owner answers a question, the answer is **relayed to the artifact the next lane reads** — never left in a conversation. An answer that survives only in a chat is invisible to the lane that must obey it, which is the same failure the `OVERRIDES:` marker above exists to prevent. Relay it into one of the recorded homes, and say which one:

- **a comment on the decision issue** — the default; the issue is what a lane actually reads;
- **the decision section of the plan doc** that governs the work;
- **a Tortoise decision Event (`:Event` with `eventKind: "decision"`),** when it outlives the issue (never a `:Point`);
- **the gate's own record**, where the work is gated by a manifest: the MCP/SDK surface rule records the owner's approval in `docs/product/canonical-mcp-tools.md` (a PR number and Daniel's handle), which the next `tools/surface_manifest.py cut` copies into `config/surface-manifest.yml` (the manifest is a committed snapshot, never a live reader) — `CONTRIBUTING.md` → "The MCP tool surface and public SDK methods cannot grow by accident" is the procedure this rule is cited from.

The relay is the point. A decision that is not recorded on the artifact is not a decision — it is a default that holds until the next lane re-decides it.

### Product-Level Gates (Harmonized)

Check with Daniel before changing any of the following:

- **Adding, removing, or renaming public MCP tools or public SDK methods** *(so the public surface list does not grow or change unchecked; also drift-checked in CI by `tools/surface-guard.py` and `config/surface-manifest.yml`; full rule below under **MCP/SDK Surface Approval**)*. Improving an **existing** tool or method (bug fixes, performance/ergonomics, backward-compatible enhancements that do not touch UX/copy/ontology or break contracts) does **not** require stopping for surface approval.
- **Ontology** (`docs/ONTOLOGY.md` — canonical concepts, node types, and relationship semantics).
- **User-facing copy and UX** (prompts, dashboard text, setup flows, error messages shown to users).
- **P0 irreversible risk** (data loss, security, or unrecoverable recurring cost >$10/mo — see clause (2) under **Working With Daniel** above).
- **Major architecture changes** — **exempt** from stopping to ask when grounded in Tortoise decision reasoning, research, and an objective eval optimization loop (pause for a brief **Criteria Check** — confirm the criteria before wiring edges — only when crossing multiple org priorities or when Tortoise has low coverage).

#### ⛔ HARD RULE: MCP/SDK Surface Approval — Ask Daniel Before You Change the Surface

You may **not** add, remove, or rename a tool on the MCP surface, or a method on the SDK surface,
without **human approval from Daniel**. This is a mandated rule, not a suggestion, and it is not
machine-enforced.

- **THE RULE.** The MCP tool surface is `TOOL_REGISTRY` in `tortoise/tool_registry.py`; the SDK
  surface is the public (non-underscore) methods on `TortoiseSDK` in `tortoise/sdk.py`. Adding,
  removing, or renaming either is a surface change that requires approval so the list does not
  grow or shift unchecked. **Improvements to an existing tool or method** (bug fixes, internal
  optimizations, or backward-compatible refinements that do not alter UX/copy/ontology or break
  existing contracts) are **allowed** without stopping for surface approval.
- **WHY IT EXISTS.** The surface is the contract every agent and customer integration is built
  on — changing it changes what every agent can see and do, so it materially affects customer
  outcomes.
- **WHAT TO DO.** Get Daniel's approval **first**, before you write the change or re-cut the
  baseline, through the "USER QUESTIONS" / "DECISION RELAY" path above: name the tool or method,
  say what it does and why it is needed. Then follow `CONTRIBUTING.md` → "The MCP tool surface and
  public SDK methods cannot grow by accident".
- **THE GATE IS NOT THE APPROVAL.** `tools/surface-guard.py` and `tools/surface_manifest.py check`
  are **drift controls**: a change that updates the code and `config/surface-manifest.yml`
  together **passes both**. They catch an *unrecorded* change and cannot tell an approved addition
  from an unapproved one. A green run is not consent.

Do **not** propose replacing this with a GitHub ruleset, `CODEOWNERS`, a required second approver,
or a separate automation identity — the owner **rejected** that direction on #4282 as
over-engineering.

### Lean Tests — Goal, Hard Rules, and Heuristics

- **Goal:** Keep the test suite small, fast, and focused on real user-visible behavior; prefer deleting noise and collapsing granular tests.
- **Hard Rules (Protected — never delete):**
  - **Governance & ontology guards** protecting canonical specs from rogue edits (for example, `docs/ONTOLOGY.md` approval/anti-drift guards and doc-affiliation checks).
  - **Customer contract surfaces** (public MCP tools and public SDK methods via `config/surface-manifest.yml` / `tools/surface-guard.py`, the write path, search, onboarding, billing, and auth).
  - **Data-loss, security, and tenant/permission isolation invariants.**
- **Heuristics (for everything else):**
  1. **Artifact check:** tests only docs prose, line numbers, citations, or another test's plumbing → **delete**.
  2. **Shape-pin check:** *would a better implementation of the same behavior fail this test?* → **delete or rewrite at the output boundary** (never revert an improvement to satisfy it).
  3. **Granularity check:** 3+ micro-tests asserting facets of one behavior → **collapse into one coarser behavior test**.

Additional Tortoise rules:

- **Before deleting a test, read `docs/ONTOLOGY.md`.** Some tests hold the ontology rather than pinning design; those stay. If a test and the doc disagree, research which one is right.
- **Cite docs by document and section heading**, never a line number or row ordinal, and do not write a test asserting a heading or row exists (`#15350`). A manifest row or registry entry counts as an artifact only where it restates documentation; the MCP/SDK surface baseline (`config/surface-manifest.yml`, tool-registry membership) is a customer-contract surface → **Keep**.
- **If you were dispatched because a check went red, classify the test before repairing it:** protected guard or real product assertion → fix the code; shape-pin → delete or collapse it, never revert the improvement; artifact test → delete it and say so in the PR body; if unsure, read `docs/ONTOLOGY.md` first.

### Core Engineering & Repo Safety

- **Good > Easy.** Fix root causes instead of adding band-aids, redundant guards, or bureaucratic checks. Right-size intelligence: use deterministic code for mechanics and decision models (like JEV, TypeSafe's closed-schema classifier) where meaning classification fits (see `docs/dev/fleet-and-jev.md`).
- **Fix broken infrastructure — don't silently work around it.** If an MCP server, DB, or API fails, diagnose and fix the root cause, or stop and escalate with a proposed fallback before switching backends or architecture.
- **Skills & independent review.** Read relevant skills before starting work. Run a fresh-context independent review before shipping; fix findings and re-review until clean.
- **Git & editing discipline.** Always work in isolated worktrees (never edit or reset a dirty shared root checkout). Commit with `git commit -F <unique-file>` (never `-m`, heredocs, or bare `git stash`). Verify tests/checks before claiming work is done. Full hazards: `docs/dev/repo-safety-and-git.md`.
- **Public vs. private repo boundary.** Public `daniel-ospina/tortoise` holds engine code, API contracts, and the published offer (`product/pricing.json`). Company strategy, go-to-market (GTM), internal pricing math / unit economics, customer pilots, **and proprietary eval suites/datasets** belong in private `daniel-ospina/premise-labs` — public `tortoise` may reference evals without publishing them. Full rule + `tools/public_repo_hygiene.py` guard: `docs/dev/repo-safety-and-git.md`.
- **Disposable tenants & early credential checks.** Run write experiments against `tools/scratch_tenant.py` (never ambient production keys), and verify remote write access early before investing time in an undeliverable diff. Details: `docs/dev/testing-and-tenants.md`.
- **Orchestration & handoffs.** Prefer typed `orchestrator` MCP tools (`claim_check`, `lane_dispatch`, `pr_queue`, `pr_review_record`, `pr_closure_audit`) over hand-rolled shell scripts, and leave a concise `WORKTREE-REPORT.md` when an autonomous lane finishes. Details: `docs/dev/fleet-and-jev.md`.

### Language & Runtime Conventions

- **Python 3.12+ (see `.python-version`)**, no build step; `uv run <cmd>` (e.g. `uv run pytest tests/ -v`). Canonical dev setup: `uv sync --extra embeddings --extra parity` (an explicit `--extra` is EXACT and silently removes extras you omit — see `docs/dev/testing-and-tenants.md`); `pip install -e .` remains the legacy/CI install path. Type hints: `from __future__ import annotations` at top of all modules. Prefer `from pathlib import Path`, never hardcoded absolute paths. `uv.lock` is the dev-environment source of truth (`uv lock --check` gates drift in CI).
- **Node 20+**, plain CJS scripts with zero npm dependencies (no root `package.json`). `agent-infra/` provides shared CI tooling and bootstrap scripts.
- **Paths:** repo root is `Path(__file__).resolve().parent.parent` from `tests/`, or `Path(__file__).resolve().parent` from `tortoise/`; from `graph-scripts/` or `tests/` add the repo root to `sys.path` (`sys.path.insert(0, str(Path(__file__).resolve().parent))`).

### Key Directories

| Path | Purpose |
|------|---------|
| `tortoise/` | Python SDK, EP engine, MCP server, connectors |
| `tests/` | Test suite (pytest) |
| `graph-scripts/` | Historical graph operations (pricing decisions, migrations, audit) |
| `scripts/` → `$AGENT_INFRA_PATH/scripts` | Agent-infra shared scripts — **machine-local symlink, gitignored, not tracked** (#9475). Materialise with `uv run python tools/link_agent_infra_scripts.py`; assert with `--check`; assert the checkout is the pinned tree with `--pin-check` (#10114). A fresh clone has no `scripts/` until that runs |
| `tools/` | In-repo tooling — e.g. `collision_preflight.py`, `who_is_on.py` / `who-is-on.sh`, `gh_write_preflight.py`, `worktree_report.py`, `cmux_dispatch.py`, `test_lane.py`, `scratch_tenant.py` |
| `config/` | YAML configs (routing, pipelines) |
| `docs/` | Architecture, ontology, legal, strategy, and on-demand `docs/dev/` operational guides |
| `data/` | Event logs, extracted documents, ontology |
| `product/` | Product strategy, competition, pricing |
| `website/` | Landing page (`website/index.html`) |
| `validation/` | Schema validation rules |
| `skills/` | Agent skill definitions |
| `operations/` | Internal operations and coordination |

### Environment

- Copy `.env.example` to `.env` before running
- `TORTOISE_DB_URI` — FalkorDB connection string (`docker://` or `bolt://`)
- `AGENT_INFRA_PATH` — path to agent-infra repo (required for bootstrap, pre-commit version gate)
- See `.env.example` for all variables

### Model Selection (Pi)

- **Most tasks:** `deepseek-v4-flash` (base default)
- **Graphics/visual tasks:** `qwen3.8-max` (Qwen 3.8) — interactive session only, where configured
- **Highly complex / tricky tasks:** `qwen3.8-max` (Qwen 3.8) — interactive session only, where configured
- **`task`-tool / sub-agent dispatch:** DeepSeek ONLY, per the base-head model-override rule. Non-DeepSeek models are never used for sub-agents.

### Skill Compliance Table

| Trigger | Must invoke | Consequence of skipping |
|---|---|---|
| Any git operation (commit, push, merge) | `skills/commit-workflow/SKILL.md` | No review gate, unreviewed code in production |
| Any Tortoise graph write (create point, operator, mitigation, NAND, supersede, annotate) | `skills/how-to-use-tortoise/SKILL.md` | EP weights nuked by batch-connected mitigations, orphaned NANDs |
| Starting work on any issue whose root is being investigated anywhere in the fleet — **read the graph BEFORE you derive** | `~/.pi/agent/state/TORTOISE-GRAPH-BRIEF.md` (URI, node ids, read/write recipes, the 8 trap rules) | A lane re-derives a conclusion the map already holds — or already refuted — and reports it as new (#6134) |
| Writing an implementation plan | `skills/writing-plans/SKILL.md` | Unplanned code, missed design decisions |
| Scoping an issue | `skills/issue-scoping/SKILL.md` | Unscoped work, missed complexity rating |
| Reviewing a PR | `skills/code-review/SKILL.md` | Unreviewed code in production |
| Finding bugs | `skills/find-bugs/SKILL.md` | Missed regressions |
| Any non-trivial research | `skills/research/SKILL.md` | Shallow analysis, costly rework |
| Writing a company strategy, competitor, GTM/SEO, finance/investor or other commercial document | `docs/dev/repo-safety-and-git.md` → **Public vs. Private Repository Boundary** (and `CONTRIBUTING.md` → "May this be committed to a public repo?") | The document is PUBLISHED the moment it is committed, and stays readable in history after a later deletion (#15919 retired 22 such files from `main`) |
| Dispatching work on any issue (worktree, branch, sub-agent, parallel workstream) | `uv run python tools/collision_preflight.py <N> --repo .` — must exit 0 before dispatch | A second agent duplicates live work; overlapping PRs and a wasted dispatch cycle (#3061) |
| Starting a lane that must **land** work — run it **before the first hour** | `uv run python tools/gh_write_preflight.py --repo .` — must exit 0 | The 17-lanes/0-landings shape (read-only token shadowing the write credential); see `docs/dev/testing-and-tenants.md` |

### ⛔ HARD RULE: Collision Pre-Flight Before Any Dispatch

Before spawning a workstream, opening a worktree, or dispatching a sub-agent for issue **N**,
run the collision pre-flight — **all surfaces queried, and untruncated where truncation could
matter**:

```bash
# from the target repo's worktree (`--repo .` pins the target to THIS repo):
uv run python tools/collision_preflight.py <N> --repo .
# or name the repo explicitly (required when dispatching an issue that lives in
# another repo — the tool RESOLVES the target, it never infers it from the cwd):
uv run python tools/collision_preflight.py <N> --repo owner/name
```

**Asking "who is on #N?" is a different question from "may I dispatch?"** The pre-flight is the
*gate* — it exits 1 on a collision, 2 when a surface cannot be queried, and 4 when the issue is
already LANDED (verify and close it, or re-state the remaining scope; do NOT dispatch). For the
human-facing question use the supported verb, which *answers*: it reuses the pre-flight's own
enumeration (so the two cannot disagree), exits 0 for a complete answer — including a landed issue
reported under its own LANDED heading — and 2, never 1, when a surface could not be queried:

```bash
tools/who-is-on.sh <N> --repo .   # who holds #N — local-only branches + worktrees included
tools/who-is-on.sh --inventory    # local-only branches carrying uncommitted work (#4256)
```

Never answer "who is on #N?" from a remote-only `gh` query: it enumerates REMOTE refs only, so it
cannot see a branch that was never pushed or a worktree's uncommitted changes — and reports live
work as free (#4256).

**Consequence of skipping:** a parallel agent duplicates work already in flight — two overlapping
PRs, a wasted dispatch cycle, and a consolidation decision that should never have been needed
(#3061). A truncated or partial check is worse than none: it manufactures false confidence. Never
`grep`/`head`/`tail` a completeness check.

### ⛔ HARD RULE: Prove the Credential Can WRITE — before an hour you cannot deliver

**One line, as the lane's FIRST command — before any work you intend to deliver:**
`uv run python tools/gh_write_preflight.py --repo .`

It proves the write by **doing** it: push the commit at `HEAD` onto a namespaced throwaway ref,
confirm it with `git ls-remote`, delete it, confirm the delete. Exit **0** = `GH-WRITE-OK(<remote>)`
(credential can write repository **contents**); exit **1** = `GH-WRITE-UNAVAILABLE(<reason>)` —
read the reason: `push-unknown` / `internal-error` / `remote-unreachable` / `verify-mismatch` are
**NO VERDICT** (re-run), `delete-failed` is litter (the push already succeeded), `push-refused` is
the only credential-shaped refusal (check the detail for branch protection); exit **2** = usage.
⛔ This proves `Contents: write` only — not `Issues: write`, not `Pull requests: write`, and not a
push target that consults no credential. Full contract (ten-token closed `REASONS` set, residuals,
the three rejected proxies): `docs/dev/testing-and-tenants.md` → "Prove Write Credentials Early".

### ⛔ HARD RULE: A production write credential is never ambient — experiments run against a disposable tenant

Run write experiments only through `tools/scratch_tenant.py` with a box-shared store
(`SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch"` on **every** command — each bash call is a fresh
shell). Never run ad-hoc probes against the box's ambient credential (#15446). Mint once per box
(signup budget: 2 teams/IP/24 h). Full recipe, scrub lists, and scope: `docs/dev/testing-and-tenants.md`.

### ⛔ HARD RULE: Git Workflow — pin before destructive, never bare stash

- **Before any commit:** invoke the `commit-workflow` skill. Branch prefixes: `feat/`, `fix/`, `chore/`. PRs auto-merge unless labeled `deploy:staging`.
- **⛔ Never `git worktree remove --force` a dirty worktree — pin the work first.** `worktree remove --force` returns 0 and destroys uncommitted content irrecoverably (#10812). Run `uv run python tools/lane_wip.py pin` before a long step, a reviewer hand-off, or any `remove`/`rm -rf`/reaper window.
- **⛔ Never run a bare `git stash pop` / `apply` / `drop` in a worktree lane.** `refs/stash` is repo-GLOBAL; a peer's push renumbers your entry (#8051, three incidents). Use `python tools/lane_stash.py push|pop|list|check|recover` instead.

Full hazard detail and recovery recipes: `docs/dev/repo-safety-and-git.md`.

### ⛔ HARD RULE: Confirm the Dispatch Landed — `cmux send` Success Is Not Delivery

Never dispatch to a cmux pane with a bare `cmux send`. **Use `tools/cmux_dispatch.py`** — it is the
only dispatch path that confirms the ARTIFACT rather than the send:

```bash
uv run python tools/cmux_dispatch.py send --workspace <ws> --surface <surf> \
    --label <lane> --file <brief.txt>        # 0 consumed · 4 queued (delivered) · 1 not consumed · 2 usage · 3 transport
```

A message pi accepts into its pending queue (`Steering:` / `Follow-up:`) is **delivered but not
consumed** (exit 4). Full failure modes and the one-line check: `docs/dev/fleet-and-jev.md`.

### ⛔ HARD RULE: Every lane leaves a `WORKTREE-REPORT.md` — silence is not a result

**Owner ruling, 2026-10-28 (#10220):** every lane writes `WORKTREE-REPORT.md` before it exits.
**⛔ Never hand-write the report, and never assert a count** — a hand-written report fails
`state-missing`. Use the tool, which derives pass/fail/skip from captured output:

```bash
uv run python tools/worktree_report.py init --issue <N>      # FIRST, before any test run
uv run python tools/worktree_report.py run --cmd '<exact command you would type>'
uv run python tools/worktree_report.py note --not-done '<what you could not do, and why>'
uv run python tools/worktree_report.py check                 # 0 green · 3 red-but-valid · 1 invalid
```

Its files (`WORKTREE-REPORT.md`, `.worktree-report/`) are gitignored and never committed. Full rule
and scope: `docs/dev/fleet-and-jev.md`.

### Testing

- `pytest` defaults to the Docker FalkorDB lane; a URI-less run fails unless `TORTOISE_TEST_CARVE_OUT=1`.
- On any box/cell where nothing serves `localhost:6379` — and whenever more than one lane is testing, even if `6379` is served (`#5084`) — use `uv run python tools/test_lane.py run -- tests/ -v` (manages a private container scoped to the worktree and exports the four seam variables). `run` reaps the container it created on exit unless a peer/client is still using it (`--keep-container` to keep it for post-mortem; a reused or kept container needs `down` or the scheduled reaper).
- Two-step shell form: `uri="$(uv run python tools/test_lane.py uri)" || exit 1` then `eval "$uri"`.
- Embedded-only carve-out: `TORTOISE_TEST_CARVE_OUT=1 uv run pytest ...`.
- Full guide (extras warning, OOM/load check, private-lane seam coverage): `docs/dev/testing-and-tenants.md`.

### Documentation Filing

For topic-to-file routing, see `docs/00_index.md`. When in doubt, open `docs/00_index.md`. On-demand
operational guides live in `docs/dev/` and are registered there.

### Quick Repo Reference

- **Python 3.12+ (`uv run`):** dev setup needs `uv sync --extra embeddings --extra parity` (omitting an extra removes it). Type hints: `from __future__ import annotations`. Node 20+ plain CJS for root tooling scripts.
- **Repo `scripts/` pointer:** Materialise once per machine via `uv run python tools/link_agent_infra_scripts.py` (see `docs/dev/agent-infra-setup.md`).
- **Key docs:** `docs/00_index.md` (topic routing), `docs/ONTOLOGY.md` (canonical terms), `CONTRIBUTING.md` (PR & surface workflow), `docs/dev/agent-infra-setup.md`, `docs/dev/testing-and-tenants.md`, `docs/dev/fleet-and-jev.md`, `docs/dev/repo-safety-and-git.md`, `docs/architecture/S2-DECISION-SEAM.md`.

<!-- tortoise:mcp-first:begin v1 -->
## Tortoise: reads go through the MCP

Reads go through the Tortoise MCP (`tortoise_*` tools). Never hand-roll HTTP to
`/v1/…` and never query the graph directly.

If the `tortoise_*` tools are absent, or the server reports not-loaded, that is a
**product defect**: stop, report it, and fix the MCP — do not silently work around
it. One command names the reason:

```bash
tortoise mcp-status
```
<!-- tortoise:mcp-first:end -->
