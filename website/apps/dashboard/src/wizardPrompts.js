// #4880 (carried by #4365): the wizard's agent-facing copy lives HERE, not in
// main.jsx, so that every guard over it can assert the RENDERED string.
//
// Why it moved. main.jsx is JSX and cannot be imported by `node --test`, so
// every guard over these prompts had to parse SOURCE TEXT — and that one
// decision produced five distinct false greens, because a guard that decides
// from the SHAPE of the source is defeated by any source of a different shape:
//   * a whole live prompt body (`step2Text`, returned for pi/cursor step 2 and
//     for both connector leaves) was never scanned at all — the extraction
//     selected only templates containing the installer URL;
//   * the live prompts' shipped-set statement was only ever checked for the
//     PRESENCE of the set, so a non-tortoise-shaped 4th name shipped green;
//   * the shared onboarding declaration was matched after stripping its
//     `${…}` interpolation, so a second host on the same line was invisible.
// A plain module with no JSX and no side effects makes all of that a
// rendered-value assertion instead (#4365 review, cycle 11).
import {
  CANONICAL_MCP_URL,
  HARNESS_NAMES,
  MCP_URL,
  ONBOARDING_INSTRUCTIONS_URL,
  servedSkillUrl,
  SKILLS_INSTALL_URL,
  SKILLS_LIST,
  WORKFLOWS_PROMPT,
  harnessDisplayName,
} from './harnesses.js'

// The docs pointer every live prompt ends with. ONE literal, because the
// optional local prompt below needs it too and a second copy is the drift class
// this module exists to prevent (#4880).
const DOCS_LINE = 'Docs: https://premiselabs.co/tortoise/docs'

// Lightweight, ask-first setup-friction reporting cue (owner request 2026-12-18).
// Helps collect real onboarding errors/OS quirks on the public Tortoise repo
// while always asking the user first and never leaking secrets or private details.
export const FRICTION_REPORT_LINE =
  'If you hit any Tortoise setup friction (errors, missing steps, or OS quirks), ask me before filing a short, redacted issue (no secrets or private details) at https://github.com/daniel-ospina/tortoise/issues.'

// The ONE onboarding sentence. Every live delivery surface interpolates this
// exact constant: the config-writing prompts below, and the connector leaves
// via wizardWorkflowsText. It must never be re-typed inline.
export const ONBOARDING_INSTRUCTIONS = `Read and follow the setup guide at ${ONBOARDING_INSTRUCTIONS_URL}.`

// #16016 (owner decision 2026-12-12): when the user keeps their API key
// separate from the prompt, the purpose is storing it in a password manager
// (like 1Password) or preferred secret mechanism rather than pasting it into
// chat or hardcoding ~/.zshrc. Never emit a paste placeholder; tell the agent
// to prompt the human to save the key in their secret store and let it know
// once it is available, or read it directly if the agent already has access.
//
// #16038 review (cycle 5): every step-1 prompt carrying this also carries
// ONBOARDING_INSTRUCTIONS, and the served doc it points at still makes a shell
// profile edit a mandatory step ("Export the key to your shell profile"), with
// no password-manager path at all. So the explicit profile constraint has to
// live HERE, in the user's own words, or the agent reads the doc and appends the
// key to ~/.zshrc: the exact mechanism the decision refuses for this mode. A
// specific user instruction outranks the doc's generic step.
export const SEPARATE_KEY_GUIDANCE =
  'Keep my API key out of this chat. Ask me to save my Tortoise API key in my password manager (like 1Password) or preferred secret store, and let you know once the tool can read it as TORTOISE_API_KEY (for example by starting the tool through your password manager\'s environment injection), or read it directly if you already have access to my secret store. Do not add the key to my shell profile; it belongs in my password manager.'

// ── #16016 (owner decisions 2026-12-13 & 2026-12-18): OAuth-FIRST leaves ───
//
// Antigravity, Codex CLI, Codex Desktop, Claude Code, Cursor, and Hermes all
// connect their hosted MCP server over OAuth 2.1 and install the two Tortoise
// skills keyless in Tier 1 (Decision 1A: skills are static markdown files with
// zero secrets; only CLI + capture hooks + API key live in Tier 2).
export const ANTIGRAVITY_CONFIG_PATH = '~/.gemini/config/mcp_config.json'

const ORIGIN = new URL(CANONICAL_MCP_URL).origin

// Helper for OS-neutral Tier-1 skill installation (Decision 1A, #16778/#16779/#16780).
// Starts with `Install the Tortoise skills (${SKILLS_LIST}):\n` so every surface
// enumerates the exact shipped skill set and satisfies `test_onboarding_variants.py`.
function osNeutralSkillsBlock(targetDir, installerHarness) {
  const curlTarget = installerHarness === 'hermes'
    ? `which writes the same ${targetDir} destination`
    : "which installs into the installer's project-scope directory and refuses when a user-global copy already exists"
  return `Then install the Tortoise skills (${SKILLS_LIST}):\n`
    + `Download each SKILL.md directly from https://app.premiselabs.co/skills/<name>/SKILL.md into ${targetDir}/<name>/SKILL.md (works on Windows, macOS, and Linux without bash; on macOS/Linux you may instead run curl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness ${installerHarness}, ${curlTarget}).`
}

// Human-facing OAuth sign-in notes rendered under Block 1 for each OAuth-FIRST leaf.
// Zero em/en dashes. Concise, honest, and specific to each harness's auth gesture.
export const OAUTH_FIRST_NOTES = Object.freeze({
  antigravity:
    'This connection signs in with OAuth, so no API key is created or stored. If Antigravity marks the server as needing authentication, choose Authenticate in Plugins → Installed → MCP Servers (labeled Customizations in earlier releases; switch Settings → General → Interface Layout to Software Engineering if MCP Servers is hidden, or run /mcp in the Antigravity CLI), sign in to Tortoise, pick your Organization, then Authorize. Antigravity may ask you to paste the authorization code back into Antigravity. To disconnect, remove the tortoise entry from that file.',
  codex:
    'This connection signs in with OAuth, so no API key is created or stored. After setup, run codex mcp login tortoise, sign in to Tortoise, pick your Organization, and click Authorize. On Windows, if credential-store errors appear, add mcp_oauth_credentials_store = "file" to ~/.codex/config.toml and retry.',
  codexDesktop:
    'This connection signs in with OAuth, so no API key is created or pasted into chat. After restarting Codex Desktop, open Settings → MCP Servers → Tortoise → Authenticate (or type /mcp login tortoise), sign in to Tortoise, pick your Organization, and click Authorize. On Windows, start a new thread after signing in if tools do not appear right away, and add mcp_oauth_credentials_store = "file" to ~/.codex/config.toml if keyring errors occur.',
  claude:
    'The Tortoise plugin connects over OAuth, so no API key is needed for MCP tools or skills. When Claude Code prompts you to authenticate (or when you run /mcp), sign in to Tortoise, pick your Organization, and click Authorize.',
  cursor:
    'This connection signs in with OAuth, so no API key is created or stored. In Grok Build (Cursor) desktop, restart and open Settings → Tools & MCP, then click Connect or Needs login on Tortoise to sign in, pick your Organization, and click Authorize. In the Grok Build CLI, install the plugin or complete OAuth sign-in when prompted.',
  hermes:
    'This connection signs in with OAuth, so no API key is created or stored. When Hermes connects to the tortoise MCP server, complete the Tortoise sign-in, pick your Organization, and click Authorize.',
})

// Human-facing notes rendered inside the optional Block 3 local-capture toggle.
// Zero em/en dashes. Never claims hooks are already installed or mentions shell profiles.
export const LOCAL_CAPTURE_NOTES = Object.freeze({
  antigravity:
    'Off by default. Show instructions to install the Tortoise CLI and session capture hooks on this machine (macOS/Linux). Local setup needs a Tortoise API key. Hiding these instructions leaves existing installations and capture settings unchanged. The hosted connection uses OAuth.',
  codex:
    'Off by default. Show instructions to install the Tortoise CLI and session capture hooks on this machine (macOS/Linux; Windows capture hooks are not yet available). Local capture needs a Tortoise API key and never replaces your OAuth MCP connection. Hiding these instructions leaves existing installations and capture settings unchanged.',
  codexDesktop:
    'Off by default. Show instructions to install the Tortoise CLI and session capture hooks on this machine (macOS/Linux; Windows capture hooks are not yet available). Local capture needs a Tortoise API key and never replaces your OAuth MCP connection. Hiding these instructions leaves existing installations and capture settings unchanged.',
  claude:
    'Off by default. The plugin already includes the hooks, but capture stays off until you install the Tortoise CLI, add a Tortoise API key, and set TORTOISE_CAPTURE=1 on this machine (macOS/Linux). Hiding these instructions leaves existing capture settings unchanged. The hosted connection uses OAuth.',
  cursor:
    'Off by default. Show instructions to install the Tortoise CLI and local IDE session capture hooks for Grok Build (Cursor) on this machine (macOS/Linux; cloud chats are not captured). Local capture needs a Tortoise API key and never replaces your OAuth MCP connection. Hiding these instructions leaves existing installations and capture settings unchanged.',
  hermes:
    'Off by default. Show instructions to install the Tortoise CLI and Hermes capture plugin on this machine (macOS/Linux). Local capture needs a Tortoise API key and never replaces your OAuth MCP connection. Hiding these instructions leaves existing installations and capture settings unchanged.',
})

// Backwards-compatible named exports preserved for tests and imports.
export const ANTIGRAVITY_OAUTH_NOTE = OAUTH_FIRST_NOTES.antigravity
export const ANTIGRAVITY_LOCAL_NOTE = LOCAL_CAPTURE_NOTES.antigravity

// The connect step's lede, as DATA so the two sentences cannot be confused. Both
// are chosen from the WHOLE ticked set (never the primary pick): the connector
// sentence only when every leaf is unconditionally key-less, the OAuth sentence
// when every leaf's MCP connection is keyless but one of them is OAuth-FIRST.
// ⛔ OAuth-FIRST local harnesses are not cloud connectors.
export const WIZARD_LEDE = {
  oauthConnector: 'Add Tortoise as a custom connector — the connector signs in to Tortoise, so no API key is needed.',
  oauthFirst: 'Connect Tortoise over OAuth. The MCP connection needs no API key.',
}

// Optional local-capture prompt for every OAuth-FIRST leaf. THIS is the only
// agent prompt in an OAuth-FIRST journey that carries a key, and only the
// `included` mode does: `separate` ignores any key passed in. The key is
// persisted with `tortoise init --api-key … --global` (0600 permissions) so
// the MCP entry stays on OAuth and never flips back to a static token.
export function localCaptureSetupText(leaf, key, mode) {
  const keyIncluded = mode === 'included'
  const credential = keyIncluded
    ? `Skip this save if the same credentials are already stored. Otherwise save my Tortoise API key for the local CLI and the capture hooks: TORTOISE_API_URL=${ORIGIN} tortoise init --api-key ${key} --global (it writes ~/.tortoise/credentials.json with 0600 permissions).`
    : SEPARATE_KEY_GUIDANCE

  if (leaf === 'antigravity') {
    return `Add the local Tortoise CLI, automatic memory injection, and session capture hooks to this machine. First verify the hosted OAuth connection works and the global tortoise entry is key-free. If not, stop and finish hosted setup first.\nBefore using a key or enabling capture, check both the setup shell and the environment that launches Antigravity. TORTOISE_API_URL must be unset or exactly ${ORIGIN}. Privately check any existing ~/.tortoise/credentials.json and TORTOISE_API_KEY for the same service and intended credential. Never display secrets. On a mismatch, unreadable setting or uncertainty, stop and ask me before making changes.\nInstall the CLI: uv tool install tortoise-graph\n${credential}\nVerify the effective key and hosted address again in the launch environment before installing hooks. Stop if they do not match.\nInstall the global hooks: tortoise install antigravity --scope global (the tortoise MCP entry is already there, so this leaves it on OAuth and writes the SessionStart digest, PreInvocation per-turn memory recall, and Stop capture hooks; memory injection is ON by default).\nVerify memory injection health: tortoise inject verify --harness antigravity (optional: tortoise inject set --visibility marker to show inline memory badges).\nTurn session filing on for this machine: set TORTOISE_CAPTURE=1 in the environment that launches Antigravity. A credential alone never enables capture.\nRestart Antigravity (or start a new conversation).\n${DOCS_LINE}`
  }

  if (leaf === 'codex' || leaf === 'codexDesktop') {
    const label = leaf === 'codexDesktop' ? 'Codex Desktop' : 'Codex'
    return `Add the local Tortoise CLI and session capture hooks for ${label} on this machine (macOS/Linux). First verify the hosted OAuth connection in ~/.codex/config.toml works and has no bearer_token_env_var or Authorization header. If not, stop and finish hosted setup first.\nBefore using a key or enabling capture, confirm TORTOISE_API_URL is unset or exactly ${ORIGIN}. Privately check any existing ~/.tortoise/credentials.json and TORTOISE_API_KEY without displaying secrets. On any mismatch or uncertainty, stop and ask me before making changes.\nInstall the CLI: uv tool install tortoise-graph\n${credential}\nInstall the Codex capture hook: tortoise install codex (this installs the SessionEnd hook under $CODEX_HOME/hooks.json; leave the OAuth [mcp_servers.tortoise] entry unchanged).\nTurn filing on for this machine: set TORTOISE_CAPTURE=1 in the environment that launches ${label}. A credential alone never enables capture.\nRestart ${label} (and approve the hook in /hooks if prompted).\n${DOCS_LINE}`
  }

  if (leaf === 'claude') {
    return `Enable local session capture for Claude Code on this machine (macOS/Linux). First verify the hosted OAuth connection works. If not, stop and finish hosted setup first.\nConfirm TORTOISE_API_URL is unset or exactly ${ORIGIN}. Privately check any existing ~/.tortoise/credentials.json and TORTOISE_API_KEY without displaying secrets. On any mismatch or uncertainty, stop and ask me before making changes.\nInstall the CLI: uv tool install tortoise-graph\n${credential}\nIf you installed Tortoise via the Claude Code plugin, the capture hooks are already bundled; otherwise run tortoise install claude without passing --api-key so your OAuth MCP entry stays unchanged.\nTurn filing on for this machine: set TORTOISE_CAPTURE=1 in the environment that launches Claude Code. A credential alone never enables capture.\nRestart Claude Code.\n${DOCS_LINE}`
  }

  if (leaf === 'cursor') {
    return `Add the local Tortoise CLI and IDE session capture hooks for Grok Build (Cursor) on this machine (macOS/Linux; cloud chats are not captured). First verify the hosted OAuth connection in ~/.cursor/mcp.json works and has no static Authorization header. If not, stop and finish hosted setup first.\nConfirm TORTOISE_API_URL is unset or exactly ${ORIGIN}. Privately check any existing ~/.tortoise/credentials.json and TORTOISE_API_KEY without displaying secrets. On any mismatch or uncertainty, stop and ask me before making changes.\nInstall the CLI: uv tool install tortoise-graph\n${credential}\nInstall the Grok Build (Cursor) capture hook: tortoise install cursor (this writes ~/.cursor/hooks.json; leave the OAuth MCP entry unchanged).\nTurn filing on for this machine: set TORTOISE_CAPTURE=1 in the environment that launches Grok Build (Cursor). A credential alone never enables capture.\nRestart Grok Build (Cursor).\n${DOCS_LINE}`
  }

  if (leaf === 'hermes') {
    // The Hermes capture plugin reads TORTOISE_API_KEY from the launching
    // environment or MCP_TORTOISE_API_KEY from $HERMES_HOME/.env — it never
    // reads ~/.tortoise/credentials.json. `tortoise install hermes --api-key`
    // writes that .env line (0600) and leaves an existing OAuth MCP entry
    // unchanged, so the key must land there (included mode) or in the launch
    // env (separate mode).
    const hermesCredential = keyIncluded
      ? `Skip this save if the same credentials are already stored. Otherwise save my Tortoise API key for the local CLI and the Hermes capture plugin: TORTOISE_API_URL=${ORIGIN} tortoise init --api-key ${key} --global (it writes ~/.tortoise/credentials.json with 0600 permissions), and store the same key for Hermes: TORTOISE_API_URL=${ORIGIN} tortoise install hermes --api-key ${key} (it writes MCP_TORTOISE_API_KEY to $HERMES_HOME/.env with 0600 permissions and leaves an existing OAuth mcp_servers.tortoise entry unchanged).`
      : `Keep my API key out of this chat. Ask me to save my Tortoise API key in my password manager (like 1Password) or preferred secret store, and let you know once the tool can read it as TORTOISE_API_KEY (for example by starting the tool through your password manager's environment injection), or read it directly if you already have access to my secret store. Do not add the key to my shell profile; it belongs in my password manager. The Hermes capture plugin reads TORTOISE_API_KEY from the launching environment or MCP_TORTOISE_API_KEY from $HERMES_HOME/.env, so launch Hermes with TORTOISE_API_KEY injected or store MCP_TORTOISE_API_KEY in $HERMES_HOME/.env.`
    return `Add the local Tortoise CLI and Hermes session capture plugin on this machine (macOS/Linux). First verify the hosted OAuth connection works. If not, stop and finish hosted setup first.\nConfirm TORTOISE_API_URL is unset or exactly ${ORIGIN}. Privately check any existing ~/.tortoise/credentials.json and TORTOISE_API_KEY without displaying secrets. On any mismatch or uncertainty, stop and ask me before making changes.\nInstall the CLI: uv tool install tortoise-graph\n${hermesCredential}\nEnable capture for Hermes: tortoise record on --harness hermes (leaves mcp_servers.tortoise on auth: oauth and writes the tortoise-volunteer plugin).\nActivate the Hermes plugin: hermes plugins enable tortoise-volunteer (Hermes plugins are opt-in, so it is only discovered until enabled).\nRestart Hermes from a new shell.\n${DOCS_LINE}`
  }

  return ''
}

// Backwards-compatible export for Antigravity callers and tests.
export function antigravityLocalSetupText(key, mode) {
  return localCaptureSetupText('antigravity', key, mode)
}

// #5439 / #15764: EVERY harness (grant-based and local-config alike) verifies
// and files its first memory through the ADVERTISED tools in `tools/list`:
// `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` and
// `tortoise_write_tool(name="create_entity", arguments={"type": "point", "name": "my first memory"})`. Retired aliases
// (`tortoise_health`, `tortoise_create_point`) are stripped from `tools/list` by
// `_RetiredToolTransform` and no longer appear in served onboarding prompts.
export const ADVERTISED_VERIFY_FILE_STEP_TEXT = `Call tortoise_read_tool(name="graph_overview", arguments={"section": "summary"}) to verify the connection, then tortoise_write_tool(name="create_entity", arguments={"type": "point", "name": "my first memory"}) to file my first memory.\nDocs: https://premiselabs.co/tortoise/docs`

// #2827 / #5439 / #15764: shared verify/file step-2 body for all harnesses.
export const WIZARD_STEP2_TEXT = ADVERTISED_VERIFY_FILE_STEP_TEXT

// #5439 / #15764: all harnesses now use the advertised verify/file prompt;
// no leaf relies on retired `get_tool` shims in Step 3.
export const LEGACY_VERIFY_HARNESSES = Object.freeze([])

export const verifyFileStepText = (harness) => (
  LEGACY_VERIFY_HARNESSES.includes(harness) ? WIZARD_STEP2_TEXT : ADVERTISED_VERIFY_FILE_STEP_TEXT
)

// Shared OAuth verify prompt (#16016 / #16778 / #16779 / #16780): confirms the
// exact Organization via `tortoise_read_tool(name="graph_overview", arguments={"section": "graphs"})` before
// running health + filing the first memory, so multi-org users cannot authorize
// the wrong Organization and silently file into the wrong graph.
export function verifyWithOrgPrompt(orgId) {
  const expected = typeof orgId === 'string' && /^[0-9a-f]{26}$/.test(orgId)
    ? `Look for an exact match for org_${orgId} or team_${orgId}. If neither appears, stop without writing and ask me to check which Organization I signed into.`
    : 'Otherwise, before writing anything, ask me to confirm that the result belongs to the Organization I chose for setup.'
  return `First call tortoise_read_tool(name="graph_overview", arguments={"section": "graphs"}) in this signed-in session. If the call fails, stop without writing. ${expected}\nOnly after confirming the Organization, follow these steps. Stop if the health check fails.\n${WIZARD_STEP2_TEXT}`
}

// ── #15609: the Claude Code PLUGIN route, alongside the OAuth fallback ────
// A Claude Code plugin bundles `skills/<name>/SKILL.md`, `.mcp.json` (OAuth),
// and `hooks/hooks.json`. The plugin is the PRIMARY route for Claude Code; the
// manual OAuth fallback stays in the same prompt for older CLIs without /plugin.
export const CLAUDE_PLUGIN_SOURCE = 'daniel-ospina/tortoise'
export const CLAUDE_PLUGIN_MARKETPLACE = 'premise-labs'
export const CLAUDE_PLUGIN_ID = 'tortoise'
export const CLAUDE_PLUGIN_ROUTE =
  `Install the Tortoise plugin (one step for the Tortoise MCP server, Tortoise skills, and session-capture hooks):\n`
  + `claude plugin marketplace add ${CLAUDE_PLUGIN_SOURCE}\n`
  + `claude plugin install ${CLAUDE_PLUGIN_ID}@${CLAUDE_PLUGIN_MARKETPLACE}\n`
  + `(In a Claude Code session, run /plugin marketplace add ${CLAUDE_PLUGIN_SOURCE} and /plugin install ${CLAUDE_PLUGIN_ID}@${CLAUDE_PLUGIN_MARKETPLACE}.)\n`
  + `Capture (filing sessions to Tortoise) is OFF until this machine opts in: it needs the tortoise CLI (\`uv tool install tortoise-graph\`), a Tortoise credential for that CLI, and \`export TORTOISE_CAPTURE=1\`. A credential alone never enables capture, and until then the hooks file nothing.\n`
  + 'The Tortoise tools may appear under a plugin prefix (mcp__plugin_tortoise_tortoise__...); that is the same server, so use whichever names Claude Code shows.'

export function wizardPromptText(harness, step, key, mode, orgId) {
  const url = MCP_URL
  const docs = DOCS_LINE
  const keyIncluded = mode === 'included'
  const twoStepNote = 'Tell me when to restart'
  const restartCue = (h) => `${twoStepNote} ${harnessDisplayName(h)}.`
  const onboardingInstructions = ONBOARDING_INSTRUCTIONS

  if (harness === 'pi') {
    const keyBlock = keyIncluded
      ? `Key: ${key}\nSave it to my shell profile (~/.zshrc).`
      : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `Add Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${FRICTION_REPORT_LINE}\n${restartCue('pi')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }

  // ── OAuth-FIRST local harnesses (#16016 / #16778 / #16779 / #16780) ──────
  // `key` and `mode` are deliberately ignored in step 1: every OAuth-FIRST
  // connect prompt is key-free BY CONSTRUCTION and installs skills OS-neutrally
  // in Tier 1 (Decision 1A). Capture hooks and API keys belong in Block 3.

  if (harness === 'codex') {
    if (step === 1) {
      return `Connect Tortoise to Codex over OAuth and install the two Tortoise skills. This needs no API key.\n`
        + `Add the remote Tortoise MCP server with no API key header:\n`
        + `codex mcp add tortoise --url ${CANONICAL_MCP_URL}\n`
        + `(Or add [mcp_servers.tortoise] with url = "${CANONICAL_MCP_URL}" to ~/.codex/config.toml. Remove any bearer_token_env_var or Authorization header on mcp_servers.tortoise so Codex uses OAuth.)\n`
        + `${osNeutralSkillsBlock('~/.agents/skills', 'codex')}\n`
        + `Skip the API-key and session-capture sections in the onboarding instructions; I choose local capture separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `Tell me when to run codex mcp login tortoise and restart Codex.\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'codexDesktop') {
    if (step === 1) {
      return `Connect Tortoise to Codex Desktop over OAuth and install the two Tortoise skills. This needs no API key and no terminal.\n`
        + `Inspect ~/.codex/config.toml (create it if missing and preserve all other entries). Add or update [mcp_servers.tortoise] so it contains only:\n`
        + `[mcp_servers.tortoise]\nurl = "${CANONICAL_MCP_URL}"\n`
        + `Remove any bearer_token_env_var or Authorization header on mcp_servers.tortoise so Codex Desktop uses OAuth sign-in.\n`
        + `${osNeutralSkillsBlock('~/.agents/skills', 'codex')}\n`
        + `Skip the API-key and session-capture sections in the onboarding instructions; I choose local capture separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `Tell me when to restart Codex Desktop and sign in.\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'claude') {
    if (step === 1) {
      return `${CLAUDE_PLUGIN_ROUTE}\n`
        + `If your Claude Code cannot install plugins, connect manually instead (still OAuth, no API key needed):\n`
        + `Run: claude mcp add --transport http tortoise ${CANONICAL_MCP_URL}\n`
        + `Only on that manual path (the plugin already bundles the two skills):\n`
        + `${osNeutralSkillsBlock('~/.claude/skills', 'claude')}\n`
        + `Skip API-key setup and session-capture activation for now; I choose local capture separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `${restartCue('claude')}\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'cursor') {
    if (step === 1) {
      const entry = `{\n  "mcpServers": {\n    "tortoise": {\n      "url": "${CANONICAL_MCP_URL}"\n    }\n  }\n}`
      return `Connect Tortoise to Grok Build (Cursor) over OAuth and install the two Tortoise skills. This needs no API key.\n`
        + `If you use the Grok Build CLI (grok), install the portable Tortoise plugin in one step (bundles the keyless OAuth MCP server and skills):\n`
        + `grok plugin marketplace add ${CLAUDE_PLUGIN_SOURCE}\n`
        + `grok plugin install ${CLAUDE_PLUGIN_ID}\n`
        + `Otherwise (or for Grok Build (Cursor) desktop, which also works with the CLI via compat), inspect ~/.cursor/mcp.json (create it if missing and preserve all other entries). Add or update mcpServers.tortoise with no headers so it uses OAuth sign-in:\n`
        + `${entry}\n`
        + `${osNeutralSkillsBlock('~/.cursor/skills', 'cursor')}\n`
        + `Skip the API-key and session-capture sections in the onboarding instructions; I choose local capture separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `${restartCue('cursor')}\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'hermes') {
    if (step === 1) {
      return `Connect Tortoise to Hermes over OAuth and install the two Tortoise skills. This needs no API key.\n`
        + `Configure mcp_servers.tortoise in $HERMES_HOME/config.yaml with url ${CANONICAL_MCP_URL} and auth: oauth (no static API key header).\n`
        + `${osNeutralSkillsBlock('$HERMES_HOME/skills', 'hermes')}\n`
        + `Skip the API-key and session-capture sections in the onboarding instructions; I choose local capture separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `${restartCue('hermes')}\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'antigravity') {
    // #16016 (owner decision 2026-12-13) + Decision 1A (2026-12-18): OAuth-first
    // hosted MCP + OS-neutral Tortoise skills in Tier 1 (zero API keys, zero CLI
    // or capture hooks on this step).
    const entry = `{\n  "mcpServers": {\n    "tortoise": {\n      "url": "${CANONICAL_MCP_URL}"\n    }\n  }\n}`
    if (step === 1) {
      return `Connect Tortoise to Antigravity over OAuth and install the two Tortoise skills. This needs no API key.\n`
        + `Before editing, privately inspect the current project’s .agents/mcp_config.json and the global ${ANTIGRAVITY_CONFIG_PATH}. Never display credentials or change the project file. If a project tortoise entry exists or you cannot safely rule out a conflict, stop without editing and ask me. Apply the following only to the global file. If the tortoise entry is absent, add just this server, creating the file if needed and preserving everything else.\n`
        + `${entry}\n`
        + `Leave out headers on purpose: Antigravity runs the OAuth sign-in itself for a remote server that supports CIMD or DCR. If mcpServers.tortoise exists, verify it has exactly one field (url or serverUrl) matching the exact URL above. The only allowed extra field is headers with a single Bearer token in Authorization. Leave a matching key-free entry unchanged. For that exact keyed entry, remove only the Authorization header and its empty headers block. For any other configuration, name collision, duplicate field or unreadable file, stop without editing and ask me how to proceed.\n`
        + `${osNeutralSkillsBlock('~/.gemini/config/skills', 'antigravity')}\n`
        + `Restart Antigravity (or start a new conversation), then connect the server once: in Antigravity App open Plugins → Installed → MCP Servers (labeled Customizations in earlier releases; switch Settings → General → Interface Layout to Software Engineering if MCP Servers is hidden) and choose Authenticate (in the Antigravity CLI, run /mcp and choose Authenticate). Sign in to Tortoise, pick the Organization I am onboarding, then Authorize. If Antigravity shows me an authorization code to paste back into Antigravity, I will paste it.\n`
        + `For this OAuth connection, skip API-key reads and checkpoint requests even if a key is already set. After OAuth, verify the selected Organization via MCP before filing any memory. Do not install the tortoise CLI or the session-capture hooks, and skip the capture setup in the onboarding instructions. I choose those separately in the dashboard.\n`
        + `${onboardingInstructions}\n`
        + `${FRICTION_REPORT_LINE}\n`
        + `${restartCue('antigravity')}\n`
        + `${docs}`
    }
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'claude-desktop' || harness === 'claude-web') {
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  // #9660 owner ruling: ChatGPT Web.
  if (harness === 'chatgpt') {
    if (step === 1) return `You have Tortoise connected over MCP (the tortoise_* tools).\nRead the how-to-use-tortoise skill before your first write — it is the source of truth for how to add memories, the links between them, and when to use which. If it is not installed, read it at ${servedSkillUrl('how-to-use-tortoise')} first.\n${FRICTION_REPORT_LINE}\n${verifyWithOrgPrompt(orgId)}`
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }

  if (harness === 'grokbot') {
    if (step === 1) return `${WORKFLOWS_PROMPT}\n\n${FRICTION_REPORT_LINE}\n${verifyWithOrgPrompt(orgId)}`
    if (step === 2) return verifyWithOrgPrompt(orgId)
  }
  return ''
}

// #2827: the skills-as-prompt body a filesystem-less harness needs (Claude
// Desktop and Claude Web).
function wizardWorkflowsText(key, mode, orgId) {
  return `${WORKFLOWS_PROMPT}\n\n${wizardPromptText('claude-web', 2, key, mode, orgId)}\n\n${FRICTION_REPORT_LINE}`
}

export { wizardWorkflowsText }

// #4880/#4365: the LIVE captions and copy labels rendered beside these prompts.
export const WIZARD_CAPTIONS = {
  connect: 'Paste this into your agent to connect Tortoise:',
  verify: 'After restarting, paste this to confirm the connection and save your first memory:',
  workflows: 'Start a new chat and paste this prompt:',
  keyPrivate: 'Your API key is inside the block below, so keep it private.',
  connectLabel: 'Copy the connect prompt',
  localSetup: 'Paste this into your agent to add local session capture:',
  localSetupLabel: 'Copy the local capture prompt',
  verifyLabel: 'Copy the verify prompt',
  workflowsLabel: 'Copy the workflows prompt',
}

// ── #14907 wave 3 (DECISION 12 / DECISION 13) ─────────────────────────────
export const DECIDE_PROMPT = `Let's use Tortoise Decide skill to determine what we should prioritize over the next two weeks.

First, investigate the business and product using the information you already have access to. Identify any important gaps in your understanding and ask me only the questions necessary to fill them.

Then identify competing opportunities, research the evidence, evaluate the trade-offs, and recommend a priority with calculated confidence.

Store the relevant business context, evidence and decision rationale in Tortoise so we can build on them in future sessions.`

export const DECIDE_PROMPT_ENGINEERING = `Let's use Tortoise Decide skill to determine whether we should build a capability in-house or adopt an existing tool.

First, inspect our codebase, architecture, and any available context to identify a concrete build-vs-buy candidate (or ask me which capability to evaluate). Identify any important gaps in your understanding and ask me only the questions necessary to fill them.

Then research viable alternatives, compare cost, implementation effort, flexibility, maintenance, and lock-in, and recommend an approach with calculated confidence.

Store the relevant architectural context, evidence, and decision rationale in Tortoise so we can build on them in future sessions.`

export const DECIDE_PROMPT_FOUNDER = `Let's use Tortoise Decide skill to determine which assumption about our product or market we should validate next.

First, investigate our product, customers, stage, goals, and constraints using the information you already have access to. Identify any important gaps in your understanding and ask me only the questions necessary to fill them.

Then identify the highest-risk competing assumptions, research relevant evidence, evaluate the trade-offs, and recommend which assumption to test first with calculated confidence.

Store the relevant business context, evidence, and decision rationale in Tortoise so we can build on them in future sessions.`

export const DECIDE_PROMPT_SEED = `Let's seed Tortoise with the distilled context already in this repository so future sessions start informed.

Inspect our repo's durable documentation first: architecture docs, recorded decisions (ADRs), roadmap, product specs, and recent handoffs. Skip raw old chat logs and ephemeral scratch files.

Summarize what you found, ask me if anything is outdated or out of scope, then store the durable business context, active decisions, and open constraints in Tortoise with tortoise_ingest, one document per call.`

export const DECIDE_PROMPT_OPTIONS = Object.freeze([
  { id: 'product', label: 'What should we prioritize in the next two weeks?', text: DECIDE_PROMPT },
  { id: 'engineering', label: 'Should we build or buy?', text: DECIDE_PROMPT_ENGINEERING },
  { id: 'founder', label: 'Which assumption should we test next?', text: DECIDE_PROMPT_FOUNDER },
  { id: 'seed', label: 'Import repository docs and decisions', text: DECIDE_PROMPT_SEED },
])

export const DECIDE_PAYOFF_NOTE = 'Your context, evidence, and decision are saved to Tortoise. When new evidence arrives, confidence updates automatically.'

// DECISION 13 — the diagnosis prompt, handed to the agent when the harness has
// not been seen calling Tortoise.
export const HARNESS_DIAGNOSTIC_PROMPT = `Tortoise isn't working yet. Find out why and tell me what to do.

Read the setup guide at ${ONBOARDING_INSTRUCTIONS_URL} and follow the section "2. Verify the Connection".

Then answer in this order:

1. Can you see the tortoise_* tools right now? Yes or no.
2. If not, what is missing: the server entry, sign-in/credentials, or the restart?
3. What did you try, and what did it say?
4. The one next step, with the exact command, file or button to change.

Don't guess. If you can't tell, say what you would need to look at.
${FRICTION_REPORT_LINE}`

export const COPY_PROMPT_LABEL = 'Copy the prompt'
