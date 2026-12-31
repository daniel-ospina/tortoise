# Tortoise

A graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph (Evidence Propagation — EP).

## Why a graph instead of flat summaries

Tortoise models memory across **five core entity types**—`Subject`, `Object`, `Point`, `Event`, and `Source`—organized with **unified W3C SKOS taxonomies** for hierarchical kinds (`schemeRole: kind`) and topic tags (`schemeRole: topic`).

- **State, not just static summaries:** Objects carry lifecycles and queryable confidence derived from the claims supporting or refuting them.
- **Auditable beliefs:** Claims (`statement` Points) link to their provenance Sources (`T0`–`T4` credibility tiers) and connect through `IMPL` (support), `NAND` (contradiction), and `coherence` (dependency) operators.
- **Extensible domain vocabularies:** Shipped and custom [Expansion Packs](docs/EXPANSION_PACKS.md) add domain kinds, topic taxonomies, pipelines, and extraction guidance per graph via declarative YAML.
- **Portable knowledge:** Export any graph together with its complete SKOS taxonomy to standard **W3C SKOS JSON-LD 1.1** or **RDF Turtle**.

Tortoise runs **as a service**—hosted or self-hosted—and your agents and scripts **connect** to it over MCP (Model Context Protocol) or REST.

A product of [Premise Labs](https://premiselabs.co).

## Quickstart — Install → Connect → Query

### 0. 1-line setup for coding agents

Paste this into your agent harness (Claude Code, Antigravity, Codex, Cursor, Pi, Hermes, Claude Desktop/Web, or ChatGPT):

```text
Set up Tortoise with me: https://premiselabs.co/setup.md
```

It connects over hosted MCP (`https://api.premiselabs.co/mcp`) using OAuth 2.1 where supported—zero manual `.mcp.json` edits and zero secrets pasted into chat. Machine-readable discovery lives at [`/llms.txt`](https://premiselabs.co/llms.txt), [`/llms-full.txt`](https://premiselabs.co/llms-full.txt), and [`/.well-known/mcp.json`](https://premiselabs.co/.well-known/mcp.json).

### 1. Choose how to run Tortoise

- **Hosted (managed)** — no install, just connect your agent: [docs/quickstart-cloud.md](docs/quickstart-cloud.md).
- **Self-hosted (recommended for teams and multiple agents): Docker Compose.** Runs the daemon plus a FalkorDB sidecar (AOF `everysec`, named volume, healthcheck) from the repo root:

  ```bash
  git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
  docker compose up -d          # daemon on http://localhost:8000 (MCP at /mcp)
  ```

  The sidecar's on-box AOF (`everysec`) survives a process or container crash, not a lost volume or host. Full durability combines on-box persistence with an off-box copy: configure `R2_*` + `TORTOISE_BACKUP_KEY` to arm the hourly off-box backup driver, or explicitly set `TORTOISE_OFFBOX_BACKUP_DECLINED=1`. See [docs/durability-posture.md](docs/durability-posture.md) for the complete durability posture.

- **Local evaluation only (embedded, no Docker):** Requires **Python ≥ 3.12**. Embedded FalkorDBLite is single-writer and intended for single-agent local evaluation only (concurrent writers lose data):

  ```bash
  git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
  uv sync --extra embeddings --extra parity   # full local dev & eval environment
  # or straight from GitHub:
  pip install git+https://github.com/daniel-ospina/tortoise.git
  ```

  Run `tortoise init` to create `~/.tortoise/tortoise.db` and connect over stdio (see [docs/quickstart-selfhosted.md](docs/quickstart-selfhosted.md)).

For production operations and maintenance, see [docs/infra-runbook.md](docs/infra-runbook.md).

### 2. Connect your agent

Use HTTP MCP for hosted and Docker deployments, or stdio for local embedded evaluation:

```bash
# Hosted (OAuth 2.1 or API key)
export TORTOISE_API_KEY=tt_YOUR_KEY
claude mcp add --transport http tortoise https://api.premiselabs.co/mcp/ \
  --header "Authorization: Bearer ${TORTOISE_API_KEY}"

# Self-hosted Docker daemon
claude mcp add --transport http tortoise http://localhost:8000/mcp
```

```bash
# Codex
codex mcp add tortoise --url http://localhost:8000/mcp --bearer-token-env-var TORTOISE_API_KEY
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

> **Claude Code scopes:** `claude mcp add` writes to private local scope (`~/.claude.json`) by default. Pass `--scope project` to write a shareable `.mcp.json` at your project root—and single-quote any `--header` containing `${TORTOISE_API_KEY}` so the variable reference is saved instead of your raw key.

### 3. Query and extend

Once connected, your agent has **8 core MCP tools** plus 26 deferred tools across 4 toolsets covering knowledge creation, hybrid search, confidence checks, decision ranking, ingestion, and source management. See the [MCP tool surface](docs/product/mcp-sdk-surface.md) and the [REST API reference](https://premiselabs.co/docs#api).

- **Expansion packs:** Customize your graph's domain kinds and topic hierarchies via the Dashboard (**Settings → Configured packs**), `POST /v1/packs/manifests`, or local YAML manifests. See [docs/EXPANSION_PACKS.md](docs/EXPANSION_PACKS.md).
- **Portable SKOS export:** Export graphs as JSON-LD 1.1 or RDF Turtle carrying W3C SKOS hierarchies with `tortoise export --no-encrypt --format jsonld|turtle` or `GET /v1/graphs/{graph_id}/export?org_id={org_id}&format=jsonld|turtle` (owner session).
- **SDK-only bulk operations:** The Python SDK (**36** public methods / 37 approved entries) includes `bulk_delete_knowledge` (mandatory `dry_run=`, 100-item chunks, one trailing confidence refresh) and `bulk_retract_knowledge` (retract or invalidate up to 1,000 claims with per-ID status). Both are intentionally omitted from the MCP tool surface; see [Beta SDK Surface](docs/product/beta-sdk-surface.md) and [MCP & SDK Surface](docs/product/mcp-sdk-surface.md).

## Client & server packages

Tortoise ships as two packages following the server/driver model:

| Distribution | What it is | License | Where to install |
|---|---|---|---|
| `tortoise-graph` | **Server:** graph engine (SDK, projection, EP), HTTP daemon, MCP server, and CLIs (`tortoise`, `tortoise-serve`, `tortoise-ingest`) | BSL-1.1 | Server host or Docker container |
| `tortoise-client` | **Thin driver:** MCP client, stdio bridge, config, and `tortoise-client` CLI — connects over MCP, never embeds the engine | Apache-2.0 | Scripts, apps, and agent tooling |

**Install the thin client** (build from source in its own virtual environment—never share a venv with `tortoise-graph`):

```bash
python3 -m venv ~/.venv-tortoise-client && source ~/.venv-tortoise-client/bin/activate
git clone https://github.com/daniel-ospina/tortoise.git ~/tortoise-client-src
cd ~/tortoise-client-src
bash client/build_client.sh
pip install dist-client/*.whl
```

Point it at a server (`TORTOISE_MCP_URL`, default `http://localhost:8000/mcp`; `TORTOISE_API_KEY` when auth is enabled) and run `tortoise-client status`. See [client/README.md](client/README.md) for usage details.

**Install the server package** (in its own virtual environment):

```bash
python3 -m venv ~/.venv-tortoise-graph && source ~/.venv-tortoise-graph/bin/activate
pip install 'tortoise-graph[backups]'
```

Include the `[backups]` extra whenever you configure an off-box R2 backup target. See [docs/client-server-split.md](docs/client-server-split.md) for package boundary details.

## Self-host configuration

| Env var | Default | Purpose |
|---|---|---|
| `TORTOISE_DB_URI` | — | Durable FalkorDB connection string (Docker Compose sidecar or FalkorDB Cloud); multi-writer safe |
| `TORTOISE_DB_PATH` | `~/.tortoise/tortoise.db` | Embedded FalkorDBLite eval path — single-writer, eval only (concurrent writers lose data); AOF is **opt-in** (`TORTOISE_EMBEDDED_AOF=1`, default off) — without it durability is up to the next snapshot/clean close; delete the db + `<db>-appendonlydir` to reset |
| `TORTOISE_EVENT_LOG_BASE_DIR` | `/data/events` when `/data` is mounted | Per-graph JSONL rebuild journal (`<base>/<graph>/events.jsonl`) used by `tortoise rebuild --dir` to reconstruct derived graph state. Durability comes from the store's persistence plus an off-box copy ([docs/durability-posture.md](docs/durability-posture.md)) |
| `TORTOISE_API_KEY` | unset | Static Bearer API key for HTTP auth; unset disables auth (always set before binding beyond localhost) |
| `TORTOISE_HOST` / `TORTOISE_PORT` | `127.0.0.1` / `8000` | HTTP daemon bind address and port |
| `TORTOISE_RATE_LIMIT` | `100` | Requests per minute per IP |
| `TORTOISE_ALLOWED_ORIGINS` | `http://localhost:8000` | Comma-separated CORS allowlist |
| `TORTOISE_TOOL_GROUP` | unset | Optional role-scoped MCP tool filter — exposes a single group (`memory`, `reasoning`, `graph`, `sessions`, `sources`, `journal`, `mining`, `review`, `onboarding`) |

You can also start the server directly with `tortoise-serve http [--host] [--port] [--api-key]` or `tortoise-serve` (stdio MCP).

**Capacity and limits:** Measured write concurrency, rate limits, graph-size caps, retrieval latency, storage footprint, and belief-propagation costs live in [docs/capacity.md](docs/capacity.md).

## License & FAQ

Tortoise is licensed under **Business Source License 1.1** — see [LICENSE](LICENSE) and [docs/license-notes.md](docs/license-notes.md).

- **Self-hosted:** Free production use for organizations under **US $5,000,000** annual revenue (trailing 12 months); above that, a commercial license is required.
- **Hosted (`api.premiselabs.co`):** Commercial managed service with a free tier.
- **Permissive client:** `tortoise-client` is licensed under **Apache-2.0**; connecting over MCP or REST keeps the license boundary at the network.
- **MPL 2.0 conversion:** Each version converts to Mozilla Public License 2.0 four years after publication.
- **Hosted service restriction:** The BSL grant does not permit reselling Tortoise (or a substantially similar product) as a hosted or managed service.

*Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism are patent pending (patent application filed).*

## Documentation & repository layout

- [`docs/quickstart-cloud.md`](docs/quickstart-cloud.md) — Hosted Cloud quickstart
- [`docs/quickstart-selfhosted.md`](docs/quickstart-selfhosted.md) — Self-hosted quickstart (Docker & local eval)
- [`docs/EXPANSION_PACKS.md`](docs/EXPANSION_PACKS.md) — Expansion pack authoring, SKOS concepts, custom pack upload, and portable export
- [`docs/ONTOLOGY.md`](docs/ONTOLOGY.md) — **Canonical ontology v3.48** (entity types, SKOS taxonomy, operators, and EP semantics)
- [`docs/INGEST_CONTRACT.md`](docs/INGEST_CONTRACT.md) — Structured bundle ingest contract
- [`docs/capacity.md`](docs/capacity.md) — Capacity, limits, and measured performance
- [`docs/data-safety.md`](docs/data-safety.md) — Encryption in transit and at rest
- [`docs/beta-feedback.md`](docs/beta-feedback.md) — Bug reporting and feedback channels
- `tortoise/` — Graph engine, SDK, MCP server, search, backup/restore, and self-host daemon
- `client/` — Thin Apache-2.0 `tortoise-client` driver package
- `packs/` — Shipped SKOS expansion packs and starter template (`packs/_template/manifest.yaml`)
- `integrations/` — Connectors that talk to Tortoise over MCP
- `tests/` — Test suite
