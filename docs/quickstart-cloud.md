---
title: "Tortoise Hosted Quickstart"
type: engineering
domain: platform
doc_status: live
subjects.team: epistemic-team
created: 2026-08-08
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-cloud, tortoise-mcp, tortoise-rest
---

# Tortoise Hosted Quickstart

Tortoise is a graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph. The hosted service at **api.premiselabs.co** runs it for you — no install, no ops. You connect your agent over MCP and start filing decisions and observations.

Want to run it yourself instead? See [quickstart-selfhosted.md](quickstart-selfhosted.md).

## 1. Sign up and get your API key

1. Go to **<https://tortoise.premiselabs.co/signup>** (Supabase sign-up — email or social login).
2. After signup, the welcome page shows your API key (starts with `tt_`) — copy it right away. It's shown **once** (like `POST /v1/team/keys`), so store it somewhere safe; if you lose it, create a new one via `POST /v1/team/keys`.

### Zero-email signup (CLI)

No email or dashboard? `tortoise signup` mints a free hosted team + key in one command and saves it to
`~/.tortoise/credentials.json` (the user-global store — **not** a file in the current directory; #1708):

```bash
$ tortoise signup
Signing up for a free hosted team (anonymous, no email)…
✅ Free team created: agent-abc123
   API key: tt_...                      # shown once — store it
   Config saved to /home/you/.tortoise/credentials.json (shown once — store it)
   Recovery token: st_...
   RECOVERY TOKEN — save this: it is the only way back into this team if your key is lost.
   Next: tortoise create-point "hello world" --kind statement
```

Measured 2026-11-23: ~11 s end to end (`docs/evidence/14424-onboarding/`). Keep the recovery token:
`tortoise recover` is the only way back into that team once the key is lost.
> ⚠️ The PyPI artefact `tortoise-graph==0.2.0` (uploaded 2026-08-08) predates this verb — its CLI has **no**
> `signup` command. Until a release is cut, the CLI path requires an install from source
> (`pip install git+https://github.com/daniel-ospina/tortoise`); the dashboard path and the MCP door are
> unaffected (tracked in #14424).

2 free anonymous teams per IP per 24h (3rd → 429 with a retry window); on a shared network or need more? Contact <support@premiselabs.co>.

## 2. Connect your agent (MCP over the stdio bridge)

The hosted endpoint is `https://api.premiselabs.co/mcp/`. Your agent reaches it through the **bridge**
(`python3 -m tortoise.mcp_bridge`), which resolves your key on every request from `TORTOISE_API_KEY`,
`./.tortoise` or `~/.tortoise/credentials.json`.

> ⛔ **Never put the credential — or `${TORTOISE_API_KEY}` — in a config file.** An `${VAR}` in a
> config is a *capture* of an environment variable your client read once, at spawn: unset, it expands
> to `""`, the request goes out carrying an `Authorization: Bearer` header with an EMPTY token, and
> the server can only answer `-32001 invalid or missing Bearer token` — a message about the key's
> VALUE when the fault is that the client never had one. The bridge carries no credential, so there
> is nothing to expand, and a missing key is a named `MCP-KEY-EMPTY` refusal instead of a silent
> empty bearer.

One command writes the entry AND verifies it with a live call:

```bash
# `pi`: writes the config of the loader that ACTUALLY RUNS on your box —
# `.mcp.json` (project) / `~/.pi/agent/.mcp.json` (user) when the `mcp-client`
# extension is installed, and `.pi/mcp.json` / `~/.pi/agent/mcp.json` when pi's
# BUILT-IN loader is the one running. The output names the loader and the file.
tortoise onboard --harness pi   # claude | codex | cursor | pi
```

> **`--harness pi` asks which loader runs before it writes** (#14904). pi ships with
> its own MCP loader ON, and the `mcp-client` extension is a *second*, independent
> one — they read different files, so a fixed path greens the wrong file on half the
> boxes. The installer detects the loader, writes **its** layers with **its** eager
> key (`lazy: false` + `timeoutMs` for the extension; `exposure: "direct"` +
> `timeout` for the built-in, whose default `codemode` would leave the tools
> reachable only from a script), and prints which loader it detected. `tortoise
> mcp-status` refuses to green a file no running loader reads
> (`loader-ignores-file`) or a project layer that is ignored until project trust
> (`project-not-trusted` — which is an ABSTENTION, and is answered from pi's own
> `~/.pi/agent/trust.json` rather than assumed). The loader NAME is not yet on the
> `mcp-status` surface (#14939); the installer is what prints it. If you want the
> layer pi reads on every session regardless of trust, `--scope user`; if you want
> the reviewable project file, `--scope project` (and trust the project once in pi).
>
> The entry the installer writes **on `pi` when the `mcp-client` extension is the
> running loader** carries **`"lazy": false`** and **`"timeoutMs": 60000`** (the
> built-in's own eager pair is `exposure: "direct"` + `timeout: 60`, described two
> paragraphs above). That is not decoration: the extension connects a
> server at session start unless its entry says `lazy`, and it merges the files
> with *the project's entry winning each field it SETS and inheriting each field it
> OMITS* — so an entry that merely omits `lazy` inherits `true` from
> `~/.pi/agent/.mcp.json` and the tools appear only after `mcp_load tortoise`. The
> 60 s connect budget covers the hosted endpoint's measured cold start (~15–35 s),
> against the client's 15 s default. `tortoise mcp-status --harness pi` reports
> the tier in `--json` as `tier` / `tier_source`, and says it in prose on the
> one line when the entry is **lazy** *and that line is loadable* (OK or
> `resolves-unprobed`) — "this entry is `lazy` … the tools are NOT present at
> session start". A DOWN class prints no tier clause, because the clause's
> remedy (`mcp_load`) needs the entry to start; the tier is still in `--json`.
> An EAGER entry prints no tier clause on that line at all — read `--json` when
> you need the answer without restarting.

By hand, the entry is below — `type` is `"stdio"`, there is **no** `headers` block, and the only
`env` value is the endpoint.

⛔ **If `pi` also reads the file you are about to paste into** (on `claude` the entry goes
into the same project `.mcp.json` `pi`'s extension reads), this hand-written entry carries **no**
tier field — so over a machine base that declares `"lazy": true` it inherits it and reproduces #14897
for `pi`. Add `"lazy": false` (and `"timeoutMs": 60000`) to the block below in that case, or let
`tortoise onboard --harness pi` write the entry instead.

**Claude Code** — add to `.mcp.json` in your project:

```json
{
  "mcpServers": {
    "tortoise": {
      "type": "stdio",
      "command": "python3",
      "args": ["-m", "tortoise.mcp_bridge"],
      "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" }
    }
  }
}
```

A project-scope `.mcp.json` stays **⏸ Pending approval** in Claude Code until you
approve it once — start `claude` in the project and allow the prompt, or run
`/mcp` (`claude mcp reset-project-choices` resets the choice).

**Cursor** — add to `.cursor/mcp.json`. Cursor infers the transport from the entry, so it carries
**no** `type`:

```json
{
  "mcpServers": {
    "tortoise": {
      "command": "python3",
      "args": ["-m", "tortoise.mcp_bridge"],
      "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" }
    }
  }
}
```

Export the key you were shown in step 1 — it stays in your shell, and the bridge reads it from there
on every request. It is never copied into a config file:

```bash
export TORTOISE_API_KEY="tt_..."   # the key from step 1; add to your shell profile to persist
```

**Codex** instead (Codex reads TOML, so its entry is a `[mcp_servers.tortoise]` table — `tortoise
onboard` writes JSON configs only and REFUSES rather than writing a file Codex cannot parse):

```bash
codex mcp add tortoise -- python3 -m tortoise.mcp_bridge
# then export TORTOISE_API_KEY=tt_YOUR_KEY in your shell, and
# TORTOISE_MCP_URL=https://api.premiselabs.co/mcp/ in the client's environment
```

Restart your client, then confirm the tools are actually there — `tortoise_*` in the client's MCP/tool list (create points, query the graph, run evidence propagation, capture sessions). A written config is not a loaded one: if the tools are missing, run `tortoise mcp-status` (and `tortoise mcp-status --live`) — it names the file it read and the class of the failure.

Rate limit: **100 requests/min per key**.

### Already installed? Re-run the installer

The installer is idempotent **and it is the upgrade path** — re-running it is how an existing setup picks up a
newer standing block, a corrected instruction, or new skill text. Nothing else rewrites them: for a Codex
project the installer owns the `AGENTS.md` block, and a block written by an older version would otherwise be
re-read in every future session, forever.

```bash
curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness codex
```

It replaces only what sits between its own `<!-- tortoise:start -->` / `<!-- tortoise:end -->` markers — **one
well-formed pair** — so the text you wrote around them is kept as written (two line-level caveats: a final line
with no newline gains one, and a CRLF file gets the block's own line endings, so a mixed-ending file stays mixed).
It prints which block version you ended up on, and what it did to get there:

| it prints | it means |
|---|---|
| `created (block vN)` | there was no Tortoise block to upgrade — no `AGENTS.md`, or one without markers |
| `upgraded (unversioned → vN)` | provisioned before versions existed — this is the migration |
| `upgraded vM → vN` | an older block was replaced |
| `refreshed (vN — same version, updated text)` | the version matched but the text did not |
| `already current` | the block on disk is byte-identical to the one just built, ignoring line endings (CRLF vs LF) |
| `written at vN (the file had vM …)` | your installer is OLDER than the block (a cached or rolled-back copy) — it says so instead of calling a downgrade an upgrade |
| `written at vN (the file's version "vM" is not a number this installer can compare …)` | the version line was malformed (e.g. `v2-rc1`); nothing is claimed about which is newer |
| `written at vN (… "vM" is too large to compare safely)` | the version has more than 18 digits |
| `MALFORMED … NOT rewritten` | the marker lines are not one clean start→end pair — two copies, a stray marker, or one with different internal spacing or an invisible character; it refuses rather than duplicate the block, prints per-marker counts (`start markers: N (first at line L), end markers: M (first at line …)`, plus how many are only indented / trailing-spaced / BOM-prefixed and how many are spacing-mangled), names the cause it actually found, and exits 3 — the SKILLS are installed at that point, only the block is not. A marker inside a fenced code block is an EXAMPLE: every fence CommonMark recognises (backticks or tildes, 3+, indented up to 3 spaces, a longer fence may contain a shorter one) is skipped for the count AND for the version read, the comparison and the rewrite, so documenting the markers does not block the install and the example is preserved verbatim. An UNCLOSED fence is refused for exactly two reasons — a MALFORMED marker state, or a marker pair that STRADDLES the fence (start above it, end below it, so the fence opens inside the block and a rewrite would delete it). In the MALFORMED case the installer says `An UNTERMINATED code fence is hiding part of this file` and exits 3 without writing, because the markers below the fence cannot be told apart from an example. With NO markers at all there is no ambiguity to resolve — the block is appended where the file ends, which is INSIDE the unclosed fence, and the installer warns loudly (`AGENTS.md has an UNTERMINATED code fence`) rather than refusing: refusing would change what the pre-#3429 installer did. Close the fence before re-running. A block that already sits BELOW the open fence is likewise written inside it: it is replaced in place, and the installer says so. A clean pair ABOVE the fence is the one case that does NOT warn — it is rewritten where it already sits and stays readable. A pair whose START marker sits ABOVE an open fence and whose END marker sits BELOW it **straddles** it: the fence opens inside the block, so replacing the block would delete the fence line and quote its contents as live instructions — that is refused with nothing written. A file with more than one HARD LINK (`ln AGENTS.md CLAUDE.md` is a common way to dual-name agent files) is written THROUGH THE SAME inode rather than renamed, so the alias never keeps stale instructions; a failed or interrupted write there is rolled back to the original bytes; if that rollback cannot itself be verified the installer exits 3 (143 when it was interrupted by a signal), says so, and LEAVES an intact copy at the path it prints — that copy lives in the installer's temporary directory, which is exactly why the path is printed rather than described. A read-only (`0444`) file is upgraded normally and kept read-only, and if the mode cannot be read the installer refuses rather than rewrite it with looser permissions |

`already current` is a statement about the **text**, not the version number, so it is safe to trust. To see what
you have without changing anything:

```bash
sed -n '/<!-- tortoise:start -->/,/<!-- tortoise:end -->/p' AGENTS.md | grep -o 'tortoise:block v[0-9]*'
```

Empty output with both markers present means the block predates versioning — re-run the installer to upgrade it.
(A match found elsewhere in the file, outside those markers, means nothing: only the block's own version counts.)

## 3. Use the CLI (optional, for scripting)

```bash
pip install git+https://github.com/daniel-ospina/tortoise.git

tortoise init --api-key tt_YOUR_KEY    # connects this directory to Tortoise Cloud
```

⚠️ `tortoise init --api-key` saves the config (a `.tortoise` file with your key) to the **current directory** — run the other CLI commands from that same directory.

Smoke test:

```bash
tortoise config show     # which credential won, and what it points at (offline)
tortoise team info       # shows your team and usage (needs the network)
```

**When something looks wrong, start with `tortoise config show`.** It answers, with no
network call: which of the credential stores won (`TORTOISE_API_KEY` env →
`<cwd>/.tortoise` → `~/.tortoise/credentials.json`), the `api_url` and org it claims, a
masked form and a short fingerprint of the key in use (never the whole key), the graph
target, and the cache-graph
naming the `record-*` verbs expect. The graph target line also says whether the repo-root
`.env` the **daemon** reads (`tortoise serve`, the MCP server) selects a *different* store —
this command does not read that file, and the report names both targets when they differ, so a
green `doctor` verdict names the store it graded instead of leaving you to assume it is the
daemon's. (That disclosure is about a `.env`; an environment that sets both `TORTOISE_DB_URI`
and `TORTOISE_DB_PATH` can still resolve differently for the two ladders, and the report says
so where it applies.) It also
prints the **separate** store the Pi harness
reads (`~/.pi/agent/tortoise-config.json`). That is often the *same* key (the report says
which): when the key *and* the `api_url` match, a refusal applies to both; a different key
— or the same key pointed at a different host — means a refusal on one says nothing about
the other. `--json` gives the same report to a script.

**`tortoise doctor` is the same question with a verdict.** Alongside its local rows it
reports a `Credentials` row (the winning store, a masked key and a fingerprint) and a
`Hosted` row: `GET /health` reachable with the measured latency, and `GET /v1/team`
**accepted** or the server's exact refusal — so a revoked key reads `❌ Hosted: … 401
Invalid API key` with the re-mint remedy, instead of a green report on a box whose
every hosted command fails. With **no** credential configured it prints one
`ℹ️` line (`self-hosted only`) and makes no request at all; `--offline` skips the two
**hosted** requests and says `not probed`, which is the answer for a proxy or an
air-gapped runner (the local graph-health probe still dials the configured DB target). A `403`/`GRAPH_SCOPED_TEAM_SURFACE` refusal is reported as information, not a
failure — the key is valid, its scope is narrower by design — and a `503`/`429` from
`/v1/team` is reported as a *service* refusal (capacity or rate limit) that leaves the key
unproven rather than wrong, so a capacity blip does not red a healthy setup. When the
identity comes from the checkout-local `./.tortoise` that `init --api-key` wrote, the
`Hosted` row says so and names the file instead of implying it is your global one. That
file is what `doctor` (and the ordinary CLI commands) resolve here — it is **not** a
transmission credential: `session capture`/`probe`/`verify`/`list`/`view`/`drain` and
`sessions import` deliberately skip a repo-supplied `./.tortoise` (#3660), so pointing one
does not route your transcripts anywhere.

Everyday commands:

```bash
tortoise create-point "The API keys are stored client-side" --kind statement
tortoise session capture --file transcript.txt     # file your agent sessions
tortoise session list                               # what's been captured
tortoise context                                    # memory digest for session-start hooks
```

### Session capture requires explicit consent

Filing a transcript to Tortoise Cloud is **off by default**, and what gates it
is **per-surface**, not uniform (#3615):

- **The consent-gated in-repo paths** fail closed on the explicit `TORTOISE_CAPTURE=1` opt-in
  (`tortoise/capture_consent.py`), which is credential-independent — exporting
  `TORTOISE_API_KEY` for the MCP `Authorization` header (section 2) does **not**
  enable capture there; it only authenticates the connection. The gated paths
  are the Claude Code `session-end.sh` hook (plus `tortoise session drain`,
  which its `SessionStart` counterpart runs in the background), `tortoise
  session capture` / `tortoise sessions import`, and the SDK's client
  transmission (`POST /v1/sessions/commit`, the hosted route — the SDK's `TortoiseSDK.commit_session` wrapper that used to call it was deleted by `#4282`).
- **The hosted MCP tool `tortoise_ingest_knowledge` is not gated by this
  variable** — it executes on the server, which cannot read the client host's
  `TORTOISE_CAPTURE` (it is the live door `tortoise_mine_knowledge_from_session`
  and `tortoise_session_capture` were retired into, #11609 / #15761). It carries the server-side recording policy
  (`session_recording`, default-ON) instead. This is **decided, not open**
  (#3662, Option 1): an explicit, agent-invoked capture is itself the agreement
  to record the session — the client's switch cannot travel with the request,
  so requiring it here is unanswerable — and the tool description tells the
  agent to disclose the filing to you before it happens. This is a deliberate
  departure from the per-session-opt-in default; see the `OVERRIDES:` marker on
  #3662. `TortoiseSDK.capture_session` was likewise ungated — its public name is retired
  by #4282 (the body survives as the private `TortoiseSDK._capture_session`), and the
  hosted lane keeps its own `hosted_api._capture_session_impl`.
  That deleted method was **not** egress-free: unlike the hosted handler it wrote
  the graph backend named by `TORTOISE_DB_URI` **and** sent each turn verbatim to
  the configured BYOK extractor provider (BYOK is the documented default), so a
  remote `redis://`·`rediss://` backend was itself a data-egress choice and the
  provider leg transmitted regardless of which backend was named. This is the
  consent history for that door; the hosted handler's own gating is the paragraph
  above.
- **The ambient indexer sweep is not gated, and it does egress.** The Claude
  Code `session-end.sh` hook runs `tortoise index directory <corpus> --metadata`
  **unconditionally** — outside its `TORTOISE_CAPTURE` branch — and
  `tortoise/session_indexer.py` posts conversation-derived text to an
  OpenAI-compatible endpoint whenever `OPENAI_API_KEY` is set (the one other
  suppression is the test-only `TORTOISE_INDEX_NO_NETWORK=1`). So everything
  above is a statement about the **consent-gated paths**; on this one an
  absolute "no transcript leaves the machine" claim is false (tracked with the
  other ungated seams, #3662).
- **The in-repo Pi capture extension is not gated either.**
  `tortoise/pi-hooks/tortoise-capture.ts` (installed by `tortoise capture
  install`, `harness: "pi"`) POSTs the conversation on `session_shutdown` and
  reads **no** `TORTOISE_CAPTURE` — installing it IS the opt-in. It differs
  from the in-repo Claude Code / Codex / Cursor hooks, which file nothing
  without this variable.
- **The Pi agent-harness `reflect-hook` is not gated that way.** It lives in
  `agent-infra` and starts hosted capture on **credential presence**, never
  reading `TORTOISE_CAPTURE` — so on a Pi host, exporting `TORTOISE_API_KEY` is
  a **data-sharing opt-in**, not a credential-only change. Open dependency:
  **agent-infra#1117**.

To let the Claude Code `session-end.sh` hook (or `tortoise session capture` /
`tortoise sessions import`) file sessions:

```bash
export TORTOISE_CAPTURE=1     # truthy: 1 / true / yes / on
```

Without it the hook files no session and prints a notice. That covers the
**capture** leg only: the same hook still runs the ambient indexer sweep
unconditionally (it sits outside the capture branch), so session content is not
necessarily machine-local — see the seam list above. The visible line repeats on
each session close while a legacy credential is present — only the durable copy
is one-time. This is a deliberate behavior
change: capture used to follow the
credential. The requirement is **host-agnostic** — it applies to a self-hosted
endpoint too (a self-hosted daemon is still data leaving the machine), so the
same opt-in is needed for `docs/quickstart-selfhosted.md`'s replay steps.
Existing installs must also re-copy the hook — `.claude/hooks/*.sh` are
per-project copies and do not update themselves:
`cp tortoise/claude-hooks/session-end.sh .claude/hooks/session-end.sh`.

A one-time notice is also written durably to
`~/.tortoise/capture-consent-notice` (a stale copied hook discards the CLI's
stderr, so the file is the channel that survives it), and `tortoise doctor`
reports the current consent state.

**Meeting transcripts:** the manual mining flow (transcript → meeting/decision/
friction events + draft Points) is a local CLI/SDK path — see the
meeting-transcripts section of [quickstart-selfhosted.md](quickstart-selfhosted.md).
Over hosted HTTP, `tortoise_mine_knowledge_from_directory` is stdio-only
(security #1090) — run `tortoise serve` locally and connect your agent to it (stdio)
for a folder of transcripts, or mine it with the CLI against a local DB.
`tortoise_ingest_knowledge` **is** served over hosted HTTP, except on its
raw-transcript arm (`conversation=` as a transcript string with `source_id=`), which
keeps the retired `tortoise_mine_conversations`' tenant-HTTP exclusion per-arm
(#11609); its document (`text=`) and session (`conversation=` as a turn list, and `items=`)
arms are the hosted door the consent section above names.

### The saved backlog: sessions captured without a provider key

A capture made with no LLM provider key — or while your team's extraction
toggle is off — **stores its turns and skips extraction** (#3892 / #4258). The
transcript is saved and searchable, but no memory was distilled from it, so
search feels thinner than the stored material suggests. Adding a key later does
not extract it by itself: **you choose** (#4197).

```bash
tortoise sessions backlog              # what is saved, what it would cost
tortoise sessions backlog --process    # extract it now (RECOMMENDED)
tortoise sessions backlog --future-only  # keep only future conversations
tortoise sessions backlog --forget <id>  # drop one record you cannot act on
```

`--forget` exists for the one record that has no way forward: a session that
`tortoise session drain` filed after the server stored it without extracting is
recorded **without a transcript path** (the spool keeps the turns, not the path
they came from), so `--process` can only report it as skipped. Dropping it is
your call to make explicitly — the record is the only evidence the session was
captured without extraction, so nothing removes it for you.

The report is the offer, and it prices the run **before** anything is spent
(~N estimated extraction units across M turns, with the provider that would be
used). Processing re-runs the capture for the saved transcripts through the
existing re-capture gate, so it also writes the turn vectors the dense
retrieval leg needs — the option fixes the retrieval gap it is offered for, not
just the extraction gap. `tortoise doctor` prints the same state (and the
recommendation) wherever it reports your provider key, so a backlog is visible
instead of staying mysterious.

The three states are distinguishable and the choice stays reversible: sessions
are reported as **not-processed**, **processed**, or the run is **declined**
(`--future-only`), and a later `--process` overrides a decline. The local
ledger lives beside your import receipts (`~/.tortoise/capture-backlog/`, or
under `$TORTOISE_IMPORT_RECEIPT_DIR`'s parent). It records the transcript path,
harness, turn count and estimate — never transcript content.

**Which capture paths populate it.** A deferral is recorded by `sessions
import`, by `session capture` (the Claude Code SessionEnd hook, which records
the durable Claude project transcript so a later `--process` can actually
re-read it), and by `session drain` when a session spooled by an interrupted
capture is filed and the server stores it without extracting. A *degraded*
success counts on all three — a 2xx whose body reports an extraction `error`,
an `empty` extraction, or a non-empty `errors` list stored the turns and
extracted nothing, so it is offered for a re-capture exactly like a store-only
one. The drain knows the spooled turns but not the transcript path they came
from, so its record has
no transcript path: `--process` reports it as skipped and tells you to re-run
that session's import with the transcript instead of pretending the backlog is
empty. One path does **not** write the ledger yet, so on it the report stays
silent until the session is imported explicitly: the Pi capture extension.

**This is a local record, not the server's verdict.** A session extracted by
another path since it was deferred — the hosted MCP `tortoise_ingest_knowledge`
(the successor to `tortoise_mine_knowledge_from_session` and `tortoise_session_capture`,
issues #11609 / #15761), or `TortoiseSDK.capture_session`
(deleted by #4282) — is not visible in the local ledger, so a
`not-processed` entry can be stale until the next `--process` replays it.

## 4. Use the REST API

Base URL `https://api.premiselabs.co`, header `Authorization: Bearer tt_YOUR_KEY` on every request.

| Method & path | Purpose |
|---|---|
| `POST /v1/points` | Create a Point |
| `GET /v1/points` | List Points |
| `GET /v1/points/{id}` | Fetch one Point |
| `GET /v1/search?q=<query>` | Search the graph |
| `GET /v1/team` | Team info and usage |
| `POST /v1/sessions` | Create / capture a session |
| `GET /v1/sessions` | List sessions |
| `GET /v1/context` | Memory digest for the current team |
| `POST /v1/team/keys` | Create an API key |
| `GET /v1/team/keys` | List API keys |
| `DELETE /v1/team/keys/{key_id}` | Revoke an API key |

```bash
curl -s https://api.premiselabs.co/v1/team \
  -H "Authorization: Bearer tt_YOUR_KEY"
```

## 5. Manage API keys

- **Create:** `POST /v1/team/keys` — the plaintext key is shown **once** in the response; store it immediately.
- **List:** `GET /v1/team/keys` — see all keys for the team (plaintext is not returned again).
- **Revoke:** `DELETE /v1/team/keys/{key_id}` — instantly invalidates that key. Losing a key? Revoke it and create a replacement.

## 6. Migrating from self-hosted to cloud

Running Tortoise yourself and moving to hosted? The primary path is **`tortoise export` → hosted import**: export your selfhost graph to a versioned, encrypted artifact (`tortoise-export-v1`), then import it into a fresh hosted team via `POST /v1/organizations/{org_id}/import`. Point IDs and edge topology are preserved (belief scores are derived — EP recomputes server-side). Verified end-to-end by the **E2E-12-D** suite's `test_parity_export_import` case, which asserts structure parity (node/edge counts, Point IDs, operator topology). The manual **replay** path below remains the documented fallback (and the only path on versions without the export tool). See [quickstart-selfhosted.md](quickstart-selfhosted.md) for the daemon side.

> ✅ **Automated export → import is the primary path** — replay remains supported as a fallback.

**What carries over:** Points, edges (operators), Point IDs, and edge topology. Queries, `context` digests, and the MCP tools behave identically here.

**What does NOT carry over:** belief scores are not copied — EP recomputes over the imported graph. API keys are **not portable across surfaces**: a selfhost static key is rejected by the hosted API and a hosted key is rejected by your daemon (both 401 — keys are scoped per team/surface), so register a fresh hosted team + key below.

### Step-by-step

1. **Export the selfhost graph** (run on your selfhost machine):

   ```bash
   tortoise export --db ~/.tortoise/tortoise.db --output graph.tortoise
   ```

   Encrypted by default (AES-256-GCM). Set `TORTOISE_BACKUP_KEY` (base64 32-byte) to use a key you control, or keep the `key_b64` the CLI prints once on its stdout JSON line — you need it to import.
2. **Register a hosted account** — [tortoise.premiselabs.co/signup](https://tortoise.premiselabs.co/signup), or from the CLI: `tortoise signup` (mints a free hosted team + key, no email).
3. **Connect a working directory**: run `tortoise init --api-key tt_<your-key>` from the directory you'll use.
4. **Import the artifact** into the team graph (owner session auth):

   ```bash
   curl -X POST https://api.premiselabs.co/v1/organizations/<org_id>/import \
     -H "Authorization: Bearer <owner-session-jwt>" \
     -H "Content-Type: application/vnd.tortoise.export.v1" \
     -H "X-Tortoise-Import-Key: <key_b64>" \
     --data-binary @graph.tortoise
   ```

   Re-importing the same artifact is idempotent (`{"imported":false,"already":true}`); a failed/tampered artifact is quarantined (422) and never touches the live graph.
5. **Verify parity** — the import response's `restored` counts should match your source graph; `tortoise team info` and `tortoise context` confirm the team and its memory digest, and the MCP tool `tortoise_graph_overview` confirms the imported graph — `section="structure_check"` (chain integrity; `tortoise_check_structure` retired into it, #11609) and `section="structure"` (counts: total points + per-gate breakdown — `tortoise_summarize_structure` retired into it, #4282). Once hosted reaches parity, decommission the daemon at your leisure.

### Fallback: manual replay

If you are on a version without the export tool, replay your knowledge through the hosted ingest path — the path verified by the original E2E-12-D replay journey (content parity; Point IDs and edge topology are NOT carried over by replay):

```bash
export TORTOISE_CAPTURE=1                        # explicit consent (session capture)
tortoise session capture --file transcript.txt    # sessions captured while self-hosted
tortoise create-point "The decision was approved" --kind statement   # individual claims
```

(`tortoise session capture` requires the explicit consent opt-in — see
*Session capture requires explicit consent* in section 3.)

For bulk, use the REST API (`POST /v1/points`) or the SDK — both accept the same content.

## 6.5 Expansion packs (optional)

Tortoise ships five starter packs by default (`dev`, `marketing`,
`product-strategy`, `pm`, `agent-ops`) — declarative YAML that extends the
core ontology with domain vocabulary, chains, and extraction guidance.
`GET /v1/packs` shows your active packs (the MCP `tortoise_packs_list` tool was
removed in #11609 — packs are SDK/REST-only).

- **Install a custom pack per team:** `POST /v1/packs/manifests` with the
  manifest YAML — validated against
  the shared schema; ontology-only v1 (no connectors/tools on tenant packs).
  Reserved starter namespaces are rejected. (The MCP `tortoise_pack_install` tool
  was removed in #11609; the REST route is the hosted install path.)
- **Author one:** same manifest format as self-host
  ([docs/EXPANSION_PACKS.md](EXPANSION_PACKS.md)).

## 7. Beta feedback & bug reports

Part of the beta cohort? Bugs and feedback go through two channels (see [beta-feedback.md](beta-feedback.md) for the full guide and triage path):

- **Bug / unexpected behavior** → [file a bug report](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml) (structured form: surface, expected vs actual, graph JSON)
- **Questions, ideas, general feedback** → [GitHub Discussions](https://github.com/daniel-ospina/tortoise/discussions)

Reports are acknowledged within 2 business days.
