// #1643: per-harness MCP onboarding data (ported from welcome.html's
// HARNESS_* constants). Single source for the wizard's harness chooser;
// env-indirection configs keep the raw key out of config files (#529 J5/T7b).
// #984/#2849: the KEYED-harness URL — the CLI self-install surfaces
// (claude / codex / codexDesktop / cursor / pi) register this slashed form
// deliberately: it is a #984-era convention pinned by six assertions in
// tests/test_harness_mcp_config.py. It is NOT the Claude connector URL.
export const MCP_URL = 'https://api.premiselabs.co/mcp/'

// #2865 (lifted from #2864's plan, Task 2 Step 3): the CANONICAL CONNECTOR
// URL — no trailing slash. This is the exact value of the OAuth resource
// indicator (`tortoise/oauth.py::mcp_resource_url` = base + '/mcp') that the
// protected-resource-metadata document advertises, so a connector configured
// with it matches `resource` byte-for-byte. Before #2864 the PRM said '/mcp'
// while every connector surface said '/mcp/' — that mismatch is what #2849 was
// filed for. CONNECTOR surfaces (the two Claude leaves + ChatGPT) must use
// THIS value; keyed surfaces keep MCP_URL above. `parse_resource` strips a
// trailing slash, so an existing connector with the slashed URL keeps working
// — no re-add is required.
//
// #2849 — the measured routing matrix. Before 814d1a3d31 the connector-URL
// comment in this file (`CHATGPT_MCP_URL`, then lines 6-9) claimed bare
// `POST /mcp` "dispatches directly into the mounted MCP app (no 307)". That
// was FALSE: Starlette's `redirect_slashes` answered /mcp with a 307 on every
// method. Measured with `TestClient(app, follow_redirects=False)`:
//   before #2864   /mcp    GET 307  HEAD 307  POST 307 → /mcp/  OPTIONS 307
//                  /mcp/   GET 200  HEAD 200  POST 401           OPTIONS 405
//   after #2864    /mcp    GET 200  HEAD 200  POST 401  OPTIONS 405
//                  /mcp/   GET 200  HEAD 200  POST 401  OPTIONS 405
// #2864 landed (PR #2910, 06dc66756) and its `McpPathCanonicalizerMiddleware`
// rewrites the exact `/mcp` scope path, so the no-slash form is served with no
// redirect. It is canonical because it matches the PRM `resource` — NOT
// because bare /mcp ever routed directly (it did not).
export const CANONICAL_MCP_URL = 'https://api.premiselabs.co/mcp'

// #1701: the name the shipped chatgpt copy still uses — same value.
const CHATGPT_MCP_URL = CANONICAL_MCP_URL

// #9660: the ORIGIN every SERVED artifact URL in this module is built from.
// `servedSkillUrl` resolves to the bytes under
// website/apps/dashboard/public/skills/<name>/SKILL.md, emitted to dist/ by
// the vite build — the SAME bytes the sha256 pin in
// `config/served-skills-upstream.yml` covers (tools/served_skills_parity.py).
// ONE literal, so a second host cannot appear next to it.
export const SERVED_SKILLS_ORIGIN = 'https://app.premiselabs.co'

// #9660: the URL of one served skill document. A filesystem-less harness has
// no skills directory and never ran the installer, so a URL is the only way it
// can reach the REAL skill instead of a prose rendering of one.
export const servedSkillUrl = (name) => `${SERVED_SKILLS_ORIGIN}/skills/${name}/SKILL.md`

// #9660 owner ruling: the ChatGPT journey installs the skills instead of pasting
// them, because (verified in the live ChatGPT uploader) an upload is the only
// hand-off that (a) works at all — a file named `SKILL.md` is the ONLY accepted
// `.md` name, so several skills cannot ship as several `SKILL.md` downloads — and
// (b) is one-time rather than re-read every chat.
//
// ⛔ ONBOARDING IS NOT ONE OF THEM (#4365). `tortoise-onboarding` is a one-time
// setup FLOW, not a reusable capability: it is READ at its served URL and never
// copied into a skills namespace — a rule its own first screen states, and one
// #4365 recorded as an owner decision. Installing it here would ship a document
// whose banner forbids its own install, permanently, into every chat.
//
// The archives are `.skill` files (a zip whose single entry is
// `<name>/SKILL.md`): each downloads under its own filename, and several can be
// picked in ONE upload. They are built from the SERVED copies under
// `public/skills/<name>/SKILL.md` and published by the DOCS origin under
// `website/skills/`, because the dashboard's `public/` tree carries the
// documents, not the archives, and duplicating the zips into it would be a
// second artifact to keep in step. The deploy stages that directory but excludes
// `*.md` at any depth, so only the `.skill` files (~21 KB in total) are published
// from it — by design, since the documents are served from the app origin.
//
// The card lives on the APP origin, so these links are cross-origin, which means
// browsers IGNORE the `download` attribute on them. The download is therefore
// the docs origin's decision, not the markup's: `website/_headers` pins
// `/skills/*.skill` to `application/octet-stream` +
// `Content-Disposition: attachment`, so the response saves under the archive's
// own name instead of depending on how the host guesses an unknown extension.
export const DOCS_ORIGIN = 'https://tortoise.premiselabs.co'
export const skillArchiveUrl = (name) => `${DOCS_ORIGIN}/skills/${name}.skill`
//: The three REUSABLE skills the ChatGPT journey installs, in reading order —
//: the same three the shell installer ships (#4365: onboarding is delivered as
//: instructions, never installed). Kept in step with
//: `tools/build_skill_archives.py` (SKILL_NAMES) by tests/test_onboarding_variants.py,
//: which reads BOTH lists and fails on any divergence, and by the archive test,
//: which fails if an archive is stale or `tortoise-onboarding` reappears here.
export const SKILL_ARCHIVE_NAMES = Object.freeze([
  'how-to-use-tortoise', 'tortoise-decide', 'tortoise-file-finding',
])

// #1701: the skills-as-prompt body shared by every filesystem-less harness
// that therefore has no local skills to install — Claude Web, Claude Desktop
// (#2827) and ChatGPT. ONE constant so the user-facing prompts can never
// drift. Composed by wizardWorkflowsText in the dashboard.
//
// #9660: this was a hand-maintained PROSE SUMMARY of the three served skills —
// a second rendering of content that already has a sha256-pinned source
// (`config/served-skills-upstream.yml`), i.e. the #4643 drift class one layer
// up: the summary could not be re-derived from the pin, so it could only rot.
// It is now a POINTER to those skills, served at their pinned URLs, so the
// agent reads the same bytes every other harness installs. Do NOT re-add rule
// text here (weights, ranges, supersede-don't-edit): that is the summary coming
// back, and the skill is the source of truth for it.
export const WORKFLOWS_PROMPT =
  `You have Tortoise connected (the 'tortoise' MCP tools). Follow these workflows — the Tortoise skills, served as documents:\n\n` +
  `- Using Tortoise (read this one first): ${servedSkillUrl('how-to-use-tortoise')}\n` +
  `- Running a decision: ${servedSkillUrl('tortoise-decide')}\n` +
  `- Filing a research finding: ${servedSkillUrl('tortoise-file-finding')}\n\n` +
  `Open and follow each one before you use the tools. They are the source of truth for how to write to the graph, run a decision, and file a research finding — do not improvise those workflows from the tool names. If you cannot open a link, say so and I will paste the document instead.`

// #1727 (Task 13): per-harness session-capture support gate — the single
// source of truth consumed by BOTH the dashboard's per-harness sessions
// toggle AND the conditional claude-web prompt paragraph below (flipped in
// the same slice/commit as the dist rebuild).
//
// #3575: `true` is DERIVED from HARNESS_CAPTURE_SEAM below, never asserted.
// A harness is capturable only when the product actually INSTALLS a capture
// step: (a) HARNESS_CAPTURE_SEAM names an in-repo artifact, (b) that artifact
// is committed, and (c) HARNESS_INSTALL[h] installs it. A `true` with no
// installed step is a false PASS — the #3575 defect (Pi advertised capture
// while HARNESS_INSTALL.pi delivered MCP config + skills only). All three
// legs are pinned by harnesses.test.js and tests/test_harness_mcp_config.py.
//
// The Claude-Web filing-path spike verdict (Slice 2, Task 13): the MCP
// custom-connector path CAN expose tortoise_session_capture to claude.ai
// workflows prompts, but the plan pins that disclosure-only is NOT a
// terminal state — the web row stays disabled-with-reason until a
// SERVER-VISIBLE web signal is confirmed (a web install-probe variant or
// observed web-harness POSTs; workflows-prompt presence alone is client-
// side and unpinnable). Until then web = false.
//
// The capture-INSTALL SEAM (#1727 T1): harness → the in-repo artifact
// HARNESS_INSTALL[h] installs. A harness with a seam entry fires a
// server-visible install-probe and files sessions with the same harness +
// session_id + conversation shape. Which harnesses have it:
//   claude = tortoise/claude-hooks/session-{start,end}.sh copied into
//            .claude/hooks + wired in .claude/settings.json
//            (SessionStart install-probe + SessionEnd capture)
//   codex  = tortoise/codex-hooks/session-end.sh copied into
//            $CODEX_HOME/hooks + wired in $CODEX_HOME/hooks.json
//            (SessionEnd capture; the detaching hook is Codex 0.154.0's
//            ~1 s SessionEnd budget, measured live)
//   pi     = tortoise/pi-hooks/tortoise-capture.ts copied into
//            ~/.pi/agent/extensions/ (extension session_start install-probe +
//            session_shutdown capture; installing it IS the opt-in — no
//            TORTOISE_CAPTURE gate, see captureInstallNote below)
//   cursor = tortoise/cursor-hooks/session-end.sh copied into
//            ~/.cursor/hooks + wired in hooks.json under
//            "sessionEnd" (Cursor 3.20.21 reads hooks.json from the HOME-scoped
//            .cursor/ dir; the entry is a FLAT {"command": …} object).
//            IDE-ONLY: cloud agents have no editor-lifetime session boundary.
// No other harness has a seam: claude-desktop is backfill-import only, and
// web/chatgpt are cloud-hosted.
// #2120: OpenClaw's seam is a native plugin (its per-turn hook surface is
// `before_prompt_build` → `prependContext`, an in-process registration —
// OpenClaw has NO shell-hook surface), so the declared artifact is the
// plugin's ENTRY file, the one the version contract grades and
// `tortoise install openclaw` writes to ~/.openclaw/extensions/tortoise/.
export const HARNESS_CAPTURE_SEAM = {
  claude: 'tortoise/claude-hooks/session-end.sh',
  codex: 'tortoise/codex-hooks/session-end.sh',
  cursor: 'tortoise/cursor-hooks/session-end.sh',
  pi: 'tortoise/pi-hooks/tortoise-capture.ts',
  openclaw: 'tortoise/openclaw-plugin/index.mjs',
  // #15545 stage 2: Hermes' seam is a native Python PLUGIN — the directory the
  // installer copies (`plugin.yaml` + this entry module) registers both halves:
  // `pre_llm_call` for recall and `on_session_end` / `on_session_finalize` for
  // capture. The declared artifact is the ENTRY MODULE, the file Hermes imports
  // and the one the version contract grades — the same relation OpenClaw's
  // entry file has above.
  hermes: 'tortoise/hermes-plugin/__init__.py',
  // #15607 stage 2: Antigravity's seam is a PAIR of shell hooks registered from
  // its own `hooks.json` — `Stop` files the session, `SessionStart` fires the
  // install probe. The declared artifact is the CAPTURE half's script, the same
  // relation `cursor` above has to its session-end hook; the two are graded as
  // ONE install-contract generation.
  antigravity: 'tortoise/antigravity-hooks/session-end.sh',
}

const CAPTURE_SEAM_HARNESSES = new Set(Object.keys(HARNESS_CAPTURE_SEAM))

export const HARNESS_CAPTURE_SUPPORT = {
  claude: CAPTURE_SEAM_HARNESSES.has('claude'),
  'claude-desktop': false,  // backfill import only (Task 15) — no live install path
  'claude-web': false,      // disabled-with-reason pending the Task 13 spike signal
  codex: CAPTURE_SEAM_HARNESSES.has('codex'),
  // #3819: capture is possible for LOCAL/IDE sessions (sessionEnd + a
  // transcript_path/agent-transcripts store). `true` here is DERIVED from the
  // seam, never asserted; the IDE-only limitation is disclosed on the install
  // surface, not encoded as a false here.
  cursor: CAPTURE_SEAM_HARNESSES.has('cursor'),
  pi: CAPTURE_SEAM_HARNESSES.has('pi'),
  // #14918 review cycle 19: `codexDesktop` was MISSING here while this PR's new
  // `HARNESS_RECORDER` declares it recordable (`codexDesktop: 'codex'`). The two
  // maps then disagreed: block 4 rendered the recording control for that leaf,
  // and `captureClaimForHarness` — whose FIRST line is this map — returned 'none'
  // for it in every state, so the done screen printed no capture sentence at all
  // (not even the honest `install-pending` line every other recorder leaf gets).
  // DERIVED from the seam, never asserted, exactly as `cursor` above and per the
  // #3575 rule: the recorder this leaf installs IS the codex seam, so whether
  // that seam can capture is the answer, and it cannot drift from the seam's own
  // registration.
  codexDesktop: CAPTURE_SEAM_HARNESSES.has('codex'),
  // #2120: installing the OpenClaw plugin IS the opt-in (same class as Pi's
  // extension — the installer writes it and nothing auto-registers), so the
  // seam is registered in the map and the per-machine gate does not apply.
  openclaw: CAPTURE_SEAM_HARNESSES.has('openclaw'),
  // #15545 stage 2: DERIVED from the seam, like every other entry here — the
  // plugin registers `on_session_end` and files with `harness=hermes`, so the
  // block-4 gate, the status strip and the checkmark all follow without a
  // per-harness UI branch.
  hermes: CAPTURE_SEAM_HARNESSES.has('hermes'),
  // #15607: DERIVED from the seam like every entry here. Antigravity's `Stop`
  // hook files with `harness=antigravity`, so block 4's switch, the status
  // strip and the checkmark all follow with no per-harness UI code.
  antigravity: CAPTURE_SEAM_HARNESSES.has('antigravity'),
  chatgpt: false,        // #1701: cloud-hosted — no server-visible filing signal
}

// #3661: which capture seams the PER-MACHINE opt-in still gates. A sentence that
// promises capture is only honest for the seams nothing further gates, so this
// map — not prose — decides the wording on the success screen: the hook seams
// file nothing until `TORTOISE_CAPTURE=1`, while installing the Pi extension IS
// its opt-in (claude-web has no automatic path at all and is not a seam here).
export const HARNESS_CAPTURE_REQUIRES_OPT_IN = {
  claude: true,
  codex: true,
  cursor: true,
  pi: false,
  // #15545 stage 2: installing the plugin IS the opt-in (the same class as Pi's
  // extension and OpenClaw's plugin): it reads no TORTOISE_CAPTURE, so the
  // shipped capture step can never silently do nothing. The Organization's
  // Agent-sessions switch still governs — the server answers 409 while it is
  // off, and the plugin honours that.
  hermes: false,
  // #15607: Antigravity's hooks are SHELL hooks that shell out to
  // `tortoise sessions import`, whose consent gate refuses before it writes —
  // the same class as Claude/Codex/Cursor, so the per-machine opt-in applies
  // and the success screen must say so.
  antigravity: true,
}

const CURSOR_MCP_CONFIG_ENV = {
  mcpServers: {
    tortoise: {
      url: MCP_URL,
      headers: { Authorization: 'Bearer ${env:TORTOISE_API_KEY}' },
    },
  },
}

// pi's mcp-client expands plain ${VAR} only — an env: prefix would
// yield an empty Bearer header (verified against the mcp-client extension).
const PI_MCP_CONFIG_ENV = {
  mcpServers: {
    tortoise: {
      url: MCP_URL,
      headers: { Authorization: 'Bearer ${TORTOISE_API_KEY}' },
    },
  },
}

// #3802: reference-only — the only reader is the archived rollback render; see
// the reachability note above `HARNESS_INSTALL`.
// #1694: per-harness UI steps shown above the snippet (NOT part of the
// copied content). The user follows these, then copies the payload below
// (prompt / commands / file JSON). Step objects support { label, code,
// copy } — label text, an inline <code> value, and a one-click Copy
// button for that value. A function of (harness, key) so steps can embed
// the real key (Cursor's export step).
export const HARNESS_STEPS = (harness, key) => ({
  // #2865: Claude Web connects key-less over OAuth (HARNESS_OAUTH) — no
  // Request-headers field, no API key. The canonical no-slash URL matches the
  // server's resource indicator.
  'claude-web': [
    'Go to claude.ai > Settings > Connectors',
    'Add custom connector and name it "Tortoise"',
    { label: 'Server URL', code: CANONICAL_MCP_URL, copy: CANONICAL_MCP_URL },
    'No API key is needed — leave Request headers empty.',
    'Sign in to Tortoise when Claude opens the authorization page: pick the Organization you are onboarding — the page names it, or asks you to choose when your account can use more than one — then click Authorize.',
    'Paste the prompt below into a Claude Web chat — it gives Claude the Tortoise workflows:',
    '(Claude connects from its own cloud — the authorization lives with Anthropic, not on your machine. No local skills on web — the prompt gives Claude the workflows.)',
  ],
  cursor: [
    { label: 'Export the key — add this line to your shell profile (~/.zshrc or ~/.bashrc) so it persists:', code: `export TORTOISE_API_KEY=${key}`, copy: `export TORTOISE_API_KEY=${key}` },
    'Create .cursor/mcp.json in this project with the JSON below — the config references the env var, not the key:',
    { label: `${SKILLS_CLAIM}:`, code: `curl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness cursor`, copy: `curl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness cursor` },
    // #3819 (owner ruling): the IDE-only limitation is disclosed on the
    // install/connect surface, not buried in a footnote.
    { label: 'Install session capture (the sessionEnd hook):', code: 'tortoise install cursor', copy: 'tortoise install cursor' },
    "Session capture is opt-in on this machine and IDE-ONLY: without `export TORTOISE_CAPTURE=1` the sessionEnd hook files nothing to Tortoise Cloud (a credential alone never enables capture, #3615); with it, local desktop-editor sessions are captured, but CURSOR CLOUD AGENT sessions are not — Cursor's docs: 'Cloud agents have no editor-lifetime session boundary. sessionEnd is tied to the IDE session, not a cloud agent chat.'",
  ],
  // #9660: the Developer-mode prerequisite is GONE from OpenAI's flow — and the
  // card therefore no longer mentions it at all. Read off the live UI (Plus
  // account, 2026-10-23): the connector is created from `Plugins → Add → Add
  // custom MCP server`, and Settings carries no Developer-mode toggle
  // (`/settings/connectors` redirects to `/settings/plugins-settings`;
  // `Security and login` holds MFA, active sessions, Security history, Login
  // connections, Lockdown mode and app CSP, not a Developer-mode switch). The
  // creation dialog has NO "Scan Tools" button: `Add custom MCP server` →
  // Name/Description → Connection (Server URL | Tunnel) → Authentication (OAuth |
  // No authentication | OAuth or no auth) → risk acknowledgement → `Create as a
  // plugin`. The OAuth grant is a separate `Connect` on the installed plugin's
  // detail page. Developer mode survives only as the RESULT (a created plugin's
  // Version field reads `dev mode`), never as a step.
  //
  // #9660 second fix: the onboarding hand-off is now ChatGPT's own Skills surface
  // (`chatgpt.com/skills → Add → Upload from your computer`, which accepts a
  // `.zip`/`.skill`/`SKILL.md` up to 25 MB — verified by uploading the served
  // tortoise-onboarding SKILL.md, which installed as `tortoise onboarding` and
  // rendered its frontmatter description). Uploading installs it ONCE for every
  // chat; pasting the 66 KB document was per-chat. Paste stays as the one-line
  // alternative.
  chatgpt: [
    'Open chatgpt.com/plugins → the Add button → Add custom MCP server.',
    'Fill in the dialog: Name = Tortoise, leave Description empty (or write your own), leave Connection on Server URL, leave Authentication on OAuth, skip Icon.',
    { label: 'Server URL — paste this into the dialog', code: CHATGPT_MCP_URL, copy: CHATGPT_MCP_URL },
    'Now tick "I understand and want to continue" and click Create as a plugin.',
    'Open chatgpt.com/settings/plugins-settings → Tortoise → View details → Connect, then confirm Connect Tortoise in the dialog it opens. Sign in to Tortoise, pick the Organization you are onboarding — the page names it, or asks you to choose when your account can use more than one — then click Authorize. That Organization is the one the connector writes to.',
    'Install the Tortoise skills once — on premiselabs.co/tortoise/docs#chatgpt download the three files (how-to-use-tortoise, tortoise-decide, tortoise-file-finding), then open chatgpt.com/skills → Add → Upload from your computer and pick them together. To update one, upload that file again and choose Replace existing. Rather not install? Paste the document below into one chat instead.',
    'The tortoise_* tools follow that connection — if they do not appear, re-open chatgpt.com/settings/plugins-settings and check Tortoise shows as connected, then ask the chat which tools it can call. Write actions ask for confirmation in chat.',
  ],
})[harness]

// #1710: per-harness short instruction shown ABOVE the snippet — what to
// do with the copy (run in a terminal / paste into the config file /
// paste into the agent). NOT part of the copied content.
export const HARNESS_INTRO = {
  claude: 'Run these commands in your terminal:',
  // #2865: both Claude connector surfaces are key-less OAuth — the intro names
  // the sign-in, never a Bearer request header.
  'claude-desktop': 'Open Claude Desktop → Settings → Connectors → Add custom connector, name it "Tortoise" and enter the Server URL. No API key is needed: Claude opens Tortoise\u2019s sign-in page on the first connection — sign in, pick the Organization you are onboarding (the page names it, or asks you to choose when your account can use more than one), then click Authorize. (For local stdio servers only, advanced users can still edit ~/Library/Application Support/Claude/claude_desktop_config.json on macOS, or %APPDATA%\\Claude\\claude_desktop_config.json on Windows, from Settings → Developer in the app.)',
  // #2361 review-r1 (UX-3): Claude Web had no intro — the copy button said
  // 'Copy prompt' but nothing explained where the prompt goes.
  'claude-web': 'Start a new chat at claude.ai (or the Claude web app) and paste the prompt below into it — that conversation becomes your connected agent.',
  codex: 'Run these commands in your terminal:',
  // #2328: Desktop variant intro (no terminal).
  codexDesktop: 'Edit ~/.codex/config.toml (create it if missing) — Codex Desktop and the CLI share this file. Copy the block, paste it in, then fully quit and reopen Codex Desktop:',
  pi: 'Paste this into your Pi agent:',
  // #9660: the workflows now arrive as installed ChatGPT skills, so the paste
  // below is the FALLBACK rather than the default hand-off. (The onboarding
  // DOCUMENT is not one of them — #4365: it is read at its served URL.)
  chatgpt: 'Start a new chat at chatgpt.com — the Tortoise skills you installed above give it the workflows. (If you skipped the install, paste the prompt below instead.)',
}

export const HARNESS_NAMES = {
  claude: 'Claude Code',
  'claude-desktop': 'Claude Desktop',
  'claude-web': 'Claude Web',
  codex: 'Codex',
  cursor: 'Cursor',
  pi: 'Pi',
  // #15545 stage 3: Hermes (Nous Research) — a local, config-writing agent
  // whose seam is a native Python plugin in `~/.hermes/plugins/`.
  hermes: 'Hermes',
  // #15607: Google Antigravity — a local, config-writing agent whose tool entry
  // lives in `mcp_config.json` and whose capture seam is a pair of hooks in
  // `hooks.json` (global `~/.gemini/config/` or workspace `.agents/`).
  antigravity: 'Antigravity',
  chatgpt: 'ChatGPT',
}

// #2912: the connect step's title/label for a leaf id. 'codexDesktop' is a
// UI-only leaf (the Codex Desktop surface — #2328) that intentionally has no
// HARNESS_NAMES entry (it is not a separate install vocabulary), so the
// chooser needs one display name for it.
const HARNESS_EXTRA_NAMES = { codexDesktop: 'Codex Desktop' }

export const harnessDisplayName = (id) => HARNESS_NAMES[id] || HARNESS_EXTRA_NAMES[id] || id

// #3802: reference-only (read only by the archived rollback render) — see the
// reachability note above `HARNESS_INSTALL`.
// Harnesses with no local file system for the file-based skills or shell
// profile (Claude Desktop/Web connect from the app/cloud — MCP only).
export const HARNESS_SKILLLESS = ['claude-desktop', 'claude-web', 'chatgpt']

// #3802: reference-only (read only by the archived rollback render).
// Harnesses whose install copy embeds the skill-install step in a self-
// contained prompt (Pi) — nothing extra is appended after the copy.
export const HARNESS_SKILLS_IN_PROMPT = ['pi']

// #3615/#3661 — THE capture-consent disclosure, stated ONCE.
//
// Before #3615 this claim was hand-authored in six instalments of copy (both
// Claude snippets, Codex, Cursor, Pi, claude-web). #3615 made every in-repo
// hook fail closed on an explicit per-machine opt-in, which turned all six
// into the OLD contract inside a user-facing install snippet — the built bundle
// shipped the old default-on sentence and `TORTOISE_CAPTURE` zero times
// (#3661). Every installed snippet below interpolates this one function, so the
// sentence cannot drift from the code again. The claude-web filing paragraph is
// the one exception: it describes the MCP tool-call path, which this opt-in does
// NOT gate (the agent's own call plus the team off-switch do), so it is worded
// separately and deliberately never names the variable.
//
// The old copy conflated TWO different layers:
//   * server policy — `session_recording`, per organization, default-ON
//     (ToS-covered), an off-switch that can only REFUSE a file (409). It never
//     enables capture.
//   * host transmission authorization — `TORTOISE_CAPTURE`, per machine,
//     default-OFF. Every in-repo hook (Claude Code, Codex, Cursor) files
//     nothing until this machine opts in, and a credential never enables
//     capture (#3615, tortoise/capture_consent.py).
// Pi's in-repo extension is the deliberate exception (`optIn: false`): it reads
// no TORTOISE_CAPTURE, so installing it IS the opt-in (that decision is pinned
// by tests/test_pi_capture_hooks.py).
export const CAPTURE_OPT_IN_ENV = 'TORTOISE_CAPTURE'
export const CAPTURE_OPT_IN_LINE = `${CAPTURE_OPT_IN_ENV}=1`

export function captureInstallNote({ heading, inert, stays, optIn = true }) {
  // `inert` names the unit that stops and `stays` says where the transcript
  // remains. Both are PER SEAM, because the local-spool fact is not shared: only
  // the Claude Code seam spools without consent (session-turn.sh runs
  // `tortoise session spool` ungated). Codex and Cursor route through
  // `sessions import`, which refuses at the consent gate BEFORE it can write
  // anything, so their transcript never reaches ~/.tortoise/capture-spool/.
  if (optIn && (!inert || !stays)) {
    throw new Error('captureInstallNote: `inert` and `stays` are required when optIn is true')
  }
  const consent = optIn
    ? [`Filing is OFF until this machine opts in — \`export ${CAPTURE_OPT_IN_LINE}\``,
       '(truthy: 1/true/yes/on), and a credential alone never enables capture.',
       `Without that opt-in ${inert}.`,
       `${stays}.`]
    : ['Installing this extension IS the opt-in: unlike the Claude Code, Codex and',
       `Cursor hooks it reads no ${CAPTURE_OPT_IN_ENV} opt-in, so the shipped capture`,
       'step can never silently do nothing.']
  return `# ${heading}
# ${consent.join('\n# ')}
# Your Organization's Agent sessions toggle is default-ON (ToS-covered) and can
# only refuse a file — the server answers 409 while it is off (Data sources >
# Agent sessions). It never enables capture.`
}

// The Claude Code seam's note, defined ONCE for BOTH Claude surfaces (the
// connect-wizard snippet and the Memory-sources row) — the same sharing rule the
// Pi/Codex/Cursor constants already follow, so the two Claude surfaces cannot
// drift and one pin covers both.
export const CLAUDE_CAPTURE_NOTE = `${captureInstallNote({
  heading: 'Session capture (#1727 T1)',
  inert: 'these hooks file no session to Tortoise Cloud',
  stays: 'Transcripts stay on this machine (spooled under ~/.tortoise/capture-spool/)',
})}
# The SessionStart hook separately sends an install probe — harness + timestamp
# only, no content. It is NOT consent-gated (it is install telemetry, not a
# session), so "no session" above is exact and this line is the disclosure.`

// #3575: the Pi capture-INSTALL step — the in-repo extension that makes Pi
// sessions land in Tortoise Cloud. Shared by HARNESS_INSTALL.pi (the setup
// prompt — reference-only since #3802) and HARNESS_CAPTURE_INSTALL.pi (rendered
// ONLY by the Settings mount's collapsed manual-install disclosure, #3513 §2)
// so the two surfaces can never drift. It is the one IN-REPO capture seam with no
// consent gate (see captureInstallNote above). The agent-infra `reflect-hook` is
// the SECOND producer and lives outside this repo: it uploaded on key presence
// alone until agent-infra `7e77470e4` (2026-10-16, #803) put both recorders on
// `extensions/shared/capture-gate.ts` — an explicit `"cloud": true` in the
// operator config *and* a key, with env able to deny only. (`agent-infra#1117`
// is the old key-presence gate's tracker: fixed in code, still open there.
// `tortoise/pi-hooks/README.md` §Migration is the measured record, #3512.)
// The server can still refuse the capture
// POST with a 409 while the organization has agent sessions switched off
// (Data sources > Agent sessions). The extension fires an install-probe on
// load (harness + timestamp only, no content) and files the session when it
// ends. It has no agent-infra dependency; the INSTALL step uses the local
// `tortoise` CLI, and the record names that command rather than scripting a
// second copy of the installer's shape analysis (#14342 round 9).
export const PI_CAPTURE_INSTALL = `${captureInstallNote({
  heading: 'Session capture for Pi (#1727 T1, #3575) — install the in-repo capture extension',
  optIn: false,
})}
# The extension probes on load (harness + timestamp only, no content) and files
# each session on exit. Install it with your Tortoise checkout's CLI:
# The installer copies tortoise/pi-hooks/tortoise-capture.ts and
# tortoise/pi-hooks/tortoise-volunteer.ts into ~/.pi/agent/extensions/,
# then retires the producers that would double-capture.
# The SUPPORTED install — the product's own seam installer, which VERIFIES the
# end state and refuses (naming what it found) rather than reporting success
# while two producers stay registered. It copies the extensions, THEN retires
# the legacy entry point, THEN the second producer's — that order is the safety
# property, so no failure can leave the box with no producer at all.
# ⛔ A hand-copied duplicate of it shipped here until #14342 round 9, and it was
# REMOVED rather than patched: it renamed a reflect-hook.ts DIRECTORY to a name
# Pi still loads, edited THROUGH a symlinked .tortoise-capture.disabled into a
# foreign checkout, and unlinked the legacy producer symlink BEFORE the copies.
# The installer is the surface with the tests; a shell copy of its shape
# analysis is a second implementation that drifts silently.
tortoise install pi
# Backfill past Pi sessions with (the EXTENSION files automatically; this
# import command is a separate, consent-gated path — it needs TORTOISE_CAPTURE=1):
tortoise sessions import --harness pi --file <session.jsonl>`

// #3818: the Codex capture-INSTALL step — the in-repo SessionEnd hook that
// makes Codex sessions land in Tortoise Cloud. Shared by HARNESS_INSTALL.codex
// (the setup prompt — reference-only since #3802) and
// HARNESS_CAPTURE_INSTALL.codex (rendered ONLY by the Settings mount's collapsed
// manual-install disclosure, never inline in the shared row, #3513 §2) so the two
// surfaces can never drift. The registration is
// HOME-scoped ($CODEX_HOME/hooks.json): verified live against Codex CLI
// 0.154.0, a project-local .codex/hooks.json fires nothing. Codex runs a hook
// only once it is trusted; the CLI's SessionEnd budget is ~1 s, so the shipped
// hook detaches the capture POST and returns immediately.
export const CODEX_CAPTURE_INSTALL = `${captureInstallNote({
  heading: 'Session capture (#3818)',
  inert: 'this SessionEnd hook files no session to Tortoise Cloud',
  stays: 'The transcript stays wherever Codex wrote it',
})}
# Codex reads hook registrations from
# $CODEX_HOME/hooks.json — the CODEX_HOME override moves the whole config
# tree, default ~/.codex — and NOT from a project .codex/, so this seam is
# home-scoped. Install from your Tortoise checkout
# (github.com/daniel-ospina/tortoise):
mkdir -p "\${CODEX_HOME:-$HOME/.codex}/hooks"
cp <path-to-tortoise>/tortoise/codex-hooks/session-end.sh "\${CODEX_HOME:-$HOME/.codex}/hooks/tortoise-session-end.sh"
chmod +x "\${CODEX_HOME:-$HOME/.codex}/hooks/tortoise-session-end.sh"
# then merge a SessionEnd command hook into "\${CODEX_HOME:-$HOME/.codex}/hooks.json"
# (create the file if missing). The command MUST be the script's ABSOLUTE path
# — Codex runs the hook from the session's cwd — and the entry is Codex's
# nested matcher-group shape (the exact JSON is in the shipped hook's header).
# Codex resolves no "timeout" key; the shipped hook detaches its capture POST
# and returns immediately, which is what fits Codex's ~1 s SessionEnd budget.
# Codex runs a hook only after you trust it: the first interactive run shows a
# review prompt (Hooks menu). Non-interactive runs need
#   codex exec --dangerously-bypass-hook-trust
# Or just run: tortoise install codex`

// #3819: the Cursor capture-INSTALL step — the in-repo sessionEnd hook that
// makes LOCAL Cursor desktop-editor sessions land in Tortoise Cloud. Rendered
// ONLY by the Settings mount's collapsed manual-install disclosure — never
// inline in the shared row (#3513 §2) — and the connect-wizard step
// (HARNESS_STEPS.cursor) carries the same disclosure. The registration is
// HOME-scoped
// (`~/.cursor/hooks.json`, Cursor's own user-scoped hook source; Cursor
// has NO config-dir env var — `CURSOR_HOME` does not exist) — a
// project-local `.cursor/hooks.json` is gated on workspace trust. Cursor's
// entry is a FLAT {"command": …} script object; its validator rejects a
// nested matcher group and invalidates the whole hooks.json.
export const CURSOR_CAPTURE_INSTALL = `${captureInstallNote({
  heading: 'Session capture for Cursor (#3819)',
  inert: 'this sessionEnd hook files no session to Tortoise Cloud —\n# not even for a LOCAL desktop-editor session',
  stays: 'The transcript stays wherever Cursor wrote it',
})}
# Install from your Tortoise checkout
# (github.com/daniel-ospina/tortoise):
tortoise install cursor
# ...or by hand: copy tortoise/cursor-hooks/session-end.sh into
# "~/.cursor/hooks/" and add it under "sessionEnd" in
# "~/.cursor/hooks.json" as a FLAT script object:
#   {"command": "<abs-path>/tortoise-session-end.sh"}
# (Cursor's validator rejects a NESTED matcher-group entry and then loads
#  NO hooks at all — the entry must be flat.) The document ALSO needs a
#  numeric "version" (e.g. "version": 1): without it Cursor rejects the
#  whole hooks.json and loads no hooks. Run "tortoise hooks upgrade --harness
#  cursor" to set the version and the flat entry for you.
#
# ** IDE-ONLY — Cursor CLOUD AGENT sessions are NOT captured. **
# Cursor's docs: "Cloud agents have no editor-lifetime session boundary.
# sessionEnd is tied to the IDE session, not a cloud agent chat." The desktop
# editor is the supported capture surface for this seam; a cloud-agent chat
# has no sessionEnd to hook.`

// #15545 stage 2: the Hermes capture-INSTALL step — the native Python plugin
// that files each session from `on_session_end` / `on_session_finalize`. Shared
// by the Settings mount's collapsed manual-install disclosure and the wizard's
// capture step, so the two surfaces cannot drift (the same sharing rule the
// Pi/Codex/Cursor constants above follow).
// `optIn: false` because installing AND ENABLING the plugin IS the opt-in: it
// reads no `TORTOISE_CAPTURE`, exactly like Pi's extension and OpenClaw's
// plugin. Hermes plugins stay opt-in even once written, so the enable step is
// part of the install.
export const HERMES_CAPTURE_INSTALL = `${captureInstallNote({
  heading: 'Session capture for Hermes (#15545)',
  optIn: false,
})}
# The plugin registers pre_llm_call (recall) and on_session_end plus
# on_session_finalize (capture). Hermes documents both session hooks as
# firing at the end of a conversation and at CLI/gateway teardown; neither
# carries the conversation, so the plugin reads the turns from
# $HERMES_HOME/state.db (the same store tortoise sessions import reads).
# The seam is the plugin entry module, tortoise/hermes-plugin/__init__.py, which
# the installer copies beside plugin.yaml into
# $HERMES_HOME/plugins/tortoise-volunteer/.
# Install it with the product's own seam installer (it writes the plugin,
# merges the mcp_servers.tortoise entry and refuses a directory it cannot
# prove it wrote):
tortoise record on --harness hermes
# Hermes plugins are opt-in even once installed — enable it or it is only
# discovered, never loaded:
hermes plugins enable tortoise-volunteer
# Stop recording later without disconnecting the tools:
tortoise record off --harness hermes
# Backfill past Hermes sessions with (a separate, consent-gated path):
tortoise sessions import --harness hermes --file <state.db>`

// #15607 stage 2: the Antigravity capture-INSTALL step — the hook pair that
// files each session from `Stop` and fires an install probe from `SessionStart`.
// `optIn: true`: both scripts shell out to `tortoise sessions import`, whose
// consent gate refuses BEFORE anything is written, so the per-machine opt-in
// genuinely gates filing (the Claude/Codex/Cursor class, not Pi's).
export const ANTIGRAVITY_CAPTURE_INSTALL = `${captureInstallNote({
  heading: 'Session capture for Antigravity (#15607)',
  inert: 'the Stop hook files no session to Tortoise Cloud',
  stays: 'The transcript stays in Antigravity\'s own brain/<conversationId> store',
})}
# Antigravity reads lifecycle hooks from hooks.json — global
# ~/.gemini/config/hooks.json or workspace <project>/.agents/hooks.json — and
# passes every handler a JSON payload on stdin whose transcriptPath names the
# conversation transcript.
# The seam is a PAIR shipped in tortoise/antigravity-hooks/ and installed as
# ~/.gemini/config/hooks/:
#   Stop         -> tortoise/antigravity-hooks/session-end.sh
#                   (files the session)
#   SessionStart -> tortoise/antigravity-hooks/session-start.sh
#                   (install probe: harness + timestamp only, no content)
# Install it with the product's own seam installer (it copies both scripts to
# ~/.gemini/config/hooks/ and merges their registrations under the hook NAME
# "tortoise" — Antigravity\'s hooks.json is keyed by hook name, not by event):
tortoise record on --harness antigravity
# Stop recording later without disconnecting the tools:
tortoise record off --harness antigravity`

// ⛔ REFERENCE-ONLY COPY (#3802). `HARNESS_INSTALL` — together with
// `HARNESS_STEPS`, `HARNESS_SKILLS`, `HARNESS_PERSIST`, `HARNESS_SKILLLESS`,
// `HARNESS_SKILLS_IN_PROMPT` and `HARNESS_SKILLS_IN_STEPS` — has ZERO live
// render consumers: its only reader is the `{LEGACY_WIZARD_ARCHIVED && …}`
// render in `main.jsx`, and that flag is a hard `false` (main.jsx's own comment
// says so). It is KEPT, not dead: that block IS the A0 rollback path (#1997 W1,
// epic §8), so an edit here reaches no user *until a rollback flips the flag*.
// What a user receives TODAY comes from other surfaces:
//   * the agent PROMPT — `wizardPrompts.js` `wizardPromptText` (the dashboard
//     never shows `claude mcp add`; it hands the agent "Add Tortoise MCP at
//     <url>"), pinned against the RENDERED value in `wizardPrompts.test.js`;
//   * `HARNESS_CAPTURE_INSTALL` — the per-harness session-capture recipe. Its
//     only render site is the Settings mount's collapsed `details.manual-install`
//     disclosure in `harnessStatusCard.jsx` (the row itself lives there, not in
//     `main.jsx`) — NOT the copy a user pastes for capture any more (#3513 §2).
//     The row hands the user the local verb instead (`tortoise record on|off
//     --harness <h>`, #14907 stage 5), and the install itself runs in the agent
//     prompt (`wizardPromptText` → `ONBOARDING_INSTRUCTIONS` → the served
//     `tortoise-onboarding/SKILL.md` §5, `tortoise install <harness>`;
//     #1728 / #3754 / #3517);
//   * `website/docs.html` — the public install commands for a manual setup.
// So an edit to a SHIPPED behavior in this block must be mirrored to the
// carrier above, and the test asserting that behavior must assert the carrier
// too (#3802). `src/wizardArchived.test.js` pins the reachability itself — this
// family losing its last live read site, or gaining one, reds there.
//
// #1710: the copyable payload is EXACTLY what the user pastes into the
// harness target (terminal / config file / chat). The lead-in instructions
// ("Run this command:", "Paste this into...") live in HARNESS_INTRO /
// HARNESS_STEPS above the snippet — never in the copied text.
export const HARNESS_INSTALL = {
  claude: (key) =>
    `claude mcp add --transport http tortoise ${MCP_URL} --header "Authorization: Bearer ${key}"

${CLAUDE_CAPTURE_NOTE}
# Install from your
# Tortoise checkout (github.com/daniel-ospina/tortoise):
mkdir -p .claude/hooks
cp <path-to-tortoise>/tortoise/claude-hooks/session-start.sh .claude/hooks/session-start.sh
cp <path-to-tortoise>/tortoise/claude-hooks/session-end.sh .claude/hooks/session-end.sh
cp <path-to-tortoise>/tortoise/claude-hooks/session-turn.sh .claude/hooks/session-turn.sh
chmod +x .claude/hooks/session-start.sh .claude/hooks/session-end.sh .claude/hooks/session-turn.sh
# then merge into .claude/settings.json:
# #3754: the explicit timeout is load-bearing — Claude Code cancels a SessionEnd
# hook at its 1.5s default; the budget rises to the highest per-hook timeout (60
# is the documented ceiling). session-end.sh measured 9.26s on a real run.
# { "hooks": { "SessionStart": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-start.sh", "timeout": 60 }] }], "SessionEnd": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-end.sh", "timeout": 60 }] }], "UserPromptSubmit": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-turn.sh", "timeout": 30 }] }] } }`,
  // #2827: these constants are NOT wired to any live surface — they are only
  // reachable from the archived LEGACY_WIZARD_ARCHIVED render in main.jsx and
  // from harnesses.test.js. A remote HTTP MCP server must NOT be documented as
  // an mcpServers JSON block regardless: claude_desktop_config.json accepts
  // local stdio servers only, so a "type"/"headers" shape silently does
  // nothing (no server, no error). These connector field values are what the
  // user actually pastes into the Connectors UI.
  // #2865: key-less OAuth — deleting the Bearer line is the whole point of the
  // issue (Anthropic's "Request headers" field is beta and absent on many
  // accounts). The `key` argument is kept so every caller keeps one signature.
  'claude-desktop': () =>
    `Tortoise — Claude Desktop (OAuth, no API key)\nClaude Desktop reaches a remote MCP server through the Connectors UI:\n1. Open Claude Desktop → Settings → Connectors → Add custom connector.\n2. Name: Tortoise\n3. Server URL: ${CANONICAL_MCP_URL}\n4. Leave Request headers empty — no API key is needed. Claude opens\n   Tortoise's sign-in page on the first connection: sign in, pick the\n   Organization you're onboarding (the page names it, or asks you to choose when\n   your account can use more than one), then click Authorize.\n5. Start a new chat and paste the Tortoise workflows prompt — it gives Claude\n   the Tortoise workflows. Then say "Set up Tortoise" so the agent calls\n   tortoise_check_connection to verify, and click "I've connected it — Continue" in the\n   dashboard connect step (the click only advances — the connection itself is\n   confirmed by your agent's first successful write).`,
  'claude-web': () => {
    const base = WORKFLOWS_PROMPT
    // The session-filing paragraph is gated on HARNESS_CAPTURE_SUPPORT — the
    // single source of truth (web is currently false: disabled-with-reason).
    const filing = HARNESS_CAPTURE_SUPPORT['claude-web'] ? `\n\n${CLAUDE_WEB_FILING}` : ''
    return base + filing
  },
  codex: (key) =>
    `export TORTOISE_API_KEY=${key}\ncodex mcp add tortoise --url ${MCP_URL} --bearer-token-env-var TORTOISE_API_KEY\n\n${CODEX_CAPTURE_INSTALL}`,
  cursor: () =>
    `${JSON.stringify(CURSOR_MCP_CONFIG_ENV, null, 2)}`,
  pi: (key) =>
    `Set up Tortoise for this project:
1. Add TORTOISE_API_KEY=${key} to my shell profile (~/.zshrc or ~/.bashrc).
2. Create or merge .mcp.json in this project with:
${JSON.stringify(PI_MCP_CONFIG_ENV, null, 2)}
3. Run: curl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness pi
   (Onboarding is NOT a skill — it is not installed. Your agent follows the
   instructions at ${ONBOARDING_INSTRUCTIONS_URL}.)

${PI_CAPTURE_INSTALL}

4. Restart Pi from a NEW terminal — quit Pi fully, open a new terminal
   window, and start Pi there. A "/reload" is NOT enough: Pi reads the key
   from the environment of the shell that LAUNCHED it, so a reload (or a
   restart in the same old terminal) silently keeps the stale or empty
   value. You get a 401, or connect to a previous organization with no
   warning at all. ('/reload' re-scans configs, skills, and MCP
   registrations, and tortoise connects eagerly at startup — the config
   doesn't mark it lazy — so no separate connect step is needed.)
   Then call tortoise_check_connection — when it passes, tell me "Tortoise is
   connected". The first time you write a memory or file a decision,
   onboarding auto-completes (no separate ceremony needed).`,
  // #1701: ChatGPT — key-less OAuth harness. Copy = WORKFLOWS_PROMPT only;
  // the connector steps live in HARNESS_STEPS / HARNESS_INTRO above the
  // snippet (never in the copied text).
  chatgpt: () => WORKFLOWS_PROMPT,
  // #2120: OpenClaw — reference-only (this map is reachable only from the
  // archived LEGACY_WIZARD_ARCHIVED render; see the reachability note above).
  // The live install path is `tortoise install openclaw`, which copies the
  // whole plugin directory and enables it in openclaw.json; the manual steps
  // below are the fallback for a machine where the CLI is unavailable. There
  // is deliberately NO capture copy in HARNESS_CAPTURE_INSTALL: the plugin is
  // both halves, so no per-machine opt-in sentence applies (#3661).
  // #15545 stage 3: Hermes — reference-only, same reachability rule. The live
  // path is the agent prompt (wizardPromptText) over the shipped installer;
  // this copy exists so the A0 rollback render still has a body for the leaf
  // instead of throwing on `HARNESS_INSTALL['hermes'](key)`.
  hermes: (key) =>
    `tortoise install hermes${key ? ` --api-key ${key}` : ''}

${HERMES_CAPTURE_INSTALL}`,
  // #15607: Antigravity — reference-only, the same reachability rule as Hermes.
  // The live path is the agent prompt (`wizardPromptText` over the shipped
  // installer); this body exists so the A0 rollback render has one.
  // ⛔ A KEY IMPLIES `--scope global`. Antigravity's workspace
  // `mcp_config.json` is a PROJECT file and never carries a token, so
  // `install_mcp_entry` REFUSES `--api-key` with the default `both` scope —
  // emitting the bare `--api-key` form here would hand the user a command the
  // CLI exits 1 on (the "instructions that fail" class this map exists to
  // avoid).
  antigravity: (key) =>
    `tortoise install antigravity${key ? ` --api-key ${key} --scope global` : ''}

${ANTIGRAVITY_CAPTURE_INSTALL}`,
  openclaw: () =>
    `# OpenClaw has no shell-hook surface — the seam is a native plugin.
# Preferred: install it with the product (writes the plugin AND enables it):
tortoise install openclaw

# Manual fallback from your Tortoise checkout (github.com/daniel-ospina/tortoise):
mkdir -p ~/.openclaw/extensions/tortoise
cp <path-to-tortoise>/tortoise/openclaw-plugin/index.mjs ~/.openclaw/extensions/tortoise/index.mjs
cp <path-to-tortoise>/tortoise/openclaw-plugin/openclaw.plugin.json ~/.openclaw/extensions/tortoise/openclaw.plugin.json
cp <path-to-tortoise>/tortoise/openclaw-plugin/package.json ~/.openclaw/extensions/tortoise/package.json
# then merge into ~/.openclaw/openclaw.json:
# { "plugins": { "entries": { "tortoise": { "enabled": true } } } }
# Restart the OpenClaw gateway (or run 'openclaw plugins reload tortoise'),
# then file the captured sessions (one spool FILE per session):
#   for f in ~/.openclaw/tortoise/turns/*.jsonl; do tortoise sessions import \
#     --harness openclaw "$f"; done`,
}

// #1643: the official skill installer — served from the product site. Its
// source of truth is THIS repo (github.com/daniel-ospina/tortoise): the file
// website/apps/dashboard/public/install-tortoise-skills.sh, emitted to dist/
// by the vite build. Installs the 3 core skills into the harness's project-
// scoped skills dir (personal for Pi and Hermes, whose skills live in
// $HERMES_HOME/skills — the agent's own source of truth). Appended to each
// harness's copy.
// #9660: it is a literal (a guard reads it as one) but it must still be on
// SERVED_SKILLS_ORIGIN — pinned by harnesses.test.js, so the origin cannot
// fork into two hosts here.
export const SKILLS_INSTALL_URL =
  'https://app.premiselabs.co/install-tortoise-skills.sh'

// #4365: the shipped skill set, stated ONCE. Every surface in THIS module that
// enumerates it interpolates these — the HARNESS_SKILLS block,
// and the HARNESS_STEPS.cursor label — so the copy cannot drift from the
// installer's own `SKILLS=(...)` array (pinned by test on both sides). The
// four LIVE dashboard wizard prompts interpolate SKILLS_LIST too — from
// wizardPrompts.js, since #4880 moved them out of main.jsx so the guards can
// assert the RENDERED string instead of parsing JSX source. The rendered copy
// and the installer's array are pinned together by
// website/apps/dashboard/src/wizardPrompts.test.js and by
// tests/test_onboarding_variants.py::test_4365_served_connect_copy_names_
// three_skills_plus_the_instructions — the constant is not its own guard.
export const SKILLS_LIST =
  'how-to-use-tortoise, tortoise-decide, tortoise-file-finding'
export const SKILLS_CLAIM = `Install the Tortoise skills (${SKILLS_LIST})`

// #4365: onboarding is NOT one of the installed skills — it is a one-time
// setup FLOW delivered as INSTRUCTIONS. This is the served instruction set
// the agent follows after the connect command (also printed by `tortoise
// init` as onboarding_prompt_url); it is byte-identical to its repo source
// (tortoise/onboarding/SKILL.md) under the parity gate.
// #9660: kept as a literal for the same reason as SKILLS_INSTALL_URL above
// (a guard reads the single-quoted form); `servedSkillUrl('tortoise-onboarding')`
// yields this exact string, and harnesses.test.js pins that they agree.
export const ONBOARDING_INSTRUCTIONS_URL =
  'https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md'

// #3802: reference-only (read only by the archived rollback render).
// #1710: harnesses whose skills + persist are rendered as HARNESS_STEPS
// (with per-step Copy buttons) instead of being appended to the copy —
// the copy is a JSON file body (Cursor), and a curl/export appended to it
// would break the file paste.
export const HARNESS_SKILLS_IN_STEPS = ['cursor']

// #3802: reference-only (read only by the archived rollback render); the live
// skills-install step is in the agent prompt (`wizardPromptText`) — see the
// reachability note above `HARNESS_INSTALL`.
// #1710: bare command with a comment lead-in only (paste-safe in a
// terminal — the prose used to be plain text inside the copy, which
// errored when pasted as-is).
export const HARNESS_SKILLS = (harness) =>
  HARNESS_SKILLLESS.includes(harness) || HARNESS_SKILLS_IN_PROMPT.includes(harness) || HARNESS_SKILLS_IN_STEPS.includes(harness)
    ? ''
    : `\n\n# ${SKILLS_CLAIM}:\ncurl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness ${harness}`

// #1694: per-harness label for the Copy action (Claude Web/Pi copy a
// prompt to paste into the agent, not a setup command).
export const HARNESS_COPY_LABEL = {
  'claude-web': 'Copy prompt',
  pi: 'Copy prompt',
  codexDesktop: 'Copy instructions',
  chatgpt: 'Copy prompt',
}

// #1694: per-harness label for the post-copy Continue affordance — for
// harnesses with manual UI steps (the Claude connectors, Claude Web), copying
// ≠ setup done, so the button says what copying actually achieved.
// #2865: both Claude connector leaves are OAuth now — the user completes the
// connector + Authorize in Claude, so "I've connected it" is the honest label.
export const HARNESS_CONTINUE_LABEL = {
  'claude-desktop': "I've connected it — Continue →",
  'claude-web': "I've connected it — Continue →",
  chatgpt: "I've connected it — Continue →",
}

// #1728 Slice 3 (Task 16): the per-harness session-CAPTURE install steps
// (extracted from HARNESS_INSTALL so a reader sees only the capture step, not
// the full MCP setup). claude = in-repo hooks install; pi = extension
// copy-install.
// #3513 §2: these are NO LONGER rendered INLINE in the Memory-sources row. Only
// the SETTINGS mount renders these steps, collapsed, inside its
// `details.manual-install` disclosure (a Settings-first user has no other path
// to them); the row itself gives the user the local verb
// (`tortoise record on|off --harness <h>`, #14907 stage 5) and the agent prompt
// installs the recorder (epic #1714 decision #2).
export const HARNESS_CAPTURE_INSTALL = {
  claude: `${CLAUDE_CAPTURE_NOTE}
# Install from your Tortoise checkout:
mkdir -p .claude/hooks
cp <path-to-tortoise>/tortoise/claude-hooks/session-start.sh .claude/hooks/session-start.sh
cp <path-to-tortoise>/tortoise/claude-hooks/session-end.sh .claude/hooks/session-end.sh
cp <path-to-tortoise>/tortoise/claude-hooks/session-turn.sh .claude/hooks/session-turn.sh
cp <path-to-tortoise>/tortoise/claude-hooks/volunteer-turn.sh .claude/hooks/volunteer-turn.sh
chmod +x .claude/hooks/session-start.sh .claude/hooks/session-end.sh .claude/hooks/session-turn.sh .claude/hooks/volunteer-turn.sh
# then merge into .claude/settings.json:
# #3754: the explicit timeout is load-bearing — Claude Code cancels a SessionEnd
# hook at its 1.5s default; the budget rises to the highest per-hook timeout (60
# is the documented ceiling). session-end.sh measured 9.26s on a real run.
# { "hooks": { "SessionStart": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-start.sh", "timeout": 60 }] }], "SessionEnd": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-end.sh", "timeout": 60 }] }], "UserPromptSubmit": [{ "matcher": "", "hooks": [{ "type": "command", "command": ".claude/hooks/session-turn.sh", "timeout": 30 }, { "type": "command", "command": ".claude/hooks/volunteer-turn.sh claude", "timeout": 10 }] }] } }`,
  // #3575: the SAME constant HARNESS_INSTALL.pi installs — the in-repo
  // extension, not an agent-infra settings toggle. Shared so the Memory-
  // sources row and the setup prompt can never drift.
  pi: PI_CAPTURE_INSTALL,
  // #3818: the Codex SessionEnd capture hook — same sharing rule as Pi.
  codex: CODEX_CAPTURE_INSTALL,
  // #3819: the Cursor sessionEnd capture hook — same sharing rule.
  cursor: CURSOR_CAPTURE_INSTALL,
  // #15545 stage 2: the Hermes plugin — same sharing rule.
  hermes: HERMES_CAPTURE_INSTALL,
  // #15607: the Antigravity hook pair — same sharing rule.
  antigravity: ANTIGRAVITY_CAPTURE_INSTALL,
}

// #3661: the claude-web filing paragraph, extracted so the gated-off branch is
// pinnable. It is `''` at render while HARNESS_CAPTURE_SUPPORT['claude-web'] is
// false, so no rendered-value assertion and no snapshot can reach it.
export const CLAUDE_WEB_FILING =
  `4) Session filing — nothing is filed unless you call it, and your team's Agent sessions toggle (Data sources > Agent sessions; default ON, ToS-covered, #1927) can refuse the file with a 409 — this path has no automatic capture. At the end of a conversation, call tortoise_session_capture(conversation=<this conversation>, harness='claude-web') to file it. If the call fails (disabled, quota, or provider limits), tell me it wasn't filed and don't retry.`

// #1728 Slice 3 (Task 16/17): per-harness disabled-with-reason copy for the
// sessions rows — pinned in the plan (web = "session capture for web is in
// progress — not available yet" until the Task 13 spike verdict flips
// HARNESS_CAPTURE_SUPPORT; claude-desktop = backfill import only until an
// install path exists (codex got one in #3818, cursor in #3819)). The
// reason map covers the DISABLED harnesses only — a supported harness renders
// the capture step, never a reason. Never hidden rows — disabled with an
// honest reason.
export const HARNESS_CAPTURE_REASON = {
  'claude-desktop': 'backfill import only — no live install path yet',
  'claude-web': 'session capture for web is in progress — not available yet',
  chatgpt: "ChatGPT connects from its own cloud — session capture isn't available for it",
}

// #1728 (Task 17): receipt/probe labels for the 4-state capture status
// (shared by the wizard step-1 and the dashboard panel).
//
// #3700: two states in this table are derived from a per-harness onboarding
// key whose harness is the CALLER's DECLARATION, not a server observation:
//   * `active` reads `session_capture_receipt_<harness>` — `body.harness` on a
//     fresh session (an authenticated agent self-report), or the Session's
//     STORED harness on a re-capture when it has one (itself recorded from the
//     declaration that first stamped it); a Session with no stored harness
//     falls back to the current caller's declaration (`stored or claimed`);
//   * `waiting` reads `install_probe_<harness>` — `body.harness` on the
//     install-probe POST the installed artifact fires.
// Either way the harness is a caller declaration. No credential→harness binding
// exists (a `tt_`/`tk_` key carries no harness), so the server never OBSERVES
// which harness captured or installed; it observes that a credential reached
// it — which is why these state words claim nothing about the harness, and why
// they stay plain.
//
// `install-pending` is not in this group: it is the fall-through when NEITHER
// per-harness STATE key (`session_capture_receipt_<h>` / `install_probe_<h>`) is
// present. #5450: it must not assert NON-installation either. "not installed
// yet" claimed a fact the server never observed and cannot observe: the browser
// cannot stat the user's filesystem, so the ONLY install signals are the
// credential-bearing beacon and the capture receipt, and this state means
// neither arrived. The label states what was observed (nothing), never a
// conclusion drawn from its absence.
//
// ⛔ #14907 stage 4 (owner ruling) — THE WORDS ARE NOW PLAIN, AND THE
// ATTRIBUTION IS GONE. The owner's complaint about this screen was the jargon
// itself: "the harness shouldn't have random text like 'not observed' (no idea
// wtf that means)". So `install-pending` and `waiting` both read
// `No sessions yet` (both are the same fact to a user — nothing has been filed
// from this harness yet), and `active` reads `Recording`. The
// `harness reported by your agent` fragment that used to sit beside the name is
// DELETED with its derivation (`harnessAttributionForHarness`) and its two test
// files, not disabled: each row now carries one real ACTION
// (`tortoise record on|off --harness <h>`), and an action that names the machine
// it acts on supersedes a caveat that only disclaimed an attribution.
export const HARNESS_CAPTURE_STATUS_LABEL = {
  off: 'Off',
  'install-pending': 'No sessions yet',
  waiting: 'No sessions yet',
  active: 'Recording',
}

// #16076: per-harness install-scope badge labels rendered beside `.capture-state`
// (never inside it — the plain state words above stay untouched per #14907).
export const HARNESS_CAPTURE_SCOPE_LABEL = Object.freeze({
  global: 'installed: global',
  'repo-only': 'installed: repo-only',
  both: 'installed: both',
})

export function formatCaptureScopeLabel(scope) {
  if (!scope || !scope.kind) return null
  const base = HARNESS_CAPTURE_SCOPE_LABEL[scope.kind]
  if (!base) return null
  const count = Number.isFinite(scope.workspaceCount) ? scope.workspaceCount : 0
  if (scope.kind === 'repo-only' && count > 1) {
    return `${base} (${count} repos)`
  }
  if (scope.kind === 'both' && count > 1) {
    return `${base} (global + ${count} repos)`
  }
  return base
}

// #3700: the per-harness FAILURE sub-line's wording — the sibling of the labels
// above, kept in this module (the
// derivation reads state and guards the null case; it authors no copy). No
// attribution here: this sentence renders inside a `role="alert"` live region,
// where an assertive announcement must carry only the failure the user has to
// act on, and where a trailing caveat would collide with server detail that
// itself ends in a parenthesis or a full stop.
//
// The sentence deliberately names no HARNESS either, even though an assertive
// announcement then reaches the screen reader without the row it belongs to:
// the harness is the caller's own declaration, so naming it here would restate
// a declared label in a region that cannot carry that qualification. The alert
// is a child of the row, so its harness is the row's, named in the head.
export const HARNESS_CAPTURE_LAST_ATTEMPT = (detail) =>
  `Last attempt — ${detail}`

// #3802: reference-only (read only by the archived rollback render).
// #1710: bare command with a comment lead-in — paste-safe in a terminal.
export const HARNESS_PERSIST = (key) =>
  `# Persist the key for future sessions — add this line to your shell profile (~/.zshrc, ~/.bashrc, or equivalent):\nexport TORTOISE_API_KEY=${key}`

export const HARNESS_ORDER = ['claude', 'claude-desktop', 'claude-web', 'codex', 'cursor', 'pi', 'hermes', 'antigravity', 'chatgpt']

// ── #2912: the wizard's TWO-LEVEL harness chooser ─────────────────────────
// The connect step used to render 6 flat tabs (Claude Code / Claude Desktop /
// Claude Web / Codex / Cursor / Pi), so one product filled half the row while
// Codex hid its CLI/Desktop split behind an in-body toggle (#2328). Codex had
// the better shape; this lifts it to every multi-surface harness:
//
//   level 1 — the HARNESS (the product you use):
//             Claude | Codex | Cursor | Pi | Hermes | Antigravity | ChatGPT
//             (⛔ hand-written on purpose to stay readable, so it drifts: the
//             authoritative list is HARNESS_FAMILY_IDS — #15545 added Hermes
//             and #15607 Antigravity, and this line had not moved for either.)
//   level 2 — the SURFACE you connect (only when there is a real choice):
//             Claude → Code, Desktop, Web;  Codex → CLI, Desktop
//
// `surface.id` is the existing HARNESS_ORDER/`wizardHarness` LEAF id, so the
// per-harness payloads (wizardPromptText, HARNESS_NAMES, capture support) stay
// keyed exactly as before — this is a UI grouping, not a vocabulary change
// (DE2E-5's 9-harness contract is untouched). CODEX_DESKTOP_COMMAND is a bare
// function, not a per-harness map: it serves the one manual leaf (#3430).
// ChatGPT was excluded here (#2698) on the grounds that its connector path was
// not reachable from the chooser and the public docs page was its only carrier.
// #9660 OWNER RULING (2026-10-23) — REVERSES that exclusion: ChatGPT Web is a
// supported onboarding journey in its own right (signup → org → pick harness →
// connect → install skills → first job). The old justification was that the
// public docs page was its only carrier (#4836); the owner directed that the
// flow must NOT dead-end cloud users in a docs page, so `chatgpt` joins the
// chooser as a single-choice family (family id == leaf id, like Cursor/Pi) and
// the docs row stays the reference copy for the same steps.
// #2865: Claude's Desktop/Web surfaces ARE key-less OAuth (HARNESS_OAUTH) and
// stay here, so every role can reach them — including members.
export const HARNESS_FAMILIES = Object.freeze([
  Object.freeze({
    id: 'claude',
    name: 'Claude',
    surfaces: Object.freeze([
      Object.freeze({ id: 'claude', name: 'Claude Code', hint: 'Terminal' }),
      Object.freeze({ id: 'claude-desktop', name: 'Claude Desktop', hint: 'Desktop app' }),
      Object.freeze({ id: 'claude-web', name: 'Claude Web', hint: 'claude.ai' }),
    ]),
  }),
  Object.freeze({
    id: 'codex',
    name: 'Codex',
    surfaces: Object.freeze([
      Object.freeze({ id: 'codex', name: 'Codex CLI', hint: 'Terminal' }),
      Object.freeze({ id: 'codexDesktop', name: 'Codex Desktop', hint: 'No terminal needed' }),
    ]),
  }),
  Object.freeze({ id: 'cursor', name: 'Cursor', surfaces: Object.freeze([]) }),
  Object.freeze({ id: 'pi', name: 'Pi', surfaces: Object.freeze([]) }),
  // #15545 stage 3: Hermes is a single-surface harness (one CLI/gateway agent
  // with one plugin path) — the same shape as Cursor/Pi, so the family id IS
  // the leaf id and no surface level is rendered for it.
  Object.freeze({ id: 'hermes', name: 'Hermes', surfaces: Object.freeze([]) }),
  // #15607: Antigravity is single-surface too — one agent (App / CLI / IDE share
  // one customization tree and one `hooks.json`), so the family id IS the leaf
  // id and no surface level is rendered for it, exactly as for Cursor/Pi/Hermes.
  Object.freeze({ id: 'antigravity', name: 'Antigravity', surfaces: Object.freeze([]) }),
  // #9660 owner ruling: ChatGPT is a first-class journey (single-choice family).
  Object.freeze({ id: 'chatgpt', name: 'ChatGPT', surfaces: Object.freeze([]) }),
])

// The leaf id a surface click selects: single-surface families ARE their
// surface (Cursor stays 'cursor'), multi-surface families keep the surface's
// own id. Keeps HARNESS_FAMILIES.surfaces[].id == a HARNESS_ORDER leaf.
export const HARNESS_FAMILY_IDS = HARNESS_FAMILIES.map((f) => f.id)

// Resolve which top-level family a leaf id belongs to (the chooser's selected
// family when the user is on a Claude Desktop / Codex Desktop surface).
export function harnessFamilyOf(leaf) {
  for (const family of HARNESS_FAMILIES) {
    if (family.id === leaf) return family
    if (family.surfaces.some((s) => s.id === leaf)) return family
  }
  return null
}

// #15970: which family stays "open" (highlighted / revealing its surface sub-pills)
// when a top-level family pill is clicked on the Step 3 Connect checklist.
// - A multi-surface family (Claude / Codex) always opens its surfaces.
// - Ticking a single-surface family (Pi / Cursor / ...) ON focuses it.
// - Unticking a single-surface family OFF never claims `wizardFamilyOpen`: if
//   another family was already open (e.g. Claude), keep it open so its surface
//   sub-pills do not collapse; if this family was open, clear to `null` so
//   `activeFamily` falls back to the remaining primary ticked harness (or none).
export function nextWizardFamilyOpen(prevOpen, family, wasPicked) {
  if (!family) return null
  if (Array.isArray(family.surfaces) && family.surfaces.length > 0) {
    return family.id
  }
  if (wasPicked) {
    return prevOpen === family.id ? null : prevOpen
  }
  return family.id
}

// The surface a family switch should land on: stay on the surface the user
// already picked when it belongs to the new family (re-clicking a family is
// non-destructive), else the family's preferred default — the terminal/CLI
// surface first (self-install, no manual connector steps).
// #3802 note: this is exported VOCABULARY with no live reader in the render
// modules since #14907's progressive reveal replaced the family-switch landing
// (the wizard reveals a clicked family's surfaces without selecting one), so
// `harnesses.test.js` is its only caller. It is kept because a family switch
// still has to answer this question if the reveal ever selects again.
export function preferredSurface(family, current) {
  if (!family) return current
  if (family.surfaces.some((s) => s.id === current)) return current
  if (family.surfaces.length > 0) return family.surfaces[0].id
  return family.id
}

// ── #2936: the copy-attribution vocabulary bridge ──────────────────────────
// The wizard's copy-attribution beacon (PATCH /v1/onboarding/state with
// {harness, section}) may only name a harness the SERVER's analytics
// vocabulary accepts; the handler drops anything else (and, since #3821,
// reports it to the unregistered-value sink — so a beacon the server refused
// stops looking like a beacon that never fired). The wizard's own vocabulary
// has grown past that set in two directions:
//
//   * `codexDesktop` (#2912) is a SURFACE leaf of the `codex` HARNESS, and its
//     copy hands the user the `--harness codex` install — so its copy is
//     attributed to `codex`. It DOES file sessions: Codex Desktop shares
//     `$CODEX_HOME` with the CLI, so the `SessionEnd` recorder that
//     `tortoise install codex` merges into `$CODEX_HOME/hooks.json` fires for
//     Desktop threads too (Codex's own hooks reference documents
//     `$CODEX_HOME/hooks.json` as the user hook source and fires `SessionEnd`
//     on thread archival / clean app-server shutdown). ⛔ This bullet used to
//     say the opposite — that codexDesktop "files no session" — which
//     contradicted `HARNESS_RECORDER`'s own `codexDesktop: 'codex'` entry
//     ninety lines below (#14918 review cycle 11); the falsifiable fact is the
//     HOOK SOURCE, and it is shared. What is NOT done, and must not be, is
//     WIDENING the server Literal: the RECORDED decision on #1701
//     (docs/scoping/2026-09-10-1701-remaining-slice-scoping.md, "Do NOT 'fix'
//     the missing beacon by widening a Literal") keeps the capture and
//     copy-attribution value sets ONE set, and the session Literal mints a
//     per-harness receipt key per member — a new member would mint a SECOND
//     receipt key for sessions that already file under `codex`. The mapping,
//     never a new member, is how a second surface joins a family.
//   * `chatgpt` is key-less OAuth with no local skills and no capture lane, and
//     `tests/test_onboarding_analytics_patch.py` pins that the server stays
//     inert for it. #2698/#2912 keep it out of the live chooser, but the
//     ARCHIVED #1643 render still maps the full HARNESS_ORDER, so the bridge
//     must answer for it too.
//
// A `null` entry means "no attributable value — emit NOTHING", never "send it
// and let the server drop it". A leaf with NO entry is taken as itself, which
// is what the server's identity-valued harnesses need; the invariant this
// rests on — every leaf the chooser can select resolves into the server
// vocabulary — is enforced by
// `tests/test_onboarding_endpoints.py::test_cross_surface_harness_vocab_contract`
// (the JS side declares the exceptions; the server side owns the vocabulary,
// so the set is not restated here where it could drift).
// #9660 owner ruling made `chatgpt` a LIVE chooser leaf, but its alias stays
// `null`: its copy beacons remain INERT because widening the value set means
// adding a member to the server's session vocabulary, and #1701 recorded that
// ChatGPT never files a session (`supports_capture=false`) so the vocabulary
// must not carry a value nothing can send. The two are separable — the leaf is
// reachable, the beacon emits nothing — and `analyticsHarnessOf`'s null rule is
// what the cross-surface contract pins as the ONE deliberate exclusion.
// Widening it would be a REOPEN of #1701, not a refactor.
// NOTE: keep this docstring OUTSIDE the literal — tests/test_onboarding_endpoints
// parses the object body by splitting on commas, so prose in here would be read
// as alias entries.
export const HARNESS_ANALYTICS_ALIASES = Object.freeze({
  codexDesktop: 'codex',
  chatgpt: null,
})

// The value the copy-attribution beacon emits for a wizard leaf, or null when
// the leaf must not be attributed at all. The ONE place this mapping lives —
// the live connect step's cards and the archived render's `wizardCopy` both
// resolve through it (main.jsx `wizardBeacon`).
export function analyticsHarnessOf(leaf) {
  if (leaf == null) return null
  return Object.prototype.hasOwnProperty.call(HARNESS_ANALYTICS_ALIASES, leaf)
    ? HARNESS_ANALYTICS_ALIASES[leaf]
    : leaf
}

// ── #1998 (W2) / #3430: the ONE rendered connect block (epic #1976 I-3) ────
// #3430 DELETED the per-harness "universal setup command" that used to live
// here: one paste-able block per harness, of which only Codex Desktop was ever
// rendered. The rest reached no user while DE2E-5 asserted their exact strings,
// so the suite could keep passing on copy the product had stopped serving.
// Do NOT re-add a block without rendering it in main.jsx first.
//
// The live connect copy is `wizardPromptText` (agent-driven harnesses: the human
// hands the agent the prompt and the AGENT does the mechanics — which `mcp add`
// subcommand, which config file, #3232) plus the Claude connector JSX in
// main.jsx (#2865). HARNESS_NAMES/HARNESS_ORDER remain the single 9-harness
// vocabulary (#15545 added hermes, #15607 antigravity); the harness table in the SERVED onboarding instructions (#4365:
// an instruction document, not an installed skill) is the agent-side
// self-adjudication source.
//
// chatgpt is key-less/OAuth (HARNESS_OAUTH) and is a live dashboard surface
// since the #9660 owner ruling (2026-10-23), which reversed the #2698/#2912
// exclusion: the connect step renders the same verified connector recipe the
// public setup docs page carries (website/docs.html#chatgpt), then the three
// `.skill` installs (#4365: onboarding is read, not installed), then the
// paste-able first job.
//
// Contract (DE2E-5), and where each clause is now pinned:
//   • every harness reaching a connected state verifiable through an ADVERTISED
//     tool — pinned on the RENDERED step-2 prompt for all NINE harnesses
//     (harnesses.test.js). Every harness now calls
//     `tortoise_graph_overview(section="health")` and
//     `tortoise_create_entity(type="point", ...)` (wizardPrompts.js
//     ADVERTISED_VERIFY_FILE_STEP_TEXT / WIZARD_STEP2_TEXT). The workflows prompt is
//     asserted too, but it embeds
//     that same step-2 text, so it is a restatement, not second coverage;
//   • the key never lands in a project-scoped/committable config (env-var
//     indirection) — pinned on the rendered prompt, never on a literal (the
//     test key is itself `tt_`-prefixed, so "contains tt_" proves nothing).
// These exports are ADDITIVE — the legacy HARNESS_* exports stay (the ARCHIVED
// #1643 wizard render + Memory-sources capture rows depend on them; A0 rollback
// path).
export const HARNESS_SELF_INSTALL = ['claude', 'codex', 'cursor', 'pi', 'hermes', 'antigravity']

// #14907 BLOCK 4's visibility gate — the REAL recorder map the spec names
// ("Block 4's visibility is driven by the real recorder map, so OpenClaw later
// is one line"). Keyed by the wizard LEAF the chooser can select; the value is
// the harness whose recorder that leaf's install puts on the machine. An absent
// key means no recorder, so the block must not render.
//
// It is NOT `HARNESS_SELF_INSTALL`, and the two differ on exactly one leaf:
// `codexDesktop` is excluded there (the agent does not install that surface for
// you — the human pastes the TOML), yet it is the leaf whose recorder EXISTS.
// Codex Desktop shares `$CODEX_HOME`, its hooks and its session store with the
// CLI, so `tortoise install codex`'s SessionEnd recorder files Desktop sessions
// too — which is also why the copy-attribution alias below maps it to `codex`.
// Gating the switch on the self-install list therefore left the one leaf that
// installs a recorder with NO recording control anywhere in onboarding (the
// pre-#14907 data-sources panel was the only one it had).
//
// Every value must be a capture seam (`HARNESS_CAPTURE_SEAM`) — pinned in
// harnesses.test.js, so a leaf cannot claim a recorder nothing files.
// `openclaw` is deliberately absent: it is not a chooser leaf yet (the spec's
// "one line" is this entry, added when it joins the chooser).
export const HARNESS_RECORDER = Object.freeze({
  claude: 'claude',
  codex: 'codex',
  codexDesktop: 'codex',
  cursor: 'cursor',
  pi: 'pi',
  // #15545 stage 2: the Hermes plugin's `on_session_end` / `on_session_finalize`
  // file the session with `harness=hermes`, so the leaf's install puts a real
  // recorder on the machine and block 4's switch is honest.
  hermes: 'hermes',
  // #15607: Antigravity's `Stop` hook files the session with
  // `harness=antigravity`, so this leaf's install puts a real recorder on the
  // machine and block 4's switch is honest.
  antigravity: 'antigravity',
})

export const HARNESS_TEACH_HUMAN = ['claude-desktop', 'claude-web', 'chatgpt']

// OAuth-only harnesses — no API key, no tt_ token: the wizard connect step
// renders these key-less (no key-mint, no key row). #1701 added chatgpt;
// #2865 added the two Claude connector leaves, whose Bearer recipe was
// unreachable on accounts without Anthropic's beta "Request headers" field.
// This is a VOCABULARY export, not a render gate — the live connect step
// branches on it directly (main.jsx), so a change here must be mirrored there.
// ⛔ A leaf whose hosted MCP is OAuth but whose LOCAL install still needs a key
// does NOT belong here — see HARNESS_OAUTH_FIRST below (#16016).
export const HARNESS_OAUTH = ['claude-desktop', 'claude-web', 'chatgpt']

// ── #16016 (owner decisions 2026-12-13 & 2026-12-18): OAuth-FIRST hosted MCP ─
//
// These leaves connect their hosted MCP server over OAuth 2.1 (and install the
// three Tortoise skills keyless per Decision 1A), so the CONNECT STEP needs no
// API key. Each entry names the OPTIONAL LOCAL capture lane that still needs a
// key, so the wizard offers that lane separately behind a toggle and asks for a
// key (and shows capture status / warnings) only when the user turns it on.
//
// ⛔ This is deliberately NOT a second `HARNESS_OAUTH`. `HARNESS_OAUTH` means
// "cloud connector — no local capture lane anywhere"; OAuth-FIRST leaves have
// an optional local capture lane (CLI + hooks + API key).
export const HARNESS_OAUTH_FIRST_LOCAL_LANE = Object.freeze({
  antigravity: 'capture',
  codex: 'capture',
  codexDesktop: 'capture',
  claude: 'capture',
  cursor: 'capture',
  hermes: 'capture',
})

export const HARNESS_OAUTH_FIRST = Object.freeze(Object.keys(HARNESS_OAUTH_FIRST_LOCAL_LANE))

// The ONE question the connect step asks about a credential: does this leaf's
// MCP connection need a key? A leaf with an optional local lane answers NO for
// the hosted path — that lane asks its own question, in its own block.
export const harnessMcpKeyless = (leaf) => (
  HARNESS_OAUTH.includes(leaf) || HARNESS_OAUTH_FIRST.includes(leaf)
)

// The key block's owner: the first ticked leaf whose MCP connection needs a key.
// `null` means this page asks for none, which is the point of the OAuth leaves.
// Pure, so the new/returning/mixed cases are testable without rendering React.
export function connectKeyBlockLeaf(leaves) {
  return leaves.find((leaf) => !harnessMcpKeyless(leaf)) || null
}

// Whether EVERY ticked leaf connects its MCP server without a key. The lede and
// the advance label both read this one answer, so a mixed selection cannot say
// "no key is needed" above a group that opens with "Get your API key".
export function allMcpKeyless(leaves) {
  return leaves.length > 0 && leaves.every((leaf) => harnessMcpKeyless(leaf))
}

// Only show diagnostics for an installation that can produce recorder evidence.
export function canObserveHarness(leaf, localLaneOn, recorder = HARNESS_RECORDER) {
  return Boolean(recorder[leaf] && (!HARNESS_OAUTH_FIRST_LOCAL_LANE[leaf] || localLaneOn(leaf)))
}

// Block 4's owner: the first ticked leaf whose install writes a recorder. An
// OAuth-FIRST leaf only does that once its local lane is selected, so the lane is
// a parameter rather than an assumption; a later recorder leaf still wins when
// the lane is off (the alternative deleted the switch for a mixed page).
export function recordingBlockLeaf(leaves, localLaneOn = () => false, recorder = HARNESS_RECORDER) {
  return leaves.find(leaf => canObserveHarness(leaf, localLaneOn, recorder)) || null
}

// Install reports describe a whole team. Only a choice made in the current
// wizard for this team can enable local setup, including in a personal workspace.
export function localLaneSelected(choice, leaf, currentOrgId) {
  return Boolean(HARNESS_OAUTH_FIRST_LOCAL_LANE[leaf] && choice && choice.orgId === currentOrgId)
}

// When no ticked leaf needs a key (`keyOwner === null`), the page's single key
// affordance belongs to the FIRST ticked OAuth-FIRST leaf whose optional local
// lane is ON. Deriving one owner (not a per-group boolean) keeps `#wizard-paste-row`
// unique under multi-select: with two OAuth-first lanes enabled, a per-group
// answer rendered the affordance twice (#15764 invariant).
export function localLaneKeyOwner(leaves, localLaneOn = () => false) {
  return leaves.find(leaf => HARNESS_OAUTH_FIRST_LOCAL_LANE[leaf] && localLaneOn(leaf)) || null
}

// Does THIS group render the page's single key affordance? A keyed leaf owns it,
// and when NO ticked leaf needs a key (`keyOwner === null`) exactly ONE OAuth-FIRST
// lane-on leaf owns it — the page then has no other affordance, so there is nothing
// to duplicate. Without that second arm the optional lane's ONLY key path was
// unreachable for the Antigravity-only selection: the gate read
// `leaf === keyBlockLeaf` against `null` and rendered a sentence naming no leaf
// (found independently by three PROVE reviewers, #16016).
export function groupOwnsKeyAffordance(leaf, keyOwner, localLaneOwner = null) {
  if (keyOwner !== null && keyOwner !== undefined) return leaf === keyOwner
  if (localLaneOwner === null || localLaneOwner === undefined) return false
  return leaf === localLaneOwner
}

// The ONE config-writing leaf still rendered as a single paste-able block.
// Codex Desktop has no terminal (#2827) and no agent-facing verify to order
// against a restart, so the human pastes a config.toml block themselves.
//
// Every other harness is agent-driven: the dashboard hands the human a prompt
// for their agent (`wizardPromptText`) and the AGENT works out the mechanics,
// so the per-harness "universal command" copy that used to live here reached no
// user while `DE2E-5` asserted against it (#3430). It is DELETED, not parked:
// a constant nobody renders is a claim the suite can keep passing while the
// product says something else. The install facts it asserted are now pinned on
// the surfaces that DO render (see harnesses.test.js).
export const CODEX_DESKTOP_COMMAND = (key) =>
    `# Tortoise — Codex Desktop (no terminal needed)
# Codex Desktop shares ~/.codex/config.toml with the CLI. Add this block to
# that file (create it if missing — never put the key in a committed file):

[mcp_servers.tortoise]
url = "${MCP_URL}"
bearer_token_env_var = "TORTOISE_API_KEY"

# TORTOISE_API_KEY must exist in Codex Desktop's environment — GUI apps do
# not read your shell profile. Pick ONE:
#   macOS:    launchctl setenv TORTOISE_API_KEY ${key}   (then fully quit +
#             reopen Codex Desktop; lasts until logout)
#   Windows:  setx TORTOISE_API_KEY ${key}   (sets your user environment;
#             relaunch Codex Desktop)
# No shell available at all? Then don't use the env var — REPLACE the
# bearer_token_env_var line above with a literal header (private file —
# chmod 600, never commit it). Keep ONE key line, never both:
#   http_headers = { Authorization = "Bearer ${key}" }
# (Settings → Integrations → MCP servers can also add Tortoise, but stores
# the token literally — the env-var form above is preferred.)

# Skills: Codex loads skills from .agents/skills in the project folder you
# have open (not .codex/skills). Run this once from any terminal (or ask
# your agent to run it inside the project):
#   curl -fsSL ${SKILLS_INSTALL_URL} | bash -s -- --harness codex
# Restart Codex Desktop (or start a new session) after the skills install so
# the new skills appear.
# Onboarding is NOT a skill (it is not installed) — your agent follows the
# instructions at ${ONBOARDING_INSTRUCTIONS_URL} after you say "Set up Tortoise".

# Then say "Set up Tortoise" in Codex Desktop — it verifies with
# tortoise_graph_overview(section="health") and reports the checkpoint. First-time MCP calls may prompt
# for approval — tortoise_graph_overview and the read-only tools are safe to allow.`
