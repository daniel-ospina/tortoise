---
title: "Testing Lanes, Disposable Tenants, and Write-Credential Preflight"
type: engineering
domain: platform
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: test lanes, disposable tenants, credential preflight, container lifetime
aboutObjects: "tools/test_lane.py, tools/scratch_tenant.py, tools/gh_write_preflight.py, #1647, #8180, #15446"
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

# Embedded-only carve-out (URI-less opt-in; the full set lives in tests/_embedded.py)
TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_embedded_lifecycle.py tests/test_guard.py -v
```

Notes:

- Always keep the two-step `uri="$(...)" || exit 1` + `eval "$uri"` form so a failed startup aborts instead of running `eval` on empty output.
- **Use `tools/test_lane.py` whenever more than one lane is testing, even if `localhost:6379` is served.** The shared docker lane is one long-lived container; test graphs are minted per run and reaped by a session-end sweep deferred while any peer is live, so under fleet concurrency it accumulates leftovers and graphs from other lanes' sessions (`#5084`: it had restarted 213 times when measured, and a single-file run showed graphs from other lanes). `tools/test_lane.py` gives the lane its own throwaway container scoped to the worktree, so no lane's run leaves residue on another's target.
- Check available memory and load (`free -g`, `uptime`) before starting a full-suite run on a small box; an OOM-killed run prints no summary line (`test_lane.py run` reports signal kills as `128+N`). A run that dies at 80 % proves nothing about `main`.
- `test_lane.py run` **reaps the container it created on exit** — including the failure path (`#8180`) — unless a peer/client is still using it (the in-use guard leaves it for the scheduled reaper). A container it **reused** (`uri`/`up`/a previous run) is left behind, not reaped; `--keep-container` keeps a created one for a post-mortem, and `down` removes a kept or reused container. `test_lane.py` only touches the container scoped to the current worktree (no `--name`/`--slug` override, so one lane cannot remove another lane's `fdb-lane-<slug>`).
- Never hand-eval the shared `localhost:6379` URI on a cell: nothing serves it there, so every collected test fails at the session-start gate (`#10399`). `tools/test_lane.py` exports all four seam variables (`TORTOISE_DB_URI`, `TORTOISE_TEST_DOCKER_PORT`, `TORTOISE_TEST_DOCKER_PASSWORD=''`, `TORTOISE_TEST_LEGACY_PORT`); a site that spells the shared URI as a literal string still addresses the shared instance (`#5084` residual).

## Python Extras Warning

Canonical dev setup installs both extras in a single command:

```bash
uv sync --extra embeddings --extra parity
```

`uv sync --extra X` is exact and silently uninstalls extras you omit. Plain `uv sync` produces a keyword-only setup (`EmbeddingModel.get()` returns `None`), so real retrieval lanes fail closed on `EmbeddingModel.get() is None` (see `tests/test_perf_lane_volunteer_context.py`) rather than degrading silently.

## Disposable Test Tenants (`tools/scratch_tenant.py`)

Never run experiments or ad-hoc probes against an ambient production write credential (which previously leaked synthetic test points into the live dogfood graph). Every bash call starts a fresh shell, so include `SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch"` on every command:

```bash
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py init   # once per box (signup limit: 2 teams/IP/24h)
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py run -- <cmd>
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py status
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py down
```

**Why:** `#15446` found synthetic `det-*`/`ctrl-*` claims inside the dogfood tenant's live graph, written by an ad-hoc capture probe run outside pytest with the box's ambient credential. Nothing on the box distinguished experiment from product; the credential decided, and it was always the production one.

Using a box-shared store at `$HOME/.tortoise-scratch` avoids exhausting the per-IP signup limit across multiple worktrees (`_repo_root()` is per-worktree by default, so a box with more than two fresh worktrees in a day exhausts the budget). `run` scrubs ambient API, graph, record, control-plane (`AMBIENT_CONTROL_NAMES`), and object-store (`AMBIENT_STORE_NAMES`) variables before invoking `<cmd>` — an inherited `R2_*` credential can delete backup artifacts, and a Supabase service-role key mints/revokes production API keys — so experiments cannot accidentally touch real databases, backups, or the control plane. `init` plants the disposable key in whatever `_store_target()` resolves (the checkout-root `.tortoise` by default, or `$SCRATCH_TENANT_STORE`). `run` refuses a store that is not a disposable target (no usable key, no `org_id`, no `minted_by` marker, or a key/team matching an ambient credential), and `down` requires the `minted_by` marker unless `--force` is passed. Decision record: `docs/ops/15492-credential-ambience.md`.

**Scope:** this covers the env-first resolution path every write probe uses. Backends, not every directory: `TORTOISE_AUDIT_FALLBACK_DIR` and the box's filesystem paths (`TORTOISE_EVENT_LOG_BASE_DIR`, `TORTOISE_INDEX_LOCK_DIR`) are not scrubbed. Making a box's ambient credential non-writable is a separate credential re-provisioning (`keys:manage`).

## Prove Write Credentials Early

Before spending an hour on a task that pushes branches, opens PRs, posts comments, or mutates a remote environment:

- Confirm the token can actually **write** to the exact target repo/resource (read access alone often passes while write returns 403/404).
- If write access is missing or expired, stop and escalate immediately rather than preparing an undeliverable diff.

**One command, as the lane's FIRST command:**

```bash
uv run python tools/gh_write_preflight.py --repo .
```

It proves the write by **doing** it: push the commit at `HEAD` onto a namespaced throwaway ref (`gh-write-preflight/<utc>-<pid>-<rand>`), confirm it with `git ls-remote`, delete it, confirm the delete the same way. `--repo` is a **checkout path**, never `owner/name`.

| Exit | Marker | Meaning |
|---|---|---|
| `0` | `GH-WRITE-OK(<remote>)` | The credential can write repository **contents**; read the cleanup clause (`deleted` / `KEPT (--keep-ref)` / `deletion UNCONFIRMED`). Under `--json` no OK line is printed — the verdict lives in `writable` / `cleaned_up`. |
| `1` | `GH-WRITE-UNAVAILABLE(<reason>)` | Read the reason class below; the marker goes to stderr. |
| `2` | — | argparse usage error, never a verdict. |

`REASONS` is a **closed set of ten** tokens: nine in three groups, plus the litter token `delete-failed` (which reads like a refusal and is not):

- **refusal — `push-refused`.** Only ONE of its causes is the credential: branch protection / a ruleset, no network, a transport failure, or a push that exited 0 without a ref update are NOT "re-mint the credential". Read the detail; if git reports protection evidence (`protected branch`, `policy prohibits`, `GH006`/`GH013`), re-run once with `--probe-ref-prefix <a namespace the ruleset allows>` before concluding read-only.
- **NO VERDICT, re-run — never "read-only":** `push-unknown` (push did not complete), `internal-error` (probe itself failed), `remote-unreachable` (reachability read failed), `verify-mismatch` (push claimed success but `ls-remote` did not show the ref at our sha).
- **environment, not the credential:** `git-absent`, `not-a-repo`, `no-remote`, `no-head`.
- **`delete-failed` is litter, not capability** — the push already succeeded. A re-run mints a NEW ref; delete the survivor named as `PROBE REF SURVIVED on <remote>: refs/heads/<ref>` (`probe_ref` under `--json`), then re-run.

⛔ **A probe killed by `SIGTERM`** (what a fleet watchdog sends) runs no cleanup, can leave the probe ref behind, and prints no verdict. After a killed run, check `git ls-remote <remote> 'refs/heads/<prefix>/*'` using the `--remote` and `--probe-ref-prefix` actually run (defaults `origin` / `gh-write-preflight`), and delete any survivor.

⛔ **What this proves — `Contents: write` and nothing else.** It does not probe `Issues: write` or `Pull requests: write` (a token can have `Contents` and lack the others, and a PR comment can 403 on a token whose contents half is fine). If the lane LANDS (comments evidence, closes constituents/issues), prove those surfaces by the operation itself. It also measures only `origin`'s push URL — not `remote.pushDefault` / `branch.<b>.pushRemote` — and a push target that consults no credential (local path, `file://`, `insteadOf` mirror) is UNMEASURED, not a PASS. A lane whose HEAD touches `.github/workflows/*` must read git's own error text (a missing `workflow` scope surfaces as `push-refused`).

⛔ **A landing lane must prove THREE grants — `Contents`, `Pull requests`, `Issues` — not two.** The grants are independent (`#10930`, `#10945`): a token holding `Contents` + `Pull requests` and no `Issues: write` passes a two-surface probe and then cannot close issues. ⛔ The endpoint does not always prove the grant you think: `PATCH /repos/{o}/{r}/issues/{n}` is documented as "at least one of" `Issues` **or** `Pull requests` write, so it CANNOT prove `Issues: write`. The Issues leg needs an endpoint whose permission set is Issues-only (`POST /repos/{o}/{r}/issues`, which creates a real issue — close it, or record the residue). ⛔ **If the Issues leg cannot be proven without residue, escalate rather than build; never record a surface as proven because a proxy for it passed.** ⛔ A measured 201-vs-403 difference on the same token in the same minute (`#10930`) does NOT isolate a cause — no causal explanation may be recorded from that measurement alone.

**Three rejected proxies — none of them is this test:** `gh auth status` exits 0 for a read-only credential; `GET /repos/{o}/{r}` → `.permissions.push` reports the authenticated USER's permissions, not the token's grants; `X-Oauth-Scopes` is absent for fine-grained PATs.
