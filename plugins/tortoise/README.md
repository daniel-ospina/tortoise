# Tortoise

Persistent, epistemically-weighted memory for Claude. Tortoise stores what you
decide, the evidence behind it, and how confident the graph is in each claim —
so a later session starts from what your team already established instead of
from a blank page.

This plugin is the one-step install for everything Tortoise puts in Claude:

| Component | Where it lives here | What it gives you |
|---|---|---|
| **MCP server** | `.mcp.json` | The hosted Tortoise tools (points, operators, mitigations, NAND edges, decisions, EP confidence) at `https://api.premiselabs.co/mcp`, over OAuth — no key to paste |
| **Skills** | `skills/` | `how-to-use-tortoise`, `tortoise-decide`, `tortoise-file-finding` — the three served skills, with the fence-language tags the repo's markdown lint requires (see below) |
| **Hooks** | `hooks/hooks.json` + `scripts/` | The Claude Code capture + memory-injection seam: memory digest at session start, per-turn memory injection (`volunteer-turn.sh`), local spool at every prompt, filing at session end |

## Install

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

The three-step manual install (`claude mcp add`, the skills installer, and
`tortoise install claude` for the hooks) still works and is still documented at
<https://premiselabs.co/tortoise/docs>. This plugin is the shorter path on top
of it, not a replacement for it: older Claude Code builds, and surfaces that do
not install plugins, keep the manual flow.

## Capture is OFF until you opt in

The bundled hooks do not carry a copy of Tortoise's capture code — they call the
`tortoise` CLI that is already installed on the machine (resolved from `PATH`,
then `~/.tortoise/hook-src-dir`, then `TORTOISE_SRC_DIR`). Filing a session
needs three things, and the seam is **fail-closed on the last one** — consent
(`#3615`):

1. the `tortoise` CLI (`uv tool install tortoise-graph` — the PyPI name; the bare
   `tortoise` name belongs to an unrelated library);
2. a Tortoise credential for that CLI;
3. `export TORTOISE_CAPTURE=1` (truthy: 1/true/yes/on) — a credential alone never
   enables capture. Without this opt-in the SessionEnd hook never calls
   `session capture`.

Nothing is filed until all three are in place, and no path ever breaks a session
(every one of them exits 0). What you actually see depends on which one is
missing — they are three different states, and only the first one is loud:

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

Two consequences worth stating plainly:

- the plugin's hooks fire in **every** project where the plugin is enabled, not
  only in the one where an installer ran, so `TORTOISE_CAPTURE=1` is a
  machine-wide enable for your Claude Code sessions;
- the SessionStart hook separately sends an install probe (harness + timestamp,
  no content). It is not consent-gated — it is install telemetry, not a session.

So: the plugin removes the MCP and skills steps. Filing sessions needs the CLI,
a credential and the opt-in. To wire the hooks per project instead,
`tortoise install claude` remains the supported path.

## The skills differ from the served documents by six fence tags

`skills/` mirrors the three core skills from
`website/apps/dashboard/public/skills/` — the documents the `app.premiselabs.co`
origin serves and the skills installer downloads (the served directory also holds
`tortoise-onboarding`, which is instructions and is deliberately not bundled, and
two skills outside this plugin's set). Five fenced blocks in `how-to-use-tortoise`
and one in `tortoise-decide` open without
a language tag in the upstream document; this repo's markdown lint (`MD040`)
rejects that, so the bundled copies tag those six openings `text` and nothing
else changes. The served mirror itself cannot be edited here — it is generated
from `daniel-ospina/tortoise-skills-and-integrations` by
`tools/served_skills_parity.py --sync`, and hand edits are refused by its pin.
When the tag is fixed upstream, a re-sync makes these copies byte-identical —
which the guard accepts as the improved end state, since it permits exactly the
pinned six-line difference or no difference at all.

## Not proven yet

This bundle was validated structurally and with `claude plugin validate`; it was
not exercised against a live Claude Code install with the plugin installed, and
it is not in Anthropic's directory. Three questions are open, and the copy in
the dashboard's connect step is written so that a different answer does not
break the user:

1. **Do plugin hooks fire for Claude Code sessions?** Anthropic's platform
   support table says hooks load in Claude Code (and in Cowork), and are ignored
   in claude.ai chat. Unverified here for this bundle.
2. **How are the plugin's MCP tools named?** A plugin's tools surface as
   `mcp__plugin_<plugin>_<server>__<tool>` — so these would be
   `mcp__plugin_tortoise_tortoise__tortoise_*` — while the skills and prompts
   name the canonical `tortoise_*` tools. Both refer to the same server; if the
   namespaced form is what a client displays, `skills/tortoise-file-finding`'s
   `allowed-tools` frontmatter (which names `mcp__tortoise__tortoise_*`) would
   need the namespaced names. Recorded, not silently rewritten.
3. **Does `${CLAUDE_PLUGIN_ROOT}` work for these hook scripts in practice?**
   Every command in `hooks/hooks.json` is written as
   `"${CLAUDE_PLUGIN_ROOT}/scripts/<hook>.sh"` — never an absolute path, because
   a plugin is installed into a versioned cache directory. The manual installer
   still writes absolute paths by design; the plugin does not depend on it.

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
or per-graph ceiling in Settings → Memory sources and the Graphs tab.

## What this plugin does not contain

No `commands/` (skills supersede them for new work) and no `agents/`.

## Links

- Documentation: <https://premiselabs.co/tortoise/docs>
- Hosted service: <https://api.premiselabs.co/mcp> (free tier available)
- Source: <https://github.com/daniel-ospina/tortoise>
- Onboarding instructions: <https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md>

A product of [Premise Labs](https://premiselabs.co). Licensed under the
Business Source License 1.1 — see `LICENSE` in the source repository.
