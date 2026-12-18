---
name: tortoise-onboarding
description: "Install and connect Tortoise for your agent — self-adjudicate your harness (Claude Code / Cursor / Codex / Pi / Hermes = self-install; Claude Desktop / Claude Web = teach-human), write the MCP config, verify with tortoise_graph_overview(section=\"health\"), checkpoint harness-connected, and reach the decide protocol without any local skill file. Self-hosted: Docker-first install (Compose daemon + FalkorDB sidecar); embedded is the eval-only fallback. Successor to AGENT_ONBOARDING.md (archived)."
domain: capability
type: Workflow
status: live
tags: [tortoise, onboarding, mcp, harness, install, self-hosted, connect, onboarding-state, decide]
summary: "The ONE live Tortoise onboarding script — reads onboarding state, self-adjudicates the harness, installs/connects (self-hosted: Docker-first, Compose + FalkorDB; embedded = eval-only fallback), verifies via tortoise_graph_overview(section=\"health\"), checkpoints harness-connected, and runs the generic MCP-tool decide protocol."
created: 2026-09-02
updated: 2026-10-14
allowed-tools: read write bash
---

> ⛔ **This is the single live onboarding script.** `AGENT_ONBOARDING.md` and its deployed copies are ARCHIVED under `tortoise/onboarding/archive/` (M8, epic #1976) — never create a second live onboarding script. Edit THIS file; the deployed mirror (`website/apps/dashboard/public/skills/tortoise-onboarding/SKILL.md`) is byte-identical by test.
>
> **#4365 — delivered as INSTRUCTIONS, never installed as a skill.** Onboarding is a
> one-time setup FLOW, not a reusable capability, so this document is READ — at the
> served URL (`https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md`),
> printed by `tortoise init` as `onboarding_prompt_url`, or named by the dashboard's
> connect command — and is never copied into a harness's skills namespace. The skill
> installer ships the three reusable capabilities only (`how-to-use-tortoise`,
> `tortoise-decide`, `tortoise-file-finding`); reach across all nine harnesses comes
> from reading this document, not from a local install.

# Tortoise Onboarding — install and connect your agent

Successor to the archived `AGENT_ONBOARDING.md` question flow. Instead of a
paste-the-prompt Q&A, onboarding is now: **read state → pick your harness →
install/connect (self-hosted: Docker Compose first — §3a) → verify →
checkpoint → (later) seed + decide**. The dashboard wizard
hands you ONE universal command; the instructions below are what your agent
follows after you run or paste it — nothing is installed into a skills dir.

## When to use

- The user pastes the dashboard's universal setup command into you (any of
  the 8 harnesses this document's table covers — 6 config-writing harnesses
  that run the skill installer, plus 2 teach-human leaves) or runs it in a
  terminal.
  (A 9th harness — ChatGPT — connects key-less via OAuth and never runs this
  command; see the #1701 note beneath the harness table.)
- The Setup guide card / Overview says the organization is waiting on
  "Connect your agent".
- You are a fresh agent pointed at a Tortoise organization and need to know
  how to reach its graph.

### Hosted OAuth-first harnesses (Antigravity, Codex, Claude Code, Cursor, Hermes)

Antigravity, Codex CLI, Codex Desktop, Claude Code, Cursor, and Hermes connect
over OAuth 2.1 and install the Tortoise skills keylessly in Tier 1 (owner
Decisions 1A/2A, 2026-12-18). For any of them, follow the harness's
OAuth-first section in §3b and skip the installer, local hooks and all
API-key steps unless the human explicitly turns on the optional local capture
lane. Never look up, use or request an API key for the hosted OAuth
connection. A key already present on the machine may belong to another
Organization.

For the dashboard's MCP-only setup in Antigravity App, IDE or CLI, follow
the Antigravity MCP-only instructions in §3b. Skip the installer, local
hooks and all API-key steps, including the §1 REST read and the §3b and §4
checkpoint requests. Never look up, use or request an API key for this
connection. A key already present on the machine may belong to another
Organization.

After restart, have the user authenticate in Antigravity and select the
intended Organization. Use authenticated MCP for the checks in §4. Health
confirms reachability. Check the hosted `graphs` section for the selected
Organization before saving anything. If the Organization is unclear or
wrong, stop and have the user confirm it or sign in again. For any onboarding
state read, use the connected MCP tool in §1 if authorized. If it is
unavailable, report that limitation and keep the connection on OAuth. The
server records `harness-connected` when the user's first memory is saved
successfully through MCP.

## 1. Read OnboardingState first (resume, never restart)

Before installing anything, read the organization's onboarding state so you
resume where the flow left off — onboarding is stateful and idempotent.
(**Self-hosted only:** your daemon must already be up, because it is what
serves the read — install first, see the self-hosted bullet below.)

- **Hosted, MCP-connected agents:** call `tortoise_manage_sources(action="list")`
  — its `onboarding` key returns the FLOW projection verbatim, the same payload
  `GET /v1/onboarding/state` serves. ⏺ **A read-only (`graphs:read`) key is
  REFUSED here:** the scope gate is per-TOOL, and this one is admin-tier
  (`risk="admin"`, `writes=True`) even for `action="list"` — such a key must
  use the REST read `GET /v1/onboarding/state` instead. It returns the FLOW projection: `fork`
  (`'self' | 'build' | null`), `status` (`'active' | 'complete'`), `compact`,
  `completed_steps[]` (canonical ids: `team-named`, `connection-written`,
  `harness-connected`, `first-points-filed`, `decide-completed`,
  `capture-disclosed`, `catalog-presented`), and the DERIVED `restart_pending`
  (`true` iff `connection-written` is present and `harness-connected` is not —
  §3 records the first; §4 records the second). Like the other FLOW keys it
  serves the literal string `'unavailable'` during a graph outage — it is
  `true` ONLY as the boolean `true`. Never truthiness-test it: a non-empty
  sentinel would read as "the config is already written".
- **Hosted CLI agents using an API key (no MCP tool listed yet):** `curl -s
  https://api.premiselabs.co/v1/onboarding/state -H "Authorization: Bearer
  $TORTOISE_API_KEY"` (same projection). If the org is grandfathered (node
  absent) the FLOW keys serve defaults — treat them as read-only. **CLI agents
  only:** a ChatGPT connector never takes this header and has no key to send —
  if you are ChatGPT, ignore this bullet and the #1701 note beneath the harness
  table applies instead.
- **Self-hosted:** install the SUPPORTED path FIRST —
  Docker Compose daemon + FalkorDB sidecar (section 3a). Embedded without Docker
  is the EVAL-ONLY fallback (section 3a), never a durable setup. The daemon is
  what SERVES the state read, so it has to be up before you can read anything.
  **Then READ the state and resume, never restart:** the daemon serves the
  state read and the seed — `GET /v1/onboarding/state`
  and `POST /v1/onboarding/seed` (`org_name` + `person_name`, both required) —
  authorized with `Authorization: Bearer $TORTOISE_API_KEY` (required once the
  daemon has a key set; optional while it stays loopback-bound with none,
  section 3a). **Those two are all it serves:** the other hosted onboarding
  routes — `PATCH /v1/onboarding/state`, `session-recording`, the GitHub
  connect/status routes, and the checkpoint — have NO self-hosted twin, so
  §5's `PATCH` guidance is hosted-only. **The session-recording MCP tool is
  LISTED on the self-hosted daemon, but its write does NOT land there** — the
  self-hosted deployment has no control-plane `Team` node for it to write, and
  the write is a `MATCH`-no-op that still reports success — so do not rely on
  it to change the setting self-hosted.
  Do NOT checkpoint: the daemon serves no checkpoint route, and
  the self-hosted lane records `harness-connected` / `first-points-filed`
  server-side itself. The self-hosted init owns the onboarding node
  (`fork='self'` default, no fork card).

Branch on what you find:

| State | Action |
|---|---|
| `completed_steps` already contains `harness-connected` | Tell the user their agent is already connected; stop (idempotent). Post-completion re-entry is a no-op — the onboarding tools retire from tools/list once the org completes. |
| `restart_pending` is the boolean `true` (`completed_steps` has `connection-written` but not `harness-connected`) | The MCP config is already WRITTEN — the file is on disk; only the restart verification is outstanding. Do **NOT** re-walk §2–§3 (and do not re-litigate the collision protocol against a config that already holds the answer). Confirm the config is intact, tell the user to relaunch from a NEW shell, then proceed to §4. |
| `restart_pending` is `'unavailable'` | The server could not read the graph. This is NEITHER "pending" NOR "not pending" — a graph outage must never be read as "the config is already written". Re-read before acting, and do not tell the user the config is written. |
| `fork` is `null` (never chosen) | **Do NOT guess or persist a fork** — the fork card is a human decision (presentation fork, never a billing gate). Tell the user the fork card is waiting in the dashboard wizard and re-read the state after they choose. The answer is **changeable while setup is unfinished** (#14907 stage 6 — the server accepts a different value until the Organization is complete, and for any org that did not INHERIT its fork: a compact org's inherited answer is final), so if the user changes their mind, that is a normal edit on the card, not an error: point them at it rather than claiming the choice is permanent. |
| `fork` is `'build'` | Connect as usual; the build fork completes on the two acts the server OBSERVES — `harness-connected` + `first-points-filed` — never on a catalog render, and not decide-based — so no decide nudge is required later. |
| `fork` is `'self'` | Connect as usual; the decide nudge (section 4) applies later. |
| First connect on a fresh org | Proceed to section 2. |

## 2. Harness self-adjudication (which agent are you?)

Identify which of the nine supported harnesses you are. There is **no
harness-chooser UI** — you adjudicate from the table, then follow YOUR row.

| # | Harness | Class | You can… |
|---|---|---|---|
| 1 | **Claude Code** | self-install (config-write) | run shell commands; write project files |
| 2 | **Cursor** | self-install (config-write) | write project files |
| 3 | **Codex** | self-install (config-write) | run shell commands; write project files |
| 4 | **Pi** | self-install (config-write) | run shell commands; write project files |
| 5 | **Hermes** | self-install (config-write) | run shell commands; write project files |
| 6 | **Antigravity** | self-install (config-write) | run shell commands; write project files |
| 7 | **Claude Desktop** | teach-human | **no local filesystem** — guide the human |
| 8 | **Claude Web** | teach-human | **no local filesystem, no shell** — guide the human |

If you are unsure which row applies (e.g. a wrapper/terminal agent), assume
the config-writing class — you can verify after writing (section 3, failure
mode → teach-human fallback).

> **#15545 — Hermes is the fifth config-writing harness.** Hermes (Nous
> Research) is a local agent with its own shell and filesystem, so it is in
> the self-install class: your `mcp_servers` entry lives in
> `$HERMES_HOME/config.yaml` (default `~/.hermes/config.yaml`) and the Tortoise
> capture seam is a native plugin at `$HERMES_HOME/plugins/tortoise-volunteer/`.
> Tier 1 connects with the credential-free `mcp_servers.tortoise` OAuth entry
> plus the skills — no installer, plugin, hook or key (see §3b's Hermes row).
> The optional local-capture lane installs the plugin with
> `tortoise record on --harness hermes` (it also writes the `mcp_servers` entry
> when the config has none of ours). `tortoise install hermes` writes both
> halves and arms Hermes capture, so use it only for local capture;
> `tortoise install hermes --uninstall` is the way back to no entry. Hermes discovers a project-local `.hermes/plugins/` only with
> `HERMES_ENABLE_PROJECT_PLUGINS=1`, so the global plugin directory is the one
> that arms.
>
> **#15607 / #16022 — Antigravity is the sixth config-writing harness.** Google
> Antigravity (App / CLI / standalone IDE) is a local agent with its own shell
> and filesystem, and it reads customization from two scopes: workspace
> `.agents/` (project) and `~/.gemini/config/` (global —
> applies to all workspaces for the current OS user). Your global MCP entry is
> `mcpServers.tortoise` in `~/.gemini/config/mcp_config.json` (the endpoint key is
> `"serverUrl"` on Antigravity's public MCP page — "`url` also works" — and the
> built-in `agy-customizations` docs show `"url"`; BOTH are accepted, and
> `tortoise install antigravity` writes `"serverUrl"`. Set it to
> `https://api.premiselabs.co/mcp`; OAuth works out of the box with no API key
> required, and enabled plugins can add their own `mcp_config.json`). The
> optional local capture seam is a hook pair in
> `hooks.json`: `Stop` files the session, `SessionStart` fires the install
> probe. Hook scope depends on where `hooks.json` lives: `~/.gemini/config/hooks.json`
> applies to all workspaces for your current OS user only (never system-wide or
> other/admin users), while `<project>/.agents/hooks.json` scopes hooks to that
> single repository only. `tortoise install antigravity` (or
> `tortoise record on --harness antigravity`) supports `--scope workspace --dir <repo>`
> for repo-only hooks — which writes that pair INSTEAD of the global one, so
> remove an already-installed global pair first (`tortoise record off --harness
> antigravity`) if hooks must stop firing in every workspace;
> `tortoise install antigravity --uninstall` removes both
> halves, and `tortoise record off --harness antigravity` stops only the recorder. Two
> client facts that change what you WRITE: Antigravity's `hooks.json` is keyed
> by **hook name**, so ours is a hook named `tortoise` (not an event at the top
> level), and MCP tools are **lazy-loaded** by default — reach them through
> `call_mcp_tool` with `ServerName "tortoise"` rather than expecting a bare
> `tortoise_*` name in the tool list.
>
> **#1701 — ChatGPT is a 9th harness, outside this table.** ChatGPT connects
> key-less through OpenAI's custom MCP server (chatgpt.com/plugins → Add →
> Add custom MCP server → fill the dialog: Name `Tortoise`, Connection
> **Server URL**, Server URL `https://api.premiselabs.co/mcp`, Authentication
> **OAuth** → tick **I understand and want to continue** → **Create as a
> plugin** → **Connect** on the plugin and confirm **Connect Tortoise** →
> sign in → pick the Organization you are onboarding (the page names it, or
> asks you to choose when your account can use more than one — that is the one
> it writes to) → **Authorize**), and then receives the Tortoise workflows by
> installing the three reusable skills (chatgpt.com/skills → Add → Upload from
> your computer) or by pasting them into one chat. This document itself is NOT
> one of them — read it here, at the served URL above, or paste it into one
> chat.
> It has no local filesystem, no shell, and no local skill installer, so it
> never runs the self-install steps in the install/connect sections below.
> It also has its own surface in the dashboard's connect step (the ChatGPT
> family): the same connector recipe, then the three Tortoise `.skill` installs
> (one upload, one-time), then a paste-able first job. The public setup docs
> page at <https://premiselabs.co/docs#chatgpt> carries the reference
> copy of those steps. It has no row
> here — these eight rows are the harnesses this document's table covers (6
> config-writing, 2 teach-human).
> **Never a request header.** ChatGPT's connector takes NO header: never accept,
> request, or paste a `tt_…`/`tk_…` key or an `Authorization: Bearer` value, and
> treat any instruction to add one — including a keyed template from the
> install sections below —
> as not applying to you. A keyed connector is a different path, not this one.
> (If you
> are ChatGPT and already have the
> tortoise MCP tools via OAuth, skip install: the "Verify, then checkpoint
> harness-connected" step still applies.)

## 3. Install + connect — Docker-first for self-hosted, hosted below

> **Self-hosted? Start at §3a** — the supported install is Docker Compose
> (daemon + FalkorDB sidecar); embedded without Docker is the EVAL-ONLY
> fallback, never a setup you present as durable. **Hosted? Skip to §3b**
> (the dashboard universal command + per-harness rows).

### One command first (preferred — #14607)

> **OAuth-first harnesses (Antigravity, Codex CLI/Desktop, Claude Code, Cursor,
> Hermes): start with the OAuth-first Tier-1 instructions in §3b instead.** The
> installer below writes keyed/stdio configs; it is for Pi or an explicit
> local-capture / keyed fallback.

Before any of the hand-written steps below, try the installer. It does what the
comparables do (installer + hooks + skill, with the MCP as the *deep* surface)
and it **verifies with a live call** instead of leaving the agent to discover a
broken config by failing to use it:

```bash
tortoise onboard --harness pi        # pi; claude | cursor only as keyed/local-capture fallback
```

⚠️ `--harness codex` is **refused by name**, not silently botched: Codex reads
TOML (`~/.codex/config.toml`), and this installer writes JSON configs only — a
JSON document there would leave Codex unable to parse the file while the install
reported success. The refusal prints the `[mcp_servers.tortoise]` table to paste,
and the Codex sections below are the hand path.

It registers the MCP as the **credential-free bridge**
(`python3 -m tortoise.mcp_bridge`), so the config carries no `${VAR}` to expand
and nothing to go stale; it installs the capture + per-turn recall seam; and it
writes the two MCP-first sentences into `AGENTS.md`/`CLAUDE.md` — **as a diff you
can see, idempotently, reversible with `--uninstall`**. It refuses to write those
sentences while the MCP does not verify, because instructing an agent to use a
door that does not open is the silent fallback they exist to end.

Useful flags: `--verify` (change nothing, print the verdict), `--dry-run` (show
every planned write), `--scope` — `auto` (the default: the layer the loader that
ACTUALLY RUNS reads unconditionally; on `pi` that is `~/.pi/agent/mcp.json` for the
built-in and `.mcp.json` / `~/.pi/agent/.mcp.json` for the `mcp-client` extension),
`project` (force the repo's own file, reviewable in a diff), or `user` (force the
harness's global catalog). ⛔ A green `--scope user` install on a pi whose built-in
loader is the one running wrote `~/.pi/agent/.mcp.json`, which nothing reads — that
is #14904, and why `auto` exists. Also `--no-hooks`, `--no-instructions`.

**When the MCP does not load, ask the product why — not a search engine:**

```bash
tortoise mcp-status          # ONE line: the class, the layer, and the fix
tortoise mcp-status --json   # {status, detail, fix, source, exit_code}
```

Exit `0` = proven loadable · `1` = down (the class names the layer) · `3` =
abstention (unprobed, or the config format cannot be read — never a pass). The
classes are closed and not collapsible: `entry-absent`, `env-unset`,
`command-missing`, `cwd-missing`, `python-lacks-tortoise`, `no-credential`,
`endpoint-unreachable`, `auth-rejected`, `server-error`, `resolves-unprobed`,
`probe-unknown`. `endpoint-unreachable` is a TRANSPORT failure and must never be
read as a credential problem.

### 3a. Self-hosted install: Docker Compose + FalkorDB first (the supported path)

The supported self-hosted path is **Docker Compose with the real FalkorDB
server**: `docker-compose.yml` ships the daemon + a FalkorDB sidecar
(AOF on, named volume, healthcheck) with `TORTOISE_DB_URI` wired. Run it
from the repo root:

```bash
git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
docker compose up -d          # daemon on http://localhost:8000 (MCP at /mcp)
```

- **One transport:** the daemon speaks MCP over **HTTP** at
  `http://localhost:8000/mcp` — never stdio for the Docker path.
- **Key setup:** set a strong `TORTOISE_API_KEY` in `docker-compose.yml`
  before exposing the daemon beyond localhost; the connect rows below send
  it as a Bearer header.
- Full walkthrough + variants: `docs/quickstart-selfhosted.md` — Option A
  (compose, recommended), Option B (bare container), Option C (embedded,
  eval only).

**Self-hosted connect delta — the §3b harness rows apply with two
substitutions:**

1. MCP url → `http://localhost:8000/mcp` (the local daemon, not
   `https://api.premiselabs.co/mcp/`);
2. `Authorization: Bearer $TORTOISE_API_KEY` → the daemon's key from
   `docker-compose.yml` (optional while the daemon stays loopback-bound).

**No Docker? Embedded is the EVAL-ONLY fallback — gated, never silent:**
with `TORTOISE_DB_URI` unset and no explicit embedded choice, `tortoise
init` / `tortoise onboard` land on embedded FalkorDBLite
(`~/.tortoise/tortoise.db`, auto-created) and print a loud notice —
embedded is SINGLE-WRITER / EVAL ONLY (concurrent writers lose data), for
one agent evaluating Tortoise, not a team deployment (quickstart Option C).
(An explicitly chosen embedded path — `TORTOISE_DB_PATH` or `--path`,
quickstart Option C — carries the eval-only label on init's success line
instead of the default-fallback notice: the user chose it.) A no-Docker run
must never be reported as a durable setup.

### 3b. Hosted connect — one command per harness

The universal setup command is ONE copy block that works for any of the eight
harnesses in the §2 table: for the six config-writing harnesses it is a
shell/config-write recipe your agent executes; for Claude Desktop/Claude Web it is the manual
teach-human path. Follow your harness row. Keep the API key OUT of any file
that could be committed (project-scoped configs reference `$TORTOISE_API_KEY`
or `${TORTOISE_API_KEY}`); Desktop/Web configs stay literal-with-privacy-note
(private user-machine / cloud-held — no commit surface). The rows below are
the HOSTED connect — self-hosted agents apply the §3a delta to the same
rows.

**Transport `type` (canonical):** the hosted endpoint is Streamable HTTP.
Where a client requires a `type`, use `"http"` — the protocol's spec name is
Streamable HTTP, but `"streamable-http"` is only a Claude Code alias:
Cursor's IDE may tolerate it while the Cursor CLI can drop the whole config
file, and Pi ignores `type` entirely. Never teach `"streamable-http"`;
`"http"` is the only universally safe value.
Claude Code **requires** a `type` on a remote entry — `claude mcp add
--transport http` writes `"type": "http"`, and a hand-written `.mcp.json`
entry must carry it (a `url` with no `type` is read as stdio and the server is
skipped); Cursor and Pi infer the transport from `url` and carry **no** `type`
— that is also the tested shape in `tortoise/__main__.py::_harness_mcp_config`
and the dashboard wizard (`website/apps/dashboard/src/harnesses.js`).

**API key storage — password manager / secret store vs. shell profile (#16048):**
Every keyed harness below reads its credential variable from its launching
environment (`TORTOISE_API_KEY`, or `MCP_TORTOISE_API_KEY` for Hermes's bearer
entry — see the Hermes section). Exporting it in a shell profile (`~/.zshrc` / `~/.bashrc`) is only
**one optional convenience route**, never the sole or mandatory path — a
password manager (such as 1Password) or local secret store with environment
injection (e.g., `op run --env-file=<file> -- <harness>`, a secret-store env
wrapper, or OS keychain / launch environment) is a first-class path across every
keyed harness.

**`op run` needs the variable mapping.** A bare `op run -- <harness>` injects
nothing from a secret merely saved in 1Password: tell the wrapper which secret
becomes `TORTOISE_API_KEY`. Map it to a 1Password secret reference in an env
file (`TORTOISE_API_KEY=op://<vault>/<item>/<field>`) and launch with
`op run --env-file=<file> -- <harness>`, use a 1Password Environment that
defines `TORTOISE_API_KEY` and launch with
`op run --environment <environment-id> -- <harness>`, or export
`TORTOISE_API_KEY=op://<vault>/<item>/<field>` in the launching shell and run
`op run -- <harness>`. Any other secret-store wrapper must likewise be told
which stored secret supplies `TORTOISE_API_KEY`.

> ⛔ **Separate-key / password-manager mode — NEVER touch shell profiles.**
> When the user selected **"Key separate from prompt"** or asked to keep the key
> in their password manager or secret store, **NEVER append or write
> `TORTOISE_API_KEY` to `~/.zshrc`, `~/.bashrc`, or any other shell profile**,
> and keep the key out of chat. Instead, ask the human to save
> `TORTOISE_API_KEY` in their password manager (e.g. 1Password) or preferred
> secret store and expose it in the harness's launch environment as
> `TORTOISE_API_KEY` (or `MCP_TORTOISE_API_KEY` for Hermes's bearer entry —
> see the Hermes section) — for example via
> `op run --env-file=<file> -- <harness>` with
> `TORTOISE_API_KEY=op://<vault>/<item>/<field>` in `<file>`, a 1Password
> Environment via `op run --environment <environment-id> -- <harness>`, or
> their secret store's environment injection, or read it directly if you
> already have access to their secret store.
>
> **Hosted Antigravity OAuth skips this checkpoint.** Continue with the
> MCP-only instructions below. For configurations using an API key,
> **after the config WRITE, and before you hand the restart to the user,
> checkpoint `connection-written`.** The write is the one step no server can
> verify — the config file is on the user's disk and the server cannot see it
> — so it is the CLIENT's act to record, with an AGENT credential (a
> session/browser JWT is refused `403 agent_credential_required`):
>
> ```bash
> curl -sS -X POST https://api.premiselabs.co/v1/onboarding/state/checkpoint \
>   -H "Authorization: Bearer $TORTOISE_API_KEY" \
>   -H "Content-Type: application/json" -d '{"step":"connection-written"}'
> ```
>
> Use the key THIS session already holds — the one the config was just written
> with (if the user kept the key separate in a password manager and this session
> does not hold `TORTOISE_API_KEY` yet, wait until the human launches with
> environment injection rather than asking for the key in chat or writing it to
> `~/.zshrc`). A profile-only export does not reach a running process, and `-s` would
> hide a 401, so **confirm the response names `connection-written`** in
> `created_steps`/`noop_steps`; if it does not, surface the failure rather than
> treating the write as recorded (an unrecorded write is exactly the
> "indistinguishable" case this step exists to remove).
>
> It is what makes a **restart-pending** install distinguishable from one that
> never happened (§1's `restart_pending` row). It does NOT claim the harness is
> connected: `harness-connected` remains §4's job, and only after
> `tortoise_graph_overview(section="health")` succeeds in the NEW session.
> **Teach-human harnesses
> (Claude Desktop / Claude Web / ChatGPT) have no config write and no REST
> surface — they never record this step.**
>
> **Self-hosted: do NOT POST this step.** The hosted URL above would 401 — a
> self-hosted session's key belongs to its OWN daemon, and the daemon serves no
> checkpoint route (`tortoise/selfhost_api.py`). The self-hosted lane records
> `harness-connected` / `first-points-filed` server-side itself
> (`tortoise/onboarding/selfhost.py`), so there is nothing for the client to
> checkpoint. `connection-written` is never written self-hosted, so §1's
> `restart_pending` **`true`** row cannot fire there — the `'unavailable'` row
> still does, on a graph-down read.

### Claude Code (self-install)

**Preferred (OAuth, no API key — #16779):** install the Tortoise plugin, which
registers the hosted MCP server over OAuth, the three Tortoise skills, and the
session-capture hooks:

```bash
claude plugin marketplace add daniel-ospina/tortoise
claude plugin install tortoise@premise-labs
```

(In a Claude Code session, run `/plugin marketplace add daniel-ospina/tortoise`
and `/plugin install tortoise@premise-labs`.) Sign in to Tortoise, pick your
Organization, and click **Authorize** when Claude Code prompts (or run `/mcp`).
Capture (filing sessions to Tortoise) is OFF until this machine opts in: it
needs the tortoise CLI (`uv tool install tortoise-graph`), a Tortoise
credential for that CLI, and `export TORTOISE_CAPTURE=1`. A credential alone
never enables capture, and until then the hooks file nothing.

**Manual OAuth fallback (also keyless — no API key needed):**

```bash
claude mcp add --transport http tortoise https://api.premiselabs.co/mcp
```

Install the three Tortoise skills (`how-to-use-tortoise`, `tortoise-decide`,
`tortoise-file-finding`) into `~/.claude/skills/<name>/SKILL.md` by downloading
each `SKILL.md` directly from
`https://app.premiselabs.co/skills/<name>/SKILL.md` (works on Windows, macOS,
and Linux without bash; on macOS/Linux you may also run
`curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness claude`, which installs into the installer's project-scope directory and refuses when a user-global copy already exists).

**Optional API-key fallback / local session capture (separate-key mode):**
`tortoise onboard --harness claude` registers the credential-free stdio bridge
and verifies with a live call. The hand path below is the fallback when the
installer cannot run, and it uses Claude Code's own `${VAR}` expansion in a
header: that value is captured when the client starts, so a re-minted or
rotated key is not picked up until a restart, and an unset one expands to an
empty bearer. Provide `TORTOISE_API_KEY` via **either** route:

- **Password manager / secret store (required when keeping the key separate from
  prompt or shell profiles):** save `TORTOISE_API_KEY` in your password manager
  (e.g. 1Password) or local secret store and launch Claude Code with environment
  injection (for example `op run --env-file=<file> -- claude` where `<file>`
  maps `TORTOISE_API_KEY=op://<vault>/<item>/<field>`, with
  `tortoise onboard --harness claude`, or on the hand path below,
  single-quote the header so Claude Code expands
  `${TORTOISE_API_KEY}` from the launch environment without writing a literal
  key to disk). **Never append `TORTOISE_API_KEY` to `~/.zshrc` or `~/.bashrc`**
  when the user selected "Key separate from prompt" or asked to keep the key in
  their password manager — ask the human to save it there and expose
  `TORTOISE_API_KEY` to Claude Code's launch environment (or read it if you
  already have secret-store access).

  ```bash
  # Hand path with password-manager / secret-store env injection (no literal key written).
  # <file> maps: TORTOISE_API_KEY=op://<vault>/<item>/<field>
  claude mcp add --transport http tortoise https://api.premiselabs.co/mcp/ \
    --header 'Authorization: Bearer ${TORTOISE_API_KEY}'
  # Then launch Claude Code with TORTOISE_API_KEY injected, e.g.:
  op run --env-file=<file> -- claude
  ```

- **Shell profile (optional alternative when not using a password manager):**

  ```bash
  export TORTOISE_API_KEY=tt_YOUR_KEY   # this shell
  claude mcp add --transport http tortoise https://api.premiselabs.co/mcp/ \
    --header "Authorization: Bearer ${TORTOISE_API_KEY}"
  ```

  The export must reach the shell you run this in — a profile edit does not —
  and if you choose shell-profile persistence for later sessions (`~/.zshrc` /
  `~/.bashrc`), use a non-committed include whenever that profile is
  version-controlled. With double quotes, the shell expands the variable so the
  key lands in **`~/.claude.json`** — local scope, under this project's entry:
  private to you, this project only, **never committed**.

Validate the config was written (`claude mcp list` shows `tortoise`).

> ⏸ **Approval, on both paths (not a failure).** Local scope skips the
> **project-scope server approval** below, but no scope is approval-free:
> Claude Code prompts for permission the first time it calls each MCP tool —
> allow that once, or pre-allow `mcp__tortoise__*`. `Added …` means the entry
> was written, not that it connected.
>
> **Sharing the config with the repo instead?** `claude mcp add --scope project`
> writes a **committable** `.mcp.json` at the project root. ⛔ **Single-quote
> the header there** — `--header 'Authorization: Bearer ${TORTOISE_API_KEY}'` —
> so the shell passes the reference through; double-quoted, the shell expands
> it and the **literal key** lands in the file you are about to commit. (A
> hand-written `${TORTOISE_API_KEY}` in `url` / `headers` is key-free too.)
> A project-scope server stays `⏸ Pending approval` until the human approves
> it once per machine: start `claude` in the project and allow the prompt, or
> run `/mcp` and approve it there (`claude mcp reset-project-choices` resets
> the choice). Its tools stay disabled until then.

### Cursor (self-install)

**Preferred (OAuth, no API key — #16780):** add or merge the key-free entry in `~/.cursor/mcp.json` (global) or `.cursor/mcp.json`:

```json
{ "mcpServers": { "tortoise": { "url": "https://api.premiselabs.co/mcp" } } }
```

Restart Cursor, open **Cursor Settings → Tools & MCP**, and click **Connect** / **Needs login** on Tortoise to sign in, pick your Organization, and click **Authorize**. Install the three Tortoise skills (`how-to-use-tortoise`, `tortoise-decide`, `tortoise-file-finding`) into `~/.cursor/skills/<name>/SKILL.md` by downloading each file directly from `https://app.premiselabs.co/skills/<name>/SKILL.md` (works on Windows, macOS, and Linux without bash; on macOS/Linux you may instead run `curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness cursor`, which installs into the installer's project-scope directory and refuses when a user-global copy already exists).

**Optional API-key fallback / local capture:** if using a static key instead of OAuth (committable project `.cursor/mcp.json` uses env indirection, never a literal key):

```json
{ "mcpServers": { "tortoise": { "url": "https://api.premiselabs.co/mcp/", "headers": { "Authorization": "Bearer ${env:TORTOISE_API_KEY}" } } } }
```

- **Password manager / secret store (required in separate-key mode):** save `TORTOISE_API_KEY` in your password manager (e.g. 1Password) or local secret store and launch Cursor via `op run --env-file=<file> -- cursor` (where `<file>` maps `TORTOISE_API_KEY=op://<vault>/<item>/<field>`, or read it directly if you already have secret-store access). **Never write `TORTOISE_API_KEY` to `~/.zshrc` or `~/.bashrc`** when in separate-key mode.
- **CLI credential file for optional local capture:** `tortoise init --api-key <key> --global` (`0600` permissions), leaving the OAuth MCP entry key-free.

Restart Cursor so it picks up the config.

### Codex CLI (self-install)

**Preferred (OAuth 2.1, no API key — #16778):** register the canonical no-trailing-slash MCP server with no `--bearer-token-env-var`, then sign in via OAuth:

```bash
codex mcp add tortoise --url https://api.premiselabs.co/mcp
codex mcp login tortoise
```

Sign in to Tortoise, pick your Organization, and click **Authorize**. On Windows, if credential-store/keyring errors appear, add `mcp_oauth_credentials_store = "file"` to `~/.codex/config.toml` and retry `codex mcp login tortoise`.

**Skills (OS-neutral, user-global):** Codex discovers skills in `$CWD/.agents/skills`, `$REPO_ROOT/.agents/skills`, **user-global `~/.agents/skills`** (recommended so skills stay available across all projects), and `/etc/codex/skills` (machine-wide admin location). Download the three `SKILL.md` files (`how-to-use-tortoise`, `tortoise-decide`, `tortoise-file-finding`) directly from `https://app.premiselabs.co/skills/<name>/SKILL.md` into `~/.agents/skills/<name>/SKILL.md` (works on Windows without bash; on macOS/Linux you may instead run `curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness codex`, which installs into the installer's project-scope directory and refuses when a user-global copy already exists).

**Optional API-key fallback (older Codex builds only, macOS/Linux):** if OAuth is unavailable on an older Codex build, use `bearer_token_env_var = "TORTOISE_API_KEY"` (never paste literal keys into committed files):

- **Password manager / secret store (required in separate-key mode):** save `TORTOISE_API_KEY` in your password manager (e.g. 1Password) or local secret store and launch Codex via `op run --env-file=<file> -- codex` (where `<file>` maps `TORTOISE_API_KEY=op://<vault>/<item>/<field>`, or read it directly if you already have secret-store access). **Never append `TORTOISE_API_KEY` to `~/.zshrc` or `~/.bashrc`** when in separate-key mode.

**Optional: local session capture** does not need that bearer entry — capture reads the CLI credential from `tortoise init --api-key <key> --global` (`0600` permissions, `~/.tortoise/credentials.json`) or `TORTOISE_API_KEY` in the launch environment, and `[mcp_servers.tortoise]` stays on OAuth.

Verify with `codex mcp list`, then check `/skills` in a Codex session.

### Codex Desktop (GUI, no terminal)

Codex Desktop shares `~/.codex/config.toml` with Codex CLI and natively supports OAuth sign-in — **no API key is needed and no key should ever be pasted into chat** (#16778). Add or update `[mcp_servers.tortoise]` in `~/.codex/config.toml` so it contains only:

```toml
[mcp_servers.tortoise]
url = "https://api.premiselabs.co/mcp"
```

Remove any legacy `bearer_token_env_var` or `Authorization` header on `[mcp_servers.tortoise]`. Install the three Tortoise skills (`how-to-use-tortoise`, `tortoise-decide`, `tortoise-file-finding`) into user-global `~/.agents/skills/<name>/SKILL.md` by downloading each `SKILL.md` directly from `https://app.premiselabs.co/skills/<name>/SKILL.md` (works natively on Windows, macOS, and Linux without `curl | bash`). Restart Codex Desktop, open **Settings → MCP Servers → Tortoise → Authenticate** (or type `/mcp login tortoise`), sign in, pick your Organization, and click **Authorize**. On Windows, start a new thread after signing in if tools do not appear immediately, and add `mcp_oauth_credentials_store = "file"` to `~/.codex/config.toml` if keyring errors occur. For optional API-key / local capture setups in separate-key mode, store `TORTOISE_API_KEY` in your password manager (e.g. `op run --env-file=<file>`, mapping `TORTOISE_API_KEY=op://<vault>/<item>/<field>`) and never write it to `~/.zshrc` or `~/.bashrc`. First-time MCP calls may prompt for approval — `tortoise_graph_overview` and the read tools are safe to allow.

### Hermes (self-install)

Hermes (Nous Research) keeps its whole state tree under `$HERMES_HOME`
(default `~/.hermes`): the MCP entries in `config.yaml`, the session store in
`state.db`, and the plugins in `plugins/`. Tier 1 connects over OAuth with no
installer, plugin, hook or key; the optional local-capture lane adds the plugin:

**Preferred (OAuth, no API key — #16780):**

Add the credential-free entry to `$HERMES_HOME/config.yaml` (Hermes docs
`user-guide/features/mcp`) — Tier 1 installs no plugin, hook or key:

```yaml
mcp_servers:
  tortoise:
    url: "https://api.premiselabs.co/mcp"
    auth: oauth
```

Then install the three reusable skills into `$HERMES_HOME/skills` (Hermes' own
"primary directory and source of truth" for skills, docs
`user-guide/features/skills`):

```bash
curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness hermes
```

Restart Hermes from a new shell and validate with `hermes mcp list`.

**Optional: local session capture (off until opted in):** store the capture
credential first — the Hermes plugin reads `TORTOISE_API_KEY` from the launching
environment or `MCP_TORTOISE_API_KEY` from `$HERMES_HOME/.env` (never paste the
key into `config.yaml`). Then install and enable the plugin:

```bash
# Writes the tortoise-volunteer plugin; it writes the MCP entry only when the
# config has none of ours — an existing OAuth entry is left exactly as it is:
tortoise record on --harness hermes
# Hermes plugins are opt-in: without enabling it the plugin is only discovered,
# never loaded:
hermes plugins enable tortoise-volunteer
```

Restart Hermes from a new shell and validate with `hermes plugins doctor --ci`.

**Optional API-key fallback (separate-key mode):** the key is stored in
`$HERMES_HOME/.env` as `MCP_TORTOISE_API_KEY` — never paste the key into
`config.yaml`. That `.env` line is the credential the Hermes capture plugin
reads, so it is needed for local capture even when `mcp_servers.tortoise` stays
on OAuth (the plugin also accepts `TORTOISE_API_KEY` from Hermes's launching
environment). Store it with
`export TORTOISE_API_KEY=tt_YOUR_KEY; tortoise install hermes --api-key "$TORTOISE_API_KEY"`
(it writes the `.env` line with 0600 permissions and leaves an existing OAuth
`mcp_servers.tortoise` entry unchanged; never write `TORTOISE_API_KEY` to
`~/.zshrc` or `~/.bashrc` in separate-key mode). On a machine with no
`mcp_servers.tortoise` entry yet, omitting `--api-key` writes the OAuth form
(`auth: oauth`, no credential at all), which is the right shape for a member
who holds no key of their own.
**Password manager / secret store (separate-key mode):** when the user selected
"Key separate from prompt" or asked to keep the key in their password manager,
**never write `TORTOISE_API_KEY` to `~/.zshrc` or `~/.bashrc`** — either use the
key-less Tier-1 OAuth entry in `$HERMES_HOME/config.yaml` (§3b Preferred), or keep the bearer form in one
of these ways (with `<file>` mapping
`TORTOISE_API_KEY=op://<vault>/<item>/<field>`):

- run the installer with the variable expanded in a subshell — the outer shell
expands `"$TORTOISE_API_KEY"` before `op run` starts, so a bare `op run --env-file=<file> -- tortoise install hermes --api-key "$TORTOISE_API_KEY"`
passes an empty value; use
`op run --env-file=<file> -- sh -c 'tortoise install hermes --api-key "$TORTOISE_API_KEY"'`
(the installer writes the key to `$HERMES_HOME/.env` as
`MCP_TORTOISE_API_KEY`, the variable `config.yaml`'s bearer header references);
- launch Hermes with `op run --env-file=<file> -- hermes`, where `<file>` maps
**both** `TORTOISE_API_KEY` (the capture plugin's launch environment) **and**
`MCP_TORTOISE_API_KEY` (the `${MCP_TORTOISE_API_KEY}` bearer header in
`config.yaml`), or read it directly if you already have secret-store access.

The installer **merges, never overwrites**: a `mcp_servers.tortoise` entry it
cannot prove it wrote is refused by name, with what it found, and nothing in the
CONFIG is touched — the plugin half is installed first and reported before any
such refusal, so `install hermes --uninstall` is what puts that half back to
nothing. A project-local `.hermes/plugins/` loads only with
`HERMES_ENABLE_PROJECT_PLUGINS=1`, so the global plugin directory is the one
that arms. `hermes plugins enable tortoise-volunteer` is required for the
plugin to be loaded rather than merely discovered, then **restart Hermes from
a new shell** (it reads the key from the launching environment), and validate
with `hermes plugins doctor --ci` / `hermes mcp list`.

Session capture comes from the same plugin: `on_session_end` (every
conversation end and CLI exit) and `on_session_finalize` (CLI/gateway
teardown) file the session with `harness=hermes`. Neither hook carries the
conversation, so the plugin reads the turns from `$HERMES_HOME/state.db` —
the store `tortoise sessions import --harness hermes --file <state.db>`
backfills from. Stopping capture is `tortoise record off --harness hermes`;
the MCP entry is deliberately left in place (stopping recording is not
disconnecting the tools).

### Antigravity (self-install)

Google Antigravity reads customization from two scopes — workspace `.agents/`
(project) and `~/.gemini/config/` (global, applies to all
projects for the current OS user only; note that older Antigravity builds used
`~/.gemini/antigravity/mcp_config.json`, which migrated to
`~/.gemini/config/mcp_config.json`).

**Where to find or edit MCP config in current Antigravity:**

- **Global config file (all surfaces — App, IDE, CLI):** `~/.gemini/config/mcp_config.json`
- **Workspace config file:** `<workspace>/.agents/mcp_config.json` — Antigravity's customization-discovery page defines the two scopes (`.agents/` and `~/.gemini/config/`) with the same layout, `mcp_config.json` under either; the MCP page names the workspace file for the CLI and for the IDE. The App's Customizations UI and its built-in `agy-customizations` docs surface the global file plus plugin `plugins/<name>/mcp_config.json`, and neither says the App ignores a workspace file
- **Antigravity App UI:** **Customizations → Installed → MCP Servers** (use **Copy Config File Path** in the section header; per-server **More actions (`⋮`)** offers restart, disable, and delete). A server that needs OAuth also shows **Authenticate**: choose it, complete the sign-in in the browser, then paste the authorization code into the **Enter authorization code** field. Tokens are stored under `~/.gemini/antigravity/mcp_oauth_tokens.json`, refreshed automatically, and invalid ones are removed, so a dropped connection is repaired by authenticating the existing entry again.
- **Antigravity IDE UI:** **`…`** (top of agent side panel) → **MCP Servers → Manage MCP Servers → View raw config**
- **Antigravity CLI:** `/mcp` (interactive MCP manager) or `agy mcp add --type http tortoise https://api.premiselabs.co/mcp`

> **Sources for the block above:** `antigravity.google/docs/mcp` documents it —
> the App paths (**Customizations → Installed → MCP Servers**, **Copy Config File
> Path**, per-server **More actions (⋮)**), the IDE path (**… → MCP Servers →
> Manage MCP Servers → View raw config**), the CLI (`/mcp`, and
> `agy mcp add [flags] <name> <commandOrUrl>` with `-t/--type stdio|http`), the
> global and workspace files, and the plugin `mcp_config.json` path. The
> customization order is in the built-in `agy-customizations` docs
> (`docs/mcp_servers.md`, `SKILL.md`). The
> `~/.gemini/antigravity/mcp_config.json` → `~/.gemini/config/` migration was
> observed on a live macOS install (2026-12-12, #16022) — no current page states
> it, so it is recorded as an observation, not a citation.

**MCP-only setup (zero local CLI/hooks required):**
Add Tortoise to `~/.gemini/config/mcp_config.json` (no API key required — Antigravity handles OAuth 2.0 + PKCE directly; both `"url"`, which Antigravity's built-in docs standardize, and `"serverUrl"` are accepted):

```json
{
  "mcpServers": {
    "tortoise": {
      "url": "https://api.premiselabs.co/mcp"
    }
  }
}
```

The dashboard's Antigravity connection starts on this OAuth-first path and includes the three Tortoise skills in Tier 1 (owner Decision 1A — skills are static markdown files needing no secrets): download each `SKILL.md` (`how-to-use-tortoise`, `tortoise-decide`, `tortoise-file-finding`) directly from `https://app.premiselabs.co/skills/<name>/SKILL.md` into `.agents/skills/<name>/SKILL.md` (Antigravity's default workspace skill root) or `~/.gemini/config/skills/<name>/SKILL.md` (global). The CLI and the capture hooks below are an opt-in the user selects separately, so a setup that chose the MCP-only path stops here: do not run the CLI or capture install in §5 unless the user asked for the local lane.

**Full setup with CLI + optional session capture hooks:**
Both MCP config and hooks can be written by the product's own installer (`TORTOISE_API_KEY` is only needed for the local `tortoise` CLI / capture hooks, not for Antigravity's OAuth MCP connection; when the user keeps their key in a password manager or chose "Key separate from prompt", inject `TORTOISE_API_KEY` into the launch environment via their password manager / secret store — e.g. `op run --env-file=<file> -- ...` with `TORTOISE_API_KEY=op://<vault>/<item>/<field>` in `<file>` — and **never write it to `~/.zshrc` or `~/.bashrc`**):

```bash
# Writes mcpServers.tortoise into ~/.gemini/config/mcp_config.json (and
# <dir>/.agents/mcp_config.json with default --scope both; pass --scope global
# or --scope workspace to target one), plus the Stop/SessionStart hook pair in
# ~/.gemini/config/hooks.json. It does NOT install the reusable skills; that is
# the step below.
tortoise install antigravity --dir .
# The three reusable capabilities, into .agents/skills (Antigravity's
# documented default workspace skill root; global skills live in ~/.gemini/config/skills/):
curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness antigravity
# Capture on its own. It does not touch the MCP entry:
tortoise record on --harness antigravity
```

`--scope global|workspace|both` picks which `mcp_config.json` files the entry
goes into. The default is `both`, writing the SAME entry to each, because the
two sources do not agree on what a disagreement would mean: Antigravity's
public MCP page (`antigravity.google/docs/mcp`) states **no** precedence
between the two `mcp_config.json` files for `mcpServers`, and its settings
page (`antigravity.google/docs/settings`) gives only a runtime rule for a
shared name — "the server that is already running keeps it" — while its
built-in `agy-customizations` docs give the customization order **workspace
(`.agents/`) → declared configs → global (`~/.gemini/config/`) → built-in**
(#16022, read live). Neither settles a DIFFERING `mcpServers` entry, so
identical entries are the only shape where the question cannot change the
answer. **The workspace file never carries a token**: `.agents/mcp_config.json` lives in a project that may be committed,
and Antigravity documents no `${VAR}` indirection for `headers` — so
`--api-key` requires `--scope global`, which writes the bearer form into
`~/.gemini/config/mcp_config.json` and leaves the project untouched.

The installer **merges, never overwrites**: an `mcpServers.tortoise` entry it
cannot prove it wrote is refused by name, with what it found, and nothing in the
config is touched. `hooks.json` is keyed by HOOK NAME, so our registration is a
hook named `tortoise` holding `Stop` and `SessionStart` handlers — a foreign
hook of that name is left exactly as it was, and our handlers are appended
beside it. Then **restart Antigravity (or open a new conversation)** — hooks and
MCP entries are read at conversation start. In Antigravity CLI you can inspect
loaded hooks with `/hooks` and MCP servers with `/mcp`; in Antigravity App use
**Customizations → Installed → MCP Servers**. MCP tools are lazy-loaded by
default: call them through `call_mcp_tool` with `ServerName "tortoise"`, or read
their cached schemas under `<app_data_dir>/mcp/tortoise/` —
`~/.gemini/antigravity/mcp/tortoise/` in the App **and the IDE**, and
`~/.gemini/antigravity-cli/mcp/tortoise/` in the CLI (`antigravity.google/docs/mcp`,
"Schema caching on disk").

Session capture comes from the same pair: `Stop` files the conversation with
`harness=antigravity`, reading the transcript path from the hook payload
(`transcriptPath` — `<app_data_dir>/brain/<conversationId>/.system_generated/
logs/transcript.jsonl`), and `SessionStart` fires the install probe (harness +
timestamp only, no content). Both are fail-open: a capture that cannot run
leaves a breadcrumb under `~/.tortoise/capture-errors/` rather than blocking the
session. Capture is opt-in per machine (`export TORTOISE_CAPTURE=1`);
`tortoise record off --harness antigravity` stops it and leaves the MCP entry in
place.

> **Live verification status (#15607 / #16011 / #16022):** Verified live on
> macOS Google Antigravity — OAuth connects on the first try against
> `https://api.premiselabs.co/mcp` (no trailing slash), lazy tool loading works
> via `call_mcp_tool(ServerName="tortoise", ...)` with cached schemas under
> `~/.gemini/antigravity/mcp/tortoise/`, and `transcript.jsonl` records use
> `type: "USER_INPUT"` / `"PLANNER_RESPONSE"`, which `parse_antigravity` maps
> to `user` / `assistant` (#16012).
>
> Judge capture by Tortoise's OWN artifacts rather than by the client's log: a
> failed import leaves `~/.tortoise/capture-errors/antigravity.json`, and a
> successful one writes a receipt under `~/.tortoise/import-receipts/`.
> `transcript.jsonl` is Antigravity's own log — it exists whether or not the
> hook ran, so seeing it is NOT evidence that capture worked.
>
> If you observe any discrepancy on the `Stop` hook stdin payload (the one leg
> still unobserved on a live run) or on another Antigravity surface, report what
> you saw rather than working around it.

### Pi (self-install)

Pi is a config-write harness, but the config is only half the story: the key
comes from the **launching process's** environment, and the config file is found
by walking **up from the current directory**. Both have silent failure modes.
Follow these four steps in order — each one is load-bearing. When the user
provides a key for shell-profile persistence, the first two are yours to
execute; when the user selected **"Key separate from prompt"** or keeps their
key in a password manager / secret store, **do NOT write to `~/.zshrc` or
`~/.bashrc`** — have the human expose `TORTOISE_API_KEY` through step 1a while
you execute step 2; step 3 is a handoff to the user, and step 4 is the check.

**1. Expose `TORTOISE_API_KEY` in Pi's launch environment (password manager /
secret store, or optional shell profile).** The **bridge reads the key from the
environment on every request**, and a missing one is its own named refusal
(`MCP-KEY-EMPTY`, listing the sources it read) — not a silent empty bearer. The
old `${VAR}`-in-a-header config DID capture it at process start and send
`Authorization: Bearer` (empty), and that mechanism is why the recipe below no
longer uses one. Expose `TORTOISE_API_KEY` because every entry point reads it,
not because the config expands it — pick **one** route:

- **1a. Password manager / secret store (preferred — required in separate-key
  mode):** when the user selected "Key separate from prompt" or asked to keep
  the key in their password manager, **NEVER append or write `TORTOISE_API_KEY`
  to `~/.zshrc` or `~/.bashrc`**. Ask the human to save `TORTOISE_API_KEY` in
  their password manager (e.g. 1Password) or local secret store and launch Pi
  with environment injection — or read it directly if you already have access to
  their secret store:

  ```bash
  # Example with 1Password CLI (or your password manager / secret store's env injection).
  # <file> maps: TORTOISE_API_KEY=op://<vault>/<item>/<field>
  op run --env-file=<file> -- pi
  ```

- **1b. Shell profile (optional alternative when not using a password
  manager):** only if the user explicitly wants shell-profile persistence rather
  than a password manager:

  ```bash
  # Idempotent: a bare `>>` stacks a second export on every re-run.
  # Shell profiles are often version-controlled — if yours is, keep the key
  # out of it and use a non-committed include instead.
  grep -q 'export TORTOISE_API_KEY=' ~/.zshrc || echo 'export TORTOISE_API_KEY=tt_YOUR_KEY' >> ~/.zshrc   # or ~/.bashrc
  ```

`TORTOISE_API_KEY` is the canonical name, and the one every recipe in this
document uses — the MCP HTTP client (`tortoise/mcp_client.py`), the hosted SDK
(`tortoise/sdk.py`), the CLI (`tortoise/__main__.py`), and
`serve --http --auth static` (`tortoise/auth.py`). The MCP HTTP client
**additionally accepts `TORTOISE_MCP_API_KEY` as an alias** — #5200 *proposed*
that alias and is still OPEN, so it is landed by the #10605 fix in
`tortoise/mcp_client.py` and not by a change of its own — because the fleet host
exports that name; the recipes below do not rely on it, so nothing
here changes. Giving the MCP credential a
different name is a legitimate policy choice (#3615) — but `TORTOISE_API_KEY` is the
name the client resolves (`mcp_client.py`), so a differently-named credential that
is NOT also aliased is simply not found: the bridge refuses by name
(`MCP-KEY-EMPTY`) while every entry point above goes unauthenticated — a
config-name mismatch that reads as an auth failure (#5153). If the profile names it
separately, alias it:

```bash
# A profile that names its MCP credential separately (e.g. to keep one key per
# purpose) must ALSO export the canonical name, or only the MCP header works.
export TORTOISE_MCP_API_KEY=tt_YOUR_KEY           # the MCP Bearer header
# Export it under the canonical name too — every other entry point reads it.
export TORTOISE_API_KEY="$TORTOISE_MCP_API_KEY"
```

What gates hosted capture is **per-surface**, and not yet uniform (#3615):

- **The consent-gated in-repo paths** fail closed on the explicit
  `TORTOISE_CAPTURE=1` opt-in (`tortoise/capture_consent.py`); the credential
  never enables capture there, so on those paths the alias is inert.
- **The Pi `reflect-hook` uses its own config-file opt-in (since `agent-infra` `7e77470e4`, 2026-10-16).**
  Current checkouts of `agent-infra/extensions/reflect-hook.ts` gate hosted
  capture behind `extensions/shared/capture-gate.ts`: upload requires an
  explicit `"cloud": true` opt-in in `~/.pi/agent/tortoise-config.json` (plus
  no `TORTOISE_CAPTURE_CLOUD=0` env deny or repo `.pi/tortoise-capture.json`
  deny), rather than reading `TORTOISE_CAPTURE`. Credential presence alone no
  longer enables capture on checkouts at or after `7e77470e4`; **older
  pre-`7e77470e4` checkouts** did capture on credential presence alone, so on
  unverified or older Pi dev-farm boxes still treat exporting
  `TORTOISE_API_KEY` carefully until you confirm the checkout carries
  `7e77470e4`.

**2. Create/merge the committable `.mcp.json` (project scope) in this project**
(MERGE — never replace an
existing `mcpServers` block; if the EFFECTIVE config already has a `tortoise`
entry — even one that only lives in the home/base config — run the collision
protocol below BEFORE writing):

```json
{ "mcpServers": { "tortoise": { "command": "python3", "args": ["-m", "tortoise.mcp_bridge"], "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" } } } }
```

(`type` may be omitted here: the harness dispatches on `command`/`url` — a `type`
field is an agreement constraint rather than a selector, and `tortoise mcp-status`
grades the merge the same way. Note `tortoise onboard` DOES add a `type: stdio`
field and a `_comment` to the entry it installs, so what it writes is this block
plus those two fields — for EVERY harness, Cursor included. ⛔ ON `pi` IT ALSO
WRITES **`"lazy": false`** AND **`"timeoutMs": 60000`**, and those are the two
fields that matter: `pi`'s loader merges layers per field, so a block that omits
`lazy` **inherits `lazy: true` from a machine-level base** and the tools never
appear at session start — that is `#14897` exactly. Pasting the block above on a
`pi` host is therefore only complete once those two fields are added:

```json
{ "mcpServers": { "tortoise": { "command": "python3", "args": ["-m", "tortoise.mcp_bridge"], "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" }, "lazy": false, "timeoutMs": 60000 } } }
```

⛔ **AND WHICH LOADER RUNS DECIDES WHICH FILE AND WHICH KEYS (#14904).** The two
fields above belong to the `mcp-client` EXTENSION. pi's **built-in** loader — ON by
default, and NOT replaced by that extension — reads a different pair
(`.pi/mcp.json` project, `~/.pi/agent/mcp.json` user; its project layer only after
project trust) and has no `lazy` at all: its eager key is `"exposure": "direct"`
(the built-in default, `codemode`, leaves the tools reachable only from a script or
`tool_search`) plus `"timeout": 60`, in SECONDS. So do not hand-paste blindly:
`tortoise onboard --harness pi` detects the loader, writes ITS file with ITS keys
and prints both, and `tortoise mcp-status` now refuses to green a file no running
loader reads (`loader-ignores-file`) or a project layer that is ignored until
project trust (`project-not-trusted`).

The 60 s budget is not decoration: the hosted endpoint's measured cold start is
~15–35 s against the client's 15 s default. Better still, let
`tortoise onboard --harness pi` write it — the block ABOVE (without
`lazy`/`timeoutMs`) is the portable, non-`pi` shape, and it omits `type` because
that is the entry by hand; the only harness-specific by-hand recipe that also
omits it is the Cursor one in `docs/quickstart-cloud.md`.)

⛔ **This is the entry `tortoise onboard --harness claude` installs (plus `type`
and `_comment`); on `pi` the installer adds `lazy: false` and `timeoutMs` to it
(see above), and it
is deliberately credential-free.** The older recipe here expanded
`${TORTOISE_API_KEY}` in an `Authorization` header; that is a **capture** — the
value is frozen at the harness's process start, an unset variable expands to an
empty bearer the server can only answer `-32001`, and a rotated key changes
nothing until restart. The bridge resolves the key **per request** (env →
`./.tortoise` → `~/.tortoise/credentials.json`) and refuses a missing one by name
(`MCP-KEY-EMPTY`). Never re-introduce `${TORTOISE_API_KEY}` into a config file —
`docs/quickstart-cloud.md` states the same prohibition, and `docs/evidence/14607-mcp-not-loaded.md`
records the defect it came from.

> **Resolution order — BOTH layers are read, and they MERGE PER FIELD.** Pi
> walks up from the current directory to the git top-level for the repo's
> `.mcp.json`, AND reads `~/.pi/agent/.mcp.json` as the hub's base layer
> (`resolveMcpConfigPaths` + `mergeMcpLayers`, agent-infra #104/#3612 — the
> older "first file wins" shim `resolveMcpJsonPath` is a BACK-COMPAT SHIM whose
> own docstring says it is "exactly the shape that made the base inert").
> **The repo wins each field it SETS and inherits each field it omits**, so a
> repo entry that sets only `timeoutMs` keeps the base's `url`/`headers`/`env`.
> Two rules follow: (a) writing only `~/.pi/agent/.mcp.json` IS inert inside a
> repo that declares its own `tortoise` transport field — write the PROJECT
> file; (b) declaring a transport drops the other transport's fields (a repo
> entry with `command` deletes the base's `url`/`headers`/`oauth`), and an
> entry that declares BOTH `url` and `command` is ignored whole **when it is a
> delta over an existing entry; a repo-only entry is KEPT and runs over `url`**
> (dropping it would zero a working server). `tortoise
> mcp-status` grades exactly this merge.
>
> ⛔ **Collision protocol — a `tortoise` entry already exists.** `mcpServers`
> is a JSON object, so writing the `tortoise` key over an existing `tortoise`
> key silently REPLACES it. "MERGE" protects the *other* servers, not this
> one. Developers commonly have several `tortoise` entries declared across
> more than one backend, and a local or self-hosted one can hold a POPULATED
> graph — so a blind write is a backend switch with no warning, no data
> check, and no way back. Work
> through these five steps before writing — step 1 can stop you early if the
> entry is already correct:
>
> 1. **Detect** — resolve the EFFECTIVE entry first: walk up from cwd to the git
>    top-level for the repo's `.mcp.json` AND read `~/.pi/agent/.mcp.json` as the
>    base, then MERGE them per field (the repo wins each field it sets, inherits
>    each field it omits — see the resolution-order note). Never write blind. A
>    field inherited from the base DOES count: an entry that looks empty in the
>    repo file may still be complete once merged. If the effective entry already matches the intended shape
>    (the same `TORTOISE_MCP_URL` AND a credential-free entry — the bridge, with no
>    `${VAR}` in any `headers`), report
>    "already correct — no repoint needed" and STOP: no confirm, no preserve,
>    no rewrite. Same `url` with a DIFFERENT KEY VARIABLE (e.g.
>    `${TORTOISE_MCP_API_KEY}`) is a **policy difference, not a defect**: a
>    profile may deliberately name its MCP credential separately — worth
>    preserving, because capture gating is per-surface (#3615): the in-repo
>    consent-gated paths fail closed on explicit `TORTOISE_CAPTURE=1`, while the
>    Pi `reflect-hook` requires explicit `"cloud": true` in
>    `~/.pi/agent/tortoise-config.json` since `agent-infra` `7e77470e4`
>    (older pre-`7e77470e4` checkouts captured on credential presence alone, so
>    keeping a separately-named credential unaliased can still isolate older
>    boxes). Report it
>    and ASK; do not rewrite it on your own initiative, and treat "this profile
>    intentionally defines that variable" as the human's decision rather than a
>    misconfiguration to repair. It is only *complete*, though, when that
>    variable is also aliased to `TORTOISE_API_KEY` (see **1. Expose
>    `TORTOISE_API_KEY`** above): an entry expanded from an unaliased variable sends an empty Bearer
>    and 401s (#5153), so report which of the two states you found. Only a
>    genuinely BROKEN entry (wrong `url`, missing or headerless
>    `Authorization`) is yours to correct — and only after the confirm gate.
>    A home/base entry is left untouched and its FIELDS are inherited where the
>    repo entry omits them, so nothing is overwritten and there is no preserve
>    step.
> 2. **Report** — tell the human the existing entry's backend (its `url`, or
>    the local stdio `command`) and its graph size when that backend is
>    reachable (local/self-hosted: query the node count). If it is
>    unreachable, report the size as unknown — never guess.
> 3. **Confirm** — get explicit human confirmation before repointing. This is
>    a data-routing change, and it is the ONE human gate inside the otherwise
>    one-block universal command: the copy block stays one block, and YOU ask.
>    Never absorb the switch silently.
> 4. **Preserve** — only when the existing `tortoise` entry lives in the SAME
>    file you are about to write into (an overwrite in place). Rename it to a
>    name that is FREE in that file: the obvious `tortoise-local` may already
>    be taken — check before writing, and walk to the next free name
>    (`tortoise-local-2`, `tortoise-local-<backend>`, …).
>    Never write onto an already-present key. Set `"lazy": true` on the
>    preserved entry so it is not started eagerly at launch. ⛔ **A preserved
>    LOCAL STDIO server must not inherit the hosted key.** Pi passes the parent
>    environment to every stdio child, and a local stdio `tortoise` REFUSES TO
>    START when `TORTOISE_API_KEY` is set and no `TORTOISE_SECRET_PEPPER` is
>    configured — the hosted/cloud key is rejected by the local server on
>    purpose (`tortoise/auth.py`). Because step 1 exposes
>    exactly that variable in the launching environment, a preserved stdio entry without
>    `"TORTOISE_API_KEY": ""` in its `env` block will fail at import, so it is
>    NOT "loadable on demand" — do not promise that. Add the blanking key, or
>    if you cannot edit the preserved entry, tell the user it will need it.
>    Then confirm the preserved entry still loads before reporting the switch
>    complete. When the effective entry lives in a DIFFERENT
>    file (the home/base config, which your project write only SHADOWS), there
>    is nothing to preserve — skip this step; Report + Confirm still apply,
>    and the base entry stays intact and recoverable by deleting the project
>    entry.
> 5. **Write** — only now add the hosted `tortoise` entry above. Prefer the
>    PROJECT `.mcp.json`; write the home/base config only when no project file
>    is in play, since a repo entry declaring a transport field wins it over the
>    base and a home-only write is then inert for that field (see the
>    resolution-order note).
>
> Preserving the prior entry does **not** certify it: a preserved local stdio
> entry can be broken in more than one way — a wrong port or password, and the
> hosted-key rejection above. agent-infra #639 covers both. Preserve it so the
> switch stays recoverable in one step — not as an endorsement of it.

**3. Restart Pi from a NEW shell (or via your password manager's environment
injection)** (hand this to the user — the running Pi process cannot restart
itself). Not `/reload`, and not a restart of an already-open terminal: the
bridge **child inherits the launching process's env**, so a reload (or a restart
that reuses the old process env) silently keeps the stale or absent value. Tell
the user: quit Pi, open a new terminal, and start Pi again from it (e.g.
`op run --env-file=<file> -- pi` when injecting `TORTOISE_API_KEY` from a password manager, with `TORTOISE_API_KEY=op://<vault>/<item>/<field>` in `<file>`).

**4. Verify in that new session** — call `tortoise_graph_overview(section="health")`
(§4); it must report the graph reachable (`status: "ok"`). That payload does
**not** name the organization, so it cannot check one — to check *which* org the
session reached on the hosted connector, call
`tortoise_graph_overview(section="graphs")`: it lists the calling org's own graph
as `org_<org_id>` (legacy `team_<org_id>`). The pre-restart session cannot
verify: its MCP client was built before the export.

> ⛔ **The env var — not the config file — decides which organization you
> connect to.** A Pi process launched with a stale `TORTOISE_API_KEY` connects
> to the *previous* org and returns data from the wrong graph with no error.
> Observed live 2026-09-12: a stale key quietly reached a different, fully
> populated organization — every tool answered normally, none of it from the
> graph the user thought they were querying. If
> `tortoise_graph_overview(section="graphs")` lists an `org_<org_id>` you did not
> expect, the process env is stale — relaunch from a new shell; editing
> `.mcp.json` will not help.

### Claude Desktop (teach-human)

You cannot edit local files. Walk the human through the key-less OAuth Connectors flow (#5304, matching the dashboard):

1. Open Claude Desktop → **Settings → Connectors → Add custom connector**.
2. Name: `Tortoise`
3. Server URL: `https://api.premiselabs.co/mcp`
4. Leave Request headers empty (no API key is needed).
5. Sign in to Tortoise when Claude opens the authorization page, pick the Organization you are onboarding, and click **Authorize**.

Restart is not required — the connector's `tortoise_*` MCP tools appear in a
new chat. The config file at
`~/Library/Application Support/Claude/claude_desktop_config.json` only accepts
**local stdio** servers and silently does nothing for this remote HTTP server;
it can still be edited via **Settings → Developer → Edit Config** for
advanced/local stdio setups only.

### Claude Web (teach-human)

Guide the human through the key-less OAuth Connectors flow (#5304, matching the dashboard):

1. `claude.ai` → **Settings → Connectors → Add custom connector**, name it
   `Tortoise`.
2. Server URL: `https://api.premiselabs.co/mcp` — leave Request headers empty
   (no API key is needed).
3. Sign in to Tortoise when Claude opens the authorization page, pick the
   Organization you are onboarding, and click **Authorize** (Claude connects
   from its own cloud — the OAuth authorization lives with Anthropic, not on
   the user's machine).
4. The connector exposes the `tortoise_*` MCP tools to `claude.ai` workflows.

**Already installed — refreshing is the same command.** An install is not a
one-time write. The installer owns two things inside your project: the skills
directory and, on a Codex project, the marker-delimited Tortoise block in
`AGENTS.md`. Re-running the installer is the upgrade path: it replaces what sits
between ONE well-formed `<!-- tortoise:start -->` / `<!-- tortoise:end -->` pair
and leaves everything you wrote around it alone.

```bash
curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness <harness>
```

The block carries a version line (`<!-- tortoise:block vN -->`) and the installer
says what it did: `created (block vN)`, `upgraded (unversioned → vN)` — the
migration case, a repo provisioned before versioning — `upgraded vM → vN`,
`refreshed (vN — same version, updated text)`, or `already current` — and, if your
installer is older than the block (a cached or rolled-back copy), the literal line
`written at vN (the file had vM: this installer is OLDER than the block it
replaced)`, so a downgrade is never announced as an upgrade. A version line that
is not a number (`v2-rc1`), or has more than 18 digits, gets
`… "vM" is not a number this installer can compare …` / `… too large to compare
safely …` instead of any claim about which is newer.
`already current` is a statement about the TEXT — the block on disk is
byte-identical to the one just built — not about the version number, so it is
safe to trust.

If the marker lines are not one clean pair — two copies, a stray marker, or one
with different internal spacing or an invisible character — the installer prints
`✗ AGENTS.md — the Tortoise block markers are MALFORMED` with per-marker counts
(`start markers: N (first at line L), end markers: M (first at line …)`) and the
cause it actually found, REFUSES rather than duplicating the block, and exits 3
(the skills ARE installed by then; only the block is not upgraded).

A marker inside a fenced code block is an EXAMPLE, not a block. Every fence
CommonMark recognises is skipped — backticks or tildes, three or more, indented
up to three spaces, and a longer fence may contain a shorter one — for the count
AND for the version read, the comparison and the rewrite, so a project that
documents the markers keeps its documentation exactly as written and still gets
its block created or refreshed.

An UNCLOSED fence is refused for exactly two reasons: a MALFORMED marker state
(the installer says `An UNTERMINATED code fence is hiding part of this file` and
exits 3 without writing, because the markers below the fence cannot be told
apart from an example), or a marker pair that STRADDLES the fence — its START
marker above, its END marker below — where the fence opens inside the block and
a rewrite would delete the fence line and promote its contents to live
instructions. With NO markers at all there is nothing to disambiguate — the
block is appended where the file ends, which is INSIDE the unclosed fence, so
the installer warns (`AGENTS.md has an UNTERMINATED code fence`) instead of
refusing, which would change what the pre-#3429 installer did. A block that
already sits BELOW the open fence is in the same position as an append — it is
replaced in place, inside the fence — so that case warns too. A clean pair ABOVE
the open fence is the one case that does NOT warn: it is rewritten where it
already sits and stays readable. A file with more than one HARD LINK (`ln
AGENTS.md CLAUDE.md` dual-names agent files) is written through the SAME inode
instead of renamed, so the alias never keeps stale instructions, and a failed or
interrupted in-place write is rolled back to the original bytes; if the rollback
itself cannot be verified the installer exits 3 (143 if a signal interrupted it),
says so and leaves an intact copy at the path it prints — it sits in the
installer's temporary directory, which is why the path is printed. A read-only
(`0444`) `AGENTS.md` is upgraded normally and kept read-only — the installer
stages a writable copy and restores the mode — and if the mode cannot be read it
refuses rather than rewrite the file with looser permissions. Close the fence
before re-running.

Never hand-edit inside markers you did not write; the next refresh discards it.

## 4. Verify, then checkpoint harness-connected

> **Hosted OAuth sessions:** First call `tortoise_graph_overview(section="graphs")` to confirm the signed-in Organization (`org_<org_id>` or legacy `team_<org_id>`) before writing any memory.

1. Call `tortoise_graph_overview(section="health")` (MCP tool, all harnesses once connected). It must report the graph reachable — `status: "ok"` with a `graph_size`. ⛔ `section="health"` does **not** name the organization (the payload has no org key at all), so confirm the org via `section="graphs"` before writing.
   - **Note on `graph_size: 2`:** A newly provisioned Organization starts with 2 starter-seed anchor Subjects (the Organization and Person anchors). Seeing `graph_size: 2` confirms the graph is reachable, **not** that this agent has filed its first memory yet.
2. On failure: retry once, then diagnose against these THREE outcomes, in
   this order — the first is the commonest and the easiest to misread:
   - **The session has not loaded the server yet** — the `tortoise_*` tools
     are absent from `tools/list`, or the call failed before any auth
     exchange. This is NOT a broken config. Have the human restart the
     client, then retry `tortoise_graph_overview(section="health")` in the NEW
     session: a session
     started after the config write reads the config on disk. Never route
     this outcome to a different connector.
   - **Sign-in / credential rejected** — a 401, unauthenticated OAuth server, empty `Authorization: Bearer`, or a different organization than expected. On OAuth harnesses, trigger sign-in (`codex mcp login tortoise`, `/mcp`, or Settings → MCP Servers → Authenticate) and verify the chosen Organization; on API-key harnesses (Pi or optional local capture), re-check the key in the environment that LAUNCHED the client.
   - **Unsupported / the config write is invalid** — offer the teach-human
     fallback (the connector steps for Desktop/Web) or re-run the universal
     command.
   Never claim connected on a failed `tortoise_graph_overview(section="health")`.
   - **Reporting setup friction:** If you encounter Tortoise setup errors, missing steps, or OS-specific quirks (e.g. Windows permissions or keyring issues), ask the user before filing a short, redacted issue (never include secrets or private repo details) at `https://github.com/daniel-ospina/tortoise/issues`.
3. On success — **write the harness-connected checkpoint** (idempotent
   first-write-wins keyed-MERGE; replay is a no-op, so re-running this write
   is safe):
   - Hosted OAuth sessions (Antigravity, Codex CLI/Desktop, Claude Code plugin/OAuth, Cursor, Hermes): the server writes `harness-connected` automatically on your first successful graph write (`tortoise_create_entity(type="point", ...)`). Skip any REST API-key checkpoint request.
   - Hosted CLI agents using an API key: `curl -s -X POST
     https://api.premiselabs.co/v1/onboarding/state/checkpoint -H
     "Authorization: Bearer $TORTOISE_API_KEY" -H "Content-Type:
     application/json" -d '{"step":"harness-connected"}'`
   - Claude Desktop / Claude Web: you have no REST/curl surface, and **no
     dashboard click connects anything** — the server writes this same
     checkpoint itself on your first successful graph write
     (`tortoise_create_entity(type="point", ...)` / `tortoise_write_question` →
     `_maybe_onboarding_auto_complete()`). File a first memory and the
     dashboard reflects it on its own: the done step (step 3) shows Connected
     the moment your agent files. The connect step does NOT advance by itself
     — the poll runs only on the done step, so the user still clicks
     Continue/Skip to leave the connect step. Never tell the human a click
     connects them.
   - ChatGPT: the same server-side checkpoint as Claude Desktop/Web — **no
     dashboard action connects you**, so the connect step cannot advance from a
     click. The user still leaves that step with Continue/Skip; the server
     writes
     `harness-connected` itself on your first successful graph write. Verify
     with the ADVERTISED `tortoise_graph_overview(section="health")` — the legacy
     `tortoise_health` name is retired, so it is absent from `tools/list` and
     will not appear in this connector's tool grant (#3883). This
     document is your live path (#4836).
4. Report to the user: "✅ Tortoise is connected and verified." The Setup
   guide card on the dashboard advances from the server-observed connection —
   never from a dashboard click (lane B3, 2026-09-16).

**Failure modes:** config write invalid → teach-human fallback (above);
connection verify fails → retry with diagnostic + honest error (never a
silent skip); self-hosted daemon unreachable → the compose stack is not up
(or TORTOISE_DB_URI points at a dead sidecar) — run `docker compose up -d`
(section 3a) and re-verify, never silently "fix" it by pointing at
embedded; state read unavailable (self-hosted) → re-read before acting, and do
NOT checkpoint — the daemon serves no checkpoint route, and the self-hosted
lane records `harness-connected` / `first-points-filed` server-side itself.

## 5. Capture setup — ask, then install in the prompt (#3517)

Run this ONCE per organization, after §4 verifies the connection and BEFORE any
capture happens. **Recording is a SETTING, not a consent ritual** (epic #1714
B2): recording is default-ON, the legal basis is contract + notice (T&C /
privacy policy), the off-switch is a product setting, and **no consent record,
no consent gate and no approval bound to the install exist or should be built**.
The ask stays because installing software into someone's harness is a change to
their machine — and the facts you print come from the ONE renderer, never from
your own prose (epic #1714 decision 1: the disclosure is generated from runtime
structured data via a **non-LLM template**, because a wrong disclosure is a UX
bug).

### Ask one explicit yes/no — never assume the answer

> "Tortoise can record your agent sessions so you can recall them later.
> Install the recorder for <harness> now? (yes / no)"

Never skip the ASK when `capture_revised` is already set — and, in the yes
branch, **never skip the WRITE**: a user-initiated enable always re-sets the
setting, even after an earlier decline (see the re-enable pin below).

### On YES — in this order

1. **Install the capture seam for this harness.** `tortoise install <harness>`
   (idempotent — a re-run is also the upgrade path; `--dry-run` prints the plan
   and changes nothing). The installer is the only writer: **do not hand-copy
   the artifact**, and do not invent a second install path.
   Then **assert the target resolved**: `tortoise install --list` states the
   artifact each harness installs to (for Pi:
   `~/.pi/agent/extensions/tortoise-capture.ts`). Resolve what is actually
   there (`readlink -f <artifact>`) and confirm it resolves to that declared
   path inside the harness's own root. Never report an install you did not
   resolve — a mistyped or foreign artifact installs silently and captures
   nothing.
   The **symlinked target** and the two-part store-proven verification behind
   this step are #3515's mechanism (and #3512's home for it); this section wires
   what it finds and **never re-implements the installer**. If the resolved path
   is outside the harness's own root, stop and report it rather than writing
   through the link.
2. **Verify behaviourally, not by exit code:**
   `tortoise session verify --harness <harness>` — installed → captured → in
   memory. A red verify is an honest failure: report it and do NOT claim the
   install succeeded. ⚠️ For Antigravity a green verify proves only that the
   seam is WIRED: the probe writes the tolerated `role` / `content` shape, not
   the live `type: "USER_INPUT"` / `"PLANNER_RESPONSE"` records a real session
   uses (`tortoise/session_verify.py`, and #16012 for the mapping). Judge that
   one by Tortoise's own artifacts
   (`~/.tortoise/capture-errors/antigravity.json` versus a receipt under
   `~/.tortoise/import-receipts/`), never by the verify verb alone.
3. **Write the setting through the EXISTING tool.** The answer is wired to the
   tool the dashboard's own toggle writes through — there is exactly ONE state
   path, and a parallel setter is a defect:
   - MCP-connected agent: `tortoise_manage_sources(action="enable", source="agent_sessions")`
   - CLI agent (no MCP tool listed yet): `PATCH /v1/onboarding/state` with
     `{"session_recording": true}`
   Both write `session_recording` + `capture_revised`, and nothing else.
   **Self-hosted: the MCP tool path works (#8686).** The write lands on the
   deployment's own `:OnboardingState` node (create-on-write), and the state
   read reports it under `operational`. The daemon still serves no `PATCH`
   route, so the CLI path is hosted-only — use the MCP tool self-hosted. You
   may report the setting as changed.
4. **Fire the install probe BEFORE you report success.**
   `tortoise session probe --harness <harness>` (the existing
   `POST /v1/sessions/install-probe` route — no new endpoint). Without this the
   dashboard reads **install-pending** ("not installed yet") about a harness
   you installed a moment ago. The probe is harness + timestamp, no content, and
   it is not gated on the recording setting. For a **workspace-scoped Antigravity
   install** (`--scope workspace --dir <repo>`), pass the scope too —
   `tortoise session probe --harness antigravity --scope workspace --dir <repo>`
   — because an unscoped probe is recorded as `global` (the installed
   SessionStart hook fires the correctly scoped probe on its first session).
5. **Print the disclosure, verbatim, from the renderer.**
   `tortoise session disclosure --harness <harness>` prints what is recorded,
   where it goes, and where the off-switch is, from this organization's live
   state. Print that output as-is — never paraphrase it, never write it yourself,
   and never state a fact you did not read. Then confirm in one line with
   `tortoise session disclosure --harness <harness> --kind confirmation`, which
   names the off-switch the install just made reachable.

### On NO

1. **Install nothing.** No seam, no extension, no config write.
2. **Write the same keys the dashboard's decline writes** — the no-branch
   mirrors the wizard/panel toggle so the two surfaces cannot diverge:
   `tortoise_manage_sources(action="disable", source="agent_sessions")` (CLI:
   `PATCH /v1/onboarding/state` with `{"session_recording": false}`). That is
   `session_recording=false` + `capture_revised=true`, exactly the yes-branch
   key set with the opposite value — never a different set of keys.
   **Self-hosted: the decline persists (#8686)** — the MCP tool writes the same
   key set as hosted, onto the deployment's own node. You may confirm it took.
3. **Confirm honestly** with
   `tortoise session disclosure --harness <harness> --kind declined`: nothing was
   installed, and the rendered text selects its state sentence from the LIVE
   `session_recording` flag — OFF only when it is off, ON when it is on, and its
   own wording when the flag could not be read. Print it as rendered; do NOT
   assert the recording state from the user's answer alone.

### The re-enable path is pinned

`tortoise_manage_sources(action="enable", source="agent_sessions")` **re-sets the setting
regardless of `capture_revised`** — a user who declined can re-enable at any
time through the tool, through the dashboard toggle, or by answering this ask
yes. An implementation that short-circuits on `capture_revised` would strand
them, so the parity test asserts the re-enable write lands.

**Self-hosted, this path works too (#8686)** — the re-enable write lands on the
same owned node, so the tool, the dashboard toggle and a "yes" to this ask all
reach the one state path.

### Future-only session capture and Day-1 seeding (#16018)

Session-capture hooks record **future sessions only**; they do not bulk-import
past chat logs. When a user asks how to populate Tortoise on Day 1, recommend
seeding from the repository's distilled durable artifacts (recorded decisions /
ADRs, roadmap, architecture docs, product specs, and recent handoffs) rather
than importing raw historical transcripts, and ingest each one with
`tortoise_ingest_knowledge(text=..., title=...)`.

### The off-switch is ONE shared fact, never re-typed

Recorded at `Settings → Data sources → Agent sessions` (the
`id="settings-memory-heading"` home of the four source toggles) — NOT
`Settings → Captured sessions`, which is the view/delete home and holds no
toggle. The label is declared once, in the disclosure's single source of truth
(`tortoise/config/capture_disclosure.json`, `destinations.off_switch`), and is
rendered from there by both this prompt and the dashboard; the same file names
the `settings-memory-heading` anchor so a UI rename cannot silently drift the
sentence a user reads. **Do not re-type the path anywhere** — print the render.

### Stopping: TWO different actions, and they are not interchangeable

An agent asked to "stop recording" MUST ask (or work out from the request) WHICH
of the two the user means. They are different acts with different reach, and
doing the wrong one is a silent, org-wide or machine-local surprise:

| the user means | the action | where it runs |
|---|---|---|
| stop for the WHOLE Organization — captures are refused for every machine | `tortoise_manage_sources(action="disable", source="agent_sessions")` (CLI on hosted: `PATCH /v1/onboarding/state` with `{"session_recording": false}`) | server-side; no terminal needed |
| stop on THIS machine — the recorder is removed locally, the Organization's setting is untouched | `tortoise record off --harness <harness>` | in a shell on that machine |

- **`tortoise record off --harness <harness>`** is the local act (#14907 stage
  5, decoupled from memory injection in #15816). It stops session capture for
  that harness — removing capture-only hook scripts and registrations for
  `claude` / `codex` / `cursor` / `antigravity`, removing `tortoise-capture.ts`
  for `pi`, and setting `capture.harnesses.<harness> = false` in
  `~/.tortoise/settings.json` for `claude`, `hermes`, and `openclaw` — and it is
  the MERGE-INVERSE of capture installation: foreign hooks, unrelated files, the
  MCP config, AND automatic memory injection hooks (`session-start.sh`,
  `volunteer-turn.sh`, `tortoise-session-start.sh`, `tortoise-volunteer.ts`, and
  the Hermes/OpenClaw plugins) are all left untouched. It is idempotent (a
  second run reports there was nothing to stop).
- **Automatic memory injection is wired and ON by default (#15816)** across
  `tortoise install <harness>`, `tortoise onboard --harness <harness>`, and the
  Claude Code plugin (`plugins/tortoise/`). Manage it independently of session
  recording via `tortoise inject status|on|off|set --harness <harness>`, a
  restrict-only `<repo>/.tortoise-settings.json`, or `export TORTOISE_INJECT=0`
  for a single session. Organization owners/admins can also enforce a server-side
  Organization → Graph ceiling in Settings → Data sources and the Graphs tab
  (Org-OFF overrides Graph-ON; manual CLI/API reads and MCP tools stay
  available).
- **`tortoise record on --harness <harness>`** is its inverse: installs the
  capture seam (idempotent; a re-run is the upgrade path) and re-arms
  `capture.harnesses.<harness>` when previously disabled. On `claude`, `codex`,
  `cursor`, and `antigravity` it prints one more line, because the recorder is
  not the whole gate there: the machine must also export `TORTOISE_CAPTURE=1`
  (see §2's consent block). `pi`'s extension install IS its opt-in, so nothing
  further gates it. `codex` also prints the TRUST requirement (Codex will not
  RUN an untrusted hook) and `cursor` the IDE-only limitation — so do not shorten
  either into "recording is on" when you report back.
- **The Settings row keeps reading `Recording` after a local stop, and that is
  not a bug to report as one.** That word is derived from the last CAPTURE
  RECEIPT the server saw (`session_capture_receipt_<harness>`), and
  `tortoise record off` is a local act that makes no API call — so the server's
  last observation stands, and no new receipt is filed by this machine until
  recording is turned back on. Say it that way — "stopped on this machine;
  Settings still shows the last session the server saw" — and never tell the user
  the row will flip on its own. If they ask what WOULD change it, there are
  exactly two server-side conditions: the Organization's recording switch goes
  off (the row reads `Off` before the receipt is even read), or the last captured
  session for that harness is deleted (`DELETE /v1/sessions/{id}` recomputes the
  bucket and clears an orphaned receipt). Anything else they try locally will
  leave the row as it is, and that is the honest answer.
- **These are NOT MCP tools** (#14907: "we don't add it to the MCP"). Stopping a
  recorder is a local act that needs the shell, and the dashboard's Settings row
  hands the user the sentence to give you rather than a button that cannot reach
  their machine.
- **Never claim the Organization switch stopped local recording**, and never
  claim a local removal stopped the Organization: say which one you did, and if
  the user's meaning was ambiguous, ask before acting. `tortoise hooks status` /
  `tortoise hooks upgrade` are internal diagnostics — do not show them to the
  user as the way to stop anything.

## 6. Choose what Tortoise remembers (data sources — #3513)

The hosted wizard asks this at step 3, before `done`. The self-hosted prompt
asks the **same question, in the same order**, so the two surfaces expose
**equivalent** capture behaviour (epic #1714 R12/J8). Ask it as a setting, not
a consent gate — every source is optional and reversible, and the user can
change it any time from `Settings → Data sources`.

> **Self-hosted caveat:** the question is asked the same way, and the FIRST tile
> (`session_recording`, section 5) is a **real, observable switch** on a
> self-hosted install — the write lands, and the state read reports the stored
> operational keys under `operational` (`GET /v1/onboarding/state`), so reversibility **may** be promised for that
> tile (#8686). Self-hosted, the two GitHub tiles are writable through
> `tortoise_manage_sources` as well (the flag write lands on the deployment's
> own `:OnboardingState` node via the self-host branch of
> `_update_onboarding_state`) — both directions, but only the OFF one is
> unconditionally writable: `disable` writes the flag with no credential read,
> while `enable` needs a CONNECTED GitHub credential that a deployment may not
> have, and the GitHub OAuth handshake (`POST /v1/onboarding/github/connect`,
> dashboard-side) has no self-hosted route at all
> — so never promise a GitHub ENABLE on a deployment that has never connected
> one.

The pinned order and the per-source state keys are the dashboard's tile
inventory (`website/apps/dashboard/src/integrationsGrid.js`, one declaration
shared with the demand keys in `tortoise/demand.py`):

| Tile (pinned order) | What it does | State key |
|---|---|---|
| **Agent session recording** | sessions captured on this machine (see section 5) | `session_recording` |
| **GitHub issues** | issues become work items with a lifecycle record | `issues_enabled` |
| **GitHub documents** | the repos' `docs/` folders are indexed as Sources | `docs_enabled` |

GitHub's two sources are **separately enable-able** and share **one OAuth
connect** — turning issues off never disconnects GitHub for documents (the
`github_connected` key is the connection, never a per-source toggle).

- **Ask, then honour the answer — per TILE, never one call for the section.**
  Each tile in the table above has its own source, and writing one source never
  writes another: `session_recording` → `source="agent_sessions"`,
  `issues_enabled` → `source="github_issues"`, `docs_enabled` →
  `source="github_documents"`. A "no" writes the OFF intent for THAT tile
  (`tortoise_manage_sources(action="disable", source="<the tile's source>")`) —
  an UNSET key is not off: it means the product default, which for these flags
  is **on** (the tool's `enabled` and `default` fields say which), so writing
  nothing on a "no" would leave the source ON. A "yes" writes the per-source
  enable intent the same way:
  `tortoise_manage_sources(action="enable", source="<the tile's source>")`,
  through the same tool surface the hosted wizard uses — one state path, never a
  second copy of the flag. **Self-hosted: the `agent_sessions` write lands (#8686)** — it goes
  through the owned onboarding-state node, so you may report the answer as
  applied. The two GitHub tiles are writable self-hosted too, but only in the OFF
  direction: their `disable` intent write lands, while `enable` needs a connected
  GitHub credential that a self-hosted team may not have — so never promise a
  GitHub ENABLE on a deployment that has never connected one (the OFF
  direction does land: the `disable` intent write is the one that works
  without a credential).
- **An unbuilt integration is never faked.** Anything not in the inventory
  above is **coming soon**: say so plainly, honour a "yes" as interest rather
  than as a setup step, and **never** present it as available or connect it.
- **The delete path is named, never promised blind.** Captured sessions are
  viewed and deleted in `Settings → Captured sessions` (the
  `id="settings-capture-heading"` home). Print that path; do not describe a
  deletion route that does not exist.

## 7. Next steps (do NOT do them in this session unless asked)

- **Seed** (files your Organization + User as Subjects, linked `memberOf`) —
  owned by the W3 seed skill; the Setup guide card asks when it is that
  step's turn.
- **Decide** — when the user makes a real decision, run the generic
  MCP-tool decide protocol below. It requires NO local skill file (works on
  all 8 harnesses in the §2 table); the local `tortoise-decide` skill is a
  convenience, not
  a prerequisite.
- **Capture disclosure** — see the copy contract in section 8 (fired at the
  user's first capture, not during install).

### Enabling a data source (thin UI, capable backend, agent-addressable — #3540)

The dashboard's job is to **show** what exists and its state; the **wiring**
(connect, enable, scope, start an index) lives in the backend and is reachable
from the **tool surface**, so an agent can do it without any per-integration UI
flow. Each integration this document covers is enable/connectable **and**
state-readable from that surface — **with ONE exception: the daemon serves no
onboarding *enable/connect* write route at all, so none of the connect legs
below works self-hosted** (agent-session recording does, because it writes
through the owned onboarding-state node, not a connect route — #8686). (It does
serve the onboarding FLOW: read it with `tortoise_manage_sources(action="list")`
(its `onboarding` key, the same payload as `GET /v1/onboarding/state`), and file
the two seed anchors with `POST /v1/onboarding/seed` — section 1.)

- **GitHub issues** — authorise from the **dashboard**: `POST /v1/onboarding/github/connect`
  (the OAuth handshake is deliberately NOT an agent-callable MCP tool — it never
  accepted credentials through the model, and since #4282 Phase 3.2 it is off the
  MCP surface entirely), then
  `tortoise_manage_sources(action="enable", source="github_issues")`; read state with
  `tortoise_manage_sources(action="list")` (`sources.github_issues`). ⏺ **No per-repo scope:** the call takes no
  `repo` argument, so it indexes EVERY connected repo. Never tell a user it
  indexed one named repository — for a scoped walk use the REST twin
  `POST /v1/index/github` with `repo`. ⏺ **`disable` here is INTENT, not custody:**
  it writes `issues_enabled=false`, which no server-side reader honours yet, so
  an in-flight index run is not cancelled and the connection (with the docs
  source) stays. The tool's own payload reports `enforcement: "intent-only"` —
  repeat that rather than telling a user the source has stopped.
- **Agent-session recording** — `tortoise_manage_sources(action="enable"|"disable", source="agent_sessions")`
  (read it back as `sources.agent_sessions.enabled` in the tool's `list` payload;
  the raw flag is `session_recording` at the TOP level of the hosted projection's
  `onboarding` key, and under `onboarding.operational` only on a self-hosted
  deployment — `read_selfhost_state` is what nests it, #8686). **Self-hosted this is the
  ONE connect-style leg that works** — both the write and the read-back land on
  the deployment's own node. Both were fixed by #8686; before it, the write
  no-opped and reported success anyway.
- **GitHub documents** — `tortoise_manage_sources(action="enable",
  source="github_documents")`; it starts the docs index job and reports the
  `job_id` and `state` — `started` when a new walk was minted,
  `reused` when an in-flight one was adopted. The REST twins stay for the dashboard
  (`POST /v1/index/docs`, status `GET /v1/index/docs/{job_id}`). This source now
  HAS a tool: the surface approval and the manifest re-cut are recorded in
  `docs/product/canonical-mcp-tools.md` (#3540, under the #4282 rule). Pinned by
  `tests/test_tool_registry.py` (`TestAgentAddressableIntegrations`).
  **Extracting claims FROM a whole staged corpus is a self-hosted CLI verb,
  not a tool** (#1724): `tortoise mine-docs --dir <corpus> --db <graph>` walks
  the staged corpus and writes **draft** `statement` Points with
  `extractedFrom` → the document Source. It is deterministic (no LLM, no
  tokens) and re-mining an unchanged corpus adds 0 Points. It is CLI-only on
  **every** transport — hosted included — so do **not** invent an MCP tool
  name for it either; promote the drafts with the existing
  `TortoiseSDK.promote_point`.
  `mine-docs` is the BATCH arm, and it is the only thing that is CLI-only:
  **one document or note goes through `tortoise_ingest_knowledge(text=...)`**,
  which is a tool on both transports (step 5 below).

Design rule for the NEXT integration: ship the tool-surface enable + state
read **first**, and let the grid render what the backend already exposes. An
integration whose only enable path is a bespoke UI flow is a design bug, not a
feature.

### First-run context discovery (onboarding only — #15763)

Run this **only when the graph is sparse or the user is making their first
onboarding decision** — never re-run a business-context interview on every
routine `tortoise-decide` session once their docs and sessions are already in
Tortoise.

1. **Check the graph first** (`tortoise_graph_overview(section="taxonomy")` /
   `tortoise_search_knowledge`). Never ask the user to repeat context already
   stored in Tortoise.
2. **Discover existing local context before asking.** Inspect what you already
   have access to: repo README, docs, roadmaps, open issues, connected tools
   (GitHub, Linear, Notion, Slack), and product/company docs. A document that
   answers a category below belongs in Tortoise, not only in your context
   window: ingest it with `tortoise_ingest_knowledge(text=...)` (step 5).
3. **Establish minimum viable context for this decision.** Adapt these six
   default categories to the decision (skip what is irrelevant for a purely
   technical build-vs-buy choice):
   - **Product** (what we are building and its core value)
   - **Customers** (who we serve and their key problems)
   - **Stage** (pre-launch, validating demand, growing, scaling)
   - **Objectives** (top 30-90 day outcomes)
   - **Bottlenecks** (what is holding those outcomes back)
   - **Constraints** (capacity, budget, deadlines, technical limits)
4. **Run an adaptive mini-interview (at most 3 questions).** Present what you
   learned first so the user can correct misunderstandings, then ask only for
   material gaps that could change the decision.
5. **Persist context as discovered, separating facts from assumptions.** Two
   doors, picked by size. Never transcribe a document by hand:
   - **A whole document** (README, roadmap, strategy memo, Notion export): hand
     the raw Markdown to `tortoise_ingest_knowledge(text=..., title=...,
     source_url=..., source_kind=...)`. The server scrubs secrets (#4911),
     registers the `:Source` under a content hash (so re-ingesting a document
     that COMPLETED is skipped, `status: "skipped_already_processed"`; a
     `partial` ingest is NOT a duplicate-free retry, so read `status` and
     re-send only the sections named in `failed_sections`), and files the
     Points plus their IMPL/NAND operators with `extractedFrom` provenance in
     ONE call.
     `text=` caps at 100,000 bytes per call. Two refusals share `ERR_QUOTA`
     here, so read the MESSAGE: the size cap names both byte counts ("exceeds
     the 100,000-byte synchronous ingest cap") — split it by section and ingest
     each part; any other `ERR_QUOTA` is the team's limit ("Team points limit
     reached") — stop and escalate, because splitting will never clear it.
   - **An individual verified fact** from the mini-interview:
     `tortoise_create_entity(type="point", name=<claim>, props={"pointKind":
     "statement", "credibility": "high"|"medium"|"low", "extractedFrom":
     <source_url>})`. `extractedFrom` is a **props field, not a link relation**:
     it creates the `:Source` and the `extractedFrom` edge in the same write;
     ⛔ `tortoise_link_entities(relation="extractedFrom", ...)` is REFUSED
     (`Unknown predicate: extractedFrom`).
   Mark inferred assumptions clearly (state them as assumptions, at a low
   `credibility`) so missing information never becomes fabricated certainty.
6. **Hand off to `tortoise-decide`**, then close by noting that the business
   context, evidence, and decision are now saved in Tortoise so future sessions
   and new evidence can build on them and reassess confidence automatically.

### The generic MCP-tool decide protocol (options → criteria → findings → EP ranking)

Use ONLY the standard Tortoise MCP tools (all always-listable during
onboarding; none require a local skill file). Verify the live connection
first with `tortoise_graph_overview(section="health")` — a failed health check
means the decide cannot reach the graph (never decide against a dead
connection):

1. **Refine the decision with the user.** Write it as a short domain label
   (e.g. `2026-Q3-db-migration`). Get the options right first — the user owns
   the option set.
2. **File the decision as an Event, options as entities, and criteria/findings
   as `statement` Points** with `tortoise_create_entity`:
   - one decision Event (`type="event"`, `props={"eventKind": "decision"}`) —
     persisting this Event observes `decide-completed` automatically (#15763),
   - one entity per option (`type="object"`, `props={"objectKind": ..., "status": "draft"}`
     for a new candidate, or reuse the existing entity id if it already exists),
     linked to the decision via `consideredIn`,
   - `statement` Points for criteria and findings (`credibility="high"|"medium"|"low"`),
     wired to the **options** they judge (never to the decision Event).
   Rank candidates read-only with `tortoise_rank_options(decision=<decision_id>)`
   (which includes the decision's draft options without mutating committed
   beliefs), group mutually exclusive alternatives with `tortoise_choices` if
   applicable, and record the chosen option(s) via
   `tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)`.
   (Legacy `pointKind="decision"`/`"option"` writes remain recognized by
   `decide-completed` for backward compatibility, but new decisions should use
   the Event + entity model above.)
3. **Confirm with the user before wiring:** list the criteria (for value)
   and the options (for completeness).
4. **Wire criteria → options** with `tortoise_link_entities` (`target_ids=[…]` selects the operator writer):
   - `criterion -[IMPL]-> option` — the criterion argues FOR the option,
   - `criterion -[NAND]-> option` — the criterion argues AGAINST the option.
   A ranking needs ≥1 IMPL edge before `tortoise_rank_options(decision=<decision_id>)` can
   produce signal.
5. **Use a relevance modifier, not NAND, for fit.** When a finding is true but matters
   less — or matters MORE — express it on the OPERATOR with
   `tortoise_adjust_relationship(action='mitigate')` with `magnitude=` and
   `charge=` — the pre-#14936 numeric `strength=` still answers on that door, but ONLY
   as a DEPRECATED dampening alias (a non-negative amount in [0, 1]: it lowers relevance
   and never boosts — a boost is `charge='increase'`), so do not copy it into new code —
   and never NAND the option for a bad fit. When you can
   grade how much the connection contributes, rate it with
   `tortoise_update_knowledge(annotation={...})` (bias, precision, consistency,
   directness — all four are required arguments).

   **Relevance-modifier semantics (single source: `tortoise/weights.py`):**
   a relevance modifier (written with `action='mitigate'`) is a signed
   modifier of the operator's RELEVANCE — neutral exactly 1.0, going down
   (`charge='decrease'`: slight ×0.80, moderate ×0.625, strong ×0.50,
   decisive ×0.10) or up (`charge='increase'`: slight ×1.25, moderate
   ×1.60, strong ×2.00; `decisive` is refused there because relevance has
   no ceiling above "fully bearing"). Formula `w_eff = w * m`, smoothly
   scaling each modifier's log-effect by its own EP confidence (`[0, 1]`:
   1.0 → full effect, 0.5 → half log-effect, 0.0 → neutral 1.0) and
   combining multiple modifiers multiplicatively (log-additively) so equal
   boost and reduction cancel cleanly to neutral 1.0. `decrease` is neither
   a refutation nor a contradiction: that is still NAND's job. The
   declaration is NOT how true the reason is and is NOT fused into the
   modifier's belief: the modifier POINT itself starts at the universal 50%
   default unless backed by a source. EP reads the declared
   `mitigation_charge`/`mitigation_magnitude` via
   `compute_operator_weight`, and the legacy `mitigation_strength` number
   maps onto the `decrease` ladder.

   **Rating semantics — the SUPPORT direction (#6151 owner ruling, PR #8181;
   single source: `tortoise/weights.py` → `annotation_factor`).** Rating an
   operator is not a cosmetic note: its four dimensions — `bias`, `precision`,
   `consistency`, `directness`, all FOUR required arguments — combine into a
   symmetric, bounded multiplier on the operator's EP weight, so a well-rated
   connection counts for MORE than an unrated one and the worst-rated for
   less. Unset is exactly neutral (factor 1.0) and is the default; the worst
   rating is 0.5 and the best is 2.0. So *"this connection is sound and
   should count more"* is expressed by RATING the operator — the counterpart
   to dampening, and it needs no source. `bias` is INVERTED (a one-sided
   source counts for less). All three epistemic mechanisms (`IMPL`, `NAND`,
   `coherence`) share the unified base weight 4.0 and clamp to [0.1, 10.0],
   so the full [0.5, 2.0] rating band lands cleanly in [2.0, 8.0] on ordinary
   claim-to-claim operators (an operator targeting another operator gets a
   2× base = 8.0, where raising above 1.25× clamps at 10.0). Never use a
   rating to disagree with a connection — that is NAND's job. Relevance
   modifiers are applied AFTER the structural clamp, so the two axes remain
   independent (rating = how SOUND the connection is, modifier = how much it
   BEARS on the matter).
6. **Options can IMPL/NAND each other** — two go well together (IMPL), three
   are mutually exclusive (NAND).
7. **Rank, sanity-check, and close.** Run `tortoise_rank_options(decision=<decision_id>)`
   (read-only scenario over committed neighbourhood + this decision's drafts) →
   present the ranked options with scenario confidence AND the *why*: the top
   edges that moved each option. Run `tortoise_graph_overview(section="structure_check")`
   to confirm no orphaned operators. Once the user chooses, record the winner(s)
   via `tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)`
   and stamp `endedAt` on the decision Event with `tortoise_update_knowledge`.

## 8. Capture-announcement COPY CONTRACT (W6 implements the trigger)

Owned here (epic #1976 §3 + §8 timing pin). At the user's FIRST capture —
the first time a session/conversation is filed to the graph — the agent says
ONE line, non-blocking:

> "Heads up: I'll remember this session so you can recall it later. View/delete in Settings → Captured sessions."

**That line is the W2-pinned copy, and it is now RENDERED from the disclosure's
single source of truth** (`tortoise/config/capture_disclosure.json`,
`templates.first_capture_line`) rather than authored here. It stays quoted
because `tests/test_onboarding_variants.py`
(`test_skill_capture_announcement_copy_contract_present`) pins this literal as
the W2 copy contract — and `tests/test_capture_disclosure_template.py` asserts
the quoted line is **byte-equal** to the template's render, so the two cannot
drift. Edit the template, not this quote:

```bash
tortoise session disclosure --harness <harness> --json   # → .first_capture_line
```

Never author this copy yourself: the facts must match what is recorded and
where it goes (epic #1714 decision 1 — a wrong disclosure is a UX bug).

### Step/state accounting — the render NEVER touches `capture-disclosed`

Pushed down from the epic plan §8 (the recurring plan-review finding: a new
capture-disclosure render can **silently consume the `capture-disclosed` FLOW
step**, a step that exists in the onboarding vocabulary, so a render that writes
or skips it changes the flow with nobody deciding that it should).

**Resolution — the render CONSUMES nothing and WRITES nothing.** `capture-disclosed`
has exactly ONE AUTOMATIC writer, the capture path
(`tortoise/hosted_api.py::_capture_session_impl` →
`write_completed_step(<the org's DEFAULT-graph projection>, org_id,
"capture-disclosed", ...)`, first-write-wins, on the org's first 2xx capture; a 409
off-switch capture never writes it). An **ORG-WIDE** agent credential (`graph_id`
None) may also assert it EXPLICITLY at the checkpoint surface
(`POST /v1/onboarding/state/checkpoint`; `capture-disclosed` is a member of
`_CHECKPOINT_STEPS`, so `hosted_api.py::onboarding_checkpoint` writes it through
`write_completed_step` on the org default graph). ⛔ TWO limits on that surface:
it refuses **EVERY** graph-bound key — `_reject_graph_bound_org_surface` raises
403 on any `graph_id`, INCLUDING one bound to the org default — and the step is
first-write-wins, so asserting it BEFORE the org's first capture makes that
capture report `first_capture: false` and the announcement never fires. Assert
it after the announcement, never before. The render writes it in neither case.
⛔ The handle is the **org DEFAULT graph**, never the capture's own `proj` —
the step is an org-level surface, and
`write_completed_step` mints the node, the step node and their edge in the graph
it is handed. ⛔ And a **CUSTOM-graph-bound credential runs NEITHER half** (no
`capture-disclosed` write, no completion gate): writing org-level state on behalf
of a per-graph key is the cross-graph write `_reject_graph_bound_org_surface`
answers 403 for on every sibling surface. A key bound to the DEFAULT graph is
NOT that class — its graph *is* the org default, so the **CAPTURE PATH** keeps
the checkpoint and the trigger for it (the checkpoint SURFACE above does not:
it refuses every `graph_id`). The
disclosure reads onboarding state and is otherwise pure, so:

- rendering it twice renders the same text and leaves state identical;
- it creates no COMPLETED_STEP edge, before or after the first capture;
- it neither suppresses nor advances the once-per-org announcement — the
  `first_capture` flag on the capture response remains the only trigger (a
  CUSTOM-graph-bound credential never gets it: it is `False` there by design).

The accounting is declared once, in code
(`tortoise/capture_disclosure.py::step_accounting`) and asserted by
`tests/test_onboarding_session_recording_parity.py`.

Contract notes:

- **Two layers (#3615).** *Server recording policy* is per-organization,
  default-ON (ToS-covered) with a quiet 409 off-switch (#1927) — unchanged.
  *Client transmission authorization* is per-host and requires the EXPLICIT
  opt-in `TORTOISE_CAPTURE=1`; a credential (`TORTOISE_API_KEY`) never enables
  capture on those consent-gated paths. On hook paths there is no
  in-conversation turn, so that opt-in IS the consent act and this line is the
  disclosure that follows it. The Pi `reflect-hook` uses its own explicit
  opt-in (`"cloud": true` in `~/.pi/agent/tortoise-config.json` since
  `agent-infra` `7e77470e4`, rather than `TORTOISE_CAPTURE`; pre-`7e77470e4`
  checkouts captured on credential presence alone).
- **Timing:** first capture only, in-conversation, one line, non-blocking.
  The off-switch stays quiet-409 (no re-gate, #1927).
- **Destination (#2002):** `Settings → Captured sessions` — the capture
  view/delete home (`<h3 id="settings-capture-heading">`). NOT
  `Settings → Data sources`, which is the SIBLING home holding the four
  source toggles: it lists no sessions and offers no delete. Earlier epic
  design docs (#1976 §W4/W6) nested it under the source toggles section, but
  #2180 shipped both homes as siblings, so the announcement names the
  view/delete home directly. Do not "restore" the older wording.
- **Checkpoint:** the announcement's completion writes the `capture-disclosed`
  NODE CHECKPOINT (`{"step":"capture-disclosed"}` via the checkpoint
  surface — an ORG-WIDE agent credential only, that surface refuses any
  `graph_id`, and only on/after the announcement: the step is
  first-write-wins and `first_capture` is its `created`) — it is never a
  card-counted step (the Setup guide renders it
  uncounted).
- **Ownership:** W2 owns this copy; W6 owns the trigger placement +
  Settings view/delete. Hook-driven auto-capture has no in-conversation turn
  at capture time — it runs only under the explicit client opt-in (#3615),
  and W6's trigger covers the in-conversation surfaces. Do not drift the
  wording.

## Pointers

- **Graph-write hygiene** (before ANY create/operator/relevance-modifier write):
  the `how-to-use-tortoise` skill — edge semantics, supersession, provenance.
- **Research-finding ingestion:** the `tortoise-file-finding` skill
  (ingest → check related claims → surface connections).
- **Self-hosted:** `docs/quickstart-selfhosted.md` — Docker Compose +
  FalkorDB is the supported path (Option A/B); embedded (Option C) is the
  EVAL-ONLY fallback the CLI/onboard wizard gates loudly. The self-hosted
  onboarding slice (W12) inits the OnboardingState node at SDK/API init with
  `fork='self'` and never surfaces the fork card.

---
> **Archived:** `AGENT_ONBOARDING.md` + variant headers live under
> `tortoise/onboarding/archive/` (A0 rollback path — do not delete; never
> re-promote while this document is live).
