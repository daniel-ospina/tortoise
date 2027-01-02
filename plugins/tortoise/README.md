# Tortoise

Persistent, epistemically-weighted memory for Claude Code, Codex, and Grok Build. Tortoise
stores what you decide, the evidence behind it, and how confident the graph is
in each claim — so a later session starts from what your team already
established instead of from a blank page.

This plugin is the one-step install for Tortoise's MCP server, skills, and
session hooks (Claude Code: full capture/memory-injection seam; Codex:
compaction-survival hooks):

| Component | Where it lives here | What it gives you |
|---|---|---|
| **MCP server** | `.mcp.json` | The hosted Tortoise tools (points, operators, relevance modifiers, NAND edges, decisions, EP confidence) at `https://api.premiselabs.co/mcp`, over OAuth — no key to paste |
| **Skills** | `skills/` | `how-to-use-tortoise`, `tortoise-decide` — the two core Tortoise skills |
| **Hooks** *(Claude Code)* | `hooks/hooks.json` + `scripts/` | The Claude Code capture and memory-injection seam: memory digest at session start, per-turn memory injection (`volunteer-turn.sh`), compaction-survival refresh (`PreCompact`/`PostCompact` + `SessionStart` source=compact), local spool at every prompt, filing at session end |
| **Hooks** *(Codex)* | `.codex-plugin/hooks.json` + `.codex-plugin/scripts/` | Codex compaction-survival hooks (`PreCompact` + `PostCompact`): reset the continuity epoch so the next per-turn injection refreshes critical goals/decisions (pair with `tortoise install codex` for Codex's per-turn injection hook; the refresh lands at the next user prompt, so a mid-turn auto-compaction resumes the rest of that turn before refreshing) |

## Install in Claude Code

Add the marketplace once, then install the plugin:

```text
/plugin marketplace add daniel-ospina/tortoise
/plugin install tortoise@premise-labs
```

Or, from a shell:

```bash
claude plugin marketplace add daniel-ospina/tortoise
claude plugin install tortoise@premise-labs
```

Then restart Claude Code (or run `/reload-plugins`) so the plugin and its MCP
server load. The first time you use a Tortoise tool, Claude Code opens
Tortoise's sign-in page — sign in, pick the Organization, authorize.

To try a local checkout without a marketplace:

```bash
claude --plugin-dir ./plugins/tortoise
```

The manual install (`claude mcp add`, the skills installer, and
`tortoise install claude` for the hooks) is also documented at
<https://premiselabs.co/tortoise/docs>.

## Install in Codex

In Codex CLI or Codex Desktop, add the `premise-labs` marketplace from
`daniel-ospina/tortoise` and install the `tortoise` plugin. The plugin bundles
the keyless OAuth MCP server (`.mcp.json`), the two core skills (`skills/`),
and the Codex compaction-survival hooks (`.codex-plugin/hooks.json`). The
compaction hooks reset the continuity ledger on `PreCompact`/`PostCompact`; the
next-prompt goals/decisions refresh is delivered by Codex's per-turn injection
hook, which `tortoise install codex` installs (the plugin alone does not ship
that per-turn hook). This refresh lands on the next `UserPromptSubmit` (Codex's
mid-turn auto-compaction resumes the current turn before that next prompt).
OpenAI documents plugin-bundled lifecycle hooks as
supported for plugins installed manually in Codex desktop only; Codex skips new
or changed hooks until the user reviews and trusts them in `/hooks`, and
plugins containing lifecycle hooks aren't eligible for the public plugin
directory. The first time you use a Tortoise tool, sign in with your Tortoise
account and choose an Organization.

## Install in Grok Build

Add the marketplace once and install the plugin from a shell:

```bash
grok plugin marketplace add daniel-ospina/tortoise
grok plugin install tortoise
```

Or open `/plugin` inside Grok Build to add `daniel-ospina/tortoise` and install
`tortoise`. The root `plugin.json` manifest bundles the keyless OAuth MCP
server (`.mcp.json`) and the two core skills (`skills/`), and deliberately
sets `"hooks": {}` so the Claude Code hooks in `hooks/hooks.json`
(`--harness claude`) do not run inside Grok Build. The first time you use a
Tortoise tool, sign in with your Tortoise account and choose an Organization.

## Install in GitHub Copilot

Add the marketplace once and install the plugin from Copilot CLI:

```bash
copilot plugin marketplace add daniel-ospina/tortoise
copilot plugin install tortoise@premise-labs
```

Copilot CLI reads the root `plugin.json` (and `.claude-plugin/plugin.json` /
`.claude-plugin/marketplace.json`) as legacy Copilot manifests; this directory
also ships the dedicated `.copilot-plugin/plugin.json` manifest. Every manifest
points at the same keyless OAuth MCP server (`.mcp.json`) and the two core
skills (`skills/`), with `"hooks": {}` so the Claude Code capture hooks do not
run in Copilot. Complete the browser sign-in the first time a Tortoise tool is
used.

The setup recipes for GitHub Copilot CLI/VS Code, Gemini CLI, Windsurf,
OpenCode, Aider, Kiro, and Cline / Kilo Code live in
[`website/setup.md`](../../website/setup.md).

## Capture is OFF until you opt in

In Claude Code, the bundled hooks call the `tortoise` CLI installed on your
machine (resolved from `PATH`, then `~/.tortoise/hook-src-dir`, then
`TORTOISE_SRC_DIR`). Filing a session needs three things, and the seam is
**fail-closed on consent**:

1. the `tortoise` CLI (`uv tool install tortoise-graph` — the PyPI name; the bare
   `tortoise` name belongs to an unrelated library);
2. a Tortoise credential for that CLI;
3. `export TORTOISE_CAPTURE=1` (truthy: `1`/`true`/`yes`/`on`) — a credential
   alone never enables capture. Without this opt-in the SessionEnd hook never
   calls `session capture`.

Nothing is filed until all three are in place, and no path ever breaks a session
(every one of them exits 0). What you see depends on which precondition is
missing:

- **No `tortoise` CLI resolved.** Nothing is spooled and nothing is filed; the
  session-start hook writes an `install-inert` breadcrumb and shows it to the
  agent, so the gap is visible.
- **CLI present, no credential.** The per-turn hook still spools the text
  locally under `~/.tortoise/capture-spool/`; the SessionEnd hook files nothing
  and says nothing — its closed-gate notice is itself conditioned on a
  credential being configured.
- **CLI and credential present, `TORTOISE_CAPTURE=1` unset.** The per-turn spool
  still runs; the SessionEnd hook files nothing and prints a one-line closed-gate
  notice on stderr at session close, written once to
  `~/.tortoise/capture-consent-notice`.

Two things to keep in mind:

- The plugin's hooks fire in **every** project where the plugin is enabled, not
  only in one project directory, so `TORTOISE_CAPTURE=1` is a machine-wide
  enable for your Claude Code sessions.
- The SessionStart hook separately sends an install probe (harness + timestamp,
  no content). It is not consent-gated — it is install telemetry, not a session.

To wire the hooks per project instead, `tortoise install claude` remains
available.

## Automatic memory injection is ON by default (decoupled from capture)

The bundled `SessionStart` (`session-start.sh`) and `UserPromptSubmit`
(`volunteer-turn.sh`) hooks automatically surface relevant Tortoise memories
whenever the local `tortoise` CLI and a credential are present — independent
of `TORTOISE_CAPTURE=1`. Configure or disable automatic injection locally with:

```bash
tortoise inject status
tortoise inject off --harness claude
# or per-session kill switch:
export TORTOISE_INJECT=0
```

Turning off recording (`tortoise record off --harness claude`) never disables
automatic memory injection, and turning off memory injection never disables
session recording or manual MCP tools. Organizations can enforce an org-wide
or per-graph ceiling in Settings → Data sources and the Graphs tab.

## Links

- Documentation: <https://premiselabs.co/tortoise/docs>
- Hosted service: <https://api.premiselabs.co/mcp> (free tier available)
- Source: <https://github.com/daniel-ospina/tortoise>
- Onboarding instructions: <https://premiselabs.co/setup.md>

A product of [Premise Labs](https://premiselabs.co). Licensed under the
Business Source License 1.1 — see `LICENSE` in the source repository.
