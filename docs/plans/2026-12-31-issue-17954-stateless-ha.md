---
title: "Stateless hosted API for >=2 Fly machines — shared cross-machine coordination slice (#17954)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-31
subjects.team: epistemic-team
aboutSubjects: Hosted reliability
aboutObjects: hosted coordination, multi-machine HA, stateless API
---

# Stateless multi-machine readiness — #17954 (slice 1)

## Research-first outcome

**Internal.** `docs/infra-runbook.md` §6.3 already names the three blockers to
`min_machines_running = 2`: a single-attach Fly volume (`[[mounts]] /data`), the
process-local state table in §6.3(b), and per-machine `/data` state. The hosted
lane already runs on Supabase's control plane; the consent-token single-use
register (`supabase/migrations/20261030000001_oauth_consent_tickets.sql`,
`tortoise/consent_token.py::ControlPlaneJtiStore`) is the existing precedent
for making a process-local guarantee shared. `tortoise/worker_topology.py`
carried a multi-WORKER ledger (`UNLANDED_GUARDS`) but no multi-MACHINE
inventory.

**External (rung 2/3, `web_search` sonar + `web_fetch`).** Fly's primary docs
confirm a volume maps one-to-one to a Machine ("A Machine can only mount one
volume at a time and a volume can be attached to only one Machine" — Fly
Volumes overview) and that `[processes]` runs each process group in its own
Machines (Fly "Run multiple process groups in an app"). Rate-limit guidance for
multi-instance apps converges on a shared atomic store (Redis for high-volume
per-request counters, Postgres upserts for lower-frequency quotas). This slice
uses the existing control-plane Postgres, avoiding a new dependency and
FalkorDB working-set RAM; high-frequency rate-limit counters are deliberately
left on the follow-up list.

**Contradiction test.** The hosted Tortoise graph was queried repeatedly for the
governing decisions (`1a294f011a7-cd4707f3a489` hosted topology, Parent Goals
`1a290480937-a422aaa61221` / `1a2af3b2427-c292d32900d6`); every call returned
`GRAPH-UNREACHABLE(HTTP 504)` (server wait budget), so **no current decision
was verified in-transaction** and none is claimed. The issue's recorded
governing decision (`performance-1x:4GB`, unchanged here) is respected: this PR
makes **no** Fly size, machine-count, or `[processes]` change, so no spend
approval gate is crossed. The graph write-back is recorded as not completed
because the store never answered.

## Delivered in this increment ($0, no spend change)

1. **Control-plane shared coordination store** — migration
   `supabase/migrations/20261231240000_hosted_coordination.sql`:
   - `hosted_coordination_kv` + `hosted_kv_put` / `hosted_kv_consume` /
     `hosted_kv_get` (atomic single-use consume via `DELETE ... RETURNING`);
   - `hosted_coordination_locks` + `hosted_lock_acquire` / `hosted_lock_release`
     (lease rows with TTL; acquisition is one PK upsert, release is fenced on
     the owner token).
   Both are service_role-only (RLS + revoked grants), bounded-prune expired
   rows, and follow the connector-sync-queue migration's posture.
2. **`tortoise/hosted_coordination.py`** — async helpers for shared KV, leases
   and `SharedLock`, raising `CoordinationUnavailable` rather than degrading to
   "acquired"/"absent". Inert for registry/selfhost deployments (no shared
   control plane).
3. **Wiring (hosted Supabase lane only; local fallbacks unchanged):**
   - GitHub OAuth CSRF states (`_GITHUB_STATES`) now use the shared KV on the
     hosted lane for REST and MCP connect paths — a callback landing on another
     machine finds its state; the in-process dict stays as the fallback and
     test seam.
   - `_PROVISION_LOCKS`, `_ORG_CREATE_LOCKS`, `_INVITE_ORG_LOCKS` use
     cross-machine `SharedLock` leases renewed while held
     (`hosted_lock_renew`); `_CLAIM_ORG_LOCKS` is registry-lane only.
   - `_LAST_DRILL_AT` cooldown is a shared one-shot lease across machines.
   - Daemon duplicate side effects are lease-gated: every `_guarded_step`
     periodic/boot step (boot and periodic paths share one canonical lease key;
     same-process calls for one key are also excluded; a renewal heartbeat keeps
     the lease alive through a long step; the memory-consolidation pass uses its
     real poll interval), plus the BackupWatcher poll gate
     (`WatcherThread.set_poll_gate` + post-poll hook, renewed during a slow poll
     and released on clean shutdown). A dead holder's lease expires after the
     interval so another machine takes over. On a coordination-store outage the
     daemon gates fail OPEN with a loud warning — availability of the DR
     watchdog and erasure sweeps beats duplicate suppression during a
     control-plane outage (request-path locks still fail closed with 503).
   - MCP workspace-source connect offloads the sync path via `asyncio.to_thread`
     and maps `CoordinationUnavailable` to `control_plane_unavailable` on both
     the deferred async tool and the sync dispatch tier.
   - Shared-lock acquisition retries once with the same owner token after a
     transport failure (a lost response cannot leak a lease), and a cancelled
     wait schedules an owner-fenced release on the executor (a harmless false
     when its in-flight acquire did not commit).
   - A SQL-level PGlite suite (`supabase/tests/20261231240000_hosted_coordination.sql`)
     pins privilege hygiene, single-use consume, expiry, owner-fenced
     release/renewal and takeover, and structural atomicity.
4. **Multi-machine ledger** — `tortoise/worker_topology.py::MULTI_MACHINE_GUARDS`
   enumerates every remaining blocker (all `/data` paths, index jobs, dream
   queues, rate-limit buckets, remaining threading locks, capture-intake
   tenant registry).

## Remaining (not this slice; no spend authorized)

- Externalize `_INDEX_JOBS`/`_INDEX_JOB_OWNERS`, `_DREAM_QUEUES`/`_DREAM_TASKS`
  and the rate-limit bucket stores.
- Move `/data/ingest`, `/data/events` (including the #14002 fail-open fallback),
  `/data/idempotency`, `/data/usage` and `/data/loop-blocks.jsonl` off local
  disk (shared store / R2 / fail-closed decision) and then drop the `[[mounts]]`.
- Owner spend gate: `[processes]` API/worker split and `min_machines_running=2`
  after the remaining ledger rows are cleared; requires `tortoise-decide` +
  owner-question approval before any spend change.

## Verification

- `tests/test_hosted_coordination.py`: cross-machine single-use KV, TTL expiry,
  lock exclusion/takeover/owner-fenced release, one-winner leases, fail-closed
  errors, and the hosted_api wiring (CSRF state, drill cooldown, org lock,
  daemon lease gate, watcher poll gate).
- `tests/test_fake_control_plane.py`: inherits the migration-derived
  `TIMESTAMPTZ_COLUMNS` pin with the two new tables included.
- Regression: `tests/test_worker_topology.py`, DR/OAuth/org-create/retention
  suites.
