# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### The close-reading probe now counts its OWN event's `about*` edges (#15717)

`decision_readings._about_linked` asks the graph whether a stored reading really
carries its `about*` edge to the option it measures — the probe that exists
because *"a reply that INFERRED the link from 'the reading exists' would report a
record it never had"*. Its anchor predicate (`e.id = $r OR e.eventId = $r`) sat in
one clause and the expansion re-bound `e` in the next, the #6976 shape: on the
canonical 6.0.1 instance that drops the predicate, so the count could include
**another event's** `about*` edges — the same silence the probe removes, one door
over. A load-bearing `WITH e` now separates them; the static rail
(`tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate`) is
what measures it, because the unit lane's 4.20.4 engine binds the shape and no
behavioural test there can see the defect.

Two further reds from the same commit are internal-only and change no behaviour:
the module docstring spelled a literal `-[:about*` edge type, which the drift
guard in `tests/test_security.py` inventories as a TYPE named `about` — one no
writer mints and `validate_rel_type` rejects — so the prose now names the
`about*` predicate FAMILY instead; and `evals/mcp-surface/cases.py`'s
`tortoise_list_knowledge` line pinned ordinal `0` in a `points DESC`-ordered
collection whose ties are unordered, so it now selects the seeded source by
identity (`?url=@source@.sourceKind`) — an ordinal-free form the eval's `_lookup`
gained for the purpose (it refuses an absent row AND an ambiguous one).

### The commit payload's three uncapped collections are now bounded (#4051)

`POST /v1/sessions/commit` bounds its payload per type — points, entities,
operators, supersessions — but three collections had **no count cap at all**:
`events[]`, `sources[]` and `provenance_refs[]`. These are what make one
request's stored growth unbounded, and the write path
(`_execute_commit_writes`) consumes them an entry at a time: `events[]` → one
`:Event` node plus its `produces` edge (and one `MERGE` per `about_entities`
name) per entry; `sources[]` → one `:Source` per entry; `provenance_refs[]` →
one session `:Source` regardless of count, but its stored `provenance_spans`
property is **every** ref's `spans` concatenated and its basenames fill the
`session_ref_urls` extraction map. With no count cap, the only remaining bound
was the 8 MiB request body — at the 1000-char event-content cap that is ~8k
`:Event` nodes from a single legal request, at 300 requests/min/key. That is
the per-request multiplier on the unbounded growth #4051 files.

- `MAX_EVENTS` / `MAX_SOURCES` / `MAX_PROVENANCE_REFS = 500` (`quota.py`),
enforced as Layer-1 → 422 with a per-field reason exactly like
`MAX_ENTITIES` / `MAX_OPERATORS`, so an over-cap payload is refused BEFORE any
write (no half-written session).
- **A request-SHAPE bound, not a retention bound.** What a tenant may keep is
unchanged: sessions stay unlimited (#4010) and there is still no eviction
window (#3853). These caps bound ONE request's node minting; they do **not**
close #4051 — the total-growth bound on the two session lanes is a separate,
owner-facing question (the issue's §4).
- No MCP tool or SDK method is added, removed or renamed.
- **Recorded residual:** `MAX_PROVENANCE_REFS` bounds the NUMBER of refs, not
  the SIZE each carries — `ProvenanceRef.spans` has no item cap, so
  `provenance_spans` is still bounded only by the 8 MiB body. Capping `spans`
  would reject a legitimately long document's span list; that is one node's
  property size, not the node-minting multiplier the `events`/`sources` caps
  close.
- **Two further per-entry growths are deliberately not bounded here**, because
  neither adds a graph node and both are pre-existing on surfaces of their own:
  `Point.slots` nested lists grow the **event journal** (one
  `EntityBindingRefused`/`EntityLinked` record per slot entry), and the `spans`
  list above grows one node's property. (`CommitEvent.slots` is validated but
  never written — the write phase consumes `Point.slots` only.) Recorded so the
  next reader does not mistake this cap set for "the commit payload is fully
  bounded".

### `ingest()` and the SDK agree on which endpoints a connection may carry (#7925)

`create_direct_edge('IMPL', <Subject>, <Object>)` wrote the edge while
`ingest()` refused the same connection with
`BundleValidationError: ... must be a plain Point — got a Subject endpoint`.
Earlier, #7902 had widened both write primitives (`create_operator`,
`create_direct_edge`) to the four epistemic labels, but ingest carried its own
hand-rolled endpoint gate and the DIRECT route still demanded plain
`:Point`s. Both validation phases now read ONE declaration — the four
epistemic labels, addressed by the node's `id` — which is exactly what the
primitives accept.

- **What still refuses:** a `:Source` (a document IS a `:Source`), an
  operator-shaped Point, and an endpoint that resolves by something other than
  its node `id` (an Event known only by `eventId`) — the last because both
  primitives key on `id`, so accepting it would pass validation and then crash
  mid-write.
- **The structure does not change.** The endpoint-KIND gate (#8499) still
  reifies any pair with a plain `:Point` endpoint, so a Point-bearing plain
  IMPL becomes an operator (with its `point_mediated_route` warning) and the
  non-Point pairs — Object↔Object, Subject/Object, Event↔Object — keep the
  operator-less direct edge. That is the Object↔Object carve-out the #8499
  comment recorded as unreachable through `ingest`; it is reachable now.
- **The terminal guard followed the widening.** A bundle-local
  `type:"subject"`/`"object"` ref is merged BY NAME, so it can land on an
  existing terminal node — or mint one from a declared terminal `status`.
  `create_direct_edge` refuses a terminal endpoint, so both shapes would have
  become a raise after earlier bundle items had already committed. Phase 1 now
  rejects them, with zero mutation. The guard resolves the declared value the
  way the WRITER does — a nested `props={"status": …}`/`props={"outdated": …}`
  spelling counts, not just the top-level key — and covers an append-only
  `type:"event"` item too, whose `status`/`outdated` would otherwise be stored
  verbatim and refused only mid-write. It resolves the node the WRITER actually
  reaches: on a SHARED name (#8864) the fold keys on the canonical id, which
  still MATCHES the carrier holding it — so that node's axes decide and a
  declared status is dropped, and only an item that mints inherits its own
  declaration.

### A url-keyed `:Source` is a visible neighbour, identified by its url (#8538)

`tortoise_entity_profile` and `tortoise_traverse` dropped every url-keyed
`:Source` from their results: the hop's dedupe filter compared `m.id`, which is
NULL on such a node, and Cypher's `WHERE` reads NULL as false — so the engine
removed the row. The node existed, the edge existed, and `get_entity(url)`
resolved it; only navigation could not see it.

- **Same graph, one more neighbour.** The filter now compares the node's
  canonical identity (`coalesce(m.id, m.url, m.eventId)`), and a hop *through* a
  url-keyed `:Source` binds its `url` rather than the `id` it does not have — so
  the nodes beyond it are reachable too.
- **A url-keyed `:Source` reports `id = url`.** That is the identity the read
  path resolves it by, and it replaces the internal FalkorDB numeric handle the
  BFS had been synthesising as `id` (the leak class #44 closed). A root and its
  neighbours now carry the same shape, and the surfaced `id` is addressable
  through `get_entity`.

### A completed connector OAuth now leaves the connector row it promised (#4685)

`POST /v1/connectors/{source_type}/auth` returned an authorize URL whose
completion created **no** `connectors` row: the GitHub callback it shares with
onboarding read only `org_id`/`org`/`created_at` from its CSRF state and stored
the token on the org, so `GET /v1/connectors` stayed empty after a flow that
had already claimed otherwise.

- **One connector per org + source; a repeat rotates it.** The completed
  connector flow creates the row (`source_type: "github"`, credential in the
  `{access_token, token_type}` object the `connectors` column declares,
  encrypted) when the org has none, and otherwise rotates that row's
  `credential_enc` **in place** — `idx_connectors_org_source` is UNIQUE on
  `(org_id, source_type)`, so a per-attempt connector is not representable. The
  row's `config` (the repo scope) survives a rotation.
- **Onboarding is unchanged.** `POST /v1/onboarding/github/connect` keeps its
  contract — token on the org plus the first index — and writes no connector
  row. The row is the *connector* flow's promise; the two entry points differ
  only by the CSRF state they mint.
- **Self-host is unchanged.** There is no connector store there (every
  `/v1/connectors` sibling answers 501), so the completion writes no row.

### `init --json` `auth_header` is a template, not a ready-to-use value (#5109)

`tortoise init --json` reports `mcp.auth_header`. It used to be a ready-to-send
header value (`"Bearer " + <live key>`), so the credential sat in every captured
copy of that payload. It is now the template `"Bearer ${TORTOISE_API_KEY}"`, so
this payload no longer carries the key.

- **This changes a machine-readable contract.** A consumer that assigns the
  field straight into a request header now sends the literal
  `Bearer ${TORTOISE_API_KEY}` and gets a 401. Resolve the key yourself from
  the file the command reports at the top-level `config_path` before building
  the header — `mcp.configs` carries only env-expansion templates and config
  file names, no key material. Reverting is not an option — the leak is the
  reason the field changed.

### Reaper pass-2 discovery is scoped and in-process (#4068)

`discover()`'s stale-socket pass used to shell out to
`find $TMPDIR -maxdepth 2 ( -name redis.socket -o -name redis.pid )` — on a
churned dev-box tempdir that is ~230k stats and 10–25 s of metadata I/O per
census, and it exceeded its own `SOCKET_WALK_TIMEOUT` and then returned `[]`
with no completeness signal (it did log a warning, but a caller read the
empty list as "nothing to clean"). It is now a depth-1 `os.scandir` scoped to
the ephemeral namespace, with a monotonic deadline.

- **Scoped, and lossless for actionable records.** For a depth-1 entry
  `_is_ephemeral_dir(dir, tmpdir)` is exactly
  `basename.startswith(EPHEMERAL_PREFIXES)` — the predicate every **removal**
  path (kill-path cleanup, stale-dir Guard 1, quarantine) already requires —
  so narrowing discovery loses no removable record. Kills are covered by the
  pass-1 lemma (a live server is enumerated by pgrep/cmdline regardless of
  its dir name). Measured 10.6 s → 0.44 s (~24×) on the reported box.
- **No `find` subprocess; a partial scan is never silent.** `_iter_candidate_dirs`
  tests `entry.name` before any stat, skips symlinked entries (parity with
  `find` without `-L`), and on budget expiry/`OSError` logs a `WARNING` and
  returns the PARTIAL set. The old code logged a warning too, but returned `[]`
  with **no completeness signal**, so a caller read a timed-out walk as
  "nothing to clean"; now `discover()`/`_run_sweep()` return a `_ScanAwareList`
  (a `list` subclass) whose `.complete` flag — read fail-closed — prints as
  `SCAN TRUNCATED` in the sweep summary.
- **`--full-scan` is operator-only.** It restores the pre-#4068 **un-scoped**
  enumeration (`TORTOISE_REAPER_FULL_SCAN` env; `[1,true,yes,on]`). It can reach
  nothing an earlier release could not, and it cannot widen an `rmtree`
  (containment is re-derived at every removal). Scoped discovery is lossless for
  **removals** (every removal path requires `_is_ephemeral_dir`) and for
  **kills** via the pass-1 lemma (a live server is enumerated by pgrep/cmdline
  regardless of its dir name). The scheduled launchd/cron sweep stays scoped.
  `tools/embedded_orphans.py --deep` requests the broad scan and reports
  `census_truncated`.
- **`_sweep_quarantine_dirs`** uses the same primitive (its removal path
  stays ephemeral-scoped), removing the second `find` and its timeout.

### Tenancy rename — the tenant is an organization, not a "team" (#3543)

The tenant identifier is now `org` across the surfaces this slice owns. Renamed
**in place; no data migration** — there are no customers before 2026-09-17.

- **Vocabulary** (pinned across the sibling slices): `teams` → `organizations`,
  `team_memberships` → `org_memberships`, `team_id` → `org_id`, `team_name` →
  `org_name`; RPC parameters `p_team_id`/`p_team_name` → `p_org_id`/`p_org_name`;
  the tenant GUC `app.current_team_id` → `app.current_org_id`; the graph
  namespace `team_<id>` → `org_<id>`.
- **`supabase/functions/tenant-provision/index.ts`**: calls `provision_team`
  with `p_org_id`/`p_org_name` and a `org_<org_id>` graph name, and sends
  `org_id`/`org_name` on its 201 body and on the `/internal/starter-seed` +
  `/internal/onboarding-email` request bodies. RPC **function names are
  unchanged** (`provision_team`, `provision_team_with_token`,
  `recover_team_key`, `revoke_signup_token`) — that is the wire contract.
- **`supabase/tests/**`**: every assertion suite now speaks the org vocabulary.
- **`supabase/tests/pglite/validate.mjs`**: the migration list is now
  **enumerated from `supabase/migrations/`** rather than hand-pinned. The pinned
  array had drifted to 31 of the 38 migrations on disk, silently leaving
  `20260817000001`, `20260829000001`, `20260830000001`, `20260907000001` and the
  three `2026090900000*` migrations unapplied — and any migration added later
  would have been uncovered again. Enumerating the directory makes full
  coverage structural.
- **`apps/graph-viz/server/main.py`**: the legacy `/api/provision` endpoint now
  takes `org_name` and returns `org_id`/`org_name`, calling `sdk.org_create`.
- **`entrypoint.sh`**: the GitHub-docs staging-path note uses `{org_id}`.
- Deliberately unchanged: `api_keys.scopes` values (`team:manage`) and the
  `chk_minted_key_no_escalation` CHECK (renaming those needs a row UPDATE — the
  forbidden data migration); the website pricing tier **"Team"**
  (`Free/Solo/Pro/Team`); and Linear/GitHub team references
  (`config/connector_manifest.yaml` `linear.team_id` is a Linear team).

### Reaper discover/reap production semantics (#1383)

The embedded reaper's discover/reap contract is now honest: every
`'candidate'` record is reapable, and live-but-unprobeable orphans are no
longer stranded by a single load-induced probe timeout.

- **Classification honesty**: a dead authoritative pid (zombie-aware
  `_pid_alive` — `/proc` Z-state discriminator, #1365 precedent) classifies
  `stale_socket` — never the phantom `'candidate'` reap()'s liveness-first
  gate could not act on. Pass-1 live servers carry their pgrep pid as
  `known_pid` so a stale registry pidfile can never misclassify a LIVE
  server as `stale_socket`; probe-failed client counts record `None`
  (unknown), never a misleading `0`.
- **`reap()` two-verb action engine**: `stale_socket` records are removed
  via a 9-guard guarded rmtree (`_remove_stale_socket_dir`): quarantine
  re-entry skip, ephemeral-tempdir containment, pidfile re-read, short
  ECONNREFUSED-only socket re-probe, mtime age x2, atomic rename-aside,
  post-rename re-probe (short-symlink probing keeps deep dirs under the
  macOS AF_UNIX 104-byte sun_path limit), moved-pidfile check, then rmtree
  of the renamed path only. Stale removals never consume the kill
  `batch_size` and are capped by `STALE_SWEEP_BUDGET`; they run in every
  mode including `--only-safe` (the guards are the safety).
- **Bounded probe retry**: `_raw_resp_client_list` retries once on a
  read/connect-phase `socket.timeout` (2×0.5s) before the fail-closed
  `None`; refused/missing are reliable verdicts and never retry — a loaded
  server filling its backlog no longer strands on a single timeout.
- **Quarantine convergence**: discover() pass 2 skips `*.reaper-stale-*`
  dirs (reaper-owned — a guard-7-preserved LIVE server in a moved dir must
  never classify `candidate`); `_sweep_quarantine_dirs` re-probes and
  removes dead quarantine leftovers, and `_run_sweep` emits
  `stale_quarantine` acted records.
- **`--json` output**: now carries `dbdir`, `removed_dir`, `quarantine_dir`
  keys; may emit `"classification": "stale_socket"` (dead/None pid; `dbdir`
  stays the original path, `removed_dir` the renamed/quarantined path) and
  `"stale_quarantine"` entries.
- Regression guards: #1005/#1115 `only_safe` kill behavior for LIVE
  candidates unchanged; #1379 discovery fixes (`ps -ww`, 3 argv forms)
  untouched.

### Added — battery harness core (#1406)

The Agent-Reasoning Eval Battery harness core (epic #1402): a `battery/` package extending `tools/longmem_eval` runner patterns — episode runner (trajectory logging, seed pinning, model-call outcome tracking, batch scenario setup), CLI (`run|parity|calibrate|validate-judge|report` + exit codes 0/1/2/3/4/5), and `battery/config/` YAML loaders (corpus/thresholds/arms/budget with [cal] table lock + gold sha256 verification).

- **`battery run`** (mock arms, no API keys): per-scenario `run_artifact.json` (run_id = seed+arm+scenario, model-call outcome enum {ok, rate_limited, timeout, fallback_cached, failed}, ep_outcome) + `summary.json`; budget guard (exit 1); empty corpus refuses with exit 5 (E2E-1.4); all-failed → exit 4 after artifacts.
- **`--batch-setup`** (N+1 fix): batched scenario graph writes at ≤2 DB round-trips per scenario (2·N total) at the query boundary, with batch==naive graph-state equivalence and idempotent MERGE setup.
- **Determinism (E2E-7.1)**: same seed + temp 0 + PYTHONHASHSEED-pinned subprocess runs → |Δ| ≤ 1e-6 across metric values; per-attempt `TORTOISE_DB_PATH` isolation.
- **Contracts for child issues**: `ArmAdapter` protocol + `ArmUnavailable`, `Scorer` seam (`ScorerResult{metrics, ep_outcome}`), contract exceptions (`JudgeGateBlocked`→2, `InconclusiveRun`→3, `IsolationBreach`→4, `EmptyCorpus`→5), run_artifact/summary schemas v1.0, sealed-gold boundary at the corpus loader.

### Added — selfhost→hosted export→import migration path (#1230)

A first-class migration path: `tortoise export` produces a versioned, encrypted artifact (`tortoise-export-v1`, AES-256-GCM, encrypt-by-default) from any selfhost graph (Docker FalkorDB or embedded FalkorDBLite), and the hosted `POST /v1/teams/{team_id}/import` endpoint ingests it into a team graph — preserving **Point IDs and edge topology** (belief scores are derived; EP recomputes server-side). Import is owner-scoped with streaming size/rate caps, a fail-closed validation chain (format → blob sha256 → key fingerprint → decrypt → payload sha256 → counts), temp-graph verify-before-atomic-swap, quarantine on failure (live graph never touched), and a `last_import_sha256` idempotency ledger (re-import → 200 `already:true`).

- **`tortoise export`** (CLI): envelope + encrypt-by-default; `TORTOISE_BACKUP_KEY` or an ephemeral key printed once on the stdout JSON line (`key_b64`); `--no-encrypt` warns loudly; one-line JSON stdout contract.
- **`POST /v1/teams/{team_id}/import`** (hosted): owner-scoped session auth (mirrors the export surface), raw-artifact (`X-Tortoise-Import-Key` header) or JSON-body wire forms, graph-name import-mode override (selfhost graph name never matched server-side).
- **E2E parity**: `test_parity_export_import` in the E2E-12-D suite beats the replay baseline (content-presence) with structure parity — node/edge counts, every source Point ID, and operator edge topology match the source after the round-trip.
- **Docs**: both quickstarts' migration sections now lead with the automated export→import path; manual replay stays the documented fallback.

### Added — thin client package (#526)

The physical client/server split: `pip install` no longer embeds the engine.

- **`tortoise-client` (new distribution, Apache-2.0):** thin MCP network driver built from the same repo via the Prefect `prefect-client` pattern (`client/` build directory — `client/build_client.sh` stages the client subset of `tortoise/`; `client/verify_client.sh` runs the acceptance gate). Ships only `tortoise/mcp_client.py` (driver) + `tortoise/mcp_bridge.py` (stdio ↔ Streamable-HTTP bridge) + `tortoise/config.py` + `tortoise/exceptions.py` (shared config/types) + `tortoise/status_vocabulary.py` (the recorded status vocabulary) + a `tortoise_client` re-export shim with a minimal `tortoise-client` CLI (`status` / `list-tools` / `call`).
- **Dependency split:** client pulls only `fastmcp-slim[client]` + `httpx` (neither is pinned in prose here — each is declared in the dist's `pyproject.toml`) — no falkordb / falkordblite / numpy / scipy / fastapi (enforced by CI gate).
- **No breakage:** `tortoise-graph` (BSL-1.1) is byte-identical in behavior — it still ships the full `tortoise.*` tree, daemon, and MCP server; `tortoise.mcp_client` remains importable from the server package.
- **Version coupling:** both dists release in lockstep with the same version; a client of minor `X.Y` targets a server of minor `X.Y` (documented in docs/client-server-split.md).
- **CI:** per-PR `client-build` job (build + acceptance gate) and tagged-release `build-client`/`publish-client` jobs in publish-pypi.yml (Trusted Publishing against a new `pypi-client` environment).

### Self-hosted trust (#942)

The durable multi-writer path is now the documented default; embedded
FalkorDBLite is honestly bounded to single-writer eval.

- **Docs flip**: README quickstart, docs/quickstart-selfhosted.md,
  website/self-hosted.html, and infra-runbook §4.5 lead with
  `docker compose up -d` (daemon + FalkorDB sidecar: AOF, named volume,
  healthcheck, loopback-published sidecar port). Embedded is labeled
  single-agent eval only everywhere; the self-hosted.html comparison table
  is now a decision table; `.env.example`/canonical host URI unified on
  `docker://:falkordb@localhost:6379/tortoise`.
- **CI proof**: new pre-merge job `test-concurrency-falkor` runs the TRUE
  cross-worker concurrency tests against a real `falkordb/falkordb-server`
  service container (`test_seq_is_monotonic_under_concurrency_live_falkor`
  — 8 workers, one shared graph, contiguous global seqs; and
  `test_concurrent_writers_live_falkor_no_lost_writes` — 5 processes, no
  lost writes). Both skip visibly when `TORTOISE_DB_URI` is unset; the job
  fails if they skip (anti-vacuity guard) and enforces the docs flip with a
  consistency grep.
- **Honest guard**: embedded mode now emits a loud SINGLE-WRITER / EVAL-ONLY
  banner at every runtime entrypoint — `serve --http` (any auth mode), the
  daemon, the stdio MCP entrypoint (`tortoise serve` /
  `python -m tortoise.mcp_server`), `tortoise key create` (the team-mode
  minting moment), and `tortoise init`. `--auth tenant` on embedded is
  marked single-agent eval only (decision: WARN, not refuse — documented in
  #942).

### Added — service model (#338)

Tortoise is repositioned from a pip library to a **service** (MongoDB-style):
run it, connect your tools over MCP.

- **Self-host daemon** (`tortoise.selfhost`): thin single-tenant service —
  MCP Streamable HTTP at `/mcp` + `/health` + `/health/ready`; `auth_mode`
  param on `create_http_app` (`tenant` default = hosted byte-identical;
  `static` = API key; `none` = localhost-bound eval); `tortoise-serve http`
  CLI.
- **MCP client** (`tortoise.mcp_client`): thin driver over fastmcp's built-in
  client — zero new deps; graceful degradation (daemon down → skip).
- **Connectors**: twenty bridge converted SDK→MCP (`integrations/` now has
  zero engine imports).
- **Docker**: `Dockerfile.selfhost` + GHCR publish workflow +
  `docker-compose.yml` (daemon + FalkorDB sidecar, AOF on) — durable
  self-host reference.
- **License**: Business Source License 1.1 — free self-hosted production use
  under $5M annual revenue; MPL 2.0 conversion after 4 years; hosted =
  commercial with free tier. See `docs/license-notes.md` (clause → precedent).
- **`.mcp.json`**: tortoise entry points at the hosted endpoint
  (`https://api.premiselabs.co/mcp/`) with an env-indirect
  `Bearer ${TORTOISE_API_KEY}` (#3601); a self-hoster points the entry's `url`
  at their own daemon (`http://localhost:8000/mcp`).

### Fixed — EP NAND under-propagation (#855)

Restored genuine cascade propagation through IMPL chains. Two root causes:

- **NAND base weight**: plain NAND carried the generic weight 1.0 vs
  `phi_nand`'s documented w=8.0 default → 8× weaker contradiction potential.
  Now `NAND_BASE_WEIGHT = 8.0` (mitigated NAND 8×2=16 → clamped 10.0).
- **`phi_impl` coupling**: product coupling `exp(w·ca·cb)` was insensitive to
  source strength — a contradicted source's weakness didn't reach its
  dependents. Changed to **difference (level-matching) coupling**
  `exp(-w·(ca-cb)²)`: the target tracks the source's level, so damage
  cascades downstream (C1 drop 0.001 → 0.022; B feedback 0.000 → 0.006).

**Also ships:** NAND factor messages no longer receive the evidence-scaled
proportional boost (would crush weak claims at w=8); EP default convergence
tolerance tightened 1e-3 → 1e-4 (more iterations per run).

**Behavior note:** difference coupling adds a small (~0.008) downward drag on
strong sources supporting weak targets (deliberate level-matching semantics,
per the canonical SVBP reference). The #86 bidirectional-IMPL NAND-style
back-message hack was removed — its role is now handled by the coupling.

### Fixed — redislite embedded process leak (issue #176)

The embedded (redislite) mode leaked one `redis-server` OS process per
connection path — 650+ orphans (~1.7 GB RSS) accumulated on dev machines.
Root cause: redislite spawns a dedicated server per non-reusable path, and
orphaned them when parents were SIGKILL'd. Fixed via three layers:

**Reaper (`tortoise.embedded_reaper`)**

- New `python -m tortoise.embedded_reaper` CLI:
  - `--no-dry-run` (default is **dry-run** — reports, kills nothing)
  - `--batch-size N` (limit kills per run)
  - `--json` (machine-readable output)
  - `--timeout N` (default 120s; env `TORTOISE_REAPER_TIMEOUT`)
  - Singleton lock (`~/.tortoise/.reaper.lock`) prevents cron/manual overlap
  - `TORTOISE_REAPER_MIN_UPTIME` env (default 30s) boot-cooldown
- Kills ONLY no-path tempdir orphans; path-based servers (stable singleton,
  CWD leaks) are NEVER touched (dual-signal classification via
  `redis.config` `dbfilename` + `dir`)
- Cron/launchd 5-min periodic install: `docs/infra/embedded-reaper-cron.md`

**Stable-path unification (`tortoise.config`)**

- New `TORTOISE_DB_PATH` env var — the single canonical embedded DB path
  (default `~/.tortoise/tortoise.db`); `resolve_db_path()` resolves with
  explicit precedence (`docker://` URI > `TORTOISE_DB_PATH` > non-docker URI
  as file > default). SDK + mcp_server wired; consumers (session_continuity,
  migrate_kinds, github_docs, tortoise_client) no longer dead-end on
  `Set TORTOISE_DB_URI` when only `TORTOISE_DB_PATH` is set.
- `FalkorProjection()` no-arg now resolves the canonical path (graph-scripts
  migrated to it)

**Relative-path rejection (breaking)**

- `FalkorProjection('tortoise.db')` now raises `ValueError` with 3 remedies.
  Relative paths are NEVER permitted — they silently created per-directory
  servers (Category-3 leak). Use `allow_nonstandard_path=True` (or env
  `TORTOISE_ALLOW_NONSTANDARD_PATH=1`) for **absolute** non-canonical paths
  only (restore/migration tools).
- `tortoise.FalkorDB` import guard: raises `RuntimeError` for relative paths
  (best-effort; pre-commit hook is the enforcement — see below)

**Lifecycle hardening**

- `FalkorProjection` now: context manager (`with ... as p:`), idempotent
  `close()`, `weakref.finalize` (GC cleanup), `atexit` (normal process exit
  never orphans). No per-instance signal handlers.
- `test_ingest.py` close-monkeypatch removed (hang fixed by lifecycle work)
- Known limitation: redislite's `close()` is inherently slow (~4s); setsid
  isolation infeasible (no preexec hook in redislite's subprocess spawn)

**Migration CLI**

- New `python -m tortoise migrate-db [--force]`: data-safe migration of
  legacy `~/.tortoise/embedded.db` → canonical `tortoise.db`. Backup-first
  (abort on backup failure), advisory lock, 3-way conflict discriminator,
  marker written only after verified rebuild, JSONL rebuild (never binary
  copy; RDB snapshot fallback only when no event log exists).
- `--force` bypasses the marker / overwrites a conflicting `tortoise.db`

**Regression gates**

- New `tools/redis-guard.py` pre-commit/CI hook blocks reintroduction of:
  relative-path `FalkorProjection` calls, direct
  `redislite.falkordb_client` imports, `redislite.Redis` bypass, and
  `Path("tortoise.db")` defaults. `# noqa: redis-guard` for documented
  intentional bypasses (smoke_test). CI job + branch protection require it.
- `.gitignore` now ignores `*.db`

### Known limitation

- **Concurrent multi-process WRITERS on one embedded redislite file lose
  data** (startup race — verified empirically). The safe embedded pattern is
  single-writer/multi-reader; route concurrent multi-process writes to
  Docker FalkorDB (`TORTOISE_DB_URI=docker://...`).

## [0.2.1] - 2026-11-24

### Fixed — `tortoise init` works on a clean machine again

0.2.1 fixes `tortoise init` failing on a clean machine
(`No such file or directory … .tortoise`), which made the documented first
command unusable in 0.2.0.

On a machine that had never run Tortoise, this sequence failed:

```console
$ pip install tortoise-graph
$ tortoise init
FATAL CONFIG FILE ERROR ... 'dir ~/.tortoise' No such file or directory
```

The config directory was read before anything created it, so on a fresh
machine there was nothing to read and the command exited 1. The fix in
`tortoise/__init__.py` (#2204) expands the path and creates the data directory
**before** redislite reads its config, so `~/.tortoise` exists by the time it
is read. That fix is present in this tree; 0.2.1 is the release that ships it.

- **Both distributions move together.** `tortoise-graph` and the thin
  `tortoise-client` driver are both `0.2.1`, and the `__version__` attributes
  (`tortoise.__version__`, `tortoise_client.__version__`) match the packaging
  metadata — a wheel whose `__version__` disagrees with its metadata is a
  support problem, so the two are bumped in lockstep.
- **No API change from this PR.** The packaging changes here are the version
  numbers only: no dependency version moves, and the only code edited is the
  three `__version__` constants. Nothing is renamed or removed *by the bump
  itself*.
- **This is the first release since 0.2.0 (2026-08-08), so read the
  `[Unreleased]` section above before upgrading.** All of it ships in this
  wheel, and two entries change behaviour a self-hoster will notice: the
  tenancy rename (#3543 — `team_id` → `org_id`; the tenant is an organization)
  and the commit-payload caps (#4051 — a payload carrying more than 500
  events, sources or provenance refs is refused with a 422 instead of stored).
- **Not published by this entry.** Publishing (a `v*` tag or a manual
  `publish-pypi.yml` dispatch) is a separate, deliberate step and is not part
  of the version bump.
