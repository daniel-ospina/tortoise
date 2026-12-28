# tortoise-client

Thin network driver for the **Tortoise** epistemic graph engine.

Tortoise runs **as a service**—hosted or self-hosted—and this package is the **driver** that connects to it over MCP (Model Context Protocol). The engine (`tortoise-graph`) runs on the server; `tortoise-client` only connects and never imports engine code.

```text
your script / agent  ──MCP──►  tortoise-server (tortoise-graph)
   tortoise-client        (self-hosted daemon or hosted api.premiselabs.co)
```

- **Thin:** Ships only the MCP driver (`mcp_client`), stdio bridge (`mcp_bridge`), shared config/types, and status vocabulary (`status_vocabulary`). No FalkorDB, numpy, scipy, or FastAPI dependencies.
- **Permissive:** Licensed under **Apache-2.0** (the server engine remains BSL-1.1).
- **Zero server deps:** Installing this package never pulls engine code or dependencies.

## Install

Requires **Python ≥ 3.12**.

Build the wheel from a clone and install it in its own virtual environment:

```bash
python3 -m venv ~/.venv-tortoise-client && source ~/.venv-tortoise-client/bin/activate
git clone https://github.com/daniel-ospina/tortoise.git ~/tortoise-client-src
cd ~/tortoise-client-src
bash client/build_client.sh          # stages shared modules, builds dist-client/*.whl
pip install dist-client/*.whl        # thin driver only — no engine code or engine deps
```

> **Do not install `tortoise-client` and `tortoise-graph` in the same environment.** Both distributions install a top-level `tortoise` package, so co-installing overwrites files and breaks the engine. Install `tortoise-client` where you connect from, and `tortoise-graph` where the server runs.

## Connect

Point the client at a running Tortoise server (see [docs/quickstart-selfhosted.md](https://github.com/daniel-ospina/tortoise/blob/main/docs/quickstart-selfhosted.md) or [docs/quickstart-cloud.md](https://github.com/daniel-ospina/tortoise/blob/main/docs/quickstart-cloud.md)):

```bash
export TORTOISE_MCP_URL=http://localhost:8000/mcp   # default for self-hosted
# export TORTOISE_API_KEY=tt_...                    # set when auth is enabled
```

For Tortoise Cloud, set `TORTOISE_MCP_URL=https://api.premiselabs.co/mcp/` and `TORTOISE_API_KEY=tt_...`.

## CLI

```bash
tortoise-client status               # connectivity + tool-count probe
tortoise-client list-tools           # list active MCP tools exposed by the server
tortoise-client call tortoise_search '{"mode": "full_text", "kind": "statement"}'
```

## Python API

```python
from tortoise_client import status, available, list_tools, call_tool

status()      # {"status": "ok", "url": ..., "tools": 8}
available()   # True when the server is reachable
tools = list_tools()  # ["tortoise_search", "tortoise_get", ...]
result = call_tool(
    "tortoise_admin_tool",
    {"name": "create_entity", "arguments": {
        "type": "point", "name": "X is Y", "props": {"pointKind": "statement"}}},
)
```

You can also import from `tortoise.mcp_client` (`from tortoise.mcp_client import status`).

In Python, `status()` and `available()` degrade gracefully without raising when the server is unreachable. In the CLI, `tortoise-client status` exits with a distinct exit code matching the client-boundary status vocabulary below.

### Client-boundary status vocabulary

`tortoise.status_vocabulary` defines four mutually exclusive status terms shared across the client CLI, Python driver, and read paths:

| Term | Condition | `status` CLI exit code |
|---|---|---|
| `available` | Endpoint reached and returned content | `0` |
| `empty` | Endpoint reached and returned no content | `0` |
| `degraded` | Endpoint is configured, but could not be reached | `3` |
| `unconfigured` | No endpoint or credentials are configured | `4` |

`empty` is never reported as `degraded` or `unconfigured`, and outages are never masked as empty results. For `list-tools` and `call`, any command failure returns exit code `1`.

An endpoint counts as configured when either `TORTOISE_MCP_URL` is set or a credential store records `api_url`.

## What's inside

| Module | Purpose |
|---|---|
| `tortoise/mcp_client.py` | Network driver (`status`, `available`, `list_tools`, `call_tool`) with per-request Bearer resolution (`MCPKeyEmptyError` if credentials are missing) |
| `tortoise/mcp_bridge.py` | Stdio ↔ Streamable-HTTP bridge (`python3 -m tortoise.mcp_bridge`) that resolves credentials from the live environment or credential store on every request instead of freezing a static header at process start |
| `tortoise/config.py` | Shared configuration constants and environment variable names |
| `tortoise/exceptions.py` | Shared error types across the client/server boundary |
| `tortoise/status_vocabulary.py` | Canonical four-term status vocabulary (`available`, `empty`, `degraded`, `unconfigured`) |
| `tortoise_client/` | Client-first shim package re-exporting the driver API and `tortoise-client` CLI |

Engine modules (`tortoise.sdk`, `tortoise.projection`, `tortoise.ep`, daemon, MCP server) are intentionally excluded.

## Version coupling

`tortoise-client` and `tortoise-graph` release in lockstep with the same version number, and a client of minor version `X.Y` targets a server of the same minor `X.Y`. Each distribution manages its own protocol dependency pins in its `pyproject.toml`. See [docs/client-server-split.md](https://github.com/daniel-ospina/tortoise/blob/main/docs/client-server-split.md) for policy details.

## License

Apache-2.0 — see [LICENSE](LICENSE). The server engine (`tortoise-graph`) remains under BSL-1.1.
