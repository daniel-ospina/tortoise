---
title: "#17969 — verified setup recipes, selfcheck and plugin support for 7 coding harnesses"
type: engineering
domain: product
doc_status: live
created: 2026-12-31
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-onboarding, tortoise-mcp
---

# #17969 — verified setup recipes for 7 coding harnesses

**Goal:** a developer using GitHub Copilot (CLI/VS Code), Gemini CLI, Windsurf,
OpenCode, Aider, Kiro, or Cline / Kilo Code can onboard to Tortoise from verified
paths: setup recipes in `website/setup.md` and `docs/onboarding.md`, native
MCP config support in `harness_onboard.py` and `mcp_selfcheck.py`, skills in the
served installer where a skills directory exists, and a `.copilot-plugin/plugin.json`
manifest alongside the existing plugin manifests.

## 1. Confirmed problem

`mcp_selfcheck.HARNESS_LOADERS` and `harness_onboard` cover four local harnesses
(`claude`, `codex`, `cursor`, `pi`; Antigravity has a separate installer module),
and `website/setup.md` has no recipe for the seven target harnesses. The tracker
holds no prior implementation or conflicting decision (#17969 is fresh; #2914 is
an open evaluation issue and its proposed OpenCode/Gemini shapes are older than
the current vendor docs).

**External research (primary docs, read 2026-12-31/2027-01-01):**

| Harness | Verified config path(s) | Entry shape / auth | Skills dir(s) |
|---|---|---|---|
| GitHub Copilot | `~/.copilot/mcp-config.json` (`COPILOT_HOME` override), project `.mcp.json` (walk up; `.github/mcp.json` also read) | `mcpServers`; remote `type: http` + `url` (+ `${VAR}` in headers); stdio `type: stdio`; OAuth automatic | `.github/skills` / `~/.copilot/skills` (plus `.agents/skills`) |
| Gemini CLI | `~/.gemini/settings.json`, `.gemini/settings.json` | `mcpServers`; remote `httpUrl` + `headers`; OAuth discovery + `/mcp auth`; `${VAR}` expansion | `.gemini/skills` / `~/.gemini/skills` (plus `.agents/skills`) |
| Windsurf | `~/.config/devin/mcp_config.json` (`XDG_CONFIG_HOME`), `.devin/mcp_config.json` + local override `.devin/mcp_config.local.json` (`devin mcp add` default); legacy editor `~/.codeium/windsurf/mcp_config.json` | `mcpServers`; remote `serverUrl`/`url` + `headers`; OAuth supported; `${env:VAR}` interpolation | `.devin/skills` (`.agents/skills`, legacy `.windsurf/skills`) |
| OpenCode | project `opencode.jsonc`/`.opencode/opencode.jsonc` (`opencode.json` supported); global `~/.config/opencode/opencode.json(c)` | **V2** `mcp.servers.<name>`; remote `type: remote`, `url`, `oauth` default on; `{env:VAR}` in headers | `.opencode/skills` / `~/.config/opencode/skills` |
| Aider | `.aider.conf.yml` (`read: [CONVENTIONS.md]`) / `--read CONVENTIONS.md` | **No MCP client** — instruction/CLI-bridge guidance only | none |
| Kiro | `~/.kiro/settings/mcp.json`, `.kiro/settings/mcp.json` | `mcpServers`; remote `url` + `headers`; OAuth automatic (DCR); `${VAR}` expansion | `.kiro/skills` / `~/.kiro/skills` |
| Cline | `~/.cline/data/settings/cline_mcp_settings.json` (`CLINE_MCP_SETTINGS_PATH`/`CLINE_DIR`/`CLINE_DATA_DIR`); IDE via MCP settings UI | `mcpServers`; remote `type: streamableHttp` + `url` + `headers`; OAuth via Authorize OAuth | `.cline/skills` / `~/.cline/skills` (plus `.agents/skills`) |
| Kilo Code | `~/.config/kilo/kilo.jsonc`; project `kilo.jsonc` / `.kilo/kilo.jsonc` (legacy `.kilocode/`) | top-level `mcp` map; remote `type: remote`, `url`, `headers`, OAuth default on (`oauth: false` disables), `{env:VAR}` | `.kilo/skills` / `~/.kilo/skills` (plus `.agents/skills`) |

Aider is the one documented non-MCP harness. GitHub Copilot's plugin reference
lists legacy manifest locations `.plugin/plugin.json`, root `plugin.json`,
`.github/plugin/plugin.json`, `.claude-plugin/plugin.json` and Agent Plugins at
root `plugin.json`; `.copilot-plugin/plugin.json` ships as the requested
Copilot-specific manifest (beads parity) while the existing root manifest is a
valid legacy Copilot manifest that the CLI loads from `.claude-plugin/marketplace.json`.

## 2. Alternatives considered

1. **Docs-only recipes.** Rejected: the issue requires `harness_onboard` /
   `mcp_selfcheck` support and tests for config resolution, idempotency and
   classification; docs alone leave `tortoise mcp-status --harness …` lying.
2. **One global adapter for all new harnesses.** Rejected: their entry contracts
   genuinely differ (`httpUrl`, `serverUrl`, `mcp.servers`, top-level `mcp`,
   `command` arrays, `environment` maps, `enabled`/`disabled`, JSONC, OAuth
   defaults). Model each difference on the existing `Loader` dataclass so one
   read/merge/classify path serves every harness without special-casing elsewhere.
3. **Write hosted OAuth entries in `harness_onboard`.** Rejected: the installer
   writes the credential-free stdio bridge for local opt-in installs; the hosted
   OAuth recipes live in `website/setup.md` and are documented per harness.

## 3. Plan

- `mcp_selfcheck.py`: extend `Loader` with `entry_container`, `config_format`,
  `entry_adapter`, `oauth_auto`, `disable_value`, `default_scope`,
  `mcp_supported`; add loaders for `copilot`, `gemini`, `windsurf`, `opencode`,
  `kiro`, `cline`, `kilocode` and instructions-only `aider`; dynamic user-path
  resolution for `COPILOT_HOME`, `CLINE_MCP_SETTINGS_PATH`/`CLINE_*`,
  `XDG_CONFIG_HOME`; JSONC comment/trailing-comma tolerant reads; canonicalize
  native entries (`httpUrl`/`serverUrl` → `url`, `command` array + `args`,
  `environment` → `env`) before the existing merge/classify; treat automatic
  OAuth as a declared credential; generalize disable semantics; support
  `{env:VAR}` / `${env:VAR}` interpolation; clear Aider `no-loader` message.
- `harness_onboard.py`: add instruction files (`AGENTS.md`, `GEMINI.md`,
  `CONVENTIONS.md` for Aider); native bridge entry shaping per adapter; generic
  JSON/JSONC container splice (`mcpServers`, `mcp.servers`, `mcp`);
  env-aware config paths; instructions-only Aider flow; keep diff printing,
  idempotency and `--uninstall`.
- `website/setup.md`, `docs/onboarding.md`: add verified OAuth-first recipes for
  all 7, with secret-safe env-var fallbacks and skills/instruction locations.
- `plugins/tortoise/.copilot-plugin/plugin.json`, `plugins/tortoise/README.md`.
- `website/apps/dashboard/public/install-tortoise-skills.sh`: add skills
  destinations and closing hints for harnesses with a documented skills dir.
- Tests: new contract/unit tests for config paths, native write/merge/uninstall
  idempotency, diffs, classification across all 7, `.copilot-plugin` validation,
  and installer arms; run existing selfcheck/onboarding/plugin suites.

## 4. Verification

- Targeted: `tests/test_mcp_selfcheck.py`, `tests/test_14904_pi_loader_path.py`,
  `tests/test_harness_mcp_config.py`, `tests/test_claude_plugin_bundle.py`,
  `tests/test_codex_plugin_bundle.py`, `tests/test_grok_plugin_bundle.py`,
  `tests/test_onboarding_variants.py`, plus the new tests.
- No secrets in any written config; hosted recipes OAuth-first, keyed fallbacks
  reference env vars only (or explicitly user-scope only where interpolation is
  undocumented for Cline).
- `.copilot-plugin/plugin.json` tracks the package version and points at the
  shared keyless `.mcp.json` and `skills/`.
