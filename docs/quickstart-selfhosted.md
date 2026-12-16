---
title: "Tortoise Self-Hosted Quickstart"
type: engineering
domain: platform
doc_status: live
subjects.team: epistemic-team
created: 2026-08-08
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-cli, tortoise-mcp
---

# Tortoise Self-Hosted Quickstart

Tortoise is a graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph. You run Tortoise as a service and your tools connect to it over MCP — like running MongoDB and connecting a driver.

This guide gets you from zero to a running server in about 5 minutes. **The recommended path uses Docker** (multi-writer; AOF-durable against a process crash — the off-box copy is a setup step, see [Option A2](#option-a2--the-off-box-backup-target-is-part-of-setup-declare-or-decline)); a no-Docker embedded path is available for single-agent eval only.

Prefer a managed server? See [quickstart-cloud.md](quickstart-cloud.md) — sign up, paste an API key, done. Operator/infra notes (deploying, upgrading, backing up the daemon itself): [infra-runbook.md](infra-runbook.md).

## Prerequisites

- **Python ≥ 3.12** — check with `python3 --version` (only needed for the pip/embedded path; the Docker path needs no local Python)
- **Docker** — check with `docker --version` (recommended path)
- **Git** — check with `git --version`

## Which path?

| You are… | Use… |
|---|---|
| One agent, experimenting / laptop eval | **Embedded (Option C)** — single-writer, eval only |
| A team / multiple agents / production | **Docker (Option A or B)** — multi-writer, AOF on-box |
| Zero-ops | [Hosted Cloud](quickstart-cloud.md) |

## 1. Install

Pick one:

```bash
# From source (clone)
git clone https://github.com/daniel-ospina/tortoise.git
cd tortoise
pip install -e .

# Or straight from GitHub (no clone)
pip install git+https://github.com/daniel-ospina/tortoise.git
```

- **Never** run `pip install tortoise` — the name is taken on PyPI by an unrelated turtle-graphics package. This project's **engine** is published on PyPI as `tortoise-graph`; the **client** (`tortoise-client`) is not published yet and builds from a clone (see § Scripting / agent tooling below).
- Optional embeddings (vector search): `pip install -e '.[embeddings]'`.
- **Off-box backup driver** (Option A2's declared target): install the `backups` extra — `pip install -e '.[backups]'`, or `pip install 'tortoise-graph[backups]'` from PyPI. The driver's `R2Storage` needs `boto3`, which ships only in that extra (`Dockerfile.selfhost` and the hosted image both install it). Without it a complete target still validates at boot and then **fails every run** with *"boto3 not installed"* instead of producing an archive.
- Use a venv: `python3 -m venv .venv && source .venv/bin/activate`. On Homebrew and Ubuntu, PEP 668 blocks bare `pip` installs into the system Python ("externally-managed-environment") — the venv sidesteps that.

## 2. Choose a database

### Option A — Docker compose (recommended, multi-writer)

The repo ships a complete reference topology (`docker-compose.yml`): the daemon plus a **FalkorDB sidecar** with AOF on, a named volume, a healthcheck, and `TORTOISE_DB_URI` wired from a **generated secret**. This is the multi-writer path — safe for teams and multiple agents writing concurrently.

```bash
docker compose up -d          # daemon on http://localhost:8000 (MCP at /mcp)
```

- **No hardcoded passwords.** On first boot the one-shot `init-secrets` service generates a random 32-byte FalkorDB password (and an API key) into the `tortoise-secrets` volume at `/secrets/` — nothing secret is ever written to the repo checkout, and the same secrets survive container restarts (the init is idempotent on re-run).
- The sidecar is bound to `127.0.0.1:6379` (loopback only) so host-side tools can reach it with `TORTOISE_DB_URI=docker://:<pw>@localhost:6379/tortoise`, where `<pw>` is the generated password — retrieve it with `docker compose exec falkordb cat /secrets/falkordb_password`. (The daemon resolves its own `TORTOISE_DB_URI` in its entrypoint at container start. `docker compose exec tortoise …` does NOT inherit a variable the entrypoint exported — Docker exec reads the container's static config env — so an in-container Tortoise CLI needs `TORTOISE_DB_URI` passed explicitly, e.g. `docker compose exec -e TORTOISE_DB_URI="docker://:$(docker compose exec tortoise cat /secrets/falkordb_password_uri)@falkordb:6379/tortoise" tortoise <cmd>`, or it falls back to the embedded path.) For a password that was **adopted** and contains special characters, substitute the percent-encoded form (`docker compose exec falkordb cat /secrets/falkordb_password_uri`) — the daemon decodes URI userinfo, so the raw value can break the URI.
- Set a strong `TORTOISE_API_KEY` in `.env` (or in `docker-compose.yml`) before exposing beyond localhost — the compose `tortoise` service forwards it into the container. A generated key is also written to `/secrets/tortoise_api_key` (read it with `docker compose exec tortoise cat /secrets/tortoise_api_key`); the daemon does **not** auto-arm it — set `TORTOISE_API_KEY` to that value (or your own) to enable static auth.
- **Upgrading from a previous install:** `requirepass` is server config, NOT stored in the RDB/AOF data files — an existing `falkordb-data` volume loads fine under a newly generated password. An existing `.env` copied from the old `.env.example` carries `FALKORDB_PASSWORD=falkordb` (and a `TORTOISE_DB_URI` with the `falkordb` password): `init-secrets` **adopts** that value, so the password does not change and existing host-side clients keep working — no action needed. ⚠️ A deployment that ran with **no `.env`** (the old compose hardcoded the `falkordb` password) has nothing to adopt: on the first upgrade `init-secrets` generates a random password, so set `FALKORDB_PASSWORD=falkordb` in `.env` **before** the first `docker compose up` to keep the old password, or update host-side clients to the generated password (retrieved above) — a client still on the old `docker://:falkordb@localhost:6379/tortoise` URI gets NOAUTH. To **rotate** to a generated password instead, remove the stored secret (blanking `.env` alone does not rotate it — the secrets volume takes precedence): `docker compose down && docker volume rm <project>_tortoise-secrets`, blank `FALKORDB_PASSWORD` / `TORTOISE_DB_URI` in `.env`, then `docker compose up -d`. Existing clients configured with the old `docker://:falkordb@localhost:6379/tortoise` URI must then switch to the generated password (retrieved above). The compose daemon always targets the `falkordb` service: a host-side `TORTOISE_DB_URI` in `.env` is NOT forwarded into the container (it is written for `localhost` clients) — its password is adopted only when it is a local `docker://` URI to the sidecar AND `FALKORDB_HOST` is local/unset (the same `local_target` gate as `FALKORDB_PASSWORD`). The adopted password must carry no whitespace, quotes, glob or shell metacharacters and must not start with `-` — the `falkordb` image expands `REDIS_ARGS` unquoted.

> **What this path survives, scoped to AOF:** the sidecar's AOF `everysec` survives
a process or container crash — **≤1 s** of lost writes. It does **not** survive
losing the named volume or the host. The full posture, including the strongest
verification actually performed, is [docs/durability-posture.md](durability-posture.md)
— the one authority for durability claims.

#### Option A2 — the off-box backup target is part of setup (declare or decline)

Durability is the store's persistence **plus an off-box copy**. On this path AOF
is on-box, so the off-box copy is a **setup decision you make here** — never a
silent default. In `docker-compose.yml`, pick exactly one:

- **Declare a target** — fill **all five**: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`,
  `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` (the repo's backup-target contract) and
  `TORTOISE_BACKUP_KEY` (the base64 32-byte archive key; the archive is
  unreadable without it). A **partial** target is not a target: the daemon
  reports it as undecided and names the missing variables, because no
  restorable archive can be sealed from it, or
- **Decline explicitly** — set `TORTOISE_OFFBOX_BACKUP_DECLINED=1` and accept
  AOF-only durability.

Leave both unset and the daemon still boots and serves — and **reports the single
local copy loudly at startup**, so the omission cannot pass unnoticed.

A **complete** declared target also arms the daemon's off-box backup driver: it
dumps this deployment's graph to the target with the read-back-verified logical
dump, every `TORTOISE_OFFBOX_BACKUP_INTERVAL_SECONDS` (default **3600 s**, i.e.
the same hourly cadence as hosted; floor 60 s), and prunes under the shared
retention triple (24 hourly + 7 daily + 4 weekly).

- **The first archive appears after the first interval** — a declared target is
  not a copy until a run reports one, and the daemon says so at startup.
- **A failed run is reported on every attempt** (an unreachable or
  misconfigured target is a loud error line, never a silent skip) — watch the
  container log for `selfhost off-box backup`.
- **Restore** uses the same archive the hosted lane reads
  (`tortoise-logical-dump-v1` + sha256 manifest + per-object ledger). ⚠️ **It has
  not been drilled on this lane** — no self-hosted archive has been restored
  end-to-end yet, which is why the posture doc's self-hosted row is honest about
  what is *verified* rather than merely *stored*.

#### Option A3 — BYO-LLM auto-detection (zero-config)

The daemon auto-detects which LLM provider you have available at boot and logs
**one structured line** (`BYO-LLM: …`) — no mandatory `.env` editing. Detection
is derived from the daemon's own provider registries (first match wins):

1. A hosted provider key — the session-extraction registry's key set, in
   registration order: `OPENROUTER_API_KEY` → `DEEPSEEK_API_KEY` →
   `OPENAI_API_KEY` → `GEMINI_API_KEY` → `VENICE_API_KEY` (presence only; no
   call is made).
2. **Local Ollama** — `OLLAMA_HOST` when set, else `http://localhost:11434`,
   verified by `GET /api/tags` returning a JSON `models` list (the
   structured-JSON capability check). Used through the `ollama:<model>` model
   spec (e.g. `tortoise-ingest --point-model ollama:llama3.2`), whose
   `OllamaModel` resolves the SAME base (there is no silent fallback to another
   URL). A local Ollama sidecar is available as an optional compose profile:
   `docker compose --profile ollama up -d` — then point the daemon at it with
   `OLLAMA_HOST=http://ollama:11434`.

⚠️ `ANTHROPIC_API_KEY` and LM Studio are **not** detected: no daemon code path
routes Anthropic (the hosted lane records the #722 decision that its presence
must not count as a provider) or reads an LM Studio base URL. The signal names
only providers the daemon can actually use.

When nothing is found the daemon prints an actionable hint and still boots and
serves. No secret value is ever logged — only the provider name and, where a
local server exposes one, the model id.

In the compose stack the `tortoise` service forwards these knobs from `.env`
(`OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
`VENICE_API_KEY`, `OLLAMA_HOST`) — compose's `.env` is interpolation-only, so a
value set there reaches the container only through that mapping. Detection
runs once at daemon startup (not at module import), in the background so it
never delays the bind.

**The `agent-host` pattern is deliberately excluded.** Routing the daemon
through the operator's local Claude Code / Codex CLI subscription would send
traffic through a subscription whose ToS binds the CLI to one human operator —
provider API keys + local Ollama cover the BYO-LLM surface without that risk
(decision recorded on #15905).

### Option B — Bare container (multi-writer variant) *(requires Docker)*

Same image, standalone — useful when you don't want the full compose stack:

```bash
# generate a strong password first, e.g.:  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
docker run -d --name tortoise-falkordb -p 127.0.0.1:6379:6379 \
  -e REDIS_ARGS="--requirepass <your-password> --appendonly yes" \
  falkordb/falkordb-server:v4.20.4
```

Pinned, not `:latest` (#8124): the floating tag drifted to engine 6.0.x, which
panics the server (`reply.rs:655`, `reply_compact`) on a Cypher shape that mixes
an aggregate with a property column — `OPTIONAL MATCH (s) RETURN count(s) AS n,
s.harness AS h` — and the process EXITS, so it reads as an unreachable database
rather than a crash. This is the same pin the compose stack above uses.

Point Tortoise at it with `TORTOISE_DB_URI=docker://:<your-password>@localhost:6379/tortoise`.

⚠️ Auth/AOF go via the **`REDIS_ARGS` env var** — the falkordb image entrypoint ignores command-line args. A bare `--requirepass` as a run arg silently starts a passwordless sidecar. This variant runs only the sidecar (no daemon), so the off-box backup target is still **your** setup step — see [Option A2](#option-a2--the-off-box-backup-target-is-part-of-setup-declare-or-decline).

### Option C — Embedded (single-agent eval only, no Docker)

`tortoise init` auto-creates `~/.tortoise/tortoise.db` using **falkordblite** (a self-contained, SQLite-backed FalkorDB). Nothing to run, nothing to manage — the CLI handles it. Explicit form (recommended, suppresses the fallback notice): `tortoise init --path ~/.tortoise/tortoise.db`, or set `TORTOISE_DB_PATH` in the MCP client's `env` block per step 3.

> ⚠️ **Embedded FalkorDBLite is SINGLE-WRITER / EVAL ONLY.** Concurrent writers (multiple agents) lose data on this engine. Fine for one agent evaluating Tortoise; for a team or production use Option A/B or Cloud.

## 3. Set the DB environment variable

| Env var | Used with | Example |
|---|---|---|
| `TORTOISE_DB_URI` | Docker (Option A/B) | `docker://:<generated-password>@localhost:6379/tortoise` (see step above — `<generated-password>` is read from `/secrets/falkordb_password`) |
| `TORTOISE_DB_PATH` | Embedded (Option C) | `~/.tortoise/tortoise.db` (the default) |
| `TORTOISE_EVENT_LOG_BASE_DIR` | Rebuild journal (daemon) | `/data/events` — set by `docker-compose.yml`; the daemon also defaults it when `/data` is a mount. Per-graph JSONL: `derived = replay(journal)`, so `tortoise rebuild --dir` can reconstruct the graph. It is the **REBUILD source, not the durability mechanism** — see [docs/durability-posture.md](durability-posture.md) |

⚠️ Set these in your **MCP client's `env` block** (step 5) — **not** in a `.env` file. A repo-root `.env` is only auto-loaded for editable installs; the CLI reads the process environment only. (With the compose daemon, the URI is already wired inside compose — host-side clients only need it if they talk to the sidecar directly.)

## 4. Create your first graph

```bash
tortoise init          # interactive — creates the graph, writes a welcome Point
tortoise init --yes    # same, no prompts (auto-indexes the repo you're inside, if any)
```

`tortoise init` resolves the DB target from `TORTOISE_DB_URI` (Docker) or `TORTOISE_DB_PATH` (embedded); the embedded success line labels itself single-writer eval only. Running bare `tortoise init` with neither var set also works — the CLI defaults to the embedded engine and prints a one-line "embedded engine active — eval-only fallback" notice first. That is expected on Option C; the Docker path (Option A) never sees it.

To index an existing repo's markdown files:

```bash
tortoise index github https://github.com/your/repo --db '<path-or-uri>'
```

`index github` clones the repo (or accepts a local path), extracts deterministically with offline mock models, and writes Points/Operators to the graph — idempotent across runs. For richer LLM-based extraction, use the standalone ingest CLI instead — `tortoise-ingest transcript.txt --db <path-or-uri>` (or `python -m tortoise.ingest`). It ingests a transcript file, requires `--db`, and defaults to offline mock models; pass `--point-model`/`--relation-model` (e.g. `ollama:llama3.2:3b`) to use a real LLM. `tortoise onboard` runs the full init → index → demo → doctor flow and passes the same resolved DB target to each step, so it works in embedded-only mode too (it used to crash; fixed in #705).

For a LOCAL corpus of `.md` files (your own notes, docs, session exports), use the
unified index path — [§4b Index a local corpus](#4b-index-a-local-corpus-of-markdown-files-the-unified-index-path) — which writes Sources + Events idempotently (a document is a Source, not a `:Document` node — D10) and is what the session-end hook's reconciliation sweep uses.

> **Indexing cost (real-world):** indexing is CPU-bound extraction, not I/O — a few hundred markdown files takes **minutes** (measured: ~280s for a 261-md repo on embedded with offline mock models). It is not hung; `tortoise onboard` Step 3 and the Q5 ingestion step run in the background until done.

## 4b. Index a local corpus of markdown files (the unified index path)

`tortoise index directory <corpus-dir> [--db URI] [--corpus-name NAME] [--metadata]`
walks a directory of `.md` files and writes **Sources + Events** — a corpus
Source per file, plus, for a doc-classified file, the per-file document (a
`:Source` carrying `documentKind`, keyed by its `documentId` and linked from
the file Source by a `references` edge — D10 retires the `:Document` label,
it does not merge the file Source and the document into one node) — and a
session/meeting Event for session exports. It is idempotent across runs
(re-runs converge to `skipped`).

```bash
tortoise index directory ~/notes --db "docker://:<generated-password>@localhost:6379/tortoise"
# stdout: ONE JSON line = the honest summary — the machine contract
#   {"directory": ..., "corpus_name": ..., "file_count": 3, "indexed": 3,
#    "updated": 0, "skipped": 0, "failed": 0, "aborted": 0, "ignored": 0,
#    "errors": [], "by_kind": {"agentSession": 2, "document": 1}, ...}
# stderr: the human-readable rendering
```

- **Exit code 0 = the run COMPLETED** (even with `failed > 0` — per-file
  failures are *reported* in the summary, never encoded in the exit code).
  Exit 1 = a pre-walk argument error or an unreachable graph.
- **`--metadata`** (opt-in): run LLM metadata extraction + session embeddings.
  Default is the no-network mode (`extract_metadata=False`).
- **`--corpus-name`**: the corpus identity in the `corpus://<name>/…` urls.
  Default = the directory basename. **On a shared graph, give each corpus a
  unique `corpus_name`** — two corpora with the same basename collide on the
  same urls.
- **Env fallback**: with no positional dir, `TORTOISE_INGEST_BASE_DIR` is used;
  with both absent, the CLI exits 1 naming both surfaces.

### Env table (all seven indexing vars)

| Var | Default | Precedence / notes |
|-----|---------|--------------------|
| `TORTOISE_DB_URI` | (unset → embedded) | Docker URI for the durable multi-writer graph; concurrent writers verified at 5 processes |
| `TORTOISE_INGEST_BASE_DIR` | (unset → no sandbox) | SECURITY sandbox: corpus dirs + progress files + resolved symlink targets must stay under it. Not the corpus selector. A typo here = pre-walk error |
| `TORTOISE_SESSION_CORPUS` | `~/.tortoise/docs/conversations` | The session-end hook's sweep-corpus selector (passed positionally). ⚠️ The base-dir-vs-corpus confusion: setting this to the real corpus while the DB points at a test graph sweeps the whole corpus into the wrong DB |
| `TORTOISE_MAX_FILE_MB` | `50` | Two-layer size guard (float MB); at/over the limit → rejected before any read |
| `TORTOISE_EMBEDDING_REPAIR_BACKOFF_HOURS` | `24` | Across-run bound on embedding-repair retries after an outage (float hours) |
| `TORTOISE_INDEX_NO_NETWORK` | (unset) | TEST-ONLY: forces the no-network omission at the new-path boundary; never honored inside the shared embedding — the frozen legacy path still embeds |
| `TORTOISE_INDEX_CHILD_STDERR` | (unset) | Debug-redirect for the backgrounded sweep: full child output (stdout+stderr), truncate-on-open, fail-safe on relative/missing-parent targets |

### Corpus layout

- **Only `*.md` is indexed — case-sensitively.** A corpus that is mostly PDFs
  reports `{file_count: 0, ignored: N}` — a zero `file_count` on a non-empty
  dir means the corpus is not markdown.
- Default session corpus: `~/.tortoise/docs/conversations` (or
  `TORTOISE_SESSION_CORPUS`).
- Session files: frontmatter `sessionId` (or `file_<stem>` fallback). Meeting
  files: `fileType: meeting` + title/date. Everything else = document.

### Verify your index

```bash
tortoise list-sources          # flat rows: url + sourceKind + points
tortoise doctor                # health check incl. the session-indexing surface
```

`session_index_health` is **session-family-only** — meeting/doc files always
appear in `unindexed` by necessity (health buckets every sessionless file).
For mixed corpora, verify with `list_sources` (count + `by_kind`) instead;
use health for the session corpus.

### Operational gotchas (each is accept-and-document — known, pinned behavior)

1. **Embedded FTS returns `[]` silently.** The default embedded backend has no
   fulltext index — `tortoise_fts_query` returns empty results deterministically.
   Text search by title requires the server-mode (`bolt://`/docker) graph.
2. **After any `rebuild_all`, session/meeting provenance edges are gone** until
   you re-run `tortoise index directory` (the re-index is the repair oracle).
   Document edges survive rebuild.
3. **Renaming/moving a corpus forks Sources.** The `corpus://` url encodes the
   basename — a rename changes every url and doubles the Sources. Use the
   explicit `--corpus-name` to keep the identity.
4. **Resume fast-skip keys use (size, mtime).** A same-size edit within the
   same mtime second can be skipped as unchanged on a `progress_file` resume —
   re-run without the progress file to force the full read.
5. **`TORTOISE_INDEX_NO_NETWORK` is test-only.** An accidentally-set value
   disables LLM/embeddings (warnings only in `errors[]`).
6. **Deleting a corpus file leaves its Source/Event/edges live** (historical
   records — accept-and-document). Health shows no false stale/unindexed for
   it; `list_sources` still lists it.
7. **A failed background sweep is invisible by default** — the hook always
   exits 0. Set `TORTOISE_INDEX_CHILD_STDERR` proactively and check
   `list_sources`/health periodically (see below).

### Monitoring the background session-end hook

The session-end hook runs a corpus-wide reconciliation sweep at every session
close — backgrounded, always exits 0. A sweep failing every session end is
invisible by default. To monitor:

```bash
export TORTOISE_INDEX_CHILD_STDERR=~/.tortoise-index-child.log   # capture the sweep output
tortoise list-sources && tortoise doctor                         # periodic check
```

Run `tortoise doctor` after upgrades.

### What the agent is told when capture does not land (#4041)

Capture is best-effort and a capture that does not land is **spooled locally
and retried**, so it is never lost. But a silent non-capture used to be
invisible from inside the agent: the local breadcrumbs (written under
`~/.tortoise/capture-errors/`) were written and read by nobody that could tell
the user. The Claude Code `SessionStart` hook now **renders those breadcrumbs to
stdout**, which Claude Code injects into the session context — so the agent
(and you) are told in the same place the memory digest arrives:

```text
code:     capture-failure
what:     Tortoise memory for this project has NOT been filed since <when>. claude capture is affected.
why:      <the recorded error, one bounded line, secrets redacted>
next:     Recovery: `tortoise session drain` retries filing from the local spool now; `tortoise doctor` reports capture health; capture is enabled with TORTOISE_CAPTURE=1. Memory is not filed until a retry succeeds, and the turns stay spooled locally meanwhile.
```

`code` is the machine-readable marker — the same `kind` the writers use
(`capture-failure` from a filing that did not land; `install-inert` when the seam could not
run — either it resolved no module dir, or a module dir resolved but no `python3` was on
`PATH`). The wording is deliberately factual: memory is **not
filed**, never "failed", because the turns are still on the local spool — and
`tortoise session drain` (also run in the background at every session start) is
what files them. The recovery half is written as available actions rather than
commands, because Claude Code treats hook output framed as out-of-band system
commands as a prompt-injection attempt and surfaces it to the user instead of
injecting it.

The `install-inert` form is rendered by the hook itself in **pure shell**,
because that record is reached precisely when the interpreter or the module
directory could not be resolved — a Python-only reader could never report it.
No breadcrumb file means **no output at all**, and the hook still exits 0.

**The two causes are independent and both are reported (#5838).** Each `kind`
owns its own slot — `capture-failure` in `<harness>.json`, `install-inert` in
`<harness>-install.json` — so an inert install no longer overwrites a live
quota or network refusal. A machine can be over quota *and* have a moved
checkout, so the payload may carry **two four-line blocks**, one per record;
the hook reads both slots rather than picking one.

The dashboard is deliberately not the surface for this: the agent session is.

⚠️ **Coverage gap:** only the Claude Code `SessionStart` seam reads the
breadcrumb back. Codex and Cursor ship a `session-end.sh` only — they have no
`SessionStart` hook, so their agents are not told (the breadcrumb is still
written for them).

### Upgrading an existing hook install

Installed hooks are per-project copies (`.claude/hooks/session-start.sh`,
`.claude/hooks/session-end.sh`, `.claude/hooks/session-turn.sh`) plus a merged
`.claude/settings.json` fragment. `session-turn.sh` (#3963) is the per-turn
cheap capture: at every user prompt it spools the conversation locally with no
network call, so a killed or interrupted session is still filed later by the
SessionStart drain. It needs a `UserPromptSubmit` entry with `"timeout": 30`.
The install is **drift-checked**: each shipped script carries a canonical
`# tortoise-hook-version: N` marker, and the settings entry each script needs
must carry a per-hook `timeout`. A stale install is silent — the hook is
fail-open (`2>/dev/null || exit 0`), so a pre-fix copy keeps filing no sessions
without any error. Check and repair it in place:

```bash
cd /path/to/your/project      # the dir containing .claude/
tortoise hooks status         # reports drift, exit 1 when the install is stale
tortoise hooks upgrade        # re-copies both scripts AND merges the settings
```

`tortoise hooks upgrade` is idempotent and also performs a fresh install when
nothing is present. The repair has **two halves**, because the two halves of
the seam live in different files:

- **Scripts** — re-copied from `tortoise/claude-hooks/`; the marker then reads
the current generation. (The previous copy is backed up to `<name>.bak`
whenever its bytes differ, before it is restored.) This includes adding the
`session-turn.sh` entry on an install that predates #3963.
- **`.claude/settings.json`** — the hook entry's `timeout` is **merged in**, not
overwritten. #3754 made the `timeout` load-bearing: Claude Code cancels a
`SessionEnd` hook at its 1.5 s default, and a pre-#3754 settings file has no
`timeout` at all, so re-copying the script alone repairs nothing. The merge
preserves every other settings key and foreign hook, and only ever touches the
entries that invoke these two scripts.

`tortoise doctor` runs the same check and reports `❌ Capture hooks` when the
install is stale (run it after upgrades, as above). Manual fallback for a
non-CLI host:

```bash
cp tortoise/claude-hooks/session-start.sh .claude/hooks/session-start.sh
cp tortoise/claude-hooks/session-end.sh   .claude/hooks/session-end.sh
cp tortoise/claude-hooks/session-turn.sh  .claude/hooks/session-turn.sh
chmod +x .claude/hooks/session-start.sh .claude/hooks/session-end.sh .claude/hooks/session-turn.sh
grep '^# tortoise-hook-version:' .claude/hooks/session-*.sh   # one marker each
# and add "timeout": 60 to the SessionStart/SessionEnd entries and
# "timeout": 30 to the UserPromptSubmit entry in .claude/settings.json
```

The marker is bumped on every behavioural edit, so a copy without the current
generation is stale by construction. An un-upgraded copy from before the
index-path migration still invokes the legacy `index sessions` — which becomes
`nohup command-not-found → /dev/null` after the legacy CLI is removed, another
silent failure.

**The ORDER of the two `SessionStart` steps is part of that contract (#3796).**
Two independent things run at every session start: the memory digest
(`tortoise context`, whose stdout Claude Code injects) and the install-probe
beacon (`tortoise session probe`, the `install_probe_<harness>` signal the
dashboard's onboarding state reads). The beacon is **dispatched first** and
reaped after the digest finishes, so it is on the wire before the digest can
spend its first second. Before generation 11 the digest ran to completion in the
foreground and the POST was only sent after it returned, so a busy-but-live
embedded store — whose acquisition prefix the hook does not bound — could delay
the beacon past the harness's `SessionStart` timeout; a harness that kills a
slow hook kills the beacon with it, and the dashboard then reads a correctly
installed seam as `install-pending`. The probe writes nothing to stdout (the
digest's stdout is the injection channel), so the two can run concurrently
without contaminating what Claude Code injects.

**This is why the upgrade matters, not just the copy:** installed hook bytes are
frozen at install time, so a copy left at generation 10 keeps the serialized
order indefinitely while `tortoise hooks status` would report it current if the
marker had not moved. `tortoise hooks upgrade` (or the manual `cp` above) is
what actually carries the new order to an existing install.

### How to restore (backup → wipe → rebuild → re-index)

1. Back up: (1) the corpus files (source of truth), (2) the FULL `events/`
   JSONL directory — the sole replay source for Sources and Events, document
   Sources included (their `DocumentCreated` events replay onto `:Source`); on
   the compose daemon this is the `tortoise-data` volume at `/data/events`
   (`TORTOISE_EVENT_LOG_BASE_DIR`); (3) the db file.
2. Restore onto a fresh graph — `rebuild_all` is line-tolerant (a torn
   trailing line from a crash is skipped, never fatal). The rebuild wipes the
   target graph first, so it requires an explicit per-call opt-in (#2944) —
   the CLI below IS that authorization:

    ```bash
    python -m tortoise rebuild --dir "<events-dir>" --db "<db-path>"
    ```

3. Re-index the corpus:

    ```bash
    tortoise index directory '<corpus-dir>'
    ```

4. **Verify — including an EDGE check.** `session_index_health` is edge-blind;
   declare success only after checking a recall/edge surface too:

    ```bash
    tortoise list-sources                     # count == file_count
    tortoise doctor                           # health
    # edge check: a recall on an indexed url must return its neighbor
    ```

**Upgrading is forward-only** — there is no binary rollback, so a binary that
predates #3585, replaying a journal written by a newer one, cannot fold the new
record kinds: it warns that the type is unrecognized and skips it, and the
rebuilt graph is silently incomplete. (It also reintroduces wipe-before-parse,
turning one torn line into total loss.) Conversely, a binary carrying #3585 or
later **fails the replay loudly** (R8) on the graph-backed rebuild and recover
engines: the run names the first few of the REFUSED records together with their
total count, and refuses — so you get a refusal rather than a silently incomplete
graph. (Exempt records are unfolded too, but they are neither counted nor
refused: see `EXEMPT_SHAPES`.) (The
in-memory index opens no run boundary, so it warns only.) Either way the restore
path is a pre-release backup per the drill above, not a downgrade.

## 8. Expansion packs (optional)

Tortoise ships five starter expansion packs by default (`dev`, `marketing`,
`product-strategy`, `pm`, `agent-ops`) — YAML manifests that extend the core
ontology with a domain vocabulary, chains, and extraction guidance. The
starter set loads automatically on every install, and the packs your
deployment loaded are the directories under `TORTOISE_PACKS_DIR` (the MCP
`tortoise_packs_list` tool was removed in #11609 — on self-host, packs are
configured by DIRECTORY and the `tortoise pack` CLI, never over REST:
`GET /v1/packs` is a HOSTED-only route and the self-host app does not serve it).

- **Use a custom pack:** put `packs/<namespace>/manifest.yaml` under
  `TORTOISE_PACKS_DIR` and restart (missing/empty dirs warn and fall back —
  never a silent empty registry).
- **Author one:** `tortoise pack new mydomain` scaffolds from the template;
  `tortoise pack validate <dir>` checks it against the shared validator
  before you install.
- **Learn the format:** [docs/EXPANSION_PACKS.md](EXPANSION_PACKS.md) (behavior)
  - `packs/_template/manifest.yaml` (schema).

## Troubleshooting: why isn't my file indexed?

1. Re-run `tortoise index directory <dir>` manually and read the `errors[]`
   entries (each names the rel-path + a cause-class: `decode` / `size` /
   `escape` / `structural` / `filename`).
2. Check the file extension — only case-sensitive `*.md`.
3. Check `TORTOISE_MAX_FILE_MB` — an over-limit file is rejected before read.
4. Check symlinks — an out-of-base resolved target is rejected (`escape`).
5. Check health / `list_sources` for the session corpus.

### Supported topologies

- **One machine + embedded default** (eval): single-writer; two processes on
  one embedded file is the #6761 crash class.
- **One graph + N corpora**: give each corpus a unique `corpus_name`
  (same-basename corpora collide on the urls).
- **Concurrent writers**: `bolt://` (docker) — design-supported via
  MERGE-keyed writes; **integration-tested to 5 concurrent writers**
  (`tests/test_embedded_concurrency.py::test_concurrent_writers_live_falkor_no_lost_writes`,
  five writer processes on one graph, no lost writes). That is verified
  coverage, not a supported ceiling. Two embedded DBs never sync (no
  replication exists); NFS/shared-volume multi-writer is untested.

  Measured capacity per deployment mode — concurrency, rate limits,
  graph-size caps, retrieval latency, storage footprint, belief-propagation
  cost — with every number's source: [docs/capacity.md](capacity.md).

## 5. Connect your agent (MCP)

One transport per setup (mirrors README §2): hosted + the Docker path talk
to the **daemon over HTTP** (`http://localhost:8000/mcp`); the no-Docker
single-agent eval path talks **stdio** (a local `python3 -m
tortoise.mcp_server`) — the eval path connects over stdio by default and
never needs a daemon (running the embedded daemon yourself via `selfhost` /
`serve --http` is optional and still eval-only; see below). Never the
other way around — the Docker path has no stdio config.

### Docker path (recommended) — connect to the daemon

The compose daemon serves MCP at `http://localhost:8000/mcp`:

```bash
claude mcp add --transport http tortoise http://localhost:8000/mcp
```

> ℹ️ **Claude Code scope + approval.** `claude mcp add` writes **local**
> scope by default — `~/.claude.json`, under this project's entry: private to
> you, this project only, **never committed**. It skips the project-scope
> server approval, but no scope is approval-free: Claude Code asks permission
> the first time it calls each MCP tool (allow it once, or pre-allow
> `mcp__tortoise__*`). `Added …` means the entry was written, not that it
> connected — `claude mcp list` is the check.
>
> **Sharing the config with the repo instead?** `--scope project` writes a
> **committable** `.mcp.json` at the project root, approved once per machine —
> start `claude` in the project and allow the prompt, or run `/mcp`
> (`claude mcp reset-project-choices` resets the choice). This command sends no
> `--header`, so the file carries no key at all.

Or add to `.mcp.json` — **project scope, so the file is committable** (no
key here: a local daemon needs none):

```json
{
  "mcpServers": {
    "tortoise": {
      "type": "http",
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

### Scripting / agent tooling — the thin Python driver (`tortoise-client`)

For Python scripts and agent integrations, install the thin driver (#526) —
it connects to the daemon over MCP and never embeds the engine. It is not on
PyPI yet, and it cannot be pip-installed from the repo subdirectory (its shared
modules are staged at build time), so build the wheel and install it. Use its
own virtualenv, **not** the one from §1: `tortoise-client` and `tortoise-graph`
both ship a top-level `tortoise` package, so co-installing overwrites files and
breaks the engine (see `client/README.md` §Install).

```bash
# pypi.org/pypi/tortoise-client → 404, so there is no `pip install tortoise-client` yet
python3 -m venv ~/.venv-tortoise-client   # its OWN venv — never §1's (that one holds the engine)
source ~/.venv-tortoise-client/bin/activate
git clone https://github.com/daniel-ospina/tortoise.git ~/tortoise-client-src   # build tree, outside your engine clone
cd ~/tortoise-client-src && git checkout v0.2.1   # the released tag — client and engine ship in lockstep
bash client/build_client.sh          # stages the shared modules, builds dist-client/*.whl
pip install dist-client/*.whl        # thin driver only — no engine code, no engine deps
# TORTOISE_MCP_URL defaults to http://localhost:8000/mcp — set TORTOISE_API_KEY if the daemon requires auth
tortoise-client status          # connectivity + tool-count probe
```

Once `tortoise-client` is published to PyPI, this block collapses to
`pip install tortoise-client`.

```python
# client-first import surface (tortoise.mcp_client also works)
from tortoise_client import status, call_tool
print(status())
```

> ℹ️ That leaves `~/.venv-tortoise-client` active for the rest of this shell (the example
> above needs it), and it holds only the driver — not the engine's `tortoise` CLI. The
> engine commands below (`tortoise key create`, `tortoise serve`, §6's `tortoise doctor` /
> `tortoise backup`, §7's `tortoise export`) run from the environment you installed the
> engine into (§1's `.venv`): run `deactivate`, `cd` to that directory, and
> `source .venv/bin/activate` before running them.

### No-Docker path (single-agent eval) — stdio

Add a `tortoise` server to your MCP client's config — `.mcp.json` for Claude
Code, or the equivalent for your client (Cursor: `.cursor/mcp.json`, whose
stdio entry needs `"type": "stdio"`):

```json
{
  "mcpServers": {
    "tortoise": {
      "command": "python3",
      "args": ["-m", "tortoise.mcp_server"],
      "cwd": "/abs/path/to/tortoise",
      "env": {
        "PYTHONPATH": "/abs/path/to/tortoise",
        "TORTOISE_DB_PATH": "~/.tortoise/tortoise.db"
      }
    }
  }
}
```

- This runs **embedded FalkorDBLite — single-writer, eval only**. A single agent is fine; two or more MCP clients sharing the embedded DB are concurrent writers and lose data. For multiple agents use the Docker path above.
- If you installed with `pip install git+...` (no clone), drop `cwd` and `PYTHONPATH` — the package is importable from anywhere.
- Inside a venv, `python3` must be the venv's interpreter (e.g. `/abs/path/to/tortoise/.venv/bin/python3`), not a different system Python.
- ⚠️ `tortoise serve` hard-exits unless `TORTOISE_DB_URI` or `TORTOISE_DB_PATH` is set — the config above always sets one.

### Dev-mode note: don't set TORTOISE_API_KEY for stdio

The stdio transport can't carry auth tokens. If `TORTOISE_API_KEY` is set, every MCP tool rejects your calls — and without `TORTOISE_SECRET_PEPPER` the server crashes at import. Leave both unset for local stdio.

**Authenticated local MCP (optional):** for real auth over localhost, use the HTTP server with tenant keys:

```bash
tortoise key create                 # prints a tt_... key once
tortoise serve --http --auth tenant # streamable-http on http://127.0.0.1:8000/mcp
```

Point your client at `http://127.0.0.1:8000/mcp` with header `Authorization: Bearer tt_<key>`.

> ℹ️ `serve --http --auth tenant` on an **embedded** DB is single-agent eval only — a durable team deployment uses Docker (Option A/B) or Cloud. (Compose users: the daemon already serves `/mcp` with auth via `TORTOISE_API_KEY`.)
> ℹ️ HTTP tenant mode uses a fresh `org_{id}` namespace — data you wrote over stdio stays in the `tortoise` graph. They're separate namespaces.

## 6. Verify and back up

```bash
tortoise doctor                                        # health check
tortoise backup --db ~/.tortoise/tortoise.db           # snapshot → backups/<timestamp>/
```

## 7. Migrating from self-hosted to cloud

Tortoise ships a first-class migration path: **`tortoise export` → hosted import**. Your graph — Points, operators, and edge topology — is exported as a versioned, encrypted artifact (`tortoise-export-v1`) and ingested by the hosted API, preserving **Point IDs and edge topology** (belief scores are derived, so EP recomputes server-side as on any surface). The journey is verified end-to-end by the **E2E-12-D** suite's `test_parity_export_import` case, which asserts structure parity — node/edge counts, Point IDs, operator topology — strictly stronger than the replay baseline below.

> ✅ **Automated export → import is the primary path.** The manual replay path below remains the documented fallback (and the only path on versions without the export tool).

**What carries over:** everything the artifact captures — Points, edges (operators), Point IDs, and edge topology. Queries, `context` digests, and the MCP tools behave identically on hosted.

**What does NOT carry over:** belief scores are not copied — EP recomputes over the imported graph. API keys are **not portable across surfaces**: a selfhost static key is rejected by hosted and a hosted key is rejected by your daemon (both 401 — keys are scoped per team/surface), so you register a fresh hosted team + key below.

### Automated path: `tortoise export` → import

1. **Export the selfhost graph** to a versioned, encrypted artifact:

   ```bash
   tortoise export --db ~/.tortoise/tortoise.db --output graph.tortoise
   # {"status":"ok","output":"graph.tortoise",...,"node_count":N,"edge_count":M}
   ```

   The artifact is encrypted by default (AES-256-GCM). Set `TORTOISE_BACKUP_KEY` (base64 32-byte) to use a key you control; otherwise the CLI generates a fresh key and prints it once as `key_b64` on the stdout JSON line — **keep it safe, you need it to import**. `--no-encrypt` exists but warns loudly (plaintext graph on disk).

2. **Register a hosted account** — [tortoise.premiselabs.co/signup](https://tortoise.premiselabs.co/signup) (Supabase sign-up), or mint a free hosted team + key with no email:

   ```bash
   tortoise signup
   # ✅ Free team created — API key printed once, saved to .tortoise
   ```

3. **Connect a working directory to cloud**:

   ```bash
   tortoise init --api-key 'tt_<your-key>'   # saves .tortoise config in this directory
   ```

4. **Import the artifact** into the team graph (owner session auth — the import endpoint is owner-scoped, like export):

   ```bash
   curl -X POST "https://api.premiselabs.co/v1/organizations/<org_id>/import" \
     -H "Authorization: Bearer <owner-session-jwt>" \
     -H "Content-Type: application/vnd.tortoise.export.v1" \
     -H "X-Tortoise-Import-Key: <key_b64>" \
     --data-binary @graph.tortoise
   # {"imported":true,"already":false,"id":"<sha>","restored":{"nodes":N,"edges":M}}
   ```

   Re-importing the same artifact is idempotent (`{"imported":false,"already":true}` — no double-swap), and a failed/tampered artifact never touches the live graph (quarantined, 422).

5. **Verify parity** — the counts returned by import (`restored`) should match your source graph, and the structure tools confirm it:

   ```bash
   tortoise doctor          # selfhost health
   tortoise team info       # hosted team + usage
   ```

   Then call the structure tool over MCP on each surface — `tortoise_graph_overview` with `section="structure_check"` (chain integrity; `tortoise_check_structure` retired into it, #11609) and with `section="structure"` (counts: total points + per-gate breakdown; `tortoise_summarize_structure` retired into it, #4282) — and compare the hosted counts to your selfhost graph. When hosted reaches parity and answers your queries, decommission the daemon at your leisure.

### Fallback: manual replay

If you are on a version without the export tool, or you prefer to re-create knowledge rather than copy the graph, replay it through the hosted ingest path. Your selfhost daemon keeps serving the graph while you replay, and hosted answers with content parity (Point IDs and edge topology are NOT carried over by replay).

1. **Keep your selfhost daemon running** — the graph stays live and queryable while you set up cloud:

   ```bash
   docker compose up -d        # or leave your embedded DB in place
   tortoise doctor             # confirm the local graph is healthy
   ```

2. **Replay the knowledge** through the hosted ingest path (run from the connected directory):

   ```bash
   # Sessions/transcripts you captured while self-hosted
   # (session capture requires explicit consent — TORTOISE_CAPTURE=1)
   TORTOISE_CAPTURE=1 tortoise session capture --file transcript.txt

   # Individual claims (or bulk via REST POST /v1/points or the SDK)
   tortoise create-point "The decision was approved" --kind statement
   ```

3. **Verify parity** — same checks as the automated path; replay reaches content parity (every replayed knowledge item present on hosted), the automated path additionally preserves Point IDs and edge topology.

## Meeting transcripts — manual ingestion

Beta flow (R4c): turn a meeting transcript into **Events + draft Points** with
source provenance. Mining is **manual by design** — you run it; sessions
capture is the automatic path. The extractor is deterministic and offline
(no LLM call): every `Speaker: text` line becomes a draft Point, and the
session produces ≥3 events: a **meeting** event, **decision** events (decision
language), and **friction**/**milestone** events (contradictions).

**Try it with the bundled sample** (repo checkout — `tests/sample_transcript.txt`):

```bash
tortoise mine-conversation tests/sample_transcript.txt \
  --source-id 2026-08-14-sync
```

Output:

- `mine-<source-id>.jsonl` — the mining event log in the current directory
- A printed summary: events (gate: ≥3), draft points, operators, and the
  per-event kind list

**Mine into your graph** — add `--db` to project Points into FalkorDB
(embedded path: `--db ~/.tortoise/tortoise.db`; Docker URI: `--db
docker://:<generated-password>@localhost:6379/tortoise`). Points land as **draft** in a
W-3-gated batch — the SDK/MCP path returns `batch_status` in its result; the
CLI prints event/point/operator counts (watch for `FalkorDB unavailable`
warnings, which mean projection failed and you're in log-only mode). Review
and promote drafts when you're ready (`tortoise_refresh_confidence(scope="promote",
point_id=…)` MCP tool — the door `tortoise_promote_point` was retired into, #11609 — /
`TortoiseSDK.promote_point`).

**Your own transcript:** any plain-text file with `Name: statement` lines.
The sample transcript is an 8-line sync between `Connor` and `Spencer` that
demonstrates the full mix (meeting + decision + friction).

**Batch / SDK / MCP:**

- SDK: `TortoiseSDK(db_path).mine_corpus(directory)` — batch-mine a folder of
  transcripts (ingest + mine per file, resume + dedup built in).
- MCP (stdio): `tortoise_ingest_knowledge(conversation=..., source_id=...)`
  for one transcript, or `tortoise_mine_knowledge_from_directory(directory=...)`
  for a batch — the two doors `tortoise_mine_conversations` was retired into
  (#11609; row 16 widened into `tortoise_ingest_knowledge` in #15761). Hosted HTTP
  excludes the directory door entirely. `tortoise_ingest_knowledge` is excluded
  there on its raw-transcript arm ONLY (`conversation=` as a string with
  `source_id=`), keeping the retired door's posture per-arm (security #1090) — run
  `tortoise serve` locally (stdio) for that arm. Its other arms (`text=` for
  documents/notes, `conversation=` as a turn list, and `items=`) are served over
  hosted HTTP.

Mining details and the W-3 batch gate: `tortoise/mining.py`
(`ConversationMiner`, `mine_conversation`, `mine_corpus`); the onboarding
skill teaches the same flow at `tortoise/onboarding/SKILL.md` (the
AGENT_ONBOARDING.md prompt it replaced is archived under
`tortoise/onboarding/archive/`, M8).

## GitHub docs — claim mining (#1724)

Once a docs corpus is indexed (the GitHub docs fetcher stages it under
`$TORTOISE_INGEST_BASE_DIR/<org>/<repo>/`, or you point at any local markdown
directory), you can extract the **claims** the docs make into your graph:

```bash
tortoise mine-docs --dir ~/ingest/acme/repo1 --db ~/.tortoise/tortoise.db \
  --repo acme/repo1
```

What it does:

- walks every `*.md` classified as a **document**, and writes one **draft**
  `statement` Point per extracted claim: `(Point)-[:extractedFrom]->(Source)`
  pointing at the document's Source, plus `(Point)-[:aboutObject]->(Object)` to
  the repo/project entity you name with `--repo` (or, when the corpus sits in
  the staged `<org>/<repo>` layout, the one derived from the path).
- expects a claim to carry a cue — normative (`must`, `never`, `always`,
  `required`), decision (`decision`, `ruling`, `overrides`) or lifecycle
  (`deprecated`, `superseded`, `retired`). Fenced code, tables, checkbox items
  and cue-less prose are **not** claims. There is no model call: the extractor
  is deterministic and offline, so a run costs no tokens and no network.
- **dedups two ways** — an unchanged document is skipped outright, and a claim's
  Point id is a hash of its normalized text, so re-extracting the same sentence
  lands on the same Point. Re-mining an unchanged corpus prints
  `NEW Points: 0`.

Output is the run summary (`documents`, `claims`, `NEW Points`, `Objects
wired`, plus any per-file errors); every Point is `status=draft`, so nothing
enters the live belief set until you promote it
(`TortoiseSDK.promote_point(point_id)`, or the
`tortoise_refresh_confidence(scope="promote", point_id=…)` MCP tool — the successor to
`tortoise_promote_point`, #11609).

**Honest difference from the meeting path:** batch directory docs mining (`tortoise mine-docs`)
has **no MCP tool and no hosted endpoint** — it is a self-hosted CLI verb only (for single
documents or notes over MCP, call `tortoise_ingest_knowledge(text=...)`). `tortoise
mine-conversation` / `tortoise_mine_conversations` remain the transcript path,
and over MCP that same path is `tortoise_ingest_knowledge` (the door
`tortoise_mine_knowledge_from_session` and `tortoise_mine_conversations` were retired into, #11609 / #15761).

### Automatic capture (optional Minutes integration)

The flow above is manual by design. A separate, operator-installed integration
(`integrations/meetings/minutes/`) can capture meetings **automatically**, and is
worth reading about before you enable it:

- **Capture is automatic.** When its LaunchAgent is installed, `cal-trigger.py`
polls the calendar every 60 s and starts recording when an upcoming event begins.
There is no per-meeting confirmation; the only notice is a notification that
fires automatically as recording starts (it is not a prompt), and the trigger
does not require the event to have guests.
- **Transcript text is copied into a CRM.** A watcher runs `bridge.py`, which posts
the first 50 lines of the transcript plus decisions and commitments as a note in
a **self-hosted Twenty** instance, and the attendees' names and emails as contact
records. Meeting title, decisions, and commitments (no transcript excerpt) also go
to the local Tortoise graph. Both destinations are local by default (Twenty on
`localhost:3001`, the Tortoise daemon on `localhost:8000`) and no hosted Premise
Labs server is contacted — but if you point `TWENTY_BASE_URL` at a remote host,
the transcript excerpt is sent there.
- **Meeting counterparties are not notified.** The people on the call are not
asked to consent and are not told they are being recorded, by this software or by
anything downstream of it. Enabling the integration is the operator's act of
consent.

Full data flow, and the two LaunchAgents that switch it on:
`integrations/meetings/minutes/README.md` and `integrations/crm/twenty/README.md`.

## Troubleshooting

- **`pip` refuses to install ("externally-managed-environment")** — you're on Homebrew/Ubuntu system Python. Create and activate a venv first (step 1).
- **MCP client can't find the module / tools never load** — the `python3` in the MCP config is a different interpreter than the venv you installed into. Use the venv's absolute path.
- **`tortoise serve` exits immediately with "Neither TORTOISE_DB_URI nor TORTOISE_DB_PATH is set"** — set one in the MCP client's `env` block (step 5).
- **Port 6379 already in use** — another container/process (local redis, another compose stack) is on it. Remap the sidecar: `-p 127.0.0.1:16380:6379` (Option B) or edit the compose `ports:` entry, then use `docker://:<generated-password>@localhost:16380/tortoise`.
- **Upgrading** — clone: `git pull && pip install -e .`; direct install: `pip install -U git+https://github.com/daniel-ospina/tortoise.git`.
- **`tortoise doctor` shows a Docker ❌** — expected in embedded-only mode (no container running). The graph-health check runs against the resolved DB target; `doctor --db <uri|path>` and `doctor --path` explicitly target a specific DB, and the bare `doctor` invocation works without extra flags.
- **`tortoise doctor` reports a `Credentials` or `Hosted` row you did not expect** — when a hosted
  credential is configured, `doctor` also answers the *hosted* question: `GET /health` reachable,
  and `GET /v1/team` accepted or refused, so a revoked key reads
  `❌ Hosted: … 401 Invalid API key` instead of a green report. **What counts as a hosted
  credential, precisely:** a **store file** (`./.tortoise` or `~/.tortoise/credentials.json`) always
  probes; an exported `TORTOISE_API_KEY` probes only when `TORTOISE_API_URL` is **also** set or the key
  is `tt_`/`tk_`-shaped; otherwise the row says `not probed` and **no request is made** — because that
  same variable is also the shared static secret this page tells you to set (line 65), and `doctor`
  must not ship a local secret to a hosted endpoint nobody configured. It resolves the credential through
  the ladder `tortoise config show` prints — `TORTOISE_API_KEY` → `./.tortoise` →
  `~/.tortoise/credentials.json` — so the two cannot disagree about which store won (unlike the
  transmitting verbs, which skip the checkout-local candidate by design, `doctor` does not). With
  **no** credential configured it
  prints one `ℹ️` line and makes **no** request at all. On a box where the endpoint is not reachable
  from here — a corporate proxy, an air-gapped runner — run `tortoise doctor --offline` (or
  `tortoise onboard --offline`): the local checks still run, and the row says `not probed` rather
  than implying the credential was verified.

## 8. Beta feedback & bug reports

Part of the beta cohort? Bugs and feedback go through two channels (see [beta-feedback.md](beta-feedback.md) for the full guide and triage path):

- **Bug / unexpected behavior** → [file a bug report](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml) (structured form: surface, expected vs actual, graph JSON)
- **Questions, ideas, general feedback** → [GitHub Discussions](https://github.com/daniel-ospina/tortoise/discussions)

Reports are acknowledged within 2 business days.
