---
title: "Tortoise Self-Hosted Quickstart"
type: engineering
domain: platform
doc_status: live
created: 2026-08-08
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-cli, tortoise-mcp
---

# Tortoise Self-Hosted Quickstart

Tortoise is a graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph. You run Tortoise as a service and connect your agents and tools over MCP or REST.

This guide gets you from zero to a running local server in about 5 minutes. **Docker Compose is the recommended path** (multi-writer safe, on-box AOF persistence, and optional hourly off-box backups); an embedded no-Docker path is available for single-agent local evaluation only.

Prefer a managed service? See [quickstart-cloud.md](quickstart-cloud.md). For production deployment and operations, see [infra-runbook.md](infra-runbook.md).

## Prerequisites

- **Docker** — recommended for teams, multi-agent setups, and production (`docker --version`)
- **Python ≥ 3.12** — required for the CLI and embedded local evaluation (`python3 --version`)
- **Git** — required to clone the repository (`git --version`)

## Choose your path

| Scenario | Recommended setup |
|---|---|
| Single agent, local laptop evaluation | **Embedded (Option C)** — single-writer, eval only |
| Team, multiple agents, or production | **Docker (Option A or B)** — multi-writer, on-box AOF + off-box backup |
| Zero-ops managed service | [Tortoise Cloud](quickstart-cloud.md) |

## 1. Install

```bash
# From source (recommended for Docker Compose + local tooling)
git clone https://github.com/daniel-ospina/tortoise.git
cd tortoise
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# Or install the server package from PyPI
pip install tortoise-graph
```

- **Package name:** Always install `tortoise-graph` (never bare `tortoise`, which is an unrelated PyPI package).
- **Optional vector embeddings:** `pip install -e '.[embeddings]'` (or `pip install 'tortoise-graph[embeddings]'`).
- **Off-box R2 backups:** Install the `backups` extra (`pip install -e '.[backups]'` or `pip install 'tortoise-graph[backups]'`) so `boto3` is available for the hourly backup driver (`Dockerfile.selfhost` already includes it).

## 2. Choose a database

### Option A — Docker Compose (recommended, multi-writer)

The repository ships a complete `docker-compose.yml` stack: the Tortoise daemon plus a **FalkorDB sidecar** with AOF enabled, a named data volume, a healthcheck, and automatically generated secrets.

```bash
docker compose up -d          # daemon on http://localhost:8000 (MCP at /mcp)
```

- **Generated secrets:** On first boot, `init-secrets` generates a random 32-byte FalkorDB password and API key inside the `tortoise-secrets` volume (`/secrets/`). Read the generated password for host-side CLI tools with:

  ```bash
  docker compose exec falkordb cat /secrets/falkordb_password
  ```

- **Loopback database access:** FalkorDB binds to `127.0.0.1:6379`. Host-side CLI tools connect with `TORTOISE_DB_URI=docker://:<password>@localhost:6379/tortoise`.
- **Enable HTTP authentication:** Set `TORTOISE_API_KEY` in `.env` (you can reuse `/secrets/tortoise_api_key` or supply your own strong key) before exposing the daemon beyond localhost.

> **On-box AOF scope:** AOF (`everysec`) survives a process or container crash (at most 1 second of writes), but does not survive losing the named volume or host. See [durability-posture.md](durability-posture.md) for the complete durability posture.

#### Option A2 — Configure off-box backups (declare or decline)

Full durability pairs on-box persistence with an off-box copy. In `docker-compose.yml` or `.env`, pick one:

- **Configure an R2 backup target:** Set all five variables—`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, and `TORTOISE_BACKUP_KEY` (base64-encoded 32-byte encryption key). A complete target arms the hourly backup driver (`TORTOISE_OFFBOX_BACKUP_INTERVAL_SECONDS`, default `3600`, floor `60`) with `24 hourly / 7 daily / 4 weekly` retention.
- **Accept on-box AOF only:** Set `TORTOISE_OFFBOX_BACKUP_DECLINED=1`.

If neither is set, the daemon still starts and logs a startup warning reminding you that only a single local copy exists.

#### Option A3 — BYO-LLM auto-detection

At startup, the daemon automatically detects your configured LLM provider in priority order and logs a single `BYO-LLM:` status line (never logging secret values):

1. Provider API keys in `.env` / environment: `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `VENICE_API_KEY`.
2. **Local Ollama:** `OLLAMA_HOST` (default `http://localhost:11434`), verified via `GET /api/tags`. You can start an optional local Ollama sidecar with `docker compose --profile ollama up -d` and set `OLLAMA_HOST=http://ollama:11434`, then pass `ollama:<model>` (for example `tortoise-ingest --point-model ollama:llama3.2`).

If no provider is configured, the daemon still boots and serves graph/search operations without LLM extraction.

### Option B — Standalone FalkorDB container (multi-writer)

If you want to run FalkorDB without the full Compose stack, run the same pinned FalkorDB image:

```bash
# Generate a strong password first:
# python3 -c "import secrets; print(secrets.token_urlsafe(32))"
docker run -d --name tortoise-falkordb -p 127.0.0.1:6379:6379 \
  -e REDIS_ARGS="--requirepass <your-password> --appendonly yes" \
  falkordb/falkordb-server:v4.20.4
```

Point Tortoise at it with:

```bash
export TORTOISE_DB_URI="docker://:<your-password>@localhost:6379/tortoise"
```

> Pass `--requirepass` and `--appendonly yes` inside `REDIS_ARGS` (the container entrypoint ignores bare command-line flags). Configure your off-box backup target per [Option A2](#option-a2--configure-off-box-backups-declare-or-decline).

### Option C — Embedded FalkorDBLite (single-agent eval only, no Docker)

`tortoise init` creates `~/.tortoise/tortoise.db` backed by embedded FalkorDBLite—zero services to manage:

```bash
tortoise init --path ~/.tortoise/tortoise.db
```

> **Embedded is single-writer / eval only.** Running multiple concurrent writers against one embedded file loses data. Use Docker (Option A or B) or Tortoise Cloud for teams and multi-agent workloads.

## 3. Set database environment variables

| Env var | Used with | Example |
|---|---|---|
| `TORTOISE_DB_URI` | Docker (Option A or B) | `docker://:<generated-password>@localhost:6379/tortoise` |
| `TORTOISE_DB_PATH` | Embedded (Option C) | `~/.tortoise/tortoise.db` |
| `TORTOISE_EVENT_LOG_BASE_DIR` | Rebuild journal (daemon) | `/data/events` — per-graph JSONL journal replayed by `tortoise rebuild --dir`. This is the rebuild log, not a substitute for store persistence + off-box backups (see [durability-posture.md](durability-posture.md)). |

Set `TORTOISE_DB_URI` or `TORTOISE_DB_PATH` in your shell or MCP client `env` block. (Inside Docker Compose, the daemon already has `TORTOISE_DB_URI` configured for its sidecar.)

## 4. Create and populate your first graph

```bash
tortoise init          # interactive setup — creates the graph and writes a welcome Point
tortoise init --yes    # non-interactive setup
```

### Index a GitHub repository

```bash
tortoise index github https://github.com/your/repo --db "$TORTOISE_DB_URI"
```

For LLM-based extraction from a transcript file, use `tortoise-ingest`:

```bash
tortoise-ingest transcript.txt --db "$TORTOISE_DB_URI" --point-model ollama:llama3.2
```

### Index a local directory of Markdown files

`tortoise index directory` walks a folder of `*.md` files and writes idempotent `Source` and `Event` records (documents are stored as `Source` nodes with a `documentKind` genre, linked by `references` edges):

```bash
tortoise index directory ~/notes --db "$TORTOISE_DB_URI" --corpus-name my-notes
```

- **Machine-readable output:** Prints one JSON summary line on stdout (`file_count`, `indexed`, `updated`, `skipped`, `failed`, `ignored`, `errors`, `by_kind`) and human-readable progress on stderr.
- **`--metadata`:** Opt-in flag to run LLM metadata extraction and session embeddings (default is offline/no-network).
- **`--corpus-name`:** Assign a unique name to each corpus stored in a shared graph so `corpus://<name>/...` URLs do not collide if directories share a basename or get renamed.
- **Only `*.md` files are indexed** (case-sensitive). Verify indexed sources with `tortoise list-sources` and `tortoise doctor`.

#### Indexing environment variables

| Variable | Default | Purpose |
|---|---|---|
| `TORTOISE_DB_URI` | unset (falls back to embedded) | Multi-writer Docker FalkorDB URI (verified to 5 concurrent writer processes) |
| `TORTOISE_INGEST_BASE_DIR` | unset | Security sandbox root restricting corpus directories, progress files, and symlink targets |
| `TORTOISE_SESSION_CORPUS` | `~/.tortoise/docs/conversations` | Default session corpus directory swept by the session-end hook |
| `TORTOISE_MAX_FILE_MB` | `50` | Maximum file size in MB; larger files are skipped before reading |
| `TORTOISE_EMBEDDING_REPAIR_BACKOFF_HOURS` | `24` | Backoff window (hours) before retrying failed embedding repairs |
| `TORTOISE_INDEX_NO_NETWORK` | unset | TEST-ONLY: forces the no-network omission at the new-path boundary; never honored inside the shared embedding — the legacy path still embeds |
| `TORTOISE_INDEX_CHILD_STDERR` | unset | Optional log file path capturing background hook sweep output |

#### Indexing notes

- **Embedded full-text search:** Embedded FalkorDBLite does not maintain a full-text index, so the full-text search leg of `tortoise_search_knowledge(mode="hybrid", query=...)` requires server-mode FalkorDB (`docker://` / `redis://` / `rediss://`).
- **After a journal rebuild:** Re-run `tortoise index directory <dir>` after `tortoise rebuild` to restore session and meeting provenance edges.
- **Resume fast-skip:** Resuming with a progress file skips files with identical `(size, mtime)`. Re-run without the progress file to force a full re-read.

### Mine meeting transcripts and Markdown docs (local CLI)

Extract draft claims and events offline (zero LLM cost):

```bash
# Mine a meeting transcript (Speaker: text lines) into draft Points + Events
tortoise mine-conversation tests/sample_transcript.txt \
  --source-id 2026-08-14-sync --db "$TORTOISE_DB_URI"

# Mine normative/decision claims from a local Markdown docs folder
tortoise mine-docs --dir ~/notes --db "$TORTOISE_DB_URI" --repo acme/docs
```

Extracted claims land as `draft` Points so you can review and promote them via `tortoise_update_knowledge(id, props={"status": "live"})` or `tortoise_refresh_confidence(scope="promote", point_id=...)`.

Over local stdio MCP, you can also ingest single transcripts with `tortoise_ingest_knowledge(conversation=..., source_id=...)` or a directory of transcripts with `tortoise_mine_knowledge_from_directory(directory=...)`.

### Managing Claude Code capture hooks

If you install project capture hooks (`.claude/hooks/session-start.sh`, `session-end.sh`, `session-turn.sh`), check and upgrade them in place after updating Tortoise:

```bash
cd /path/to/your/project
tortoise hooks status     # exits 1 if local hook copies or settings timeouts are stale
tortoise hooks upgrade    # updates hook scripts and merges .claude/settings.json timeouts
```

- Enable automatic hook upload with `export TORTOISE_CAPTURE=1`.
- If a background capture fails to reach the server, turns are spooled locally and surfaced on the next Claude Code `SessionStart` hook; run `tortoise session drain` to retry spooled sessions immediately.
- Set `export TORTOISE_INDEX_CHILD_STDERR=~/.tortoise-index-child.log` to inspect background sweep logs.

### Supported topologies & concurrency

- **Single machine, embedded (Option C):** Single-writer evaluation only.
- **Docker FalkorDB (Option A or B):** Multi-writer safe via MERGE-keyed writes; integration-tested to **5 concurrent writer processes** with zero lost writes. See [docs/capacity.md](capacity.md) for full measured limits.

## 5. Connect your agent over MCP

### Docker Compose daemon (HTTP MCP — recommended)

The Compose daemon serves Streamable HTTP MCP at `http://localhost:8000/mcp`:

```bash
claude mcp add --transport http tortoise http://localhost:8000/mcp
```

Or add to `.mcp.json`:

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

### Thin Python client (`tortoise-client`)

For scripts and integrations that talk to the daemon without embedding the engine, build and install `tortoise-client` in its own virtual environment (never co-install with `tortoise-graph`):

```bash
python3 -m venv ~/.venv-tortoise-client && source ~/.venv-tortoise-client/bin/activate
git clone https://github.com/daniel-ospina/tortoise.git ~/tortoise-client-src
cd ~/tortoise-client-src
bash client/build_client.sh
pip install dist-client/*.whl
tortoise-client status
```

```python
from tortoise_client import status, call_tool

print(status())
```

See [client/README.md](../client/README.md) for the full client CLI and Python API.

### Embedded local evaluation (stdio MCP — no Docker)

Add a stdio entry to `.mcp.json` (Claude Code) or `.cursor/mcp.json` (Cursor):

```json
{
  "mcpServers": {
    "tortoise": {
      "command": "/abs/path/to/tortoise/.venv/bin/python3",
      "args": ["-m", "tortoise.mcp_server"],
      "env": {
        "TORTOISE_DB_PATH": "~/.tortoise/tortoise.db"
      }
    }
  }
}
```

> **Leave `TORTOISE_API_KEY` unset for stdio.** Stdio cannot carry auth tokens; if `TORTOISE_API_KEY` is set, stdio tool calls reject authentication.

**Authenticated local HTTP server (optional):**

```bash
tortoise key create                   # prints a tt_... key once
tortoise serve --http --auth tenant   # Streamable HTTP at http://127.0.0.1:8000/mcp
```

Send `Authorization: Bearer tt_<key>` on client requests. Note that HTTP tenant mode uses a separate `org_{id}` graph namespace from local stdio (`tortoise`).

## 6. Verify, back up, and restore

```bash
tortoise doctor                                        # health + hook + credential check
tortoise backup --db ~/.tortoise/tortoise.db           # embedded: snapshot → backups/<timestamp>/
```

> `tortoise backup --db <path>` copies a **local** database file (plus `events.jsonl`). On Docker deployments (Option A/B) the database lives in the FalkorDB container — use the off-box backup from [Option A2](#option-a2--configure-off-box-backups-declare-or-decline). Passing a `docker://` URI triggers a server-side `BGSAVE` and records it in the manifest, but copies no snapshot.

### Restore from a rebuild journal

1. Back up your Markdown corpus files, your full JSONL `events/` directory (`/data/events` in Docker Compose), and the database volume/file.
2. Replay the journal into a fresh graph:

   ```bash
   python -m tortoise rebuild --dir "<events-dir>" --db "<db-path-or-uri>"
   ```

3. Re-index local Markdown corpora so session/meeting provenance edges are restored:

   ```bash
   tortoise index directory '<corpus-dir>' --db "<db-path-or-uri>"
   ```

4. Verify counts and connectivity with `tortoise list-sources`, `tortoise doctor`, and a spot-check search/connection query.

## 7. Expansion packs & portable SKOS export

Tortoise ships five starter expansion packs (`dev`, `marketing`, `product-strategy`, `pm`, `agent-ops`) plus optional catalog packs (`venture`, `portfolio`), all using unified W3C SKOS `ontology.concepts` manifests.

- **Load custom packs:** Place `packs/<namespace>/manifest.yaml` under `TORTOISE_PACKS_DIR` and restart the daemon.
- **Scaffold and validate a pack:**

  ```bash
  tortoise pack new mydomain
  tortoise pack validate packs/mydomain
  ```

- **Learn the manifest format:** See [docs/EXPANSION_PACKS.md](EXPANSION_PACKS.md) and [`packs/_template/manifest.yaml`](../packs/_template/manifest.yaml).
- **Portable W3C SKOS export:** Export your graph and complete SKOS taxonomy as standard JSON-LD 1.1 or RDF Turtle:

  ```bash
  tortoise export --db "$TORTOISE_DB_URI" --format jsonld --no-encrypt --output graph.jsonld
  tortoise export --db "$TORTOISE_DB_URI" --format turtle --no-encrypt --output graph.ttl
  ```

  `--no-encrypt` writes raw standard files; without it `tortoise export` wraps the output in an AES-256-GCM `tortoise-export-v1` envelope (`.jsonld.tortoise` / `.ttl.tortoise`), unwrappable with `tortoise export decrypt`.

## 8. Migrating from self-hosted to cloud

Export your local graph to an encrypted archive and import it into Tortoise Cloud to preserve Point IDs, entity kinds, SKOS taxonomies, and edge topology (EP recomputes belief scores server-side):

1. **Export:**

   ```bash
   tortoise export --db ~/.tortoise/tortoise.db --output graph.tortoise
   ```

   Save the `key_b64` printed once on stdout (or set `TORTOISE_BACKUP_KEY` beforehand).
2. **Create a hosted account** at <https://app.premiselabs.co/signup>, or run `tortoise signup` (saves credentials to `~/.tortoise/credentials.json`).
3. **Import** into your hosted team (owner session auth):

   ```bash
   curl -X POST "https://api.premiselabs.co/v1/organizations/<org_id>/import" \
     -H "Authorization: Bearer <owner-session-jwt>" \
     -H "Content-Type: application/vnd.tortoise.export.v1" \
     -H "X-Tortoise-Import-Key: <key_b64>" \
     --data-binary @graph.tortoise
   ```

4. **Verify parity:** Check `restored` counts, `tortoise team info`, and MCP `tortoise_graph_overview(section="structure")` and `tortoise_graph_overview(section="structure_check")`.

### Manual replay fallback

```bash
export TORTOISE_CAPTURE=1
tortoise session capture --file transcript.txt
tortoise create-point "The decision was approved" --kind statement
```

## 9. Troubleshooting

- **`pip` refuses to install ("externally-managed-environment"):** Create and activate a virtual environment first (Step 1).
- **MCP tools do not appear in your client:** Confirm the `command` in your MCP config points to your virtual environment's `python3` binary, and run `tortoise mcp-status --live`.
- **`tortoise serve` exits immediately:** Set either `TORTOISE_DB_URI` or `TORTOISE_DB_PATH` in the environment.
- **Port `6379` already in use:** Remap FalkorDB (for example `-p 127.0.0.1:16380:6379`) and update `TORTOISE_DB_URI` to port `16380`.
- **Files skipped during `tortoise index directory`:** Re-run and inspect `errors[]` in the JSON summary. Confirm files end in lowercase `.md`, stay under `TORTOISE_MAX_FILE_MB`, and stay inside `TORTOISE_INGEST_BASE_DIR` if set.
- **`tortoise doctor` probes hosted credentials unexpectedly:** Run `tortoise config show` to see which credential store is active (`TORTOISE_API_KEY`, `./.tortoise`, or `~/.tortoise/credentials.json`), or pass `tortoise doctor --offline` to skip network probes.

## 10. Beta feedback & bug reports

See [beta-feedback.md](beta-feedback.md) for the full guide:

- **Bug / unexpected behavior:** [File a bug report](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml)
- **Questions, ideas, general feedback:** [GitHub Discussions](https://github.com/daniel-ospina/tortoise/discussions)
