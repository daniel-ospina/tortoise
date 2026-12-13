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
  HARNESS_NAMES,
  MCP_URL,
  ONBOARDING_INSTRUCTIONS_URL,
  servedSkillUrl,
  SKILLS_INSTALL_URL,
  SKILLS_LIST,
  WORKFLOWS_PROMPT,
} from './harnesses.js'

// The ONE onboarding sentence. Every live delivery surface interpolates this
// exact constant: the four config-writing prompts below, and the two
// connector leaves via wizardWorkflowsText. It must never be re-typed inline.
export const ONBOARDING_INSTRUCTIONS = `Read and follow the one-time setup instructions at ${ONBOARDING_INSTRUCTIONS_URL} (do not install them as a skill).`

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

// #5439 / #15764: EVERY harness (grant-based and local-config alike) verifies
// and files its first memory through the ADVERTISED tools in `tools/list`:
// `tortoise_graph_overview(section="health")` and
// `tortoise_create_entity(type="point", name="my first memory")`. Retired aliases
// (`tortoise_health`, `tortoise_create_point`) are stripped from `tools/list` by
// `_RetiredToolTransform` and no longer appear in served onboarding prompts.
export const ADVERTISED_VERIFY_FILE_STEP_TEXT = `Call tortoise_graph_overview(section="health") to verify the connection, then tortoise_create_entity(type="point", name="my first memory") to file my first memory.\nDocs: https://premiselabs.co/tortoise/docs`

// #2827 / #5439 / #15764: shared verify/file step-2 body for all harnesses.
// Points at ADVERTISED_VERIFY_FILE_STEP_TEXT so no harness is told to call
// retired tool names (`tortoise_health`, `tortoise_create_point`).
export const WIZARD_STEP2_TEXT = ADVERTISED_VERIFY_FILE_STEP_TEXT

// #5439 / #15764: all harnesses now use the advertised verify/file prompt;
// no leaf relies on retired `get_tool` shims in Step 3.
export const LEGACY_VERIFY_HARNESSES = Object.freeze([])

export const verifyFileStepText = (harness) => (
  LEGACY_VERIFY_HARNESSES.includes(harness) ? WIZARD_STEP2_TEXT : ADVERTISED_VERIFY_FILE_STEP_TEXT
)

// ── #15609: the Claude Code PLUGIN route, alongside the three-step one ────
// A Claude Code plugin bundles exactly what the three steps install separately:
// `skills/<name>/SKILL.md`, `.mcp.json` (the MCP server), and `hooks/hooks.json`
// (the capture seam). The bundle lives in this repo at `plugins/tortoise`, and
// `.claude-plugin/marketplace.json` lists it, so one marketplace-add plus one
// install delivers all three. The plugin is the PRIMARY route for Claude Code;
// the three-step flow below is KEPT in the same prompt, because a user on an
// older CLI (one without `/plugin`) or on a surface with no plugin installer
// still needs it. Both routes stay visible in the SAME pinned string, so the
// pair cannot drift apart unnoticed.
//
// ⛔ TOOL NAMING (issue #15609 unknown 2): a plugin's MCP server surfaces its
// tools as `mcp__plugin_<plugin>_<server>__<tool>` — i.e.
// `mcp__plugin_tortoise_tortoise__tortoise_*` — while our prompts and skills
// name the canonical `tortoise_*` form. Neither form is proven to be what a
// client displays (no live install was exercised), so the prompt names the
// SERVER ("the Tortoise tools"), states that the prefixed form is the same
// server, and leaves the agent to use whichever it is shown. It names one
// canonical tool nowhere, deliberately: a prompt that hard-codes either form is
// broken by the other.
//
// The marketplace and source are literals here because copy cannot interpolate
// a `harnesses.js` value that does not exist yet; `tests/test_claude_plugin_bundle.py`
// pins them against `.claude-plugin/marketplace.json` and
// `plugins/tortoise/.claude-plugin/plugin.json`, so the copy cannot name a
// marketplace or plugin id the bundle does not declare.
export const CLAUDE_PLUGIN_SOURCE = 'daniel-ospina/tortoise'
export const CLAUDE_PLUGIN_MARKETPLACE = 'premise-labs'
export const CLAUDE_PLUGIN_ID = 'tortoise'
export const CLAUDE_PLUGIN_ROUTE =
  `Install the Tortoise plugin (one step for the Tortoise MCP server, Tortoise skills, and session-capture hooks):\n`
  + `claude plugin marketplace add ${CLAUDE_PLUGIN_SOURCE}\n`
  + `claude plugin install ${CLAUDE_PLUGIN_ID}@${CLAUDE_PLUGIN_MARKETPLACE}\n`
  + `(In a Claude Code session, run /plugin marketplace add ${CLAUDE_PLUGIN_SOURCE} and /plugin install ${CLAUDE_PLUGIN_ID}@${CLAUDE_PLUGIN_MARKETPLACE}.)\n`
  // #15609 review round 2 (P1): the plugin DELIVERS the hooks but does not carry the
  // capture code, a credential, or the consent flag — so the prompt states the whole
  // precondition set, not just the CLI. The seam is fail-closed on an explicit
  // per-machine opt-in (#3615): without `TORTOISE_CAPTURE=1` the SessionEnd hook never
  // calls `session capture`, whatever credential is present. The wording follows
  // `captureInstallNote` (harnesses.js), the ONE canonical statement of this gate
  // that the #3661 guard covers for the OTHER capture surfaces; this route is pinned
  // by the same assertion in `tests/test_claude_plugin_bundle.py`. `tortoise-graph` is
  // the PyPI name (the bare `tortoise` name is an unrelated library).
  + `Capture (filing sessions to Tortoise) is OFF until this machine opts in: it needs the tortoise CLI (\`uv tool install tortoise-graph\`), a Tortoise credential for that CLI, and \`export TORTOISE_CAPTURE=1\`. A credential alone never enables capture, and until then the hooks file nothing.\n`
  + 'The Tortoise tools may appear under a plugin prefix (mcp__plugin_tortoise_tortoise__...); that is the same server, so use whichever names Claude Code shows.'

export function wizardPromptText(harness, step, key, mode) {
  // #2865: the keyed URL comes from harnesses.js — a third hardcoded copy
  // here would re-create exactly the drift the MCP_URL/CANONICAL_MCP_URL
  // split exists to prevent.
  const url = MCP_URL
  const docs = 'Docs: https://premiselabs.co/tortoise/docs'
  const keyIncluded = mode === 'included'
  const twoStepNote = 'Tell me when to restart'
  // #3232: the M1 restart cue. ONE authored sentence for every config-writing
  // leaf, named from HARNESS_NAMES — the same vocabulary the step-3 caption
  // (`Restart ${HARNESS_NAMES[…]} and verify`) interpolates, so the cue in the
  // prompt and the caption above the verify block cannot drift. The cue states
  // what the USER does; it never claims what the client can or cannot do — the
  // config-reload behaviour is documented-flow-supported, not reproduced, so a
  // capability claim could outlive the fact.
  const restartCue = (h) => `${twoStepNote} ${HARNESS_NAMES[h]}.`

  // #2827: every body starts at its first actionable instruction. The step
  // heading the user reads ("Paste this into your agent...", "Restart X...") is
  // the JSX caption above the card — the SINGLE place that sentence may appear.
  // #4365: onboarding is NOT installed as a skill — it is instructions the
  // agent READS. Every LIVE connect surface names the served instruction set:
  // the four config-writing prompts below inline it, and the two Claude
  // connector leaves (Claude Desktop/Web — which never ran the installer and
  // have no skills directory) get it in the workflows prompt body
  // (wizardWorkflowsText). #9660 OWNER RULING (2026-10-23) reverses the earlier
  // "ChatGPT has NO surface in this chooser" state: chatgpt is a live
  // single-choice family, so it gets its own prompt below and the served docs
  // row (website/docs.html#chatgpt) is its reference copy, not its only carrier.
  // One constant (harnesses.js) for the URL, one (ONBOARDING_INSTRUCTIONS) for
  // the sentence.
  const onboardingInstructions = ONBOARDING_INSTRUCTIONS
  if (harness === 'pi') {
    // #3218: MCP config → skills install → restart. The restart note used to
    // sit BEFORE the skills line, so an agent following the prompt in order
    // would restart Pi (loading the skills directory) and only then install
    // the skills — requiring a second reload for them to appear.
    const keyBlock = keyIncluded
      ? `Key: ${key}\nSave it to my shell profile (~/.zshrc).`
      : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `Add Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('pi')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  if (harness === 'cursor') {
    const keyBlock = keyIncluded
      ? `Key: ${key}\nSave it to my shell profile (export TORTOISE_API_KEY=...) so Cursor can read it from its environment.`
      : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `Add Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('cursor')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  if (harness === 'claude') {
    // #3232: the same two-block handshake Pi/Cursor use. Both server-dependent
    // calls used to ride the SAME prompt that writes the MCP config — the
    // session cannot have loaded a server configured after it started, so the
    // first `tortoise_health` could only fail (or hit a stale tool list) and the
    // checkpoint never landed. Step 1 now ends at the restart cue; the verify and
    // the memory write are step 2's block, after the client has read the config.
    // #15609: the plugin route comes FIRST (it is the one-step path on a current
    // Claude Code), and the three-step flow is the labelled FALLBACK — not a
    // deleted path. A user whose CLI predates `/plugin`, or whose surface has no
    // plugin installer, follows the fallback and gets exactly the onboarding the
    // product shipped before the plugin existed. The plugin's MCP server is
    // OAuth (no key), which is why the key line sits inside the fallback only.
    const keyBlock = keyIncluded ? `Key: ${key}` : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `${CLAUDE_PLUGIN_ROUTE}\nIf your Claude Code cannot install plugins, connect manually instead:\nAdd Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('claude')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  if (harness === 'codex') {
    // #3232: as `claude`. Codex additionally persists the credential to the
    // shell profile (M2) before the restart; Claude Code's adding shell expands
    // the header, so it carries no mechanism sentence.
    const keyBlock = keyIncluded
      ? `Key: ${key}\nSave it to my shell profile (export TORTOISE_API_KEY=...).`
      : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `Add Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('codex')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  if (harness === 'hermes') {
    // #15545 stage 3: the same two-block handshake as Claude/Codex (#3232) —
    // MCP config first, restart, then verify + first memory. Hermes is a local
    // config-writing agent (its `config.yaml` holds `mcp_servers.tortoise` and
    // `$HERMES_HOME/plugins/` holds the Tortoise plugin), so the prompt names
    // the MCP entry and the key, and the AGENT works out the mechanics — the
    // same division of labour every other config-writing row keeps. The
    // credential is persisted to the shell profile because the capture half
    // needs it too (Hermes reads `TORTOISE_API_KEY`, or the `$HERMES_HOME/.env`
    // the installer writes).
    const keyBlock = keyIncluded
      ? `Key: ${key}\nSave it to my shell profile (export TORTOISE_API_KEY=...).`
      : SEPARATE_KEY_GUIDANCE
    if (step === 1) return `Add Tortoise MCP at ${url}.\n${keyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('hermes')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  // #2827: both filesystem-less harnesses (Claude Desktop/Web) need only the
  // verify/file step in the conversation; the workflows body rides
  // wizardWorkflowsText below.
  if (harness === 'antigravity') {
    // #15607 / #16022 / #16016: Antigravity supports OAuth for remote MCP
    // (global config: ~/.gemini/config/mcp_config.json) without an API key,
    // and uses the same password-manager-safe separate-key guidance whenever
    // local CLI/hook setup needs a key.
    //
    // ⛔ #16038 review (cycle 7): in INCLUDED mode the installer must be the ONE
    // entry-creating step. Antigravity documents no `${VAR}` indirection for
    // `headers`, so a shell-profile export never reaches the server, and
    // `install_mcp_entry` writes `api_key` only on its FIRST creation
    // (tortoise/antigravity_config.py: the "left unchanged" early return). So
    // telling the agent to add the entry first and then pass `--api-key` was a
    // silent no-op: the entry existed, the key was dropped, and the only auth
    // left was an OAuth leg nobody has exercised. Measured both directions.
    const configPath = '~/.gemini/config/mcp_config.json'
    const antigravityKeyBlock = keyIncluded
      ? `Add Tortoise MCP at ${url} with the key in one step: tortoise install antigravity --api-key ${key} --scope global (writes the global config at ${configPath}; if the tortoise CLI is missing, run uv tool install tortoise-graph first).\nIf a Tortoise entry is already there, remove it first with tortoise install antigravity --uninstall --dir <the folder Antigravity opens for that project>: that deletes the entry from the global config and from that project's .agents/mcp_config.json, leaves every other server untouched, and also removes the Antigravity capture hooks. Then re-run the install command above so the key is written to the new entry. The entry can live in either file, Antigravity documents no precedence between them, and the installer will not add the key to an entry that already exists.`
      : `Add Tortoise MCP at ${url} (global config: ${configPath}).\nAntigravity supports OAuth without an API key.\nIf local CLI or hook setup needs my Tortoise API key:\n${SEPARATE_KEY_GUIDANCE}`
    if (step === 1) return `${antigravityKeyBlock}\nThen install the Tortoise skills (${SKILLS_LIST}) from ${SKILLS_INSTALL_URL}.\n${onboardingInstructions}\n${restartCue('antigravity')}\n${docs}`
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  if (harness === 'claude-desktop' || harness === 'claude-web') {
    if (step === 2) return WIZARD_STEP2_TEXT
  }
  // #9660 owner ruling: ChatGPT Web. Its connector is added in ChatGPT's own
  // UI (the dashboard cannot do it), and its skills arrive as `.skill` uploads,
  // so the prompt's job is the FIRST JOB — read the method it just installed,
  // follow the onboarding instructions, then verify + file the first memory.
  // No key line: HARNESS_OAUTH, and a connector surface never carries one.
  if (harness === 'chatgpt') {
    // #2361 anchor: the live wizard copy says "memory"/"memories", never the
    // node word — the ratchet in overview.test.js scans this file (comments
    // included), and the node word is the WRONG mental model for the user
    // anyway: to them the graph holds memories.
    // The skill is installable, and a user may skip the install (nothing on the
    // card forces it), so this sentence may not assert that it is installed — a
    // skipper would copy a first job that tells its agent to read a file it does
    // not have. The served document is named as the fallback instead.
    // The verify call is `tortoise_graph_overview(section="health")`, NOT the retired
    // `tortoise_health`: a tool-grant client builds its grant from `tools/list`,
    // which does not advertise retired names (see ADVERTISED_VERIFY_FILE_STEP_TEXT).
    if (step === 1) return `You have Tortoise connected over MCP (the tortoise_* tools).\nRead the how-to-use-tortoise skill before your first write — it is the source of truth for how to add memories, the links between them, and when to use which. If it is not installed, read it at ${servedSkillUrl('how-to-use-tortoise')} first.\n${onboardingInstructions}\n${verifyFileStepText('chatgpt')}`
    if (step === 2) return verifyFileStepText('chatgpt')
  }
  return ''
}

// #2827: the skills-as-prompt body a filesystem-less harness needs (Claude
// Desktop and Claude Web keep no local skills, so the Tortoise workflows have
// to arrive in the conversation). It ends with the same verify/file step every
// other tab gets. Rendered via WizardPromptCard so it is COPYABLE (it used to
// be a bare <pre> with no copy affordance).
function wizardWorkflowsText(key, mode) {
  // #4365: the filesystem-less harnesses have no skills directory and never ran
  // the installer, so the onboarding INSTRUCTIONS must arrive in the
  // conversation itself — this prompt is their only delivery surface. The
  // closing sentence is the shared constant, not a re-typed copy.
  return `${WORKFLOWS_PROMPT}\n\n${wizardPromptText('claude-web', 2, key, mode)}\n\n${ONBOARDING_INSTRUCTIONS}`
}

export { wizardWorkflowsText }

// #4880/#4365: the LIVE captions and copy labels rendered beside these prompts.
// These were the last agent-facing prose no invariant observed: a caption
// claiming onboarding arrives as a skill reached the user with BOTH suites
// green, because the only guard able to see it was reading main.jsx as source.
// They live here, as data, so the same rendered-value rules apply to them.
export const WIZARD_CAPTIONS = {
  connect: 'Paste this into your agent to connect Tortoise:',
  verify: 'After restarting, paste this to confirm the connection and save your first memory:',
  workflows: 'Start a new chat and paste this prompt:',
  // #16038 review: this caption renders on exactly ONE surface — the Codex
  // Desktop arm (main.jsx:10156), whose block is a TOML file the HUMAN pastes
  // into its config, not a prompt given to an agent (main.jsx:9977-9981). The
  // humanizer pass must not rename the only accurate noun: "block below".
  keyPrivate: 'Your API key is inside the block below, so keep it private.',
  connectLabel: 'Copy the connect prompt',
  verifyLabel: 'Copy the verify prompt',
  workflowsLabel: 'Copy the workflows prompt',
}

// ── #14907 wave 3 (DECISION 12 / DECISION 13): the two prompts that are NOT
// per-harness. They live here, beside the wizard's other agent-facing copy, for
// the reason this module exists (#4880): a hand-written JSX blob is unobservable
// to `node --test`, so its bytes get pinned as RENDERED text instead.

// DECISION 12 — the owner's prompt, VERBATIM, copied by the end page. It is the
// handoff: the last page's whole job is to say "now do this in your agent".
// ⛔ Do not paraphrase, re-wrap or "improve" a single word of this: the owner
// supplied the text and the page's claim is that it is THEIR prompt.
export const DECIDE_PROMPT = `Let's use Tortoise Decide skill to determine what we should prioritize over the next two weeks.

First, investigate the business and product using the information you already have access to. Identify any important gaps in your understanding and ask me only the questions necessary to fill them.

Then identify competing opportunities, research the evidence, evaluate the trade-offs, and recommend a priority with calculated confidence.

Store the relevant business context, evidence and decision rationale in Tortoise so we can build on them in future sessions.`

// #15763 (owner ruling 2026-12-10, OVERRIDES #14907 DECISION 12 single-prompt lock):
// Starter prompts on Step 5 so code-only repos and different roles get a
// relevant first decision (#16018 adds the Day-1 repo seeding chip).
// Owner copy rule: NO em dashes anywhere in Step 5 copy.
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

Summarize what you found, ask me if anything is outdated or out of scope, then store the durable business context, active decisions, and open constraints in Tortoise with tortoise_ingest_knowledge, one document per call.`

export const DECIDE_PROMPT_OPTIONS = Object.freeze([
  { id: 'product', label: 'Product: Prioritize next 2 weeks', text: DECIDE_PROMPT },
  { id: 'engineering', label: 'Engineering: Build vs. buy', text: DECIDE_PROMPT_ENGINEERING },
  { id: 'founder', label: 'Founder: Validate next assumption', text: DECIDE_PROMPT_FOUNDER },
  { id: 'seed', label: 'Seed: Import repo docs and decisions', text: DECIDE_PROMPT_SEED },
])

export const DECIDE_PAYOFF_NOTE = 'Your context, evidence, and decision are saved to Tortoise. When new evidence arrives, confidence updates automatically.'

// DECISION 13 — the diagnosis prompt, handed to the agent when the harness has
// not been seen calling Tortoise. It points at OUR served onboarding document,
// which already carries the per-harness self-adjudication and the verify step,
// so the agent reads our instructions instead of improvising a diagnosis.
// "Don't guess" is deliberate: an agent that cannot tell should SAY so rather
// than produce a plausible fix. Harness-agnostic on purpose — the dialog's own
// heading names the harness.
// The URL interpolates `ONBOARDING_INSTRUCTIONS_URL` (never a second literal
// host) and renders byte-identical to the served document's address.
export const HARNESS_DIAGNOSTIC_PROMPT = `Tortoise isn't working yet. Find out why and tell me what to do.

Read the setup instructions at ${ONBOARDING_INSTRUCTIONS_URL} and follow the section "Verify, then checkpoint harness-connected".

Then answer in this order:

1. Can you see the tortoise_* tools right now? Yes or no.
2. If not, what is missing: the server entry, the key, or the restart?
3. What did you try, and what did it say?
4. The one next step, with the exact command, file or button to change.

Don't guess. If you can't tell, say what you would need to look at.`

// The label on BOTH copy controls that hand over one of the two prompts above.
// One constant because the two blocks are the same act ("take this to your
// agent"), and the label reads identically on both.
export const COPY_PROMPT_LABEL = 'Copy the prompt'
