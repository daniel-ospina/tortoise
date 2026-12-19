---
title: "Testing Lanes, Disposable Tenants, and Write-Credential Preflight"
type: engineering
domain: developer-experience
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
---

# Testing Lanes, Disposable Tenants, and Write-Credential Preflight

Operational reference moved out of `AGENTS.md`.

## Test Lanes (Docker vs. Embedded Carve-Out)

`pytest` defaults to the Docker FalkorDB lane (epic `#1647`). A URI-less run fails unless you opt into the embedded carve-out (`TORTOISE_TEST_CARVE_OUT=1`).

On any box or cloud cell where nothing listens on `localhost:6379`, use `tools/test_lane.py` so the tool manages a private throwaway container and exports all four override variables (`TORTOISE_DB_URI`, `TORTOISE_TEST_DOCKER_PORT`, `TORTOISE_TEST_DOCKER_PASSWORD`, `TORTOISE_TEST_LEGACY_PORT`):

```bash
# Preferred one-step invocation (starts private container, exports all 4 vars, runs pytest)
uv run python tools/test_lane.py run -- tests/ -v
uv run python tools/test_lane.py run -- tests/test_directional_impl_fix.py -v
uv run python tools/test_lane.py status
uv run python tools/test_lane.py down

# Two-step shell form when you need variables exported in the current shell
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"
uv run pytest tests/ -q

# Shared docker lane (only on a machine serving FalkorDB on localhost:6379)
TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix' uv run pytest tests/ -v

# Embedded-only carve-out (17 embedded-only test files)
TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_embedded_lifecycle.py tests/test_guard.py -v
```

Notes:

- Always keep the two-step `uri="$(...)" || exit 1` + `eval "$uri"` form so a failed startup aborts instead of running `eval` on empty output.
- Check available memory and load (`free -g`, `uptime`) before starting a full-suite run on a small box; an OOM-killed run prints no summary line (`test_lane.py run` reports signal kills as `128+N`).
- Private containers live until you run `tools/test_lane.py down`, and `test_lane.py` only touches the container scoped to the current worktree.

## Python Extras Warning

Canonical dev setup installs both extras in a single command:

```bash
uv sync --extra embeddings --extra parity
```

`uv sync --extra X` is exact and silently uninstalls extras you omit. Plain `uv sync` produces a keyword-only setup (`EmbeddingModel.get()` returns `None`), so real retrieval lanes fail closed via `battery/runner/retrieval_preflight.py::require_hybrid_retrieval` rather than degrading silently.

## Disposable Test Tenants (`tools/scratch_tenant.py`)

Never run experiments or ad-hoc probes against an ambient production write credential (which previously leaked synthetic test points into the live dogfood graph). Every bash call starts a fresh shell, so include `SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch"` on every command:

```bash
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py init   # once per box (signup limit: 2 teams/IP/24h)
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py run -- <cmd>
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py status
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py down
```

Using a box-shared store at `$HOME/.tortoise-scratch` avoids exhausting the per-IP signup limit across multiple worktrees. `run` scrubs ambient API, graph, control-plane (`AMBIENT_CONTROL_NAMES`), and object-store (`AMBIENT_STORE_NAMES`) variables before invoking `<cmd>` so experiments cannot accidentally touch real databases or backups.

## Prove Write Credentials Early

Before spending an hour on a task that pushes branches, opens PRs, posts comments, or mutates a remote environment:

- Confirm the token can actually **write** to the exact target repo/resource (read access alone often passes while write returns 403/404).
- If write access is missing or expired, stop and escalate immediately rather than preparing an undeliverable diff.
