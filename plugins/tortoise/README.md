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
| **Hooks** | `hooks/hooks.json` + `scripts/` | The Claude Code capture seam: memory digest at session start, local spool at every prompt, filing at session end |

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

## Capture needs the local CLI

The bundled hooks do not carry a copy of Tortoise's capture code — they call the
`tortoise` CLI that is already installed on the machine (resolved from `PATH`,
then `~/.tortoise/hook-src-dir`, then `TORTOISE_SRC_DIR`). With no CLI on the
machine the hooks are inert: they exit 0, they never break a session, and the
session-start hook prints a one-line `install-inert` breadcrumb to the agent so
the gap is visible instead of silent.

So: the plugin removes the MCP and skills steps. Filing sessions still needs
`tortoise` installed — `uv tool install tortoise-graph` (the PyPI name; the bare
`tortoise` name belongs to an unrelated library). To wire the hooks without the
plugin, `tortoise install claude` remains the supported path.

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

## What this plugin does not contain

No `commands/` (skills supersede them for new work) and no `agents/`. The
volunteering-memory hook (`tortoise/claude-hooks/volunteer-turn.sh` in the
source tree) is deliberately not registered — it is an opt-in reflex, not part
of the capture contract.

## Links

- Documentation: <https://premiselabs.co/tortoise/docs>
- Hosted service: <https://api.premiselabs.co/mcp> (free tier available)
- Source: <https://github.com/daniel-ospina/tortoise>
- Onboarding instructions: <https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md>

A product of [Premise Labs](https://premiselabs.co). Licensed under the
Business Source License 1.1 — see `LICENSE` in the source repository.
