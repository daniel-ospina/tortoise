---
title: "Tortoise Hosted Quickstart"
type: engineering
domain: platform
doc_status: live
created: 2026-08-08
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-cloud, tortoise-mcp, tortoise-rest
---

# Tortoise Hosted Quickstart

Tortoise is a graph engine for agent memory: claims are **Points**, relationships are **edges**, and belief scores are computed by propagating evidence through the graph. Tortoise Cloud runs the engine for you at **`https://api.premiselabs.co`**—no install and no operations.

Want to run Tortoise yourself instead? See [quickstart-selfhosted.md](quickstart-selfhosted.md).

## 0. 1-line setup for coding agents (recommended)

Paste this prompt into Claude Code, Antigravity, Codex, Cursor, Pi, Hermes, Claude Desktop/Web, or ChatGPT:

```text
Set up Tortoise with me: https://premiselabs.co/setup.md
```

Your agent connects to hosted MCP (`https://api.premiselabs.co/mcp`) using **OAuth 2.1** (PKCE) where supported—your browser opens once to sign in and authorize your graph, with no manual `.mcp.json` edits and no API keys pasted into chat.

Prefer to configure credentials manually or script with the CLI and REST API? Follow the steps below.

## 1. Sign up and get your API key

1. Go to **<https://app.premiselabs.co/signup>** and sign up with email, GitHub, or Google.
2. Copy the API key shown on the welcome screen (starts with `tt_`). Plaintext keys are shown **once**—store it in a secret manager or your shell profile. You can mint replacement keys anytime in the Dashboard or via `POST /v1/team/keys`.

### Zero-email signup (CLI)

If you prefer an anonymous free hosted account from the terminal:

```bash
tortoise signup
```

This creates a free hosted team, prints your `tt_` API key and `st_` recovery token once, and saves your credentials to `~/.tortoise/credentials.json`. Keep the recovery token safe—`tortoise recover` is the only way back into an anonymous team if you lose your key.

Anonymous signup allows up to 2 free teams per IP per 24 hours. On a shared network or need more capacity? Contact <support@premiselabs.co>.

## 2. Connect your agent over MCP

### Option A — OAuth 2.1 hosted MCP (no API key required)

Clients that support remote MCP with OAuth 2.1 connect directly to `https://api.premiselabs.co/mcp` and complete authorization in the browser. See [docs/oauth-mcp.md](oauth-mcp.md) for discovery and client configuration details.

### Option B — Stdio bridge with an API key

The hosted MCP endpoint is `https://api.premiselabs.co/mcp/`. For harnesses using an API key, install `tortoise-graph` on **Python >= 3.12** (see §3 below) and connect through the distribution-unique local bridge command (`tortoise-mcp-bridge`), which reads your key on every request from `TORTOISE_API_KEY` or `~/.tortoise/credentials.json` (and a legacy `./.tortoise` if present) without storing credentials inside config files. Using `tortoise-mcp-bridge` (instead of bare `python3 -m tortoise.mcp_bridge`) avoids failing when system `python3` is `< 3.12` or has the unrelated PyPI `tortoise` (Tortoise ORM) package installed; `python3.12 -m tortoise.mcp_bridge` also works when invoking an explicit Python >= 3.12 interpreter with `tortoise-graph` installed.

Export your API key in your shell (add to `~/.zshrc` or `~/.bashrc` to persist):

```bash
export TORTOISE_API_KEY="tt_YOUR_KEY"
```

Run the interactive installer to write the right config file for your harness and verify the connection:

```bash
tortoise onboard --harness claude   # claude | cursor | pi
```

Or configure your client manually:

**Claude Code** (`.mcp.json` in your project root):

```json
{
  "mcpServers": {
    "tortoise": {
      "type": "stdio",
      "command": "tortoise-mcp-bridge",
      "args": [],
      "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" }
    }
  }
}
```

Approve the project `.mcp.json` prompt when Claude Code starts (or run `/mcp`).

**Cursor** (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "tortoise": {
      "command": "tortoise-mcp-bridge",
      "args": [],
      "env": { "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/" }
    }
  }
}
```

**Codex**:

```bash
codex mcp add tortoise -- tortoise-mcp-bridge
```

Make sure `TORTOISE_API_KEY` and `TORTOISE_MCP_URL=https://api.premiselabs.co/mcp/` are available in Codex's environment.

**Pi**: Run `tortoise onboard --harness pi` so the installer detects your active Pi MCP loader and writes eager loading settings (`--scope user` for global availability, or `--scope project` for project-local config).

Restart your client and confirm the `tortoise_*` tools appear. If tools do not show up, run `tortoise mcp-status --live` to inspect the resolved config file and connection status.

Rate limit: **100 requests/min per API key**.

### Installing or upgrading Tortoise skills

To install or refresh Tortoise's agent skills and `AGENTS.md` instructions for Codex or other harnesses, run the idempotent installer:

```bash
curl -fsSL https://app.premiselabs.co/install-tortoise-skills.sh | bash -s -- --harness codex
```

The installer updates only the section between `<!-- tortoise:start -->` and `<!-- tortoise:end -->` markers, preserving the rest of your `AGENTS.md`. Re-run it anytime to pick up updated skills.

## 3. Use the CLI (optional)

**Requires Python >= 3.12.** Install **`tortoise-graph`** from PyPI (or GitHub) — **not** the unrelated PyPI `tortoise` package (Tortoise ORM), which shares the top-level `tortoise` import name and does not include `tortoise.mcp_bridge` — and connect to Tortoise Cloud:

```bash
pip install tortoise-graph      # or: uv tool install tortoise-graph (Python >= 3.12)
tortoise init --api-key tt_YOUR_KEY
```

Installing `tortoise-graph` puts both `tortoise` and the `tortoise-mcp-bridge` console script on your `PATH`.

`tortoise init --api-key` saves your credentials to `~/.tortoise/credentials.json` (mode `0600` in a `0700` directory, written atomically) — it does not create any file in your working directory. Export `TORTOISE_API_KEY` to override the stored key in a shell.

If your working directory already has a legacy `.tortoise` file from an older setup, it still takes precedence for that directory; `init` warns and names the file. Remove that legacy file to use the global credentials instead.

Verify your setup:

```bash
tortoise config show     # shows active credential store, API URL, and graph target (offline)
tortoise doctor          # verifies local setup and probes hosted /health + /v1/team
tortoise team info       # shows team name, plan, and usage
```

Use `tortoise doctor --offline` in air-gapped or proxied environments to skip hosted network checks.

Everyday CLI commands:

```bash
tortoise create-point "API keys are stored client-side" --kind statement
tortoise session capture --file transcript.txt
tortoise session list
tortoise context
```

### Session capture opt-in

Automatic transcript upload from local CLI commands and shell hooks (`tortoise session capture`, `tortoise sessions import`, `tortoise session drain`, and the Claude Code `session-end.sh` hook) is **off by default**. Exporting `TORTOISE_API_KEY` authenticates API/MCP calls without turning on automatic capture.

To enable automatic session capture from CLI and hooks:

```bash
export TORTOISE_CAPTURE=1     # truthy values: 1 | true | yes | on
```

Notes on other surfaces:

- The hosted MCP capture tool (`tortoise_write_tool(name="capture_session", ...)`, also the retired
  `tortoise_session_capture`) runs server-side, where your `TORTOISE_CAPTURE` cannot be read. It
  requires the client-carried consent header **`X-Tortoise-Capture: 1`** (absent/falsy is refused
  with 403) in addition to your graph's recording policy (`tortoise_admin_tool(name="configure_workspace_source", arguments={"action": "set_recording", ...})`). The
  stdio bridge sends that header automatically when `TORTOISE_CAPTURE=1` is set in its own
  environment — add `"TORTOISE_CAPTURE": "1"` to the `env` block of the bridge config above to
  opt in. Direct HTTP MCP clients must send the header in their connection config.
- The client-side SDK capture lane `TortoiseSDK.ingest_knowledge(conversation=...)` requires the same `TORTOISE_CAPTURE=1` opt-in: it runs where your setting is readable and sends each turn to the configured extractor provider as well as writing the graph.
- Installing the Pi capture extension (`tortoise install pi`) acts as an explicit opt-in for Pi session shutdown capture.
- You can check your current capture consent state anytime with `tortoise doctor`.

### Processing deferred session backlogs

If a session was saved without extraction, for example because a provider key was missing or extraction was paused, you can process it later. The backlog lists captures recorded on this machine. Review the estimated cost before starting extraction.

The Pi extension keeps the transcript path and capture result in its local spool. Run `tortoise sessions backlog`, `tortoise doctor`, or `tortoise session drain` to pick up deferred Pi sessions. Keep the original JSONL file and use the same project and credentials to process it. If the conversation has changed, review it before importing it explicitly. Older Pi captures without this information, and entries evicted before pickup, need an explicit `tortoise sessions import --harness pi --file <path> --session-id <id>`.

```bash
tortoise sessions backlog                # inspect deferred sessions and estimated units
tortoise sessions backlog --process      # run extraction on saved sessions
tortoise sessions backlog --future-only  # skip backlog and extract only future sessions
tortoise sessions backlog --forget <id>  # drop a backlog entry you no longer need
```

## 4. Use the REST API

Base URL: `https://api.premiselabs.co`  
Header on every request: `Authorization: Bearer tt_YOUR_KEY`

| Method & path | Purpose |
|---|---|
| `POST /v1/points` | Create a Point |
| `GET /v1/points` | List Points |
| `GET /v1/points/{id}` | Fetch one Point |
| `GET /v1/search?q=<query>` | Search the graph |
| `POST /v1/graphs/{graph_id}/ingest` | Ingest a structured bundle (see [INGEST_CONTRACT.md](INGEST_CONTRACT.md)) |
| `GET /v1/team` | Team info, plan, and usage |
| `POST /v1/sessions` | Create / capture a session |
| `GET /v1/sessions` | List sessions |
| `GET /v1/context` | Memory digest for the current team |
| `GET /v1/packs` | List active expansion packs |
| `POST /v1/packs/manifests` | Upload and activate a custom expansion pack |
| `GET /v1/graphs/{graph_id}/packs?org_id={org_id}` | View configured and available packs for a graph |
| `PUT /v1/graphs/{graph_id}/packs?org_id={org_id}` | Update active/disabled packs for a graph |
| `POST /v1/team/keys` | Create an API key |
| `GET /v1/team/keys` | List API keys |
| `DELETE /v1/team/keys/{key_id}` | Revoke an API key |

```bash
curl -s https://api.premiselabs.co/v1/team \
  -H "Authorization: Bearer tt_YOUR_KEY"
```

## 5. Manage API keys

- **Create:** `POST /v1/team/keys` (or in the Dashboard) — plaintext is returned once; store it immediately.
- **List:** `GET /v1/team/keys` — inspect active keys, scopes, and graph bindings.
- **Revoke:** `DELETE /v1/team/keys/{key_id}` — immediately invalidates the key.

Building an app with one isolated graph per end-user? See [docs/how-to/provision-a-graph-per-end-user.md](how-to/provision-a-graph-per-end-user.md).

## 6. Migrating from self-hosted to cloud

Move a self-hosted graph to Tortoise Cloud with **`tortoise export` → hosted import**, which preserves Point IDs, entity kinds, SKOS concepts, and edge topology (EP recomputes belief scores server-side).

> API keys are not shared across environments—create a fresh hosted team and API key before importing.

1. **Export your self-hosted graph:**

   ```bash
   tortoise export --db ~/.tortoise/tortoise.db --output graph.tortoise
   ```

   Exports are encrypted with AES-256-GCM by default. Set `TORTOISE_BACKUP_KEY` (base64 32-byte key) to use your own key, or save the `key_b64` printed once on stdout.
2. **Create a hosted account** at <https://app.premiselabs.co/signup> (or run `tortoise signup`).
3. **Import the archive** (using your owner session token):

   ```bash
   curl -X POST https://api.premiselabs.co/v1/organizations/<org_id>/import \
     -H "Authorization: Bearer <owner-session-jwt>" \
     -H "Content-Type: application/vnd.tortoise.export.v1" \
     -H "X-Tortoise-Import-Key: <key_b64>" \
     --data-binary @graph.tortoise
   ```

   Re-importing the same archive is idempotent; tampered or invalid archives are rejected (`422`) without modifying the live graph.
4. **Verify parity:** Compare the `restored` counts in the import response against your local graph, then check `tortoise team info`, `tortoise context`, and the MCP tool `tortoise_read_tool(name="graph_overview", arguments={"section": "structure_check"})` and `tortoise_search`.

### Manual replay fallback

If you prefer to replay content without copying node IDs, re-ingest transcripts and points into your hosted graph:

```bash
export TORTOISE_CAPTURE=1
tortoise session capture --file transcript.txt
tortoise create-point "The decision was approved" --kind statement
```

## 7. Expansion packs & portable SKOS export

Tortoise Cloud includes seven starter expansion packs (`dev`, `marketing`, `product-strategy`, `pm`, `agent-ops`, `finance`, `gtm`) plus optional catalog packs (`venture`, `portfolio`), all modeled as unified W3C SKOS concepts (`ontology.concepts`).

- **Configure packs per graph:** Open **Settings → Configured packs** in the Dashboard (or use `GET`/`PUT /v1/graphs/{graph_id}/packs?org_id={org_id}`) to enable, disable, or remove packs per graph.
- **Upload a custom pack:** Upload your `manifest.yaml` in the Dashboard or via `POST /v1/packs/manifests` (ontology-only custom packs; starter namespaces are reserved). See [docs/EXPANSION_PACKS.md](EXPANSION_PACKS.md) for the full authoring guide.
- **Portable W3C SKOS export:** Export any graph together with its `ConceptScheme` and `Concept` taxonomy as JSON-LD 1.1 or RDF Turtle via `GET /v1/graphs/{graph_id}/export?org_id={org_id}&format=jsonld` or `format=turtle` (authenticated with an owner session; `GET /v1/organizations/{org_id}/export` is an owner-session route too). All hosted exports automatically redact credential-shaped values.

## 8. Beta feedback & bug reports

Have a bug or feedback? See [beta-feedback.md](beta-feedback.md) for details:

- **Bug / unexpected behavior:** [File a bug report](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml)
- **Questions, ideas, general feedback:** [GitHub Discussions](https://github.com/daniel-ospina/tortoise/discussions)
