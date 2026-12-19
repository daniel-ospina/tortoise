---
title: "Client/Server Package Split — tortoise-client thin driver"
type: engineering
domain: platform
doc_status: live
created: 2026-08-15
updated: 2026-12-18
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-client, tortoise-graph
---

# Client/Server Package Split (`tortoise-client`)

Tortoise ships as two separate Python distributions:

- **`tortoise-graph`** (BSL-1.1) — the full server and engine (`sdk`, projection,
  belief propagation, daemon, MCP server, hosted/self-hosted APIs, CLIs).
- **`tortoise-client`** (Apache-2.0) — a lightweight network driver and stdio
  bridge for scripting and integrations, with no server or engine code bundled.

Applications that install `tortoise-client` talk to a Tortoise server (hosted
or self-hosted) over MCP without pulling the BSL-1.1 engine into their
dependency tree.

## 1. Architecture

| Component | Distribution | License | Contents |
|---|---|---|---|
| **Server** | `tortoise-graph` | BSL-1.1 | Engine (`sdk`, projection, EP), daemon, MCP server, hosted/self-host APIs, CLIs (`tortoise`, `tortoise-serve`, `tortoise-ingest`) |
| **Client** | `tortoise-client` | Apache-2.0 | Thin MCP driver (`tortoise/mcp_client.py`), stdio ↔ Streamable-HTTP bridge (`tortoise/mcp_bridge.py`), shared config and error types, status vocabulary (`tortoise/status_vocabulary.py`), minimal CLI (`tortoise-client`) |

The bare `tortoise` PyPI name belongs to an unrelated package, so the server
distribution is published as `tortoise-graph` and the thin driver as
`tortoise-client`.

## 2. Package structure

`tortoise-client` is built from the `client/` staging directory in the same
repository so shared modules stay single-source without shipping engine code:

```text
client/
  pyproject.toml           # tortoise-client metadata (Apache-2.0, client-only deps)
  README.md                # client distribution README
  LICENSE                  # Apache-2.0 license
  build_client.sh          # stages canonical shared modules + client shims, builds wheel/sdist
  shared_modules.sh        # derives the shared-module list from build_client.sh
  verify_client.sh         # clean-venv import and dependency gate
  tortoise/__init__.py     # lightweight namespace shim (__version__ only)
  tortoise_client/         # public re-export package + console script `tortoise-client`
    __init__.py
    cli.py
    __main__.py
```

The built wheel includes:

- `tortoise/mcp_client.py` — network MCP driver
- `tortoise/mcp_bridge.py` — stdio ↔ Streamable-HTTP bridge
- `tortoise/config.py` — shared configuration
- `tortoise/exceptions.py` — shared exception types
- `tortoise/status_vocabulary.py` — status vocabulary (`available` / `empty` /
  `degraded` / `unconfigured`)
- `tortoise/__init__.py` — lightweight namespace shim
- `tortoise_client/` — re-exports and CLI

Everything else (engine, FalkorDB dependencies, FastAPI/uvicorn server, MCP
server, auth, billing, ingest/index CLIs) stays exclusively in `tortoise-graph`.
`tortoise-graph` continues to ship `tortoise.mcp_client`, so existing server
imports remain unchanged.

## 3. Dependencies

| Distribution | Dependencies |
|---|---|
| `tortoise-graph` (server) | `fastapi`, `httpx`, `uvicorn`, `numpy`, `scipy`, `falkordb`, `falkordblite`, `pyyaml`, `fastmcp`, `prometheus-client`, `posthog` (+ extras) |
| `tortoise-client` (client) | `fastmcp-slim[client]`, `httpx>=0.27` |

- `fastmcp-slim[client]` provides the MCP client transport without server or
  engine dependencies (`falkordb`, `falkordblite`, `numpy`, `scipy`, `fastapi`).
- Each distribution owns its own `fastmcp` pin in its `pyproject.toml`; client
  and server interoperability is governed by the MCP protocol version rather
  than identical package pins.
- `httpx>=0.27` is declared directly for `tortoise/mcp_bridge.py`'s HTTP
  forwarding.

## 4. Versioning and installation

Both distributions are released with matching minor versions (`X.Y`). The MCP
tool surface is additive within a minor release, so any `X.Y.z` client works
against any `X.Y.z` server.

```bash
# Client-only environment (Apache-2.0)
pip install tortoise-client

# Server / self-hosted environment (BSL-1.1)
pip install tortoise-graph
```

**Do not install both in the same Python environment.** Both distributions
provide the top-level `tortoise` package, so installing them together
overwrites files. Keep client and server virtual environments separate.

## 5. License boundary

- **`tortoise-graph`:** Business Source License 1.1 (see root `LICENSE`).
- **`tortoise-client`:** Apache-2.0 (see `client/LICENSE`). Applications that
  depend on `tortoise-client` connect over the network and never bundle BSL-1.1
  engine code.

## 6. Local build and verification

```bash
client/build_client.sh     # builds dist-client/*.whl
client/verify_client.sh    # verifies clean-venv install, imports, and transport
```

The verification script confirms in a clean virtual environment that:

- `pip install tortoise-client` pulls only client dependencies (no `falkordb`,
  `falkordblite`, `numpy`, `scipy`, or `fastapi`);
- `import tortoise.mcp_client` succeeds;
- `import tortoise.sdk` and `import tortoise.projection` raise `ImportError`;
- the MCP client transport pairs cleanly with the installed `fastmcp` auth
  layer.

## 7. Credentials in long-lived sessions (`tortoise.mcp_bridge`)

A static `Authorization: Bearer ${TORTOISE_API_KEY}` header in a harness config
is resolved when the harness starts or connects, so credential rotation can go
stale and an unset variable can silently send an empty Bearer header.

`tortoise-client` avoids this in two layers:

1. **Per-request credential resolution (`tortoise/mcp_client.py`):**
   Resolves the Bearer token on each request rather than capturing it at startup,
   checking `TORTOISE_API_KEY`, then `TORTOISE_MCP_API_KEY`, then the
   project-local `./.tortoise` file (from `tortoise init --api-key`), then
   `~/.tortoise/credentials.json`.
   - **Repository trust boundary:** a credential file tracked by git (or inside
     a git worktree when git cannot verify tracking status) is ignored so a
     cloned repository cannot smuggle a key or redirect endpoint.
   - **Co-sourced endpoint:** when a key comes from a credential file, the
     endpoint comes from that same file's `api_url` rather than an external
     `TORTOISE_MCP_URL`, preventing cross-host credential leakage. A credential
     whose co-sourced host does not match the client's endpoint is withheld
     (`MCP-CREDENTIAL-HOST-MISMATCH`).
   - **Clear errors:** a missing credential raises `MCPKeyEmptyError`
     (`MCP-KEY-EMPTY`) listing every source checked, and `status()` reports
     `unconfigured`.

2. **Local stdio ↔ Streamable-HTTP bridge (`tortoise/mcp_bridge.py`):**
   Harnesses can run the bridge as a local command with no key in the config
   file:

   ```json
   {
     "mcpServers": {
       "tortoise": {
         "command": "python3",
         "args": ["-m", "tortoise.mcp_bridge"],
         "env": {
           "TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"
         }
       }
     }
   }
   ```

   - **Live credential file reload:** because the bridge is a child process, its
     environment is fixed at spawn, while credential files (`./.tortoise` and
     `~/.tortoise/credentials.json`) are re-read on every request so rotations
     take effect without restarting the harness.
   - **Distinct auth diagnostics:** separates `MCP-KEY-EMPTY` (no credential
     found), `MCP-CREDENTIAL-NOT-CARRIED` (credential dropped across a
     cross-origin redirect), and server-side token rejection, with any echoed
     secret redacted from logs.
   - **Separate call and handshake timeouts:**
     - `TORTOISE_MCP_BRIDGE_TIMEOUT` (default `3580` s) governs `tools/call`
       requests (such as long-running `tortoise_search_knowledge` or ingest
       calls) so hung calls return a named error without cutting off valid
       long-running tool calls.
     - `TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT` (default `40` s) governs
       `initialize`, `tools/list`, `ping`, `notifications/*`, `resources/*`,
       and `prompts/*` as a wall-clock budget (with a 20 s silence bound) so
       stalled handshakes fail fast with a clear diagnostic before the harness
       times out.
     - Connect, write, and pool phases are capped at 10 s each. Both resolved
       timeout values are logged at startup, and malformed values fall back to
       their defaults.
