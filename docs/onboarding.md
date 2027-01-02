---
title: "Onboarding"
type: operations
domain: operations
doc_status: live
created: 2026-08-23
updated: 2027-01-01
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: "epistemic-team"
aboutObjects: "tortoise, dashboard"
---

# Onboarding

You can connect Tortoise to your AI agent in three ways: through the
in-dashboard setup wizard, with a one-line prompt in your agent, or by
installing the Tortoise plugin for Claude Code or Codex.

## In-dashboard setup wizard

When you first sign in to <https://app.premiselabs.co>, a 5-step getting-started
wizard guides you through setup:

1. **Create your Organization** — create a new Organization or accept a pending
   invitation.

   Right after your Organization exists — before step 2 — you may see one
   optional question: **“How did you first hear about us?”**. Pick one answer
   and select **Continue**, or select **Skip for now** without choosing. Choosing
   **Other** reveals an optional single-line note (up to 200 characters; please
   enter no personal information). The answer is used only to understand where
   people find Tortoise and never adds fields to the signup form.

2. **Choose how you'll use Tortoise** — pick whether you are setting up
   Tortoise for your own workflow, building an application on top of it, or
   deciding later. You can change this choice while setup is still in progress
   (unless your Organization inherited its setup mode from an existing
   workspace).
3. **Connect your agent** — select one or more supported harnesses: Claude Code,
   Claude Desktop, Claude Web, Codex, Cursor, Pi, Hermes, Antigravity, or
   ChatGPT. OAuth-capable harnesses connect directly through your Tortoise
   account with no API key to copy. Harnesses with local session capture also
   show a live connection check and recording controls.
4. **Additional data sources** — optionally connect GitHub issues, GitHub
   documents, or other integrations (also available anytime under
   **Settings → Data sources**).
5. **You're all set** — pick a starter prompt (for example, prioritizing work,
   running a build-vs.-buy decision, validating an assumption, or seeding your
   graph from repository docs) and start working with your connected agent.

If you leave setup early, resume anytime from **Settings → Setup guide**.

## One-line agent setup

Outside the dashboard wizard, paste a single prompt into any coding agent:

```text
Set up Tortoise with me: https://premiselabs.co/setup.md
```

Tortoise also publishes machine-readable discovery endpoints on
`https://premiselabs.co`:

- `https://premiselabs.co/setup.md` — harness-by-harness setup guide (OAuth-first
  for supported harnesses, secret-safe key handling for API-key harnesses).
- `https://premiselabs.co/llms.txt` — concise product overview and MCP links.
- `https://premiselabs.co/llms-full.txt` — full epistemic graph overview and
  registered MCP tools.
- `https://premiselabs.co/.well-known/mcp.json` — MCP endpoint
  (`https://api.premiselabs.co/mcp`) and OAuth 2.1 discovery metadata.

## Additional coding harnesses (verified setup recipes)

Beyond the wizard's nine harnesses, Tortoise documents verified MCP setup for
seven missing coding harnesses in [website/setup.md](../website/setup.md) §1 (Cline and Kilo Code share a section; each has its own config path and installer id). Each
recipe is OAuth-first and names the harness's own config file and skills
location:

| Harness | Config file(s) | Skills directory |
|---|---|---|
| GitHub Copilot (CLI & VS Code) | `~/.copilot/mcp-config.json` (`$COPILOT_HOME` override), workspace `.mcp.json` | `.github/skills/`, `~/.copilot/skills/` |
| Gemini CLI | `~/.gemini/settings.json`, `.gemini/settings.json` | `.gemini/skills/`, `~/.gemini/skills/` |
| Windsurf / Devin Local | `~/.config/devin/mcp_config.json`, `.devin/mcp_config.json`, `.devin/mcp_config.local.json` (local override — `devin mcp add` writes here by default) (legacy `~/.codeium/windsurf/mcp_config.json`) | `.devin/skills/` (legacy `.windsurf/skills/`) |
| OpenCode | `opencode.jsonc` / `.opencode/opencode.jsonc`, `~/.config/opencode/opencode.jsonc` | `.opencode/skills/`, `~/.config/opencode/skills/` |
| Aider | `.aider.conf.yml` (`read: CONVENTIONS.md`) — no MCP client | none |
| Kiro | `~/.kiro/settings/mcp.json`, `.kiro/settings/mcp.json` | `.kiro/skills/`, `~/.kiro/skills/` |
| Cline | `~/.cline/data/settings/cline_mcp_settings.json` (`CLINE_MCP_SETTINGS_PATH` override); IDE via MCP settings UI | `.cline/skills/`, `~/.cline/skills/` |
| Kilo Code | `~/.config/kilo/kilo.jsonc`, project `kilo.jsonc` / `.kilo/kilo.jsonc` | `.kilo/skills/`, `~/.kilo/skills/` |

`tortoise onboard --harness <copilot|gemini|windsurf|opencode|kiro|cline|kilocode>`
writes the credential-free stdio bridge in each harness's native config shape
(diff shown, idempotent). `--uninstall` removes only the marked instruction
block, so delete the `tortoise` entry from the harness's config file by hand to
undo the bridge write. `--harness aider` writes only the `CONVENTIONS.md` block. The skills installer
(`install-tortoise-skills.sh --harness …`) accepts every harness with a
documented skills directory listed above.

## Claude Code, Codex, and GitHub Copilot plugins

For Claude Code, Codex, and GitHub Copilot, the Tortoise plugin installs the
hosted OAuth MCP server and the two core skills in one step (plus session capture
and memory-injection/compaction-survival hooks in Claude Code, and
compaction-survival hooks in Codex):

- **Claude Code:** run `/plugin marketplace add daniel-ospina/tortoise` followed
  by `/plugin install tortoise@premise-labs`, then restart Claude Code and sign
  in when prompted.
- **Codex:** add the `premise-labs` marketplace from `daniel-ospina/tortoise`
  and install the `tortoise` plugin, then sign in with your Tortoise account.
  The plugin bundles compaction hooks (supported for manually installed Codex
  Desktop plugins; review and trust them in `/hooks`). They reset the continuity
  ledger on compaction while `tortoise install codex` installs the per-turn
  injection hook that delivers the refresh.
- **GitHub Copilot:** `copilot plugin marketplace add daniel-ospina/tortoise`
  then `copilot plugin install tortoise@premise-labs`; the bundle ships
  `.copilot-plugin/plugin.json` alongside the root and `.claude-plugin`
  manifests, carries the keyless OAuth MCP and the two core skills, and keeps
  the Claude-only capture hooks off (`hooks: {}`).

See [plugins/tortoise/README.md](../plugins/tortoise/README.md) for full plugin
details and capture opt-in instructions.

## Core skills vs. optional skills

- **Core skills (2 skills, installed by default via the plugin or skills installer):**
  - `how-to-use-tortoise` — safe graph writes, signed relevance modifiers,
    operator ratings, the Event/entity decision model, search modes, and
    discovery across the MCP tool surface.
  - `tortoise-decide` — structured decision workflow (decision Event, option
    entities, `consideredIn` / `selectedIn` edges, and read-only scenario
    ranking via `tortoise_read_tool(name="rank_options", ...)`).
- **Onboarding setup guide (read during setup, not an installed skill):**
  `https://premiselabs.co/setup.md` (the legacy
  `https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md` URL 301s here)
- **Optional skills (available at `https://app.premiselabs.co/skills/<name>/SKILL.md`, not installed by default):**
  - `research-domain` — graph-guided research loop using
    `tortoise_read_tool(name="find_knowledge_gaps", ...)`.
  - `analyse-for-contradictions` — read-only contradiction audit against your
    graph.

## How setup completion works

Onboarding progress is tracked automatically by the server as you use Tortoise
— never by clicking a manual "Done" button:

- **Connected & first memories filed:** recorded automatically when your agent
  writes its first memory to your graph.
- **First decision completed:** recorded automatically when your agent persists
  a decision Event (`eventKind: "decision"`) or creates a decision question via
  `tortoise_admin_tool(name="create_entity", arguments={"type": "event", "props": {"eventKind": "decision"}, ...})`.
- **Defaults:** the free tier requires no credit card, additional data sources
  are always optional, and credentials are never passed through an LLM.
