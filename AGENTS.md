# AGENTS.md — Tortoise

Lean instructions for coding agents working in `daniel-ospina/tortoise` (Python graph engine, SDK, MCP server, dashboard, and belief-propagation engine for agent memory and reasoning). Detailed setup, testing, and fleet recipes live in `docs/dev/` and are loaded only when needed.

## 1. Working With Daniel (Owner UX)

- **Auto-continue by default.** Keep moving through research, edits, tests, and PRs without pausing for "Ready?", "Proceed?", or "Should I continue?". Stop **only** at a real gate: (1) an explicit decision/approval gate below, (2) high consequence risk (data loss, security, unrecoverable recurring cost >$10/mo), (3) genuine ambiguity after research (<50% confidence), or (4) another agent live-working on the same target.
- **Auto-file gaps.** When you hit a bug, workflow gap, or pre-existing defect, check for an existing GitHub issue and add to it — or file a new one — without asking permission first.
- **Research first, then ask clearly.** Before asking Daniel a question, research comparable practices and check Tortoise for existing decisions. If new evidence contradicts a recorded decision, do not silently override it: reopen that decision in Tortoise (and on its issue) with the evidence and argue it explicitly.
- **Plain, canonical language.** Use canonical terms from `docs/ONTOLOGY.md` and product docs. Technical jargon is fine **when you explain it briefly in plain words**. Every internal reference (issue/PR numbers, env flags, internal scripts/tools, or acronyms) **must be explained** so a reader does not have to look it up. When a real decision is needed, give concise context, options, tradeoffs, and a recommendation.
- **Short recaps.** End turns with current state, key decisions/changes, and any genuine next gate or action — never blow-by-blow debugging trivia unless it changed scope or architecture.

## 2. Dogfood Tortoise for Decisions

- **Record decisions and reasoning in Tortoise** instead of bare prose "user rulings" with no rationale. Every meaningful decision should capture the question, options considered, evidence, **why** the option was chosen, mitigations, and boundary conditions — using the `tortoise-decide` workflow (`tortoise_choices` for mutually exclusive options, `tortoise_link_entities` for `supports`/`refutes`/`selectedIn`/`consideredIn`, `tortoise_adjust_relationship` for mitigations and relevance modifiers, and `tortoise_record_decision` when human approval applies) and linking back to the relevant GitHub issues and graph objects.
- **File product friction.** If Tortoise itself blocks, times out, or forces awkward steps during dogfooding, file or update a GitHub issue with the exact tool output rather than silently routing around it.
- *(See the managed `tortoise:mcp-first` block at the bottom of this file for the read-via-MCP rule.)*

## 3. Product-Level Gates (Harmonized)

Check with Daniel before changing any of the following:

- **Public MCP tools or public SDK methods** *(also enforced in CI by `tools/surface-guard.py` and `config/surface-manifest.yml`)*.
- **Ontology** (`docs/ONTOLOGY.md` — canonical concepts, node types, and relationship semantics).
- **User-facing copy and UX** (prompts, dashboard text, setup flows, error messages shown to users).
- **Major architecture changes** — **exempt** from stopping to ask when grounded in Tortoise decision reasoning, research, and an objective eval optimization loop.

## 4. Lean Tests — Triage Process

Prefer fewer, coarser, behavior-level tests over many granular design-shaped checks. Use this 3-step triage process whenever writing, reviewing, or repairing a test:

1. **Shape-pin check:** *Would a better implementation of the same behavior fail this test?* If **yes**, it pins internal design rather than behavior — **delete or collapse it** instead of reverting the improvement.
2. **Artifact check:** *Does it only inspect documentation, comments, line numbers, citations, or another test's plumbing?* If **yes**, **delete it**.
3. **Behavior check:** *Does it verify a user-visible output, contract, or data/security invariant?* If **yes**, **keep it** — and collapse duplicate granular tests for that same behavior into one broader test.

## 5. Core Engineering & Repo Safety

- **Good > Easy.** Fix root causes instead of adding band-aids, redundant guards, or bureaucratic checks. Right-size intelligence: use deterministic code for mechanics and decision models (like JEV, TypeSafe's closed-schema classifier) where meaning classification fits (see `docs/dev/fleet-and-jev.md`).
- **Fix broken infrastructure — don't silently work around it.** If an MCP server, DB, or API fails, diagnose and fix the root cause, or stop and escalate with a proposed fallback before switching backends or architecture.
- **Skills & independent review.** Read relevant skills before starting work. Run a fresh-context independent review before shipping; fix findings and re-review until clean.
- **Git & editing discipline.** Always work in isolated worktrees (never edit or reset a dirty shared root checkout). Commit with `git commit -F <unique-file>` (never `-m`, heredocs, or bare `git stash`). Verify tests/checks before claiming work is done.
- **Public vs. private repo boundary.** Public `daniel-ospina/tortoise` holds engine code and API contracts. Company strategy, go-to-market (GTM), pricing, customer pilots, **and proprietary eval suites/datasets** belong in private `daniel-ospina/premise-labs` — public `tortoise` may reference evals without publishing them.
- **Disposable tenants & early credential checks.** Run write experiments against `tools/scratch_tenant.py` (never ambient production keys), and verify remote write access early before investing time in an undeliverable diff. Details: `docs/dev/testing-and-tenants.md`.
- **Orchestration & handoffs.** Prefer typed `orchestrator` MCP tools (`claim_check`, `lane_dispatch`, `pr_queue`, `pr_review_record`, `pr_closure_audit`) over hand-rolled shell scripts, and leave a concise `WORKTREE-REPORT.md` when an autonomous lane finishes. Details: `docs/dev/fleet-and-jev.md`.

## 6. Quick Repo Reference

- **Python 3.12+ (`uv run`):** Dev setup needs `uv sync --extra embeddings --extra parity` (omitting an extra removes it). Type hints: `from __future__ import annotations`. Node 20+ plain CJS for root tooling scripts.
- **Repo `scripts/` pointer:** Materialise once per machine via `uv run python tools/link_agent_infra_scripts.py` (see `docs/dev/agent-infra-setup.md`).
- **Tests (private Docker lane — safe on cells):** `uv run python tools/test_lane.py run -- tests/ -v`, or export into the current shell in two steps:

  ```bash
  uri="$(uv run python tools/test_lane.py uri)" || exit 1
  eval "$uri"
  ```

  Embedded-only carve-out: `TORTOISE_TEST_CARVE_OUT=1 uv run pytest ...`. Full guide: `docs/dev/testing-and-tenants.md`.
- **Key docs:** `docs/00_index.md` (topic routing), `docs/ONTOLOGY.md` (canonical terms), `CONTRIBUTING.md` (PR & surface workflow), `docs/dev/agent-infra-setup.md`, `docs/dev/testing-and-tenants.md`, `docs/dev/fleet-and-jev.md`, `docs/architecture/S2-DECISION-SEAM.md`.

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
