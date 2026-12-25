---
title: "#15492 — a box must not hold a production write credential: the disposable-tenant destination"
type: decision
domain: platform
doc_status: live
created: 2026-12-07
updated: 2026-12-25
ownedBy: epistemic-team
aboutSubjects: ambient credential, tenant isolation, credential scopes, disposable tenant, hosted capture path
aboutObjects: "#15492, #15446, #15138, #3713, tools/scratch_tenant.py"
---

# `#15492` — the credential must not be ambient

## The fact

`#15446` found synthetic `det-*`/`ctrl-*` claims inside the dogfood tenant's live graph. The writer
was an ad-hoc capture probe, run **outside** pytest, using the credential the box already had:

```text
python (inline) → POST https://api.premiselabs.co/v1/sessions
                   Authorization: Bearer $TORTOISE_API_KEY     ← the box's ambient credential
```

Measured on this box (2026-12-07), the credential is graph-scoped (`GET /v1/team` →
`403 GRAPH_SCOPED_TEAM_SURFACE`) **and bound to the production graph**: a read of the surviving
fixture session with it answers `200`.

```text
GET /v1/team                                    -> 403 GRAPH_SCOPED_TEAM_SURFACE
GET /v1/sessions/ctrl-Kubernetes-a-1796573569   -> 200   (the tenant's graph, with the box's key)
```

So the defect is not a missing guard on the write path. It is that **the credential a lane reaches
for is the tenant's own credential**, and nothing in the box's default environment says "this is an
experiment".

## Decision — a separate target plus a credential that cannot reach the tenant

**Chosen: the disposable-tenant destination (`tools/scratch_tenant.py`), on top of the scope
enforcement the server already ships.** A lane that wants to exercise the write path gets a throwaway
tenant, and the production credential is never the path of least resistance.

**Why the other two lose — on evidence, not taste:**

| shape | why it loses |
|---|---|
| `TORTOISE_ALLOW_PROD_WRITE=1`-style gate, default off | The observed writer was **raw HTTP with a bearer token from the environment**. No client code was in the path, so a client-side flag polices only the callers that already behave — `curl` walks past it. Enforcing it server-side is a **new gate on the write path**, the machinery the owner's ruling refuses. |
| a per-write "is this target disposable?" assertion | `POST /v1/sessions` carries **no graph selector** (`SessionRequest`); **the credential decides the tenant**, and the handler's own docstring says the graph is the tenant's. The question cannot be answered where the write happens — and answering it from content is the allowlist machinery `#15446` §2 already refused. |
| a separate tenant + scoped credential (**chosen**) | Nothing new to police: a credential that is not the tenant's **cannot** address the tenant. That is a scope, and it is already enforced (`_require_scope(org, "graphs:write", …)` on the data-plane write handlers; `GRAPH_SCOPED_KEY_CROSS_GRAPH` for a graph-bound key naming another graph). |

## What makes it true

1. **The write is refused by a scope that already exists.** A credential without `graphs:write` gets
   `403 INSUFFICIENT_SCOPE` on the data-plane write handlers, on the handler's first statement —
   pinned against a real minted key by `tests/test_tenancy_spine.py` for points, sessions, dream and
   ingest. Re-provisioning a box's ambient credential as read-scoped therefore makes the box **unable**
   to write a tenant's memory, with no new machinery.
2. **The sanctioned destination exists and is the easier path.**
   `uv run python tools/scratch_tenant.py init` mints a throwaway tenant through the product's own
   `tortoise signup` producer (in an isolated `HOME`, through a scrubbed environment), and plants its
   credential in the **project-local** `./.tortoise` — the one store `mcp_client.resolve_connection`
   reads per-lane, per-checkout, and which is gitignored.
3. **It is not ambient.** `resolve_connection` reads the environment **first**, so an exported key
   shadows `./.tortoise`. `scratch_tenant.py run -- <cmd>` executes the child with the hosted
   credential/URL seams **removed** and the *disposable* key put in their place — so the credential in
   force is the throwaway tenant's even for a child that changes directory, where the cwd-relative
   `./.tortoise` would stop resolving and the global store would answer instead. A deliberate act by
   the lane, which is the whole point. **The scrubbed set is larger than those four names**, and the
   list to read is `tools/scratch_tenant.py`'s `AMBIENT_NAMES` (built from `AMBIENT_KEY_NAMES`,
   `AMBIENT_URL_NAMES`, `AMBIENT_GRAPH_NAMES`, `AMBIENT_CONTROL_NAMES`, `AMBIENT_STORE_NAMES`) — see
   the write-destination bullet below for what the other four cover and why.
   **Scope, stated so the guarantee is not over-read:** this is the ENV-FIRST path (`mcp_client.
   resolve_connection`, and the CLI/SDK's `_resolve_config_path` with `include_env=True`) — every
   surface a write probe uses, including the capture/upload verbs (which exclude only `./.tortoise`).
   The surfaces that exclude BOTH the environment and `./.tortoise` (`include_env=False,
   global_only=True`, `#2369` D1.2 — the session-start hosted digest and the per-turn volunteer
   reflex) keep reading the global store under `run`, by design, because a repo-controlled
   `./.tortoise` must never re-aim a transmitted prompt. Neither writes memory.
4. **A production credential is refused as a target.** `run` refuses when the store it would put in
   force carries the same **key** or the same **team** as any ambient credential it can see (env, then
   `~/.tortoise/credentials.json`), and refuses any store THIS tool did not plant (a `minted_by`
   marker). The key comparison is the load-bearing one: an env-sourced ambient credential carries no
   `org_id`, so a team comparison alone is dead on exactly the boxes this exists for — that is the
   shape `~/keys.env` produces. Naming the tenant's own credential a "scratch target" is precisely
   how the fixtures got in.
   ⚠️ **Residual, stated rather than implied:** `minted_by` is a self-declared literal and cannot be
   provenance on its own. A hand-copied production store that also carries the marker passes when the
   ambient credential is env-sourced AND its key differs from the store's — there is no org metadata
   on an env value to compare. What closes the realistic path is the combination: `init` plants a key
   this box has never seen, and `run` compares keys. The marker is a guard against the accidental
   copy, not against a deliberate one.

## Evidence (measured 2026-12-07, this box)

Throwaway tenant minted: `agent-59a88b`; ambient tenant: `agent-a28284`.

```text
$ uv run python tools/scratch_tenant.py status
ambient (what a bare `python -c` on this box resolves):
  key    present  via ~/.tortoise/credentials.json
  org    agent-a28284
  url    https://api.premiselabs.co
scratch target (…/.worktrees/15492-key/.tortoise):
  key    present
  org    agent-59a88b
  url    https://api.premiselabs.co
  different tenant from the ambient credential: yes
  usable as a disposable target: yes
  in force only under `run` — the environment shadows this store otherwise (that is what `run` removes).
```

A real write, run under the disposable target — `POST /v1/points` (same `graphs:write` door as the
capture path), and the point is then searchable **in the throwaway tenant**:

```text
$ uv run python tools/scratch_tenant.py run -- python write.py
write (disposable)   (200, '{"id":"1a24ecbb8ac-fa6bd0005334","content":"Scratch probe for #15492 — the
                       Aldergate write path is disposable.","kind":"statement", …}')
search (disposable)  (200, '{"results":[{"id":"1a24ecbb8ac-fa6bd0005334", …}]}')

$ # the SAME content, searched with the box's ambient (production) credential:
$ curl -G -H "Authorization: Bearer $TORTOISE_MCP_API_KEY" --data-urlencode \
       "q=Scratch probe disposable write path" https://api.premiselabs.co/v1/search
{"count": 10, …}          # 10 real knowledge hits; `leak: False` — the probe is not among them
```

The capture path itself was attempted under the same credential and reached the **admission gate**
(`429 capture_capacity_saturated`, `in_flight 16 / limit 16`) — i.e. past auth, scope, recording and
quota, which is the credential question this issue is about. The 429 is a server-load condition, not
a target problem; it is re-attemptable and writes nothing.

And the property that matters — the disposable credential **cannot reach the production tenant**:

```text
$ uv run python tools/scratch_tenant.py run -- python isolation.py
→ running against the disposable tenant (agent-59a88b) at https://api.premiselabs.co with the
  ambient credential, endpoint, graph, record, control-plane and object-store names removed:
  python isolation.py
credential in force: TORTOISE_API_KEY (present)  url: https://api.premiselabs.co/mcp/
read  prod session    (404, '{"detail":"Session not found"}')
write prod graph      (404, '{"detail":{"error_code":"GRAPH_NOT_FOUND","message":"no active graph
                      'live-v4' in this organization that this credential may write", …}}')
```

Read with the ambient credential, the same session answers `200` — that is the difference the whole
issue is about.

The box-side half, proven where the write is refused rather than by a flag:

```text
$ env -u TORTOISE_API_KEY -u TORTOISE_MCP_API_KEY TORTOISE_TEST_CARVE_OUT=1 \
    uv run python -m pytest tests/test_scratch_tenant.py -v
tests/test_scratch_tenant.py::test_run_refuses_a_store_that_is_not_a_disposable_target PASSED
tests/test_scratch_tenant.py::test_run_puts_the_disposable_credential_in_force PASSED
tests/test_scratch_tenant.py::test_a_stranded_mint_keeps_its_token_and_a_refusal_does_not PASSED
tests/test_scratch_tenant.py::test_init_agrees_with_run_about_what_is_disposable PASSED
tests/test_scratch_tenant.py::test_status_never_prints_key_material PASSED
tests/test_scratch_tenant.py::test_the_planted_store_is_private_and_never_modified_in_place PASSED
tests/test_scratch_tenant.py::test_an_unreadable_store_is_never_reported_as_absent PASSED
tests/test_scratch_tenant.py::test_the_cwd_gap_is_named_from_a_subdirectory PASSED
tests/test_scratch_tenant.py::test_down_removes_the_credential_or_refuses_without_a_traceback PASSED
tests/test_scratch_tenant.py::test_a_tool_only_diff_selects_this_pin PASSED
tests/test_scratch_tenant.py::test_down_removes_only_a_store_this_tool_planted PASSED
tests/test_scratch_tenant.py::test_init_never_overwrites_a_store_it_did_not_plant PASSED
tests/test_scratch_tenant.py::test_a_present_store_is_never_reported_absent_by_any_verb PASSED
tests/test_scratch_tenant.py::test_a_mint_without_an_org_id_is_not_planted PASSED
14 passed
```

The scope half is pinned once, against a **real minted key**, by
`tests/test_tenancy_spine.py::test_read_only_key_write_denied_everywhere` (points, sessions, dream,
ingest) — not re-proved here (one behaviour, one test).

## Using it

```bash
uv run python tools/scratch_tenant.py init          # once per box (see the budget below)
uv run python tools/scratch_tenant.py status        # what is ambient here vs what `run` puts in force
uv run python tools/scratch_tenant.py run -- …       # exercise the write path against it
uv run python tools/scratch_tenant.py down           # remove the credential this tool planted
```

`init` mints through the **product's** `tortoise signup` verb, not a second producer (`#3713`).
`tortoise signup` itself writes `~/.tortoise/credentials.json`, which is why the mint runs under an
isolated `HOME`: a shared one would overwrite **the box's own credential** with the throwaway one.

### ⛔ The mint budget is per BOX, and the default store is per CHECKOUT

The signup server allows **2 teams per IP per 24 h** (measured: `POST /v1/signups` answers `429
over_signup_ip_rate_limit` on the third). `init` is idempotent **for the store it can see** — it
reuses a planted credential unless `--force` asks for a new tenant — but that bounds consumption
only within ONE store, and the default store is `<checkout>/.tortoise`: `_repo_root()` resolves
`git rev-parse --show-toplevel`, which in a linked worktree is **that worktree**. A fleet box with
more than two fresh worktrees in a day therefore exhausts the budget, and the sanctioned destination
becomes unavailable — which is the state that sends a lane back to the ambient credential, i.e. the
thing this record exists to close.

The ceiling is spent by MINTING, not by running, so the fix is to mint once and share:

```bash
# ⛔ a PER-SHELL override: every pi bash tool call is a fresh shell, so put it on EACH command
# (or add the line to the box's `~/keys.env` once, so every shell inherits it)
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" tools/scratch_tenant.py init   # once per 24 h, for the whole box
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" tools/scratch_tenant.py run -- <cmd>
```

With the override set, every verb resolves that absolute path from any cwd, and `run` still puts the
disposable key and both endpoint names in the child's environment — so the guarantee is unchanged and
the per-worktree mint disappears. The default stays project-local because that is what bounds
`down`'s blast radius to one checkout. A store planted by one checkout is also accepted by another
(the `minted_by` marker travels with it), so copying `./.tortoise` works too, without the override.

**Measured 2026-12-15 on the `cmux` box: `~/keys.env` exports no `SCRATCH_TENANT_STORE` and no
profile sets one**, so no box has the shared store in force by default and a lane's `export` dies
with the bash tool call that made it. The tool therefore names the gap rather than leaving a lane to
re-mint: when the default target is absent and a minted, disposable box-shared store is planted at
`$HOME/.tortoise-scratch`, `status` and `run`'s refusal name that store and the exact command that
uses it, `init` refuses BEFORE spending a mint unless `--force` is passed, and `init`'s success line
carries the override when it was set. (The default resolution is unchanged — this is a diagnostic,
never a fallback target.)

When the producer writes nothing because the budget is spent, `init` says so and names both remedies
rather than reporting it as a producer fault — the tool cannot see the producer's stderr, so it names
the likely cause instead of guessing a different one.

## Residual — the half this repo cannot do (escalation, not a gap in the mechanism)

Making a box's **ambient** credential non-writable is a credential re-provisioning, and it needs a
`keys:manage` / full-access credential, which a graph-scoped key does not hold (measured: `GET
/v1/team` → `403 GRAPH_SCOPED_TEAM_SURFACE`).

**Owner decision (2026-12-24, Option A):** mint a `graphs:read`-scoped key bound to the production
graph (`g_2b7e4c9d1a6f8035`), store it in Bitwarden Secrets Manager (project `Tortoise`), and
re-provision agent boxes off the ambient production write key. The issue stays open until the key is
placed.

**Measured 2026-12-25 (worker lane, `cmux`):**

- The auth machinery for a read-scoped key has landed: Wave 0 (`#17330`), Wave 1A (`#17345` —
  `read_scope_mode`/`read_graph_ids` schema, `provision_api_key_v2`, `tortoise/key_permissions.py`)
  and Wave 1B (`#17324`). Wave 2 (`#17317`) is still open — the enforcement/mint-UI half.
- **The key is not minted yet.** `GET /v1/team/keys` lists 21 keys; the newest `created_at` is
  `2026-12-23T22:35:44Z` (a revoked temp verify key). No key was created after the 2026-12-24
  decision. The ambient key is unchanged: `TORTOISE_MCP_API_KEY` resolves to the production write key
  (`tt_e7dbea6…`, key id `989c68e6a35b479b923a28542e`, `graph_id=g_2b7e4c9d1a6f8035`, `scopes=[]`).
- A lane cannot execute the placement from this box: no `BWS_ACCESS_TOKEN` (and no `~/.bws` /
  `~/.config/bws`), no dashboard session, and no `keys:manage` credential
  (`~/.tortoise/credentials.json` holds a stale `tt_s…` key that answers `401`).

### Exact remaining steps (owner)

1. Mint a `graphs:read`-scoped key bound to `g_2b7e4c9d1a6f8035` through the dashboard `#/keys`
   Read-only + Graph selector (Wave 0) or `POST /v1/team/keys` with an owner/full-access credential:
   `{"scopes":["graphs:read"],"graph_id":"g_2b7e4c9d1a6f8035","name":"ambient-read"}`.
2. Store it in Bitwarden Secrets Manager (project `Tortoise`) as `TORTOISE_MCP_API_KEY_READONLY`.
3. On each box, replace the ambient write credential without breaking the two seams below:

```bash
# ~/keys.env  ->  export TORTOISE_MCP_API_KEY="<the read-scoped key>"
#                 (do NOT also export TORTOISE_API_KEY — it shadows the capture seam's file)
# ~/.pi/agent/tortoise-config.json (mode 0600)  ->  {"apiKey": "<the tenant write key>",
#                                                     "apiUrl": "https://api.premiselabs.co"}
# ~/.tortoise/credentials.json  ->  tortoise init --api-key <the read-scoped key>
```

**Two measured caveats for step 3** (so the re-provisioning does not silently break capture or the
CLI):

- **Capture write credential.** The capture seam's `resolveConfig`
  (`tortoise/pi-hooks/tortoise-capture.ts`) resolves `apiKey` from env `TORTOISE_API_KEY` first, then
  from `~/.pi/agent/tortoise-config.json` (`apiKey`). Once the ambient key is read-only, a capture
  POST (`graphs:write`) gets `403 INSUFFICIENT_SCOPE` unless a write credential reaches that file
  **and env `TORTOISE_API_KEY` is not exported** — an exported read-only `TORTOISE_API_KEY` shadows
  the file and the capture 403s. Put the tenant's write key only in that file (0600) and nowhere
  inherited. (Capture is inactive on a box with neither `TORTOISE_CAPTURE` nor the config file
  today.)
- **CLI alias and store install.** `tortoise/__main__.py::_resolve_config_path` reads only
  `TORTOISE_API_KEY`, while `tortoise/mcp_client.py::_ENV_KEY_NAMES` reads `TORTOISE_API_KEY` then
  the `TORTOISE_MCP_API_KEY` alias. With `TORTOISE_API_KEY` unset (required by the capture caveat),
  the CLI falls through to `./.tortoise` then `~/.tortoise/credentials.json`. `tortoise init
  --api-key` is the supported event that writes that store, and it now accepts a graph-scoped key:
  its `/v1/team` probe gets `403 GRAPH_SCOPED_TEAM_SURFACE`, which is the server refusing team-level
  info for a valid graph-bound key by design (`#2114` C5), not a key rejection. Naming the credential
  separately from `TORTOISE_API_KEY` is the per-surface policy choice recorded in `#3615`, not a
  defect.

Until the placement lands, a box still holds the tenant's write credential ambiently, and the
destination above is what makes not-using-it the easier path. `#15138` owns the tenancy topology this
interlocks with (which graph the fleet's own writes belong to).

## What this is not

- **Not a gate.** No flag guards the write path; the refusal is a credential scope that already
  existed, and `scratch_tenant.py`'s one check decides only whether the tool may *call* a target
  disposable — it is not on any write path.
- **Not test bloat.** One test per behaviour, at the coarsest grain: `run` refuses a non-disposable
  store; `run` puts the disposable credential and endpoint in force (for a child that `cd`s); `init`
  agrees with `run` about what is disposable (a ✔ from `init` cannot bless a store `run` refuses);
  `status` never renders key material; `down` removes only a store this tool planted, refuses one it
  did not, and refuses rather than tracebacking or reporting a live store as "no credential";
  **neither writer destroys a store it did not plant BY DEFAULT** (`down` refuses one it did not
  mint — `down --force` is the deliberate override; `init` refuses one without the marker even under
  `--force` — and a present store is never reported as absent by ANY verb: `status`, `run`, `init`
  and `down` all separate "missing" from "there but unreadable" and from "there but no `api_key`");
  the cwd gap
  is named (`./.tortoise` resolves against the caller's directory, so a store at the checkout root is
  invisible from a subdirectory); the plant is private
  and never modifies an existing store in place; the one failure that may discard a minted tenant's
  token is the deliberate refusal (a data-loss invariant — a stranded, interrupted or non-zero-exit
  mint that wrote key material keeps the only copy of its recovery token, including the producer's own
  pre-rename `credentials.json.tmp-*`; a same-team refusal does not leave a production credential in
  `/tmp`); and a tool-only diff selects this suite (`tools/` is dropped by `ci_selection`, so the
  registration alone does not run it). The scope half is pinned by `test_tenancy_spine.py`, not
  re-proved. Not pinned, deliberately: the `#1708` umask *window* is invisible to a post-state
  assertion — observing it means naming the call that closes it, which is a test of the implementation
  rather than of the product. Its DATA-LOSS half is pinned, because the observable consequence
  separates the shapes: a plant that cannot create its replacement must fail and leave the existing
  store byte-identical, which an in-place truncating write does not.
- **No MCP/SDK surface change.** No tool was added to `TOOL_REGISTRY`; no public `TortoiseSDK` method
  was added. `tools/` is lane machinery, the same shelf `tools/test_lane.py` lives on.
- **No record data deleted.** `down` removes **only a credential this tool planted** (the
  `minted_by` marker) and nothing else — `./.tortoise` is also where `tortoise init --api-key` writes
  the operator's own key, which has no recovery token, so `down` refuses that store unless given
  `--force`. There is no
  org-delete: `DELETE /v1/organizations/{org_id}` depends on a signed-in SESSION
  (`get_current_user`), so a `tt_` bearer gets `401 Invalid session token` — an unreachable
  destructive verb would be worse than none.
- **Every backend write destination, not only the hosted one.** `run` removes the hosted credential/URL
  seams AND the graph, record, control-plane and off-box object-store destinations that name a place
  to write:
  `TORTOISE_DB_URI`, `TORTOISE_DB_PATH`, `TORTOISE_RECORD_SCRATCH_DSN`, `TORTOISE_RECORD_DSN`,
  `TORTOISE_RECORD_BACKUP_DSN`, `TORTOISE_AUDIT_DSN`, `SUPABASE_URL`, both service-key spellings and
  the `R2_*` / `R2_MIRROR_*` object-store targets, plus the legacy `FALKORDB_HOST` / `FALKORDB_PORT` /
  `FALKORDB_PASSWORD` trio (`tortoise/__main__.py` honours it as a `docker://` graph target when
  `TORTOISE_DB_URI` is unset — and `run` removes that URI, so leaving the trio behind would hand the
  child a real graph by the fallback path) (`tools/scratch_tenant.py`, `AMBIENT_GRAPH_NAMES` +
  `AMBIENT_CONTROL_NAMES` + `AMBIENT_STORE_NAMES`; the primary record DSNs, the service-key and the
  mirror names are IMPORTED from the product constants (`RECORD_DSN_ENV`,
  `RECORD_BACKUP_DSN_ENV`, `_SERVICE_KEY_ENV`, `_MIRROR_REQUIRED`) so a rename cannot leave a stale
  copy here; `TORTOISE_RECORD_SCRATCH_DSN` and `TORTOISE_AUDIT_DSN` have no product constant — one is
  typed in `tortoise/__main__.py` and the other in `tortoise/audit_events.py`, neither exported — so
  they are typed here and held to the product by the floor in `tests/test_scratch_tenant.py`. The
  primary `R2_*` set is COPIED — `tortoise/selfhost.py` is the server module, so importing it boots
  the app and `tortoise/auth` runs at import — and is held to the product by a source-level drift
  test). The credential is not the only
  door to a real backend: a child that constructs a `TortoiseSDK()` directly would otherwise write
  whatever graph the ambient DSN named; an inherited Supabase service-role key mints and revokes API
  keys on the production org; and an inherited `R2_*` credential opens a bucket in which
  `prune_record_backups` DELETES whole backup artifacts (`tortoise/record_backup.py`), reached with no
  stated choice through `R2Storage()` (`tortoise/alert_channel.py`). `SUPABASE_ANON_KEY` is
  deliberately NOT scrubbed: it is the public half every browser holds, so it closes nothing and would
  break a child that legitimately loads the public config. A lane that genuinely wants the local graph
  **states it**: `run -- env TORTOISE_DB_URI=… <cmd>`. That makes the destination a stated choice
  rather than an inheritance — which is the whole rule, applied to the other doors.

  ⚠️ This paragraph used to say the opposite (*"`TORTOISE_DB_URI` and friends are NOT touched"*). It
  was TRUE when written and became FALSE when the review of this change closed that gap, so it is
  restated rather than left to mislead the next lane into skipping the explicit form and landing its
  probe in the embedded `TORTOISE_DB_PATH` fallback while believing it hit the docker graph.

  ⚠️ **BACKENDS, not every directory — the file arms are a stated residual.** The audit seam's
  `TORTOISE_AUDIT_FALLBACK_DIR` (`tortoise/audit_events.py`) is NOT scrubbed: with the DSN gone, a
  `run` child writes its JSONL fallback into the box's ambient audit directory. Scrubbing it would
  not close the `~/.tortoise` default a child writes under either, so it is named here rather than
  half-closed — and the box's own path names (`TORTOISE_EVENT_LOG_BASE_DIR`,
  `TORTOISE_INGEST_BASE_DIR`, `TORTOISE_IMPORT_RECEIPT_DIR`, `TORTOISE_INDEX_LOCK_DIR`,
  `TORTOISE_PACKS_DIR`) are filesystem locations rather than a production backend, which is the
  class this bullet is about.
