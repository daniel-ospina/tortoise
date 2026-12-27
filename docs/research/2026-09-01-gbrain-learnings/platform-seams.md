---
title: "Research — Platform Seams Matrix for the Volunteering-Memory Reflex (#2080)"
type: product
issue: "#2080"
date: 2026-09-01
created: 2026-09-01
domain: product
doc_status: draft
subjects.team: epistemic-team
aboutSubjects: tortoise-memory, tortoise-volunteering-reflex
aboutObjects: tortoise-mcp, tortoise-why-recall
---

# Platform Seams Matrix — per-turn volunteering-memory injection

Epic #2080 end-state delivery (issues #2119–#2126). For the
**Claude-hooks-compatible family** each seam is a thin registration over the
ONE shared per-turn reflex:

```text
UserPromptSubmit hook  →  volunteer-turn.sh <harness>  →  `tortoise volunteer`
                                                          (hosted POST /v1/context
                                                           or local SDK volunteer_context
                                                           — one pipeline, tortoise/volunteer.py)
```

**That model does NOT cover every harness.** Pi (#2119) and OpenClaw (#2120)
have no shell-hook surface: their seam is an in-process plugin/extension, so
`tortoise install <harness>` writes a package and the "thin registration"
framing does not apply to them. Each row below states its own mechanism; do
not infer one from this diagram.

⚠️ The Pi row said the OPPOSITE until 2026-11-08 — that Pi's extension API had
no per-turn prompt hook, so injection was "not reachable". It was false, and it
is why the seam went unbuilt for two months (the owner ruling of 2026-09-14 is
in `#2119`). Re-measured evidence, both primary: the installed pi-coding-agent's
`docs/extensions.md` (*"Fired after user submits prompt, before agent loop. Can
inject a message and/or modify the system prompt"*, and *"A returned `message`
is added to either kind of run"*), and its exported type
`dist/core/extensions/types.d.ts::BeforeAgentStartEvent` /
`BeforeAgentStartEventResult`. See the correction log below.

⚠️ **Continuity is not optional on this row either.** `#2119`'s first cut passed
only `--session-id` and its comment claimed the reflex suppresses a re-mentioned
pointer "when it is given the session id" — the SAME false premise the `#2120`
correction below records for Hermes. `session_id` is carried and never
consulted; the suppression set is `pointer_ids_in_text(prior_context)`. The
shipped seam now writes the `{window, session_id, prior_context}` contract dict
to the CLI's stdin and sends `prior_context` in the hosted body, holding one
turn of continuity per session (`createContinuity`, the same depth as
`tortoise/openclaw-plugin/index.mjs`). Pinned by
`tortoise/pi-hooks/tortoise-volunteer.test.ts` → `CONTINUITY: turn 2 hands the
reflex turn 1's block as prior_context` and its hosted twin.

For a harness whose per-turn surface is a native PLUGIN rather than a shell
command (Hermes, #2121), the callback invokes the same `tortoise volunteer`
CLI directly — the arrow on the left is the only part that differs.

Install (agent-first onboarding, #2123/#2124 mandate): `tortoise install
<harness>` for codex / claude / cline / devin / cursor / hermes / pi / openclaw /
gemini / opencode / antigravity. Everything else in this matrix is the documented
manual registration.

One shape note for reading the table: `codex`, `claude` and `devin` are all
Claude-hooks-shaped **JSON** seams, but Devin's file is the only one with **no
`"hooks"` wrapper key** — `.devin/hooks.v1.json` *is* the hooks object
(`{"UserPromptSubmit": [{"hooks": [{"type": "command", "command": …}]}]}`),
while `.codex/hooks.json` and `.claude/settings.json` nest theirs under
`"hooks"`. Devin also reads `.claude/settings.json` hooks when
`read_config_from.claude` is on (the default), which is why `install devin`
warns when a claude registration would make the reflex fire twice per turn.

## Contracts (verified against harness primary docs)

| # | Harness | Hook event | Registration target | Output contract | Wave-1 status |
|---|---------|-----------|--------------------|-----------------|---------------|
| #2126 | Claude Code / Desktop | `UserPromptSubmit` | `.claude/settings.json` `hooks` | `hookSpecificOutput.additionalContext` | shipped (`install claude`); MCP priming in `mcp_server.py` |
| #2123 | Codex | `UserPromptSubmit` | `<repo>/.codex/hooks.json` (also `~/.codex/hooks.json`) | `hookSpecificOutput.additionalContext` (stdin JSON has `prompt`) | shipped (`install codex`) |
| #2124* | Cline | `UserPromptSubmit` | `<dir>/.clinerules/hooks/UserPromptSubmit` (project — the ONE dir every Cline surface reads) or `~/Documents/Cline/Hooks` (global, extension); enable Hooks in settings | `{"cancel": false, "contextModification": "<text>"}` — **flat string**; stdin is NESTED: `{"userPromptSubmit": {"prompt": …}}` | **shipped two-way (`install cline` + `sessions import --harness cline`)**: RE-VERIFIED 2026-11-08 against Cline's SOURCE (`hooks.proto` `string context_modification = 1`, `hook-factory.ts:74-84`, `disk.ts` `hooksDir: ".clinerules/hooks"`); `parse_cline` ingests `api_conversation_history.json` (2026-12-26) |
| #2124* | Devin | `UserPromptSubmit` + `Stop` | `.devin/hooks.v1.json` (also `~/.config/devin/config.json` `hooks`) | `hookSpecificOutput.additionalContext` on `UserPromptSubmit`; silent exit-0 JSONL spool on `UserPromptSubmit` + `Stop` (`~/.tortoise/devin-turns/`) | **shipped two-way (`install devin` + `sessions import --harness devin`)** — primary docs re-fetched 2026-10-11 & 2026-12-26; file IS the hooks object (no `"hooks"` wrapper); `UserPromptSubmit` (`prompt`) + `Stop` (`last_assistant_message`) spool to per-session JSONL parsed by `parse_devin` |
| #2119 | Pi (pi-coding-agent) | **`before_agent_start`** — "Fired after user submits prompt, before agent loop. Can inject a message and/or modify the system prompt"; `messageType: "user"` carries `prompt`, a `pi.sendMessage(..., {triggerTurn:true})` run arrives as `"custom"` with no prompt | `~/.pi/agent/extensions/tortoise-volunteer.ts` (TS extension, written by `tortoise install pi` beside the capture extension; Pi loads every top-level file there as an INDEPENDENT extension) | `BeforeAgentStartEventResult.message` — `{customType, content, display}`; `display: false` = silent injection, `true` = rendered with the reflex's `surfaced` disclosure marker. Never `systemPrompt` (that REPLACES the run's prompt) | **shipped** — `tortoise install pi` writes both artifacts; the read seam is graded end to end by `tests/test_pi_volunteer_seam.py` (installed extension → real reflex → seeded graph) and its own `node --test` suite |
| #2122 / #8109 | Cursor | `sessionStart` → `additional_context` + `postToolUse` → `additional_context` (throttled/capped per session); per-turn `beforeSubmitPrompt` is observe/block ONLY | `~/.cursor/hooks.json` (flat script entries, absolute command; project `.cursor/hooks.json` is workspace-trust-gated) | `{"additional_context": …}` (snake_case) on `sessionStart` and `postToolUse` (emitted contract only; delivery remains Cursor-side) | **shipped** — `tortoise install cursor` registers `sessionStart` (cold-context digest), `postToolUse` (throttled/capped mid-loop injection, #8109, v14), and `sessionEnd` (capture); per-turn `beforeSubmitPrompt` push stays Cursor-blocked (watch item). **A hosted cloud agent runs none** (user-level file not loaded, `sessionStart` excluded) — Self-Hosted Machines workers fire events from project/enterprise hooks; re-measured 2026-11-10 & 2026-12-26 |
| #2120 | OpenClaw | **native plugin** — per-turn hook `before_prompt_build` → `{prependContext}` (in-process; OpenClaw has NO shell-hook surface) | `~/.openclaw/extensions/tortoise/` (plugin dir; `openclaw.plugin.json` + entry `index.mjs`) → `before_prompt_build`; capture via the `llm_output` hook → `$OPENCLAW_STATE_DIR/tortoise/turns/<session>.jsonl` (one file per session) → `tortoise sessions import --harness openclaw <file>` | `PluginHookBeforePromptBuildResult.prependContext` | **shipped** — `tortoise install openclaw` writes the plugin + `plugins.entries.tortoise.enabled`; injection graded by `tortoise/openclaw-plugin/index.test.mjs`, install by `tests/test_openclaw_seam.py`. Continuity: the plugin hands the reflex `prior_context` = the block it injected last turn (local: `tortoise volunteer`'s JSON contract; hosted: the documented `/v1/context` body), so the reflex's own re-mention suppression runs — see the 2026-10-13 correction below |
| #2121 | Hermes | `pre_llm_call` (directory plugin: `register(ctx)` + `ctx.register_hook`) | `<dir>/.hermes/plugins/tortoise-volunteer/` (`plugin.yaml` + `__init__.py`, written by `tortoise install hermes`) | the callback RETURNS `{"context": "<block>"}`, injected into the current turn's user message | written by `install hermes`, but **INERT until two opt-ins** (`HERMES_ENABLE_PROJECT_PLUGINS=1` + `hermes plugins enable tortoise-volunteer`) — the installer prints both; ingestion: `tortoise sessions import --harness hermes --file <state.db>` (reads `$HERMES_HOME/state.db` read-only) |
| #2124* | Gemini CLI | **`BeforeAgent`** ("after user submits prompt, before planning") — the model hook `BeforeModel`/`llm_request` also exists, but it fires per LLM CALL | `.gemini/settings.json` (project) > `~/.gemini/settings.json` (user) > `/etc/gemini-cli/settings.json` (system) > extensions, under `hooks` — the SAME matcher-group shape codex/claude/devin use; `timeout` is MILLISECONDS (default 60000) | `hookSpecificOutput.additionalContext` (`hookEventName: "BeforeAgent"`) + optional `systemMessage` on marker visibility | **shipped two-way (`install gemini` + `sessions import --harness gemini`)** — owner ruling 2026-12-26 lifted the demand gate; registers `hooks.BeforeAgent` (`timeout: 5000` ms) in `.gemini/settings.json` → `volunteer-turn.sh gemini`; `parse_gemini` parses `.jsonl` event logs (`MessageRecord`/`$patch`/`$rewindTo`/`$set`) and legacy `.json` snapshots |
| #2124* | OpenCode | **V2 native plugin** — `ctx.session.hook("prompt")` + `ctx.session.hook("context")` → `event.system.push({ type: "text", text })` (V1 `chat.message` / `experimental.chat.system.transform` do not run in V2) | `<dir>/.opencode/plugins/tortoise/index.js` (auto-discovered by OpenCode V2 `PluginSourceDirectory.discover`; default export `{ id: "tortoise", async setup(ctx) }`) | `AI.SystemPart` (`{ type: "text", text }`) appended to `event.system` with single-turn tool-loop caching and cross-turn `prior_context` continuity | **shipped two-way (`install opencode` + `sessions import --harness opencode`)** — owner ruling 2026-12-26 lifted the demand gate; re-verified against `anomalyco/opencode@v2.6.7`; `parse_opencode` reads `opencode.db` read-only via private WAL snapshot for both V2 (`session_v2`/`session_message`/`session_part`) and V1 (`session`/`message`/`part`) schemas |
| #2125 | Frameworks (SDK-level middleware: Google ADK / LangGraph / Semantic Kernel) | ADK `before_model_callback`; LangGraph pre-model node; SK Prompt Render Filter | project code imports `tortoise/framework.py` and registers the returned hook | the reflex `block` appended to the prompt (ADK: request instructions; LangGraph: one appended message; SK: `rendered_prompt` prefix) | shipped, **opt-in** — `tortoise/framework.py` + the `#2125` seam grade |

\* #2124 (harness adapters): **owner ruling 2026-12-26 lifted the prior demand
gate** (*"we should build this for all the harnesses we support. Otherwise we
have patchy coverage and we risk forgetting"*). Shipped: the shared reflex
script + per-turn READ registration for **codex / claude / cline / devin /
gemini**, the native OpenCode V2 plugin for **opencode**, and session-store
parsers for **gemini** (`.jsonl` + `.json`), **opencode** (`opencode.db` V2 +
V1), **cline** (`api_conversation_history.json`), and **devin** (hook-captured
per-session JSONL spool from `UserPromptSubmit` + `Stop`). The earlier sentence — "the shared script's default emits the bare
block (harmless where unsupported)" — remains **retracted**: at Gemini CLI a
bare-text emission is not an injection at all (non-JSON stdout →
`systemMessage`, shown to the user, never the model's context; see the
correction log). That is why `volunteer-turn.sh` has a dedicated `gemini` arm
emitting strict JSON with `hookEventName: "BeforeAgent"`.

> **#2125 framework-name drift (recorded 2026-10-15):** this row previously
> listed *Vercel AI SDK / LangChain / Mastra / OpenAI Agents SDK*. Issue #2125's
> title + scope — **Google ADK, LangGraph, Semantic Kernel** — are the
> authoritative pair (they trace to `platform-landscape.md` §3, "Tier 2 —
> adapters"), and they are what `tortoise/framework.py` implements. The old
> list was a sketch written before the issue was filed; the issue wins.

## Correction log

### #2119's Pi row — "no per-turn prompt hook" (re-measured 2026-11-08)

The row read: *"session lifecycle only (no per-turn prompt hook in the extension
API today) | n/a — per-turn injection not reachable via extension API"*. Both
halves were wrong, and the row is the recorded reason the seam stayed unbuilt.

| Claim | Re-measurement |
|---|---|
| Pi's extension API has no per-turn prompt hook | **False, measured on the installed `pi-coding-agent`.** `docs/extensions.md`: *"`before_agent_start` exposes both the current prompt and its structured `systemPromptOptions`"*, *"Fired after user submits prompt, before agent loop. Can inject a message and/or modify the system prompt"*, and *"A returned `message` is added to either kind of run"*. Public mirror: `earendil-works/pi` `packages/coding-agent/docs/extensions.md` (fetched 2026-11-08) — the same text. |
| …so per-turn injection is "not reachable" | **False.** `dist/core/extensions/types.d.ts`: `BeforeAgentStartUserEvent` (`messageType: "user"`, `prompt`, `images?`) and `BeforeAgentStartEventResult` (`{message?: Pick<CustomMessage, "customType"\|"content"\|"display"\|"details">, systemPrompt?: string}`). A returned `message` is ADDED to the run's context; `systemPrompt` REPLACES it (so a seam that wants to append must use `message`, not `systemPrompt`). |
| One extension can carry both halves | **False, and it matters.** Pi's loader `collectAutoExtensionEntries` enumerates directory entries with **no basename dedupe** — `tortoise-capture.ts` and any sibling `.ts` are independent extensions. Folding the read half into the capture file would make a capture-only `install pi` silently start injecting; hence TWO files, one install command, one contract number. |
| Pi fires `before_agent_start` only for user prompts | **False since upstream #10267/#5581/#10739.** It also fires for runs started by `pi.sendMessage(..., {triggerTurn:true})`, delivered as `messageType: "custom"` with a `message` and NO `prompt`. A seam that injects into those lets its own message start a second run — the shipped extension skips anything but `"user"`. |

**Why this class of error is expensive.** The stale row was not a claim about
Pi's ceiling; it was a claim about what a lane could BUILD, and #2119 therefore
carried "documented limitation" as its status. The owner ruling of 2026-09-14
(#2119) is the other half — `tortoise install` also told Pi users a
`tortoise-context` extension would "auto-inject context", a file that has never
existed (#3502 removed that) — so both the promise and the omission were
prose with nothing coupling either to a shipped artifact. The reading that
survives: **grade a seam by running the artifact the installer writes.** That is
what `tests/test_pi_volunteer_seam.py` does (the installed extension, loaded
through Pi's handler contract, against the real reflex over a seeded graph).

### #2124's Gemini / OpenCode / Cline rows (re-measured 2026-10-18)

Three sibling lanes (#2120, #2121, #2122) each found this matrix's per-row
status optimistic — a row describing a contract nobody had built. This pass
re-measured #2124's remaining rows against PRIMARY sources *before* a lane
builds on them. The issue's demand gate still holds (neither adapter is built
here); what changed is what a future lane would have to build, and which
claims were wrong.

| Claim | Re-measurement |
|---|---|
| Gemini CLI: *"`BeforeModel` mutates `llm_request.messages`"* (issue #2124 body) | **The seam is real; the CHOICE of seam was wrong.** `BeforeModel` / `llm_request` DOES exist in Gemini CLI — re-fetched 2026-10-18 from `docs/hooks/reference.md` (`google-gemini/gemini-cli` @ main), the same page `platform-landscape.md:192-193` records it from: *"Fires before sending a request to the LLM. Operates on a stable, SDK-agnostic request format"*, input `llm_request` {model, messages, config}, output `hookSpecificOutput.llm_request` *"overrides parts of the outgoing request (for example, changing models or temperature)"*. What #2124's row got wrong is the SEAM it named: `BeforeModel` is a **per-LLM-CALL model hook**, while Gemini CLI ships a first-class **per-turn AGENT hook**, `BeforeAgent` — *"Fires after a user submits a prompt, but before the agent begins planning"* — whose output carries **`hookSpecificOutput.additionalContext`**, *"Text that is appended to the prompt for this turn only"*, the same field Claude/Codex/Devin use, and no message rewriting to construct. Gemini CLI's hooks system (`docs/hooks/index.md` + `docs/hooks/reference.md`, `google-gemini/gemini-cli` @ main) is 11 events, **including BOTH** `BeforeAgent` and `BeforeModel`. `llm_request` is also Google ADK's parameter name (#2125's `before_model_callback(callback_context, llm_request)`): the name collides across two different harnesses, which is how this row was misread once already — the collision is not identity in either direction. Config layers: `.gemini/settings.json` (project) > `~/.gemini/settings.json` (user) > `/etc/gemini-cli/settings.json` (system) > extensions, in the same `{"hooks": {Event: [{matcher, hooks: [{type, command, timeout}]}]}}` matcher-group shape. Two traps for the next lane: Gemini's `timeout` is **milliseconds** (default 60000), and matchers are REGEX for tool events but EXACT STRINGS for lifecycle events. |
| *"shared script's default emits the bare block (harmless where unsupported)"* | **Retracted for Gemini CLI — it is not an injection there.** Gemini's stdio rule is strict JSON: *"If stdout contains non-JSON text, parsing will fail. The CLI will default to 'Allow' and treat the entire output as a `systemMessage`"*, and its reference defines `systemMessage` as *"Displayed immediately to the user in the terminal"*. A bare block therefore reaches the TERMINAL, not the model's context — a silent non-injection that must not be read as the fail-open posture. The shared script's `claude` arm already emits the right FIELD; it carries `hookEventName: "UserPromptSubmit"` rather than `"BeforeAgent"`, so a `gemini` arm is a small addition once demand arrives. |
| OpenCode: *"(`chat.message` plugin hooks)"*, session store *"`.opencode/sessions` JSONL"* | **The hook is real; the store claim is unsupported.** `@opencode-ai/plugin@1.19.3` `dist/index.d.ts` declares `"chat.message"` (`output: {message, parts}` — mutable, so a plugin can append a Part), `"experimental.chat.system.transform"` (`output.system: string[]`) and `"experimental.session.compacting"` (`output.context: string[]`). The DOCS page (`opencode.ai/docs/plugins`) documents plugin loading (`.opencode/plugins/`, `~/.config/opencode/plugins/`) and the `event` subscription list — it does NOT list `chat.message`, so the per-turn surface is TYPED but undocumented in prose. The `.opencode/sessions` JSONL store is **not verified**: nothing in this pass corroborates that path, so the parser target is left UNRECORDED rather than recorded wrong. |
| Cline: shipped seam, *"`UserPromptSubmit` → `contextModification.context`"* | **RESOLVED 2026-11-08 — the recorded contract was wrong, and the seam never injected.** The docs are still a stub, so this row was re-grounded against Cline's **source**, which is stronger: the output field is a **flat string** (`hooks.proto` `string context_modification = 1`; `hook-factory.ts:74-84` returns *"Invalid hook output: 'contextModification' must be a string"* for anything else), stdin is **nested** (`hooks.proto` `UserPromptSubmitData user_prompt_submit = 12`), and the workspace hook dir the VS Code extension reads is `.clinerules/hooks` (`disk.ts` `hooksDir`), while `.cline/hooks` is read by the SDK/CLI only. All three were wrong in the shipped seam; see the 2026-11-08 subsection. **Indicator 2 is CLOSED for Cline.** |
| Devin CLI registration, *"pending a primary-doc re-fetch"* (the wave-1 comment) | **Shipped** (#8108), re-fetched 2026-10-11. No action. |

**Reconciliation with the sibling record.** This correction does not supersede
`docs/research/2026-09-01-gbrain-learnings/platform-landscape.md` (`:47`, `:85`,
`:111`, `:192-194`, `:239` — the live Gemini CLI record, most recently
maintained by #8110): the two now say the SAME thing, **because the sibling's
Gemini rows were corrected in this same pass (2026-10-18)**. Before that edit it
recommended the seam this correction retracts — `:47` "`BeforeModel` … → per-turn
injection", `:111` "mutable `llm_request.messages` → append pointer block … Real
per-turn seam", `:193` "→ per-turn injection by mutating
`llm_request.messages`", `:239` "`BeforeModel` message mutation" — so a reader
arriving from the sibling doc still got the wrong seam. What both records now
say: Gemini CLI's `BeforeModel` hook takes `llm_request` (per LLM CALL), AND
`BeforeAgent` → `hookSpecificOutput.additionalContext` is the per-turn seam to
register, because `#2125`'s ADK callback independently names its own parameter
`llm_request`. An earlier draft of this row concluded from that shared
parameter name that the seam belonged to a different harness; that reading was
WRONG, is corrected in the row above, and is not carried forward. The agreement
is pinned per LINE, not by symbol presence
(`tests/test_platform_seams.py::test_seam_matrix_pins_the_measured_gemini_contract`)
— symbol presence passes on the contradicting text, because the lines that
carried the wrong recommendation also contained the two symbol names. If either
doc is re-measured and they diverge again, fix BOTH here in one pass.

Two facts a future Gemini adapter needs for its INGESTION half (measured
2026-10-18 in `packages/core/src/services/chatRecordingService.ts` and
`packages/core/src/config/storage.ts`): the transcript is
`<projectTempDir>/chats/session-<timestamp>-<shortId>.jsonl` (older `.json`
files are normalized to `.jsonl`), subagent sessions nest under
`chats/<parentSessionId>/`, and the project directory is a **slug** resolved
through the `projects.json` registry under the global runtime dir — the legacy
per-project HASH directory is migrated away, so a parser that hashes the
project root would read a directory Gemini no longer writes.

Sources (fetched 2026-10-18): `google-gemini/gemini-cli@main`
`docs/hooks/index.md`, `docs/hooks/reference.md`,
`packages/core/src/services/chatRecordingService.ts`,
`packages/core/src/config/storage.ts`; the `@opencode-ai/plugin@1.19.3`
tarball's `dist/index.d.ts`; `opencode.ai/docs/plugins`;
`docs.cline.bot/llms.txt`, `customization/hooks.md`, `sdk/plugins.md`,
`sdk/guides/writing-plugins.md`.

### #2124's Cline seam — re-verified against Cline's SOURCE (2026-11-08)

The 2026-10-18 pass could not re-verify this row from Cline's docs (the Hooks page is a stub), so
indicator 2 of #2124 stayed OPEN and the seam was *"graded by OUR tests only"*. That was the whole
problem: our tests graded a **fabricated** contract, so they passed on a seam that could not work.
Re-grounded against `cline/cline` @ `main` (fetched 2026-11-08 via `gh api`), three independent
defects, all now fixed:

| Was recorded | Cline's actual contract (source of truth) |
|---|---|
| output `contextModification.context` (an **object**) | **flat string**: `hooks.proto:37-41` `message HookOutput { string context_modification = 1; bool cancel = 2; string error_message = 3; }`. `hook-factory.ts:74-84`: *"contextModification is optional, but if provided must be a string"* → `"Invalid hook output: 'contextModification' must be a string. … Received type: object"`. Cline's own e2e fixture (`apps/vscode/src/test/e2e/fixtures/workspace-hooks/.clinerules/hooks/UserPromptSubmit`) emits `{"cancel":false,"contextModification":"HOOK_INJECTED_FACT: …"}`. |
| stdin carries a top-level `prompt` | **nested**: `hooks.proto:12` `UserPromptSubmitData user_prompt_submit = 12;` with `{prompt, attachments}`, and `hook-factory.ts` serialises `jsonObj.userPromptSubmit` (defaulting `.prompt` to `""`). A top-level-only reader falls back to the raw stdin blob and queries the reflex with JSON syntax. |
| project target `.cline/hooks/UserPromptSubmit` | `.clinerules/hooks/UserPromptSubmit` is read by **every** surface: `apps/vscode/src/core/storage/disk.ts` ships `hooksDir: ".clinerules/hooks"` in `GlobalFileNames`, consumed by `getWorkspaceHooksDirs()` → `getAllHooksDirs()` → `hook-factory.ts`. The **SDK/CLI** loader reads BOTH — `sdk/packages/shared/src/storage/paths.ts` `resolveHooksConfigSearchPaths()` pushes `<ws>/.clinerules/hooks` (`DEPRECATED_CONFIG_DIR`) and `<ws>/.cline/hooks` (`CLINE_CONFIG_DIR`). So `.cline/hooks` was invisible to the VS Code extension, the surface a project install targets. |

**Why our tests could not catch it.** `test_volunteer_turn_hook_cline_contract` fed
`{"prompt": …}` and asserted `out["contextModification"]["context"]` — it graded the contract we
invented. Worse, the *input* half is not observable from a graph-seeded test at all: the envelope
**contains** the question text, so the retrieval leg still matches on the blob. The repair therefore
added a **stubbed-reflex** test (`::test_volunteer_turn_hook_cline_stdin_prompt_is_extracted`) that
asserts what the reflex RECEIVED — that one goes RED when the nested read is reverted (measured).

**Trap for the next lane:** Cline's own `.clinerules/hooks/README.md` documents the workspace hooks
dir as `.clinerules/hooks` and never mentions `.cline/hooks`, while the SDK/CLI resolver
(`sdk/packages/shared/src/storage/paths.ts` @ main, `resolveHooksConfigSearchPaths()` lines 495-509)
pushes `<ws>/.clinerules/hooks` **first** (`DEPRECATED_CONFIG_DIR`) and `<ws>/.cline/hooks`
**second** (`CLINE_CONFIG_DIR`). `DEPRECATED_CONFIG_DIR` is a **naming label, not a search
preference** — the deprecated directory is still searched AHEAD of the one that replaced it. Do not
read that constant's name as a verdict about precedence: the VS Code extension's
`GlobalFileNames.hooksDir` is `.clinerules/hooks` (`apps/vscode/src/core/storage/disk.ts:25`), so it
is the ONE directory every surface reads, and it is what we install to. **Read the resolver's
ORDER, not its constant names, and not the README.**

**Sources (fetched 2026-11-08, `cline/cline` @ main):** `apps/vscode/proto/cline/hooks.proto`;
`apps/vscode/src/core/hooks/hook-factory.ts`; `apps/vscode/src/core/storage/disk.ts`;
`apps/vscode/src/sdk/hooks-adapter.ts`; `sdk/packages/shared/src/storage/paths.ts`;
`sdk/packages/core/src/hooks/hook-file-config.ts`; `apps/vscode/src/core/hooks/templates.ts`;
`.clinerules/hooks/README.md`; `CHANGELOG.md`. Cross-checked with `web_search` (model `sonar`).

### #2122's Cursor row (re-measured 2026-10-11)

The row read *"Hook event `UserPromptSubmit` (Claude Code-compatible)"* /
*"`hookSpecificOutput.additionalContext`"* / *"registration file
documented"* — and the wave-1 comment on #2122 (*"a thin registration over the
shared surface … register the shipped `volunteer-turn.sh`"*) rested on the
first two. **Both are wrong for Cursor**, and the third described work that had
not been done:

| Claim | Re-measurement (Cursor's own hook reference + third-party-hooks page, 2026-10-11) |
|---|---|
| `UserPromptSubmit`/`beforeSubmitPrompt` can inject | **No.** `beforeSubmitPrompt` output is `{continue, user_message}` — it observes and BLOCKS a prompt; there is no `additional_context` (nor Claude's `additionalContext`) on it. Mapping Claude's `UserPromptSubmit` onto it (third-party-hooks) inherits exactly that limit, so registering the shared per-turn reflex at Cursor would be claiming an unshipped seam (indicator 3 of #2122). |
| Output contract `hookSpecificOutput.additionalContext` | **Wrong field for Cursor.** The one Cursor event that injects is `sessionStart`, and it reads `additional_context` (snake_case). Cursor's config/output validation is strict in this repo's measurements (#3819: an unknown key invalidates the whole document), so the shipped hook emits the native field only. |
| "Registration file documented" | The registration is now BUILT: `tortoise/cursor-hooks/session-start.sh` + the `sessionStart` entry in `~/.cursor/hooks.json`, installed by `tortoise install cursor` (contract generation 3→4), graded by `tests/test_cursor_capture_hook.py`. |

Two further findings from the same pass:

1. **A second injection seam exists that wave-1 did not know about**: `postToolUse`
   output carries `additional_context` ("extra context injected into the
   conversation after the tool result"). That is a *post-tool* seam, not the
   pre-prompt reflex, so it is NOT claimed here — filed as a follow-up issue
   (#8109).
2. **Delivery is still Cursor's side of the seam.** `sessionStart` runs
   fire-and-forget and the field is documented, but community reports of
   `additional_context` not reaching the model are unresolved. We therefore
   claim the EMITTED CONTRACT (what the hook prints, graded by tests), not
   delivery to the model, and no per-hook `timeout` is written: Cursor's
   reference documents the unit (`Execution timeout in seconds`) but not the
   kill semantics for a fire-and-forget session event, and an omitted key
   inherits Cursor's own default rather than a budget we would have to defend.
3. **Indicator 1's tool list is stale too.** #2122 names
   `tortoise_search`/`tortoise_ask`/`tortoise_recall`/`tortoise_analyze` as the
   enriched pull surface, but `tortoise_ask` was removed from the MCP / SDK /
   REST surface under #3849/#3929 (it is eval-only), so the pull surface is
   `tortoise_search` / `tortoise_recall` / `tortoise_analyze` — verified over
   MCP stdio on 2026-10-11: 82 tools exposed, all three present,
   `tortoise_ask` absent. The why-contract on those three is graded by
   `tests/test_w4_why_enrichment.py` (the #2101 successor).

### #2122's Cursor row — release-cadence re-check (2026-11-10)

The issue's own target says *"re-check per-turn injection on Cursor release cadence"* (#2122),
and the section above is dated 2026-10-11. Re-fetched Cursor's hook reference on 2026-11-10
(`https://cursor.com/docs/agent/hooks`, `web_fetch` = rung 3, primary source). One finding
holds, one is new and was undisclosed:

1. **`beforeSubmitPrompt` still cannot inject — UNCHANGED.** The published output contract is
   still exactly `{ "continue": true | false, "user_message": "<message shown to user when
   blocked>" }`. There is no `additional_context` (nor Claude's `additionalContext`) on it, so
   the 2026-10-11 finding stands and #2122's **indicator 3** (per-turn push NOT claimed) is
   still correct. The watch item stays open upstream; #8109 remains the only adjacent
   injection seam (`postToolUse` / `postToolUseFailure` → `additional_context` — post-tool
   result, not the pre-prompt reflex).
2. **Hosted cloud agents get NEITHER hook — NEW, and it was previously undisclosed.** Cursor's
   reference lists `sessionStart` under *"Hooks not available in cloud agents"* — *"Deferred
   while cloud agents can still start in a read-only environment. Hooks don't load there, so a
   cloud `sessionStart` would fire too late (after the first write) rather than at true session
   start"* — and states *"User-level hooks (`~/.cursor/hooks.json`) are not available in cloud
   agents. Cloud agent VMs don't have access to your local home directory configuration."*
   `tortoise install cursor` registers at the **USER level only** (`~/.cursor` is Cursor's one
   writable root — `root_home_default=".cursor"`, `root_env=None`, no project-level default),
   so a **hosted** Cursor cloud agent runs no Tortoise hook at all — neither capture nor cold-context
   injection. The install surface disclosed only the `sessionEnd` half, which reads as
   "injection still works in the cloud". Per the **#3819 owner ruling** (the IDE-only limit is
   disclosed *where the user chooses Cursor — the install surface, not buried*), that
   disclosure now covers both hooks and names the MCP pull surface as the cloud-agent route.
   Hosted-cloud-agent users' volunteering memory is therefore **pull only** — the same shape this row
   already claims for the platform, since MCP pull is the universal seam.

3. **"IDE-only" is NOT the right absolute — a THIRD surface fires both events (added
   2026-11-10 by the #11806 review; tracked as #11807).** The same page, one section below
   the cloud table: *"Self-Hosted Machines workers (Pools and My Machines) run the same
   command-based project hooks, and on Enterprise also run team and enterprise-managed hooks.
   On those workers, `sessionStart` and `sessionEnd` fire when a session claims the worker and
   when that claim is released."* So the two **events** are not IDE-only in every Cursor
   surface, and this row's earlier label *"IDE-only, BOTH hooks"* asserted more than the source
   settles. What stays true — and is what the install message claims about the **load path** —
   is that `tortoise install cursor` registers at the USER level, and *"User-level hooks
   (`~/.cursor/hooks.json`) are not available in cloud agents"*. The same scoping applies to the
   exclusion itself: it is settled for the **hosted VM** (*"Cloud agent VMs don't have access to
   your local home directory configuration"*), not for a self-hosted worker, so both the message
   ("a session running in a hosted cloud agent VM") and this row ("a hosted cloud agent") scope
   it there. Whether a user-level registration loads on a Self-Hosted Machines worker is
   **unverified** (the page names project, team and enterprise-managed hooks there), which is
   exactly why the disclosure states the load path it writes, and scopes the exclusion to the
   hosted VM, instead of asserting a universal. Consequence for a customer: the two **events**
   do fire there, but reaching them needs a **project-level**
   registration (plus team and enterprise-managed hooks on Enterprise — the page's own gate)
   that this installer does not write — and a repo-committed `hooks.json` cannot simply
   point at this install's scripts, which register by **absolute** path under `~/.cursor/hooks/`
   (`hook_install.py` `absolute_command=True`) and read their state from `$HOME`
   (`session-start.sh` `~/.tortoise/…`), so it would not resolve on a worker that never ran the
   install — and on one that did, the registration is THAT machine's own copy of the same
   installer, not this repository's. #8109's
   `postToolUse` seam is the adjacent route; it is not a pre-prompt reflex.

### #2121 Hermes — corrected contract (2026-10-11, primary source)

The wave-1 row above previously read "`pre_llm_call` (agents-hub) /
`.agents.yml` actions / tool-result text = the block / hook output mapping
documented; **parser entry added**". Two claims in it were wrong and are
corrected here:

1. **No parser entry existed.** A fleet-wide search for a Hermes parser
   returned nothing (`git log --all -S"parse_hermes"` is empty; no
   `hermes` reference in `tortoise/` or `tests/` outside unrelated
   fixtures), so the status was aspirational, not shipped. The parser
   (`tortoise/session_import/parsers.py::parse_hermes`) and the
   `--harness hermes` CLI choice land with #2121.
2. **`.agents.yml` actions is not a Hermes surface.** Code search across
   `NousResearch/hermes-agent` returns 0 hits for `agents.yml` /
   `agents-hub`; the injection surface is the `pre_llm_call` PLUGIN hook,
   which is REGISTERED FROM PYTHON, not from a YAML action, and whose
   RETURN VALUE (not a tool result) carries the block:
   * `website/docs/developer-guide/plugins/index.md` §"`pre_llm_call`
     context injection" — "Per-hook context is capped at `10,000`
     characters by default. Anything above the cap is written to
     `$HERMES_HOME/hook_outputs/<session_id>/<uuid>.txt`";
   * `plugins/AGENTS.md` — general plugins live in `plugins/<name>/`,
     `~/.hermes/plugins/`, `./.hermes/plugins/`; `register(ctx)` registers
     `pre_llm_call`;
   * `agent/turn_context.py::_collect_pre_llm_call_context` — the callback's
     `{"context": ...}` (or string) is appended to the CURRENT turn's user
     message; a raising callback is caught and logged (fail-open);
   * `hermes_state.py` — `DEFAULT_DB_PATH = get_hermes_home() / "state.db"`,
     and `hermes_state_common.py` carries the `sessions` / `messages` DDL
     the parser reads (live transcript = `messages.active = 1`, ordered by
     `id`, which the store itself uses — `timestamp` is not monotonic).

Because Hermes' read seam is a Python plugin rather than a shell command,
the seam does NOT add a `hermes` arm to `volunteer-turn.sh` (that would be
dead code) — the plugin invokes the SAME `tortoise volunteer` CLI the shell
hook does. Ingestion rides `tortoise sessions import`
as the wave-1 note on #2121 prescribes (no hook-driven live capture).

> ⚠️ **Correction (2026-10-13): the continuity input is `prior_context`, not
> `session_id`.** This paragraph previously said the harness `session_id` was
> passed "for the reflex's cross-turn re-mention suppression". The reflex
> validates `session_id` and never consults it for suppression — stage 5 keys
> on `prior_context` alone (`tortoise/volunteer.py`, "Re-mention suppression
> runs BEFORE the pointer budget"). So the Hermes plugin's `--session-id`
> suppresses nothing and it has no other dedupe: its cross-turn dedupe is
> unimplemented (filed as #8957). Fixed for the OpenClaw seam in the same pass
> that gave `tortoise volunteer` a `--prior-context` input.

**Activation is TWO opt-ins, and the installer names both (correction
2026-10-12).** A `tortoise install hermes` write is not by itself a live
seam, because Hermes gates plugin loading twice
(`hermes_cli/plugins_discovery.py` @ main): project plugins under
`./.hermes/plugins/` are scanned only when `HERMES_ENABLE_PROJECT_PLUGINS`
is enabled (disabled by default), and a non-bundled manifest is loaded only
when its key is in `plugins.enabled` (`gate_manifest` — "not enabled in
config (run `hermes plugins enable <lookup_key>` to activate)"; upstream
docs: "plugins are opt-in"). So the install prints the two required steps
(`HERMES_ENABLE_PROJECT_PLUGINS=1` and
`hermes plugins enable tortoise-volunteer`), and the plugin writes the same
`capture-errors/<harness>-install.json` (`kind: install-inert`) breadcrumb the
shipped shell hooks write when its reflex cannot resolve — an inert install
must leave evidence, never read as a working seam (#4314). Caveat
(2026-10-13): unlike the shell seams, whose `session-start.sh` renders the
record, a capture-less Python plugin has **no automated reader** — `session
verify` enumerates `capture_install.CAPTURE_SEAM` (no `hermes` arm) and the
Python renderer owns only `capture-failure`; the record is operator-inspectable
at its canonical slot, and the reader is tracked by #8360.

## Fail-open / fail-closed posture (all seams)

### Correction log — #2120's OpenClaw row (re-measured 2026-10-11)

The row above previously read *"per-turn hook surface = AgentRequest hook"* /
*"`~/.openclaw/*.claw` AgentRequest handler"* / *"harness-store parser
scaffolded"*. **All three were wrong**, and the wave-1 comment on #2120 —
*"a thin registration over the shared surface"* — rested on them:

| Claim | Re-measurement |
|---|---|
| `~/.openclaw/*.claw` AgentRequest handler | No `.claw` file extension and no `handle_AgentRequest` symbol exist anywhere in `openclaw/openclaw` (code search: 0 hits; no mention in `docs/plugins/*`). |
| "Thin registration" of `volunteer-turn.sh` | OpenClaw has **no shell-hook surface at all**. Its real per-turn seam is an in-process plugin hook (`before_prompt_build` → `prependContext`, `docs/plugins/hooks/prompt-and-session.md`), so the seam is a plugin PACKAGE (manifest + entry + config enablement), not a script registration. |
| "harness-store parser scaffolded" | No OpenClaw parser existed (`PARSERS` had codex/claude-desktop/cursor/pi). Neither had Hermes (#2121) — the matrix's per-row statuses for unbuilt seams were optimistic and are now only claimed where code exists. |

Verified sources (2026-10-11): `docs/plugins/hooks/prompt-and-session.md`,
`docs/plugins/manifest.md`, `docs/plugins/manifest/package-json.md`,
`src/plugins/hook-types.ts` (`PluginHookBeforePromptBuildEvent`,
`PluginHookLlmOutputEvent`), `extensions/memory-core/index.ts` (a shipped
reference for the same hook shape).

A second consequence of the re-measurement: OpenClaw keeps its runtime
transcript in SQLite (`~/.openclaw/agents/<agentId>/agent/openclaw-agent.sqlite`)
with no documented per-session JSONL, so ingestion does **not** ride a
harness-store file parser. The plugin writes its own capture spool — **one
file per session** (`$OPENCLAW_STATE_DIR/tortoise/turns/<session>.jsonl`),
because `tortoise sessions import` files one session per file and a shared
spool would file every session as one merged conversation — and
`tortoise sessions import --harness openclaw` parses THAT, which keeps consent,
receipts, provenance and REPHRASE dedup in the one existing import pipeline.

* **Content fail-open**: any reflex failure (unreachable, misconfig, empty
  graph, nothing above the confidence gate) → the hook emits NOTHING and
  exits 0. The agent turn proceeds untouched.
* **Auth fail-closed**: hosted capture/auth channels keep their own deny
  rules. The hook process carries no credentials of its own, but the reflex
  it invokes transmits the Bearer identity resolved from ONE source chain
  (#2369 D1, hardened): a file-sourced key transmits only to the SAME
  file's `api_url` or the built-in default — the env `TORTOISE_API_URL`
  override applies only to env-sourced keys; the transmitting identity
  resolves from the user-global `~/.tortoise/credentials.json` only (a
  repo/cwd `.tortoise` can never supply it — repo config feeds only local,
  non-sending mode); and a hosted-against-file run prints a stderr
  endpoint-mode note (`tortoise: hosted-mode note:`) that the shipped hook
  relays to the harness log, so a future redirect is loud at run time.
  Env alone (a bare `TORTOISE_API_KEY`) still never flips the hook to
  hosted mode (#1708 D1b).

  ⚠️ **The Pi read seam does not fit this bullet's key store (#2119).** It
  keeps its OWN key, in `~/.pi/agent/tortoise-config.json` — **never**
  `~/.tortoise/credentials.json` — because it can satisfy the reflex
  in-process instead of only shelling out to `tortoise volunteer`: the
  extension POSTs the window itself (`runReflexHosted`). Rotating the
  credentials file therefore does **not** stop it. Its consent rule is
  otherwise the STRICTER one — a file-sourced key only, no env key, and no
  env `TORTOISE_API_URL` override — so the "env alone never flips it" clause
  above holds here too; see the `#2119` Pi row in the table above.

  The **log-loudness** clause above also does not describe it: its hosted leg
  emits no note at all (only a `TORTOISE_VOLUNTEER_DEBUG=1` trace), and on
  its CLI transport the child's stderr — where `tortoise: hosted-mode note:`
  goes — is captured and dropped on success. ⛔ That gap is **not** unique to
  this row: #2120's OpenClaw plugin (`tortoise/openclaw-plugin/index.mjs`,
  the `execFile` callback reading only `stdout`) and #2121's Hermes plugin
  (`tortoise/hermes-plugin/__init__.py`, `subprocess.run(...,
  capture_output=True)` returning only `proc.stdout`) discard the note the
  same way. So "loud at run time" is currently true of the shell-hook family
  only — a standing audit gap on the in-process rows, not a property of this
  seam.
* W4 user-exposure opt-in: per-turn injection originally shipped behind a separate opt-in install command.
  > **OVERRIDES (2026-12-10, #15816):** Owner ruling (`#15816#issuecomment-7600431082`) flips automatic memory injection to **default-ON** across `tortoise install <h>`, `tortoise onboard --harness <h>`, and the Claude Code plugin (`plugins/tortoise/`), governed by the split-plane Org → Graph server ceiling and per-harness local controls (`~/.tortoise/settings.json`, `tortoise inject`, `TORTOISE_INJECT=0`).

### Correction log — #2120's injection leg, once it was executed (2026-10-13)

The shipped plugin's two injection paths were graded only for the LOCAL one
(`runCommand` over a fake `tortoise`), and the local one depended on a
continuity input the CLI did not have. Two defects, both fixed in the same
pass:

| Claim | Re-measurement |
|---|---|
| The plugin's hosted leg is `POST /v1/context` (`apiKey` config, the ONLY reflex path for a user with no local CLI) | **It never worked.** `runHosted` posted `{prompt}`; `POST /v1/context` requires `window: [{role, content}]` (`VolunteerContextRequest`, `tortoise/hosted_api.py`), so every hosted turn was a 422 — and the fail-open catch turns that into an empty injection with no signal anywhere. Graded now by `tests/test_openclaw_seam.py::test_hosted_body_is_the_contract_the_server_validates`, which executes the plugin under a stubbed `fetch` and validates the emitted body with the SERVER's own model (a hand-copy of the shape would have re-encoded the bug). |
| "Cross-turn dedupe" = the plugin's block digest | **Incomplete.** The digest only suppresses an IDENTICAL block; a block that changes by one pointer re-surfaces the rest. The reflex has a stage-5 re-mention suppression that reads `prior_context` — and no CLI seam could supply it, because `tortoise volunteer` had no `--prior-context` (only `--session-id`, which the pipeline validates and never consults). The CLI now takes `--prior-context` (and `prior_context` in its JSON contract dict), and the plugin passes the block it injected last turn. Both polarities are pinned: `tests/test_platform_seams.py::test_volunteer_cli_prior_context_suppresses_a_re_mention`. The one-shot shell hooks have nowhere to keep a prior block, and **Hermes' `--session-id` claim is the same false premise (#8957)**. The Pi seam shipped the same false premise in `#2119`'s first cut and was corrected the same way: it writes the contract dict to stdin and sends `prior_context` in the hosted body (see the Pi row above). |

Note on the W3 harness row: #2120's scope item "W3 harness seam entry (ingest
and inject graded)" is *partly* delivered. **Injection** is fully graded:
`tests/test_openclaw_seam.py::test_real_seam_both_directions_over_a_seeded_graph`
drives the shipped handlers through the REAL `tortoise volunteer` over a
seeded embedded graph. **Ingest** is graded through the replay matrix's own
renderer —
`tests/eval/write_path/test_write_path_runner.py::test_openclaw_ingest_roundtrip_through_the_matrix_renderer`
renders a committed corpus conversation into the OpenClaw spool shape the
SHIPPED plugin writes and files it back with the REAL `parse_openclaw` — but it
is **not yet a corpus ROW**: the matrix iterates committed FIXTURES and renders
`fixture["harness"]`, and no fixture declares `openclaw`, so `run_benchmark`
never replays one. A fixture row changes the corpus hash and therefore needs a
justified re-bless (`schema.bless` refuses an unexplained `fixtures_hash`
change). What was the real gate — `schema.HARNESS_VALUES` rejecting `openclaw`
outright, so the fixture could not even be written — is removed and pinned by
`test_harness_values_mirror_the_capture_boundary`. Nothing about this waits on
issue 8125: the graded reflex is the harness default
(`tests/eval/harness/corpus.py:33`, activated by `8ac79e12f1`) and the
CI-gating echo lane's baseline carries it
(`tests/eval/harness/baselines/m2.json:6`); only the llm product lane's
re-bless (`baselines/main.json:6`) needs a keyed run.

## Frameworks (#2125) — SDK-level middleware, injection only

A framework app owns its own sessions and files them with the EXISTING
ingestion (`POST /v1/sessions`) — there is no harness session format to parse.
The only missing piece per framework is the per-turn **injection** hook:
`tortoise/framework.py` supplies one thin, duck-typed, fail-open adapter per
documented extension point, and every adapter calls the ONE canonical reflex
(`tortoise/volunteer.py`) through a provider the app supplies.

| Framework | Extension point (primary docs) | Adapter |
|---|---|---|
| Google ADK | `before_model_callback(callback_context, llm_request)` — mutate the `LlmRequest` before the call | `adk_before_model_callback(reflex)` |
| LangGraph | a node immediately before the model node, appending to `messages` | `langgraph_pre_model_node(reflex)` |
| Semantic Kernel | Prompt Render Filter — override `context.rendered_prompt` after `await next(context)` | `semantic_kernel_prompt_render_filter(reflex)` |

One-line agent-installable registration (the app already has `tortoise-graph`
installed — no extra package, no framework dependency pulled in by Tortoise):

```python
# Google ADK
from tortoise.framework import adk_before_model_callback, sdk_reflex
agent = LlmAgent(name="...", model="...",
                 before_model_callback=adk_before_model_callback(sdk_reflex(sdk)))

# LangGraph
from tortoise.framework import langgraph_pre_model_node, sdk_reflex
graph.add_node("volunteer", langgraph_pre_model_node(sdk_reflex(sdk)))
graph.add_edge("volunteer", "model")           # immediately before the model node

# Semantic Kernel
from semantic_kernel.filters import FilterTypes
from tortoise.framework import semantic_kernel_prompt_render_filter, sdk_reflex
kernel.add_filter(FilterTypes.PROMPT_RENDERING,
                  semantic_kernel_prompt_render_filter(sdk_reflex(sdk)))
```

Providers: `sdk_reflex(sdk)` (in-process `TortoiseSDK.volunteer_context()`) or
`http_reflex(base_url, api_key)` (`POST /v1/context`). Endpoint and credential
are EXPLICIT arguments — embedded middleware carries no ambient identity
resolution; the #2369 D1 chain belongs to the hook process, not the app.

Posture, identical to the harness seams: **content fail-open** (degraded,
clean-empty, unreachable, or a framework object of an unexpected shape injects
NOTHING and never raises into the turn; Semantic Kernel's own `next` error is
the app's and DOES propagate) and **W4 opt-in** (importing
`tortoise.framework` pulls in no framework and registers nothing — the app
registers the hook explicitly).

## Verification

W3 harness seam grade (tests/eval/harness or tests/test_*): executes the
SHIPPED `volunteer-turn.sh` against a seeded embedded graph and asserts the
per-harness output contract carries the reflex block (see the wave-1 seam
test in tests/).

The Cursor `sessionStart` injection half (#2122) is graded
the same way in `tests/test_cursor_capture_hook.py`: the shipped
`tortoise/cursor-hooks/session-start.sh` is executed from an INSTALLED path
with a fake reflex, and the emitted `{"additional_context": …}` contract, the
broken-PATH-shim fallback (#8106's class, closed for this seam), the
empty-answer silence and the inert-with-evidence branch are asserted.

The framework seams are graded the same way by
`tests/test_framework_middleware.py` (#2125): one seeded embedded graph drives
all three adapters through the REAL `sdk_reflex` provider and asserts the
identical block lands in each framework's prompt, plus the fail-open / opt-in /
window-bounding contract.

The Hermes seam grades the same way at its own surface:
`tests/test_hermes_seam.py` installs the shipped plugin into a temp root,
imports it, fakes the reflex CLI, and asserts the `register(ctx)` →
`pre_llm_call` → `{"context": ...}` path (plus the cap, fail-open, and the
`parse_hermes` ingest leg over a real SQLite `state.db`).
