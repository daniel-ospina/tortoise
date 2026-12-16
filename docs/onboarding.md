---
title: "Onboarding — the in-dashboard wizard (#1976 / #14907)"
type: decisions
domain: operations
doc_status: live
created: 2026-08-23
updated: 2026-12-10
ownedBy: epistemic-team
---

# Onboarding wizard

The first-run experience is a 5-step getting-started wizard **inside the
dashboard** (`website/apps/dashboard/src/wizardFlow.js`, `wizardPrompts.js`,
`harnesses.js`, `main.jsx`):

1. **Create your Organization** — creates the user's Organization (required,
   editable name) or lets them accept a pending invitation.
2. **Choose how you'll use Tortoise** — presentation fork (`For my internal
   setup`, `Build an application on top`, or `Not sure yet — decide later`).
   Changeable while setup is unfinished (`#14907`) — ⛔ **except for a COMPACT
   Organization, which is never changeable** whatever its status: it inherited
   its fork at creation and `write_fork` refuses the change (`forkAnswerChangeable`,
   `wizardFlow.js`; `tortoise/onboarding/state.py`).
3. **Connect your agent harness** — progressive-reveal multi-select checklist
   covering 9 harness leaves across Claude (Code [plugin route + fallback],
   Desktop, Web), Codex, Cursor, Pi, Hermes, Antigravity, and ChatGPT. Includes
   per-harness session recording controls, and — for the leaves that carry a
   recorder seam, **not** the three teach-human leaves (Claude Desktop, Claude
   Web, ChatGPT) — a live per-harness connection status strip with
   `Re-check connection`, plus a non-blocking advance warning with a copyable
   diagnostic prompt.
4. **Additional data sources** — optional integrations grid (`MemorySources`
   component shared with `Settings → Memory sources`) for GitHub issues,
   GitHub documents, and upcoming connectors.
5. **You're all set** — clean success screen. It hands over a **starter prompt
   switcher** (`DECIDE_PROMPT_OPTIONS` in `wizardPrompts.js`: *Product:
   Prioritize next 2 weeks*, *Engineering: Build vs. buy*, *Founder: Validate
   next assumption*, and *Seed: Import repo docs and decisions*, the Day-1
   seeding chip added by #16018), a copyable card for the selected prompt, and the
   persistent-memory payoff note (`DECIDE_PAYOFF_NOTE`). `main.jsx`'s
   `isBuildFork ? … : …` renders that block in the ELSE arm — the **self** fork —
   so the **build** fork's done page is its connection report instead, headed
   `Finish connecting in your app` until the server observes a write.
   (`#15763`, an owner ruling that **OVERRIDES** `#14907` DECISION 12's single
   prompt; the diagnosis prompt is DECISION 13.)

## Agent-native discovery & 1-line setup (#15902)

Outside the in-dashboard wizard, coding agents and users can start with a single prompt:

```text
Set up Tortoise with me: https://premiselabs.co/setup.md
```

Public discovery endpoints served from `website/` on `https://premiselabs.co`:

- `https://premiselabs.co/llms.txt` — concise overview, when to use / when not to use Tortoise, and credential-safe MCP links.
- `https://premiselabs.co/llms-full.txt` — expanded epistemic graph overview and the registered MCP tools (`config/surface-manifest.yml`): 26 served over hosted HTTP, with the 3 stdio-only tools marked.
- `https://premiselabs.co/setup.md` — harness-by-harness setup guide (OAuth-first for Antigravity and OAuth-capable harnesses, password-manager-friendly key handling, `#3540` no-secrets-through-LLM invariant).
- `https://premiselabs.co/.well-known/mcp.json` — machine-readable MCP endpoint (`https://api.premiselabs.co/mcp`) and OAuth 2.1 discovery metadata.

## Shipped skills vs. optional next set (#4643 / #1652 / #15762)

- **Core shipped set (3 skills, installed by `install-tortoise-skills.sh` and
  authored in `daniel-ospina/tortoise-skills-and-integrations`, sha-pinned in
  `config/served-skills-upstream.yml`):**
  - `how-to-use-tortoise` — safe graph write operations, `#14936` signed
    relevance modulation, `#6151` operator rating (SUPPORT), `#15147`
    Event/entity decision model, search modes, and discovery on the live
    29-tool MCP surface.
  - `tortoise-decide` — the 8-step decision workflow (`eventKind: decision`
    Event, ordinary/draft option entities, `consideredIn`/`selectedIn`
    participation edges, read-only scenario ranking via `tortoise_rank_options`).
  - `tortoise-file-finding` — filing a research finding as a `statement` Point
    with `:Source` provenance (`extractedFrom`) and surfacing connection
    candidates.
- **Onboarding instructions (read, not installed — `#4365`):**
  `tortoise/onboarding/SKILL.md` (mirrored byte-identically to
  `website/apps/dashboard/public/skills/tortoise-onboarding/SKILL.md`).
- **Optional next set (served at `https://app.premiselabs.co/skills/<name>/SKILL.md`,
  deliberately not installed by default — `#1652`):**
  - `research-domain` — graph-guided research loop (`tortoise_check_confidence(recall=True, mode="gaps", ...)`).
  - `analyse-for-contradictions` — read-only contradiction audit against the graph.

## Server-owned completion state

Onboarding progress is held in the graph (`tortoise/onboarding/state.py`,
`tortoise/onboarding/selfhost.py`) and observed server-side — never from a
dashboard click:

- `harness-connected` + `first-points-filed`: observed on a real agent write.
- `decide-completed`: observed on a decision-shaped **Point** — a write whose
  `pointKind` is `decision` or `option` (`DECISION_SHAPED_POINT_KINDS`) through
  `tortoise_create_entity(type="point", …)` — **and** on a persisted decision
  **Event**, via the `elif _entity_type == "event"` arm of `create_entity`
  (`tortoise/mcp_server.py`; `DECISION_SHAPED_EVENT_KINDS` = `decision`, matched
  with the namespace stripped, so `core:decision` counts — `#15763`). Ordinary
  events (meeting, deployment, …) observe nothing. Also `tortoise_write_question`.
  (`tortoise_file_decision` still RESOLVES through the `#3883` warning shim, whose
  message names `tortoise_write_question`; it is retired, not advertised.)
- Returning users with incomplete setup resume through `Settings → Setup guide`
  (`setupGuide.js`). Completed Organizations never re-enter the wizard.

**Design rules:** free tier is the default (no card); data sources stay
optional; the raw API key never leaves the app origin (`#1082`); GitHub tokens
are per-org encrypted; and the wizard is gated on `authed && !mountError`.
