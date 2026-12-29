# Tortoise for OpenClaw (#2120)

The two-way volunteering-memory seam for [OpenClaw](https://openclaw.ai):
per-turn why-context injection **in**, session capture **out**.

Install it with the product — do not copy files by hand:

```bash
tortoise install openclaw            # writes ~/.openclaw/extensions/tortoise/
tortoise session verify --harness openclaw
tortoise sessions import --harness openclaw
```

`tortoise install openclaw` copies this directory to
`~/.openclaw/extensions/tortoise/` (OpenClaw's documented global discovery
path — see `docs/plugins/manifest/package-json.md`) and merges the plugin's
config block into `~/.openclaw/openclaw.json`. Nothing auto-registers: the
install IS the W4 exposure opt-in.

## Verified contract

OpenClaw has **no shell-hook surface**, so this seam is a native plugin, not a
`volunteer-turn.sh` registration. The two hook points this plugin uses:

| Direction | OpenClaw hook | Payload this plugin reads | Output |
|---|---|---|---|
| Inject | `before_prompt_build` | `event.prompt` (string) | `{ prependContext }` |
| Capture | `llm_output` | `event.prompt`, `event.assistantTexts` | one JSONL spool file per session |

Primary sources: `docs/plugins/hooks/prompt-and-session.md` (hook semantics),
`src/plugins/hook-types.ts` (`PluginHookBeforePromptBuildEvent`,
`PluginHookLlmOutputEvent`), `docs/plugins/manifest.md` (`openclaw.plugin.json`).

The earlier `platform-seams.md` row for #2120 (`~/.openclaw/*.claw` +
`handle_AgentRequest`) named a contract that does not exist; it was corrected on
2026-10-11 against the upstream repository.

## Behaviour

* **Fail-open.** Every handler catches. Unreachable API, missing key, timeout,
  empty graph or nothing above the confidence gate ⇒ nothing is injected and the
  turn proceeds untouched. A reflex failure can never break an OpenClaw turn.
* **Cross-turn dedupe.** A block identical to the one just injected is not
  injected again on the next turn (per session key), and the block itself is
  handed back to the reflex as `prior_context` — `tortoise volunteer`'s JSON
  contract locally, the `POST /v1/context` body hosted — so a pointer the last
  injected block carried is suppressed when the next block differs — **except on
  an explicit ask** (a wh-question, a trailing "?", or "remind me what X was"),
  which deliberately re-fires (`volunteer._is_explicit_ask`): the user asked
  for it again. Measured, not assumed: a turn 3 phrased as a question re-fires
  with correct continuity in place, so that carve-out is not a continuity
  failure.
  Continuity is **one turn deep**: `createContinuity` remembers the last block
  per session key, not a session-wide ledger of every pointer surfaced, so a
  pointer surfaced two or more turns ago can fire again. `prior_context` is the
  reflex's only re-mention-suppression input; a session id alone suppresses
  nothing.
* **No credentials required for capture.** Captured turns go to a local spool,
  **one file per session** — `$OPENCLAW_STATE_DIR/tortoise/turns/<session>.jsonl`
  (default `~/.openclaw/tortoise/turns/`) — which
  `tortoise sessions import --harness openclaw <file>` parses, so consent,
  receipts, provenance and REPHRASE dedup stay in the one existing import
  pipeline. One file per session is load-bearing: `sessions import` files one
  session per file, so a shared spool would file every session as one merged
  conversation.

```bash
for f in ~/.openclaw/tortoise/turns/*.jsonl; do
  tortoise sessions import --harness openclaw "$f"
done
```

Ingestion inherits the shared import posture rather than re-implementing it: the
explicit-consent gate, the 2xx-only receipt, the idempotency key, and the #4714
spool-and-retry for a retryable refusal (402/408/425/429/5xx) all apply
unchanged. Like every sibling harness (`codex`, `pi`, `cursor`) ingestion is an
explicit step: OpenClaw's hook cannot POST on the user's behalf without a key in
the plugin config, so the plugin files nothing to the network itself.

## Config (in `~/.openclaw/openclaw.json`, `plugins.entries.tortoise.config`)

| Key | Default | Meaning |
|---|---|---|
| `command` | `$TORTOISE_COMMAND` | Local `tortoise` executable for a **best-effort** local reflex — keeps the turn on-box (no key leaves the machine), but every turn spawns a Python process and **cannot meet the hosted `≤300 ms p95` target**; raise `timeoutMs` well above the default (see below) or use the hosted `apiKey` path |
| `apiKey` | vault-first (`~/.tortoise/credentials.json`), then plugin config `apiKey` | Key for the hosted reflex — the preferred, target-meeting path (`POST /v1/context`, the documented `{window, session_id, prior_context}` contract). Bare `$TORTOISE_API_KEY` is **not** read on this per-turn seam (`#2369 D1b`) |
| `apiUrl` | vault `api_url` when the vault supplies `api_key`, else plugin config `apiUrl`, else `https://api.premiselabs.co` | Hosted API base. Bare `$TORTOISE_API_URL` is **not** read on this per-turn seam (`#2369 D1b`) |
| `timeoutMs` | `800` | Per-turn reflex budget. It matches the HOSTED call (the `≤300 ms p95` delivery target); the local `command` path spawns a Python process on every turn — measured ~1.4–13 s per invocation depending on host and embedding install (re-measured 2026-12-28, still far above the default) — so raise it well above the default when `command` is set, or the plugin's fail-open timeout injects nothing and leaves an `install-inert` breadcrumb (`#4314`, `#8959`) |
| `capture` | `true` | Append turns to the capture spool |

`apiKey` and `command` are two transports for the same reflex. The hosted
`POST /v1/context` path is the preferred one — it is the only path that can
meet the `≤300 ms p95` per-turn target. The local `command` path is
**best-effort** and slow by construction (process startup + graph load every
turn). A local-command timeout or spawn failure is no longer silent: it writes
an `install-inert` breadcrumb to
`$HOME/.tortoise/capture-errors/openclaw-install.json` (or
`$(dirname $TORTOISE_IMPORT_RECEIPT_DIR)/capture-errors/` when that override is
set) and logs the reason to stderr (`#4314`, `#8959`). If both transports are
configured, the local `command` path is selected; unset `command` /
`$TORTOISE_COMMAND` to use the hosted path.

## Test

```bash
node --test tortoise/openclaw-plugin/index.test.mjs
```

`tests/test_openclaw_seam.py` runs the same suite and pins the installer, the
spool parser, and the hosted body (validated with the server's own
`VolunteerContextRequest`) against it.

`tortoise-hook-version` is the install-contract generation (version 5: the
hosted contract + continuity, plus the local-failure breadcrumb). Re-install
after an upgrade —
`tortoise session verify --harness openclaw` / `tortoise doctor` report an
older installed copy as stale.
