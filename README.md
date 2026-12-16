---
title: "Tortoise — Semantic + Epistemic + Episodic + Procedural Graph Engine"
type: readme
domain: epistemic
status: live
created: 2026-07-24
updated: 2026-08-10
---

# Tortoise

A graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph (EP — Evidence Propagation).

## Core hypothesis: the graph is the memory, not the summaries

The graph stores **STATE, not decisions**. Competitors store decision objects
("Decision X was made because of Reasons"); we do not. The record is: state
(objects/options with queryable lifecycle events — promoted/deprecated/
superseded — and confidence) + points (the logic: claims connected to the
state, the arguments that move confidence) + events (what happened, including
the decision moment as an Event node, so the decision dimension stays
queryable as a timeline). The graph says "this state is based on these
reasons". The narrative lives in the graph's content, structure, **and** its metadata; agents are the computational layer that reads and maintains it; semantic summaries are
derived projections, never the record. Evidence stays authoritative: every
Point keeps its quoted source span, and the graph is an auditable index over
unrewritten evidence.

This is the product's core, falsifiable hypothesis (evidence: temporal-KG
memory beats vector-summary memory — Graphiti arXiv:2501.13956; n26modi
head-to-head: staleness error 87%→20%, historical-belief retrieval 60%→100%;
event sourcing precedent). Full framing + the falsification experiments:
`docs/drafts/2026-08-12-graph-as-memory-hypothesis.md`. Every epic takes it
into account (filed 2026-08-12).

Tortoise runs **as a service** — self-hosted or hosted — and your tools **connect** to it over MCP (Model Context Protocol). You don't import it into your application; you run it and point your agent at it, the way you'd run MongoDB and connect a driver.

A product of [Premise Labs](https://premiselabs.co).

## Quickstart — Install → Connect → Query

### 0. 1-line setup for coding agents

Paste this into your agent harness (Claude Code, Antigravity, Codex, Cursor, Pi, Hermes, Claude Desktop/Web, or ChatGPT):

```text
Set up Tortoise with me: https://premiselabs.co/setup.md
```

It connects over hosted MCP (`https://api.premiselabs.co/mcp`) using OAuth 2.1 where supported — zero manual `.mcp.json` edits and zero secrets pasted into chat. Machine-readable discovery lives at [`/llms.txt`](https://premiselabs.co/llms.txt), [`/llms-full.txt`](https://premiselabs.co/llms-full.txt), and [`/.well-known/mcp.json`](https://premiselabs.co/.well-known/mcp.json).

### 1. Install

New to Tortoise? There are two ways to run it:

- **Hosted (managed)** — no install, just connect your agent: [docs/quickstart-cloud.md](docs/quickstart-cloud.md)
- **Self-hosted — multi-writer (recommended): Docker compose.** Runs the daemon
  plus a FalkorDB sidecar (AOF, named volume, healthcheck) from the repo root:

  ```bash
  git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
  docker compose up -d          # daemon on http://localhost:8000 (MCP at /mcp)
  ```

  The compose sidecar is the supported team/production path — AOF (`everysec`)
  survives a process or container crash (≤1 s), **not** a lost volume or host.
  Durability is that persistence **plus an off-box copy**, so the off-box backup
  target is a setup step: declare the complete `R2_*` + `TORTOISE_BACKUP_KEY`
  target — which arms the daemon's hourly backup driver — or set
  `TORTOISE_OFFBOX_BACKUP_DECLINED=1` (see
  [docs/durability-posture.md](docs/durability-posture.md) — the one authority
  for durability claims). For a single-agent eval without Docker, use the pip
  path below — embedded FalkorDBLite is SINGLE-WRITER / EVAL-ONLY (concurrent
  writers lose data).

- **Eval substrate only — embedded, no Docker (NOT a way to run the product):**
  This is what evals and parity runs execute on; a deployment is the compose
  path above. Requires **Python ≥ 3.12**:

  ```bash
  git clone https://github.com/daniel-ospina/tortoise.git && cd tortoise
  uv sync --extra embeddings --extra parity   # canonical dev env incl. the eval/parity extras
  # or straight from GitHub (no clone):
  pip install git+https://github.com/daniel-ospina/tortoise.git
  ```

  ⚠️ `uv sync` on its own gives you a **keyword-only product**
  (`EmbeddingModel.get()` → `None`, hybrid retrieval silently degrades to
  FTS-only). And an explicit `--extra` list is EXACT — it removes every extra
  you leave out (`uv sync --extra embeddings` drops `parity`/pyarrow, which is
  how a measurement run broke mid-investigation). Name every extra in ONE
  command, or use `--all-extras`. Real measurement lanes fail closed on a
  keyword-only env (#2985).

  Embedded (no Docker) is the EVAL-ONLY fallback: `tortoise init` creates
  `~/.tortoise/tortoise.db` (a bare init prints a one-line "embedded engine
  active — eval-only fallback" notice first) and your agent connects over
  **stdio** (quickstart
  §5) — FalkorDBLite is SINGLE-WRITER / EVAL-ONLY, one agent evaluating
  Tortoise, never a team deployment. Want the daemon's HTTP surface on
  embedded anyway? `uv run python -m tortoise.selfhost` serves
  `http://localhost:8000` — still eval-only on embedded.

Operator/infra (deploying and maintaining the daemon): [docs/infra-runbook.md](docs/infra-runbook.md).

### 2. Connect

One transport per setup — daemon MCP over **HTTP** for hosted + the Docker
path; **stdio** for the no-Docker single-agent eval path (quickstart §5):

```bash
# Hosted — export it in this shell (and in your profile for later sessions;
# if your profile is version-controlled, use a non-committed include instead)
export TORTOISE_API_KEY=tt_YOUR_KEY
claude mcp add --transport http tortoise https://api.premiselabs.co/mcp/ \
  --header "Authorization: Bearer ${TORTOISE_API_KEY}"
# Self-hosted — Docker path (compose daemon from §1): daemon MCP over HTTP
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
> (`claude mcp reset-project-choices` resets the choice). ⛔ Re-using the hosted
> `--header` there? **Single-quote it** (`'Authorization: Bearer
> ${TORTOISE_API_KEY}'`) so the shell writes the reference, not your key, into a
> file you are about to commit.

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

No Docker — single-agent eval on embedded FalkorDBLite (SINGLE-WRITER, eval
only)? Connect over **stdio**, not the daemon HTTP: `tortoise init` creates
`~/.tortoise/tortoise.db`, then use the stdio `.mcp.json` form
(`command: python3 -m tortoise.mcp_server`, `TORTOISE_DB_PATH` set) from
[quickstart §5](docs/quickstart-selfhosted.md). The Docker path never
connects over stdio; the eval path never needs the daemon.

### 3. Query

Your agent now has Tortoise's tools — create points, query the graph, check belief structure, run evidence propagation. See the [MCP tool surface](tortoise/tool_registry.py) for the full registry (58 tools) and the [REST reference](tortoise/tool_registry.py) (as it lands).

## Client & server packages (#526)

Tortoise ships as **two distributions** — the MongoDB-driver model: the engine runs on the server, and you connect to it with a thin driver.

| Distribution | What it is | License | Install where |
|---|---|---|---|
| `tortoise-graph` | The **server**: engine (SDK, projection, EP), daemon, MCP server, CLIs (`tortoise`, `tortoise-serve`, `tortoise-ingest`) | BSL-1.1 | Docker image / server host |
| `tortoise-client` | The **thin driver**: MCP client + config + types + a `tortoise-client` CLI — connects, never embeds the engine | Apache-2.0 | anywhere you script / integrate — from a clone, below |

**Scripting / integration / agent tooling — install the client:**

```bash
# `tortoise-client` is not on PyPI yet (pypi.org/pypi/tortoise-client → 404), and it
# cannot be pip-installed straight from the repo: the driver's shared modules are
# staged at build time, so `pip install ...#subdirectory=client` yields a package
# that is missing its own `tortoise.mcp_client` module. Build the wheel, then install it —
# in its OWN venv, never the one holding `tortoise-graph` (they share a `tortoise` package):
python3 -m venv ~/.venv-tortoise-client && source ~/.venv-tortoise-client/bin/activate
git clone https://github.com/daniel-ospina/tortoise.git ~/tortoise-client-src   # build tree, outside any repo
cd ~/tortoise-client-src && git checkout v0.2.1   # the released tag — client and engine ship in lockstep
bash client/build_client.sh          # stages the shared modules, builds dist-client/*.whl
pip install dist-client/*.whl        # thin driver only — no engine code, no engine deps
```

Point it at a running server (`TORTOISE_MCP_URL`, default `http://localhost:8000/mcp`; `TORTOISE_API_KEY` when auth is on) and run `tortoise-client status`. A clean client install contains no engine code and pulls no engine dependencies (no FalkorDB / numpy / scipy / fastapi). Install it in its own venv, never the one holding `tortoise-graph`: both dists ship a top-level `tortoise` package, so co-installing overwrites files and breaks the engine.

**Running the server** (self-hosted): Docker compose (`docker compose up -d`) or `pip install tortoise-graph` + `tortoise-serve` — see [docs/quickstart-selfhosted.md](docs/quickstart-selfhosted.md). The `tortoise-graph` package still ships the full SDK surface for server-side power use and local eval. (The bare `tortoise` PyPI name is squatted by an unrelated library — the engine is published on PyPI as `tortoise-graph`; the client's PyPI name will be `tortoise-client`, but only the engine is published today: the client builds from a clone, as above, #258/#526.)

```bash
# the engine goes in its OWN env, never the client venv above
python3 -m venv ~/.venv-tortoise-graph && source ~/.venv-tortoise-graph/bin/activate
pip install 'tortoise-graph[backups]'   # server package: engine + daemon + MCP server
#   [backups] is the off-box backup driver's dependency (boto3 for its R2
#   store, #8544). Leave it off only if you never declare a target: a complete
#   target with no boto3 validates at boot and then fails every backup run.
# from source (clone): uv sync --extra embeddings --extra parity --extra backups
#   && uv run python -m tortoise.selfhost
#   The explicit --extra list is EXACT: name every extra the env needs in ONE
#   command (or use --all-extras) — `uv sync --extra embeddings` alone drops
#   parity, and dropping `backups` leaves a declared target failing every run.
```

Full split mechanics (build, version coupling, license boundary): [docs/client-server-split.md](docs/client-server-split.md).

## Self-host configuration

| Env var | Default | Purpose |
|---|---|---|
| `TORTOISE_DB_URI` | — | Durable FalkorDB connection string — the recommended path (docker compose sidecar or managed Cloud); multi-writer safe |
| `TORTOISE_DB_PATH` | `~/.tortoise/tortoise.db` | Embedded FalkorDBLite eval path — SINGLE-WRITER, eval only (concurrent writers lose data); AOF is **opt-in** (`TORTOISE_EMBEDDED_AOF=1`), **default off** since #915 — without it durability is up to the next snapshot/clean close, **not ≤1s** (#2879); delete the db + `<db>-appendonlydir` to reset |
| `TORTOISE_EVENT_LOG_BASE_DIR` | `/data/events` when `/data` is a mount (compose sets it) | Per-graph JSONL **rebuild journal** (`<base>/<graph>/events.jsonl`) — the source `tortoise rebuild --dir` replays, so the derived graph is not the only copy. The daemon arms this automatically for a persistent `/data` volume and logs loudly instead of pretending to record when it cannot be written. **The journal is NOT the durability mechanism** — durability is the store's own persistence + an off-box copy ([docs/durability-posture.md](docs/durability-posture.md), #2881) |
| `TORTOISE_API_KEY` | unset | Set → `auth_mode=static` (Bearer key); unset → `auth_mode=none` — ⚠️ a non-localhost bind with no key exposes an unauthenticated engine |
| `TORTOISE_HOST` / `TORTOISE_PORT` | `127.0.0.1` / `8000` | Daemon bind |
| `TORTOISE_RATE_LIMIT` | `100` | Requests per minute per IP (MCP SSE bursts ≈ 5–10 req/call) |
| `TORTOISE_ALLOWED_ORIGINS` | `http://localhost:8000` | CORS allowlist (comma-separated) |
| `TORTOISE_TOOL_GROUP` | unset | Role-scoped MCP surface (#523) — e.g. `memory` exposes only memory tools (tool-selection accuracy degrades past ~20 tools; groups: memory, reasoning, graph, sessions, sources, journal, admin, onboarding) |

Also: `tortoise-serve http [--host] [--port] [--api-key]` (flags override env), and `tortoise-serve` (stdio MCP) for scripting.

**Capacity and limits** — write concurrency per deployment mode, request rate limits, graph-size caps, retrieval latency, storage footprint per element, and belief-propagation cost. Every published number names the committed artifact or code symbol it comes from; dimensions with no measurement are listed as unmeasured rather than estimated: [docs/capacity.md](docs/capacity.md).

## License & FAQ

Tortoise is **Business Source License 1.1** — see [LICENSE](LICENSE) and the [license notes](docs/license-notes.md) (clause-by-clause precedent + audit).

- **Self-hosted:** free production use for organizations under **US $5,000,000** annual revenue (trailing 12 months); above that, a commercial license is required.
- **Hosted (api.premiselabs.co):** a separate commercial product with a **free tier** — not covered by the BSL grant.
- **MIT products are never blocked:** connect over MCP/REST and you never import Tortoise — the license boundary sits at the network, so your distribution stays clean.
- **MPL 2.0 conversion:** every version converts to Mozilla Public License 2.0 (file-level copyleft — enterprise-safe) four years after publication.
- **Can't offer Tortoise as a service:** the grant never permits reselling Tortoise (or a substantially similar product) to third parties as a hosted/managed service.
- **Thin client is Apache-2.0 (#526):** the `tortoise-client` driver distribution is permissively licensed (MongoDB/Redis driver precedent) — a client-only install never ships BSL code, so the license boundary sits at the network. The engine stays BSL-1.1. Rationale + boundary mechanics: [docs/client-server-split.md](docs/client-server-split.md).

## What's here

- `tortoise/` — the SDK, MCP server, projection, search engine, backup/restore, and the self-host daemon (`tortoise/selfhost.py`)
- `client/` — the thin `tortoise-client` driver distribution (staging build + acceptance-gate scripts, client shim package, #526)
- `integrations/` — thin connectors that talk to Tortoise over MCP (not SDK imports)
- `website/` — the hosted product's landing pages + dashboard (deploys to Cloudflare Pages)
- `docs/ONTOLOGY.md` — **canonical ontology v3.4** (co-located with the code it governs)
- `docs/capacity.md` — **capacity and limits**, measured per deployment mode, with the unmeasured dimensions named
- `tests/` — test suite

## Canonical ontology

`docs/ONTOLOGY.md` is the single source of truth for the entity model (Point, Subject, Object, Event, Source), edge topology (IMPL/NAND/structural/about*), kind vocabularies, and EP semantics. It is **canonical** — product gaps are filed as issues, never added to the ontology as roadmap detail.

## Repository layout

**`daniel-ospina/tortoise` (this repo)** is the **full product** — graph runtime, SDK, MCP server, self-host daemon + docker compose, Fly.io deployment config (`fly.toml`), Dockerfile.selfhost, embedded reaper, Supabase edge functions (`supabase/functions/tenant-provision/`), backup pipeline, and the hosted dashboard (`website/` dir → Cloudflare Pages). This is the canonical source of truth. If you want to deploy Tortoise (self-host or hosted), this is the only repo you need.

**`daniel-ospina/premise-labs`** is a **partial copy** of the tortoise tree used as an **SDK-import surface** by dependent repos (notably `daniel-ospina/swarm`, which sets `PYTHONPATH` to import `tortoise/projection.py`, `tortoise/ids.py`, `tortoise/pipeline_cli.py`, and `config/` from it). It is **not** the full product — it lacks `docker-compose.yml`, `Dockerfile.selfhost`, `tortoise/embedded_reaper.py`, `tortoise/selfhost.py`, `fly.toml`, and `supabase/functions/tenant-provision/`. It also carries an outdated `.env.example` (a passwordless `:6379` URI example vs this repo's generated-password compose form `docker://:<generated-password>@localhost:6379/tortoise` — compose publishes 127.0.0.1:6379 and generates the password into the `tortoise-secrets` volume).

**Guidance:** if you clone `premise-labs` for swarm imports, also clone `tortoise` for deployment infrastructure. `premise-labs` is SDK-only — it cannot run a Tortoise server. (#761)

## Repo map & issue routing

File issues in the repo that owns the code:

| Repo | Owns | File issues for |
|---|---|---|
| **daniel-ospina/tortoise** (this repo) | Tortoise product: SDK, MCP, hosted API, graph engine, ontology, deployment infra | Tortoise product bugs, features, ontology gaps |
| **daniel-ospina/agent-infra** | Agent infrastructure: Pi extensions, skills, commit-workflow, CI gates, review-enforcer | Skill/pipeline/extension/CI work |
| **daniel-ospina/premise-labs** | Premise Labs internal ops: meetings recorder, CRM (Twenty), bridge scripts, health checks; also an SDK-import surface for the swarm (partial tortoise tree — see above) | Ops tooling, CRM, meeting pipeline |
| **daniel-ospina/eldato** | El Dato app (eldato.com.mx): scanner, webapp, deals/offers, notifications, ads, SEO | El Dato product work |

**Rule of thumb:** if the issue is about Tortoise code (this repo's `tortoise/` or `website/` dirs), file it here. If it's about agent tooling, file in agent-infra. If it's about Premise Labs ops (meetings/CRM), file in premise-labs.
