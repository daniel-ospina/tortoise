---
title: "#15138 — the tenant's graphs, measured from a box with only a team key"
type: evidence
domain: platform
doc_status: live
created: 2026-12-04
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: Tortoise graph topology, per-tenant graph identity, control-plane graph rows
aboutObjects: "#15138, #15170, #13989, #13082, PR #15141, docs/ops/graph-retirement-plan-15138.md"
---

# `#15138` — the tenant's graphs, measured from a box with only a team key

This directory is the **measurement** half of `#15138` phase 2. The decision and the
retirement plan it feeds are in `docs/ops/graph-retirement-plan-15138.md`.

Phase 1 (`PR #15141`) delivered the resolver and `tools/graph_topology_census.py`.
**That tool cannot run on this box**, and the point of this directory is to say so with
the tool's own refusal rather than with a claim, and then to measure the subset a team
key *can* measure — because that subset turns out to contain the fact the decision
turns on.

⛔ **That file is `#15141`'s, not this PR's.** Run at this PR's head (or on `main`),
`uv run python tools/graph_topology_census.py` exits **2 for a different reason** — Python's own
`can't open file '…/tools/graph_topology_census.py': [Errno 2] No such file or directory`
— which is **not** the refusal in the table. The refusal was captured on a tree with
`#15141` applied at head `ecc0670` (the only tree that carries the file), and the two `2`s
must not be read as one measurement.

## What could not be measured here, and why (measured, not assumed)

| surface | status | verbatim reason |
|---|---|---|
| `tools/graph_topology_census.py` | **refused, exit 2** | `census: no Supabase control plane configured — the census compares the store against the CONTROL-PLANE sweep set, so a registry/embedded deployment has nothing to compare (use reap_empty_test_graphs.py for a store-only listing)` |
| `GRAPH.LIST` (server-wide population) | **not attempted** | no surface here exposes a store-wide graph list to a tenant key: raw Cypher (`tortoise_query`) is archived (`tortoise/tool_registry.py:306`), `GET /v1/graphs` 403s (`GRAPH_LISTING_VIA_SESSION`), and MCP `section="graphs"` lists only this account's namespaces |
| `GET /v1/graphs` (control-plane rows) | **403** | `GRAPH_LISTING_VIA_SESSION` — *"This REST endpoint lists an account's graphs from a signed-in session, so an API key cannot call it"* |
| `GET /v1/graphs/{id}/packs` (per-graph metadata) | **403** | `dashboard_login_disabled` — *"API-key dashboard login is disabled for this team"* |
| `fly ssh console -a tortoise-y4mjjq` (how the issue's table was measured) | **unavailable** | no `fly`/`flyctl` on this box |
| per-graph **bytes** | **not exposed** | `GRAPH.MEMORY USAGE` needs the store handle; the hosted surface offers no per-graph memory read. The byte figures in the issue's table were measured inside the app and are **not** re-measured here |

So this is **not** a complete census and must never be rendered as one. Two of the
`#15138` decisions do not need the refused surfaces, which is why the measurement below
is still decision-grade.

## What could be measured (`census.json`, produced by `probes/census_via_hosted.py`)

Provenance: `measured_at` in `census.json` (`2026-12-04T04:07:52Z` — the same reading §3's
last row carries), branch base `e525e5995d` (`origin/main` at dispatch). Re-run with:

```bash
set -a; . ~/keys.env; set +a
export TORTOISE_API_URL=https://api.premiselabs.co
uv run python docs/evidence/15138-topology-census-20261204/probes/census_via_hosted.py \
    --out docs/evidence/15138-topology-census-20261204/census.json
```

### 1. The tenant's graph namespaces — 5, and no bare `g_` among them

```text
org_3326a01ea34ae595d84de5d8f9                                  ← the org-SDK default namespace
org_3326a01ea34ae595d84de5d8f9_g_311d79c684de4d0e8953d189ed     ← live-v5
org_3326a01ea34ae595d84de5d8f9_g_d99392a8c0334f37be7efd8219     ← acl-verify-20261027
org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035              ← live-v4
team_3326a01ea34ae595d84de5d8f9                                 ← pre-#3543 org-level spelling
```

This reproduces phase 1's finding: **`g_311d79c684de4d0e8953d189ed` is a graph id, never a
graph name.** The listing contains no bare-id name, and `#15138`'s "third naming scheme"
is the id being read as a name.

### 2. The declared rows, as the key surface answers them

`GET /v1/team/keys` (answered because this key is **legacy full-access** — `delegation_depth IS NULL`
and `scopes == []`, the owner class, so `_require_keys_manage` passes it; it does **not** hold
`keys:manage`) returns 12 keys, 4 of them live and graph-bound:

| key | `graph_id` | scopes | created | last used |
|---|---|---|---|---|
| `tk_eb30094` | `g_311d79c684de4d0e8953d189ed` (live-v5) | `graphs:read`, `graphs:write` | 2026-11-13 | 2026-11-17 |
| `tk_f397e3f` | `g_2b7e4c9d1a6f8035` (live-v4) | `graphs:read` | 2026-10-27 | never |
| `tt_a889230` | `g_2b7e4c9d1a6f8035` (live-v4) | — (unscoped legacy team key) | 2026-09-13 | never |
| `tt_e7dbea6` | `g_2b7e4c9d1a6f8035` (live-v4) | — (unscoped legacy team key) | 2026-09-12 | 2026-12-04T04:07:53Z (this probe's own call) |

⛔ **This corrects a phase-1 statement.** Phase 1 reported the fleet credential as bound
to `live-v5`. Both exist: `tk_eb30094` is bound to **live-v5**, and the two `tt_` keys
(`tt_a889230`, `tt_e7dbea6`) to **live-v4**. The divergence is not only "fleet vs customer"
— it runs **inside the fleet**: two credentials, two different test graphs, and the one
in use is `live-v4`. (`tt_` is the prefix the mint gives a key with no scopes AND no graph
binding — `hosted_api._mint_key`; both rows carry `graph_id g_2b7e4c9d1a6f8035` today, which is
the binding step 3 acts on, so label them by the shape the prefix records rather than by the
binding they have since acquired. Of the two, only `tt_e7dbea6` has ever been used, and that
use is this probe's own MCP call, 1.25 s after `census.json`'s `measured_at`.)

### 3. What `live-v4` holds — and that it is being written to *while we measure*

`tortoise_graph_overview(section="structure")` on the one graph this credential is bound
to (`#9340` refuses re-targeting, so every other row is a refusal — see `census.json`):

| reading | `total` | `operators` |
|---|---|---|
| 2026-12-03, in-app (comment posted 2026-12-04T01:58:59Z) | 11,331 (Points) | — |
| 2026-12-04T04:01Z | 11,510 | 2,598 |
| 2026-12-04T04:02Z | 11,517 | 2,600 |
| 2026-12-04T04:04Z | 11,557 | 2,604 |
| 2026-12-04T04:07:52Z (`census.json`) | **11,574** | **2,608** |

Every reading above, with its timestamp and its source, is in `readings.json` — including
the intermediate ones and the window each delta covers, so the growth claim this section
rests on is auditable from the artifact and not only from this table. What is auditable is
the **arithmetic and the windows**: the three intermediate readings' console output was
**not retained** (only the last run's report is committed, as `census.json`), which
`readings.json` states, and it is why only the last row carries sub-minute precision. Each
of the three intermediate readings is the **console output of its own invocation** of
`probes/census_via_hosted.py` (the probe reports **one** `structure` reading per run), and
the instant beside it is the minute-resolution mark the operator recorded for that run, whose
own sub-minute stamp was lost with the output. Each run's report DID carry that stamp: the
probe sets `measured_at` once per run, before the first request
(`probes/census_via_hosted.py:174`, `report["measured_at"]`), and prints the whole report once at
the end. What the
file adds is those marks and the arithmetic, not a second measurement.

**+64 Points from `04:01Z` to the last reading (`04:07:52Z`, ≈7 minutes — not "between those two
readings", which is the `04:01Z → 04:04Z` pair and +47; the end is the
probe's RUN-START stamp rather than a read instant — the read lands at or just after it, so
the interval is approximate in both directions), and +243 since the in-app reading of
2026-12-03** (posted 01:58:59Z, so **≥ 2 h 08 m 53 s** — not a six-minute window, and the
two figures must not be quoted as one). The graph a retirement plan would
target is an **active write target right now**; the reading that carries a rate is the
retirement plan's **§1 row 3** (+47 Points in 3 minutes, 04:01Z → 04:04Z), repeated in
**§4 Steps 0 and 1** — §7 only repeats the figure in passing, in its external-research pass. Any plan that begins with "delete the
test graphs" begins by deleting live data — which is the second reason the order the plan
gives is *first copy → freeze → declare → re-home → verified dump → tombstone → verify →
purge*, and not *delete* — the verified dump sits after the re-home because a graph a write verb
still reaches cannot be dumped onto a quiet tree (the plan's step 1 Verify).

The other four namespaces are **refusals, not zeros** (`census.json` keeps `structure:
null` and the refusal text apart, so no reader can render them as empty):

- `org_3326…_g_311d79…`, `team_3326…`, `org_3326…_g_d99392a8…` —
  *"This credential is bound to one graph and cannot be re-targeted by a `graph`
  argument"*
- `org_3326a01ea34ae595d84de5d8f9` (the 86 MB one) — *"No graph '…' is reachable from
  this workspace"*, i.e. **the namespace the customer's writes land in has no row the
  product will open by name**.

### 4. The record store

**Not empty — written, and lossy store-wide.** `#15170` corrected its own 0-row reading on
2026-12-04T04:12:41Z: that count was an **unscoped** read through the tenancy boundary.
`record_projection.TENANT_GUC_SQL` (`record_projection.py:365`) is issued through ONE seam,
`record_projection.scope_connection` — the two record doors (`replay()` and
`cache_projection.read_record_view()`) and the in-tree readers and `tools/` that drive the
same seam — and a
missing `app.current_org_id` makes the row-level `USING` predicate
see NULL — **zero rows, no error**, which is the signature the boundary migration
(`20261025000001_record_tenancy_role_and_guc.sql`) pins deliberately. The store itself
reports committed record writes:

| instant | `record_writes_applied` | `durability.lost` |
|---|---|---|
| 2026-12-04T03:53:51Z (`#15170`'s re-measurement) | 3,099 | 161 |
| 2026-12-04T04:52:47Z (`GET /health`, `.record`, this box) | **4,789** | **197** |

The second row is the read this lane took to check the first, and it is committed as
`record-health-20261204T045247Z.json` beside this file (method, fields and the re-read
command are in it).

So the answer to the rebuild question is neither `#15138`'s 01:58:59Z inference (*"the
record store retains enough to repopulate a graph from empty"*) nor "the record is
empty": the store **is written**, and it has **lost writes** — 197 `durability.lost` of
4,986 attempts (4,789 applied + 197 lost = 4,986; 197 / 4,986 = 3.95%), cumulative since
the process started, read at that instant.

⛔ **But these counters are the STORE's, not a graph's.** The same read carries
`single_tenant_declared: false` and a DSN hash — no org, no graph, no tenant — so nothing
here says *which* writes were lost or whether any particular graph is fully covered. That
is a different read, and `#15170` names it: a scoped count through the record's one scoping
seam (`record_projection.scope_connection` → `TENANT_GUC_SQL`), which `record-reconcile`
already drives (`--db --org --graph`; `--journal` adds the journal leg) and which `tools/record_tenant_count.py`
drives for a count. ⛔ The verdict is THAT tool's, and
it landed on `main` as PR `#15176` (`c6d6ac1`): its `--graph-resident N` returns `RECORD-GAP`
(exit 3) when the graph holds rows for the tenant and the record holds none,
`RECORD-PRESENT` when both do, `RECORD-NOT-ARMED` (exit 4) for no DSN, and
`EMPTY-SCOPE-UNJUDGED` (exit 5) when the record is empty and no residency reading was given —
**or when `--graph-resident 0` is supplied** (its own exit table: "the record is empty and NO
residency was given, or the graph is empty too") — its own code on purpose, so an unjudged
empty scope is never reported as either verdict. ⛔ `record-reconcile`
does **not** take `--graph-resident` (its flags are
`--db`/`--org`/`--graph`/`--cache-graph`/`--journal`/`--json`/…), and its exit 3 means
`divergence observed`, not `RECORD-GAP`. A tenant at `RECORD-GAP` loses **everything**, and
nothing in either artifact excludes it — `#15170`'s own operative sentence is the weaker
one (the issue body's contradiction test, quoted verbatim): *"Never delete graph data on the
assumption the record has it."*

So the state is: **the record is written; its per-graph coverage is not measured here; its
store-wide loss is.** That is exactly why the plan treats it as a gate rather than an
assumption — a **verified dump is the only verified faithful copy** (a rebuild from the
record alone is lossy at best, and at `RECORD-GAP` at worst), and `#13989`'s
eviction must stay off: an eviction into a store whose coverage for this tenant is
unmeasured is a deletion.
⛔ The earlier reading should not be quoted as "0 rows in every table": rendered that way
it is a `null` dressed as a `0`, the same defect this section's table is careful about.

## What this measurement changed

1. **The canonical graph cannot be "the default row's namespace" as the row stands.**
   The row derives from `organizations.graph_name`, and the org-wide write path does
   **not** read that value: `_data_graph_name` (`hosted_api`) answers
   `_graph_name_for_namespace(org_id)` → **`org_{org_id}`** for every org that has not
   promoted (`_default_graph_name` → `None`, `#10180`). So the product *writes* to
   `org_3326…` (86 MB) while the row *declares* `team_3326…` (36 MB) — the pre-#3543
   spelling, which no data migration rewrote.
2. **`live-v4` is the fleet's live memory, not residue.** It is the one row **observed growing
   while measured**, which makes a dump-before-retire mandatory rather than tidy — and it is not
   the only row that needs one, nor the only writable one: `live-v5` is writable too (`tk_eb30094`
   still holds `graphs:write` on it, §2), and its content is **unmeasured** — the 7,388-Point
   reading exists, but the key it was credited to carries a `last_used_at` of 2026-11-17 (a lost
   best-effort bump leaves an old stamp), the reading's own transcript shows its caller refused
   re-targeting to `live-v5`, a later comment calls the same figures an in-app read, and the
   probe's credential is bound to `live-v4`. Retiring `live-v5` without a dump therefore
   destroys a graph whose contents no reading recorded here establishes.
3. **Nothing on this box can enumerate blind spots.** `org_3326…`'s 86 MB is visible only
   because it appears in the MCP listing; a namespace that appears in neither that list
   nor the control plane is still invisible from here. `tools/graph_topology_census.py`
   on a box with the control plane remains the way to close that.
4. **The backup sweep and the meter address the residue, not the data.**
   `backup_sweep.org_graph_name` returns `organizations.graph_name` verbatim
   (`backup_sweep.py:1245`) and the default row's namespace **is** that value
   (`ensure_default_graph_row`, `supabase_control.py:4677`) — so both name
   `team_3326…` (36 MB) while the org-wide write path opens `org_3326…` (86 MB,
   `_data_graph_name` → `_graph_name_for_namespace`, both in `hosted_api`). That is
   `#15138`'s "backup that names the wrong namespace is a backup of nothing",
   **confirmed for the default row** — the in-app table measures that row's namespace; the
   `organizations.graph_name` value behind it is taken from that table, **not read from this
   box** (plan §8 states that residual) — and it is a durability finding, not a tidy-up.
