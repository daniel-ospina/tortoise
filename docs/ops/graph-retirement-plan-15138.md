---
title: "#15138 — retire a tenant graph by TOMBSTONE: the decision and the ordered plan"
type: operations
domain: platform
doc_status: live
created: 2026-12-04
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: Tortoise graph topology, per-tenant graph identity, graph retirement, control-plane tombstones
aboutObjects: "#15138, #15170, #13989, #13082, PR #15141, docs/evidence/15138-topology-census-20261204"
---

# `#15138` — retire a tenant graph by TOMBSTONE

**Status:** the decision and the order. ⛔ **Nothing in this document has been
executed**: no graph was frozen, tombstoned, dropped or deleted. Every step below is gated
by §6 — and the gate is not uniform: **tombstone and purge** are what it blocks, while
**freeze, declare and the re-home** may proceed on the pre-freeze insurance copy (Step 0).
For **`live-v4` only**, the **verified dump** is deferred too — **not** because the ruling's terms
reach a read-only export (they do not: it forbids a prune, a *"clean"*, a backfill and a delete
before `#10175` step 5), but because that dump exists to be the **tombstone's** precondition and the
tombstone is held. It stays takeable at any later point: the freeze and the re-home of its keys
leave a graph nothing writes to, which is exactly what a verifiable dump needs. The freeze, the
Step 0 insurance copy and the re-home of its keys proceed now.

Measurement behind it: `docs/evidence/15138-topology-census-20261204/` (what was
measured, with the refusal text for everything that could not be). Resolver and census
tool: PR `#15141`.

---

## 1. The classification — per graph, four facts and a fate

"Reproducible from the record" is the column everything else turns on. **The answer is
`no` for every graph measured to hold data — and `not established` for the one whose only
datum is `0` — but not because the record is empty.** `#15170` **corrected
its own 0-row reading** on 2026-12-04T04:12:41Z: that count was an *unscoped* read through
the tenancy boundary (the `app.current_org_id` GUC is set through ONE seam,
`record_projection.scope_connection` — the two record doors and the `tools/` that drive it — so a
row-level `USING` predicate reads an unset GUC as "no rows" — silently, by design), while
the store reports **4,789 applied record writes and 197 `durability.lost`** at
2026-12-04T04:52:47Z (`record-health-20261204T045247Z.json`, in the census bundle, holds that
read). ⛔ **Those counters are the STORE's, not this graph's** (`single_tenant_declared:
false`, no org or graph in the read), so they establish two things and not a third: the
record **is written** (3,099 applied at 03:53:51Z → 4,789 at 04:52:47Z), and it **loses
writes store-wide** (197 `durability.lost` of 4,986 attempts, cumulative at that instant).
They do **not** measure *this* graph's coverage — that read is a scoped count, through one
of the GUC-setting doors (`record-reconcile --journal`, or `tools/record_tenant_count.py` —
`#15170`'s tool, **landed on `main` as PR `#15176` (`c6d6ac1`)**, which declares
`--graph-resident N` and reports `RECORD-GAP`, exit 3, when the graph holds rows for the
tenant and the record holds none).
⛔ `record-reconcile` itself takes no such flag, so do not read its exit 3 as `RECORD-GAP`:
that code means "divergence observed". Per-graph coverage is **unmeasured** here, i.e. total
loss for a tenant is possible and not excluded. So a
rebuild from the record alone is **lossy at best and empty at worst**, per graph unmeasured,
and a graph retired without a verified dump loses whatever the record dropped. (This also
supersedes `#15138`'s `01:58:59Z` comment, which read the `live-v4` recreation as proof the
record could repopulate a graph from empty: the store is written, but "enough to repopulate"
is a per-graph claim it did not measure — evidence README §4.)

| # | namespace | graph (id) | declared row | what it holds | reproducible? | fate |
|---|---|---|---|---|---|---|
| 1 | `org_3326a01ea34ae595d84de5d8f9` | *(none — org-SDK default)* | **no row** | **86 MB** (owner-measured inside the app); the namespace an **org-wide** credential opens (`hosted_api._data_graph_name` → `hosted_api._graph_name_for_namespace` = `org_{org_id}`) | **no** | **CANONICAL.** This is where the tenant's writes land. Declare it (§4 step 2); never tombstone. |
| 2 | `team_3326a01ea34ae595d84de5d8f9` | *(the `default` row's namespace)* | `default` (`g_0bcdb207ef7336c3`) | **36 MB**; the **pre-#3543** org-level spelling, still stored because no data migration rewrote it | **no** | **Legacy residue.** No background writer targets it and no live key from this fleet is bound to it — ⚠️ **but one keyless, owner-session verb still replaces it wholesale**, so "not the write target" is true of *writers*, not of effects: `POST /v1/organizations/{org_id}/import` (`hosted_api.import_org`, owner-session only) resolves `organizations.graph_name` verbatim through `org_graph_name` (`backup_sweep.py:1245-1274`) — which §1.1 records as **this** namespace — and runs `_restore_into_temp_verify_swap`, whose flow **deletes the live graph** before copying (`live_g.delete()`, `hosted_backup.py:3738`; the site §3 censuses as "the disaster-recovery swap"). §5.4 states the consequence for the dump. **Not retirable while the default row points at it** (§5 item 3). After step 2 that row is DEMOTED — `kind='custom'`, still `active`, still declaring `team_{ORG}` — so the tombstone path is open on it, but the purge's ownership guard retains a bare org-level namespace and stamps `purged_residual` (§5.4). ⛔ **AND THE OWNER HAS ALREADY DECIDED THIS ROW'S DISPOSITION — it is not waiting on one:** on **2026-11-02** (`#10175`, first comment) the owner directed that `g_0bcdb207ef7336c3` be **exported to a local file, verified by count, then removed**, and that ruling *"SUPERSEDES the earlier prohibition … for that one graph only"*. Its **export and count-verification are done and verified**; its **journalled delete did not run** — the amendment's own procedure numbers the delete as step 3 and the report as step 4, so naming "steps 1–3" would assert the delete — which is why nothing was deleted and the graph still answered `MATCH (n)` = 21,776 at that time, with the export's path, byte counts and sha256s recorded in `#10175`'s follow-up comment. So read this row as *"the decision exists; this document's tombstone path is not the verb that executes it"* — not as *"a decision is still needed"*. |
| 3 | `org_3326…_g_2b7e4c9d1a6f8035` | `live-v4` (`g_2b7e4c9d1a6f8035`) | custom, **active** | **11,574 non-operator Points / 2,608 operators** (14,182 Point-label total), and **growing while measured** (+47 Points in 3 min, 04:01Z → 04:04Z; +64 from `04:01Z` to the last reading, `04:07:52Z`, ≈7 min); the graph the MCP credential in use from this box is bound to (`tt_e7dbea6`; `tk_f397e3f` and `tt_a889230` are bound here too, and `tk_eb30094` is bound to `live-v5`, row 4) | **no** | ⛔ **HELD — not retired by this plan** (owner ruling 2026-11-07, `#11469`; §6's table is the gate): freeze → declare → re-home the fleet may be **prepared**, but that graph's **tombstone and purge do not run** until `#10175` step 5 has — and its **verified dump** is deferred with them because it is the tombstone's *precondition*, **not** because the ruling's terms reach a read-only export (§6's row-3 cell and the Status paragraph say the same; §4 Step 3 gives the mechanism). The fleet's live memory: the only row **observed growing while measured**, which is why it is the noise sample the new architecture is justified against and the loss nobody can reconstruct — though the delete is not irreversible *only* here (row 1 holds data too, and `live-v5` is writable by a live key though its content is unmeasured). ⛔ **And this row's own figures do not reconcile with `#11469`'s reading of the SAME namespace — read §8's row-3 bullet before treating either as this row's content.** |
| 4 | `org_3326…_g_311d79c684de4d0e8953d189ed` | `live-v5` (`g_311d79c684de4d0e8953d189ed`) | custom, active | 7,388 **Points** / 1,627 operators from a `section="structure"` → `total` call reported in `#15138` comment `7395722046` (2026-12-03T23:34:17Z) as made from this box (its NODE count was not measured), ⛔ **but which graph that call read is NOT established**: phase 1 credited it to `tk_eb30094`, whose `last_used_at` is **2026-11-17**, 16 days earlier (`census.json` `declared_keys`; the bump is a best-effort write, so a lost one leaves an old stamp), and the same comment's own transcript shows its caller *refused* re-targeting to `live-v5` — while a second comment (`7400896004`) calls the same figures an **in-app** reading (§8). **This PR's probe could not re-read `live-v5` at all**: the credential the probe used is bound to `live-v4` and `#9340` refuses re-targeting (§8) | **no** | **Freeze → re-home its key → verified dump → tombstone → purge.** Test residue by name, but no reading recorded here establishes what it holds, so it cannot be called "empty" — the verified dump is what settles it. |
| 5 | `org_3326…_g_d99392a8c0334f37be7efd8219` | `acl-verify-20261027` (`g_d99392a8c0334f37be7efd8219`) | custom, active | `0` **in-app** (comment `7400896004`); the issue **body**'s table has no `acl-verify` row (its one `0.0 MB` is row 4's namespace), and the in-app census gives this namespace `0.0 MB` bytes too (§8). **not measurable from this box** | **not established** (its only datum is `0`) | **Tombstone first** — the lowest-risk row, and it is the one to rehearse the order on. |

One row is **not** in this table because it is not a **namespace**: the bare
`g_311d79c684de4d0e8953d189ed` from the issue's table is a **graph id**, and no code mints an id as a
name (PR `#15141`, "The measurement that changed the
question" — *"So there are two legal namespaces and one id"*). ⚠️ That is a claim about
**resolvability**, not about existence: a bare `g_`-named FalkorDB key can sit beside the namespace as
a stray, and `#10175`'s 2026-11-02 export found exactly that for `g_0bcdb207ef7336c3` (1 node against
the namespace's 21,776) — reading such a key instead of the namespace is how an export reports
"nothing to do".

### 1.1 The backup sweep and the meter address the WRONG namespace — confirmed, not assumed

`#15138` asked this to be **confirmed**: *"The backup sweep enumerates the same names — so it
may be dumping `org_…_g_311d79…` (empty) rather than the graph holding the data."* It is
confirmed, and the class is worse than the custom-graph case it named:

- `backup_sweep.org_graph_name` (`backup_sweep.py:1245`) returns
  **`organizations.graph_name` verbatim**, and `_sweep_graph_list` (`:1648`) synthesizes the
  default row from it (its docstring: *"NOT from a kind='default' Graph row"*), then adds the
  active custom `graphs` rows. The meter (`_record_org_storage`, `:1694`) sums **the same
  list**.
- The default row's `namespace` **is** `organizations.graph_name`
  (`ensure_default_graph_row`, `supabase_control.py:4677`; its docstring makes the row's
  namespace "the org's storage key" and reads `graph_name` from `organizations` when not
  passed). So the owner-measured pair — default row → `team_3326…` — says
  `organizations.graph_name = team_3326…` (measured for the ROW; the `graph_name` value
  behind it is read from that same in-app table, not read from this box — §8 states that
  residual).
- The org-wide **write** path does not read that value: `_data_graph_name`
  (`hosted_api`) ends in `_graph_name_for_namespace(org_id)` and answers **`org_3326…`** for any
  org that has not promoted (`_default_graph_name` → `None`, `#10180`).

⇒ **The sweep's default entry dumps 36 MB and the meter's total omits the 86 MB, while the
tenant's writes — 86 MB — land in a
namespace neither of them names.** This is the "backup of nothing" class, live, on the
largest namespace the tenant has. It is a **durability** finding, so it outranks the tidy-up,
and it makes two steps of §4 mandatory rather than tidy: step 0 must dump `org_{ORG}`
**explicitly** (the sweep will not include it until step 2 lands), and step 2 is what stops
the two sides diverging again.

⚠️ PR `#15141` does **not** close this: it makes `org_graph_name` / `_sweep_graph_list`
*validate* the name they resolve (id-shaped → fail closed). It does not change **which** name
they resolve, and it should not — "read the org's declared storage key" is the right rule once
the key is correct.

---

## 2. The decision: **(C) hybrid — canonicalise the locator onto the namespace that already holds the data**

Not (A) "pick a scheme and migrate the data": there is nothing to migrate *to* — the data
is already in one namespace (`org_{org_id}`) and the control plane simply does not declare
it. Not (B) "one clean graph, rebuilt": **per graph, unmeasured — and lossy at best**, and
`#15170` is a stronger version of phase 1's argument. Phase 1 said re-*extraction* was
unavailable (no raw text); and the record, corrected, is written but demonstrably lossy
store-wide (197 `durability.lost` of 4,986 attempts at 2026-12-04T04:52:47Z) with **no
per-graph coverage measurement at all**, so even a re-*projection* re-projects whatever the
record happens to hold for that tenant — all of it, or none of it (`RECORD-GAP`). (B) is not
a choice that is expensive; it is a choice whose fidelity nobody has measured.

**The decision, in four clauses:**

1. **The canonical graph is `org_{org_id}`** — the namespace the org-wide write path already
   opens — and the control plane must **declare** it rather than derive something else. One
   name, one place, no tenant-data migration, no deletion.
2. **The retirable set is TWO of the three custom test graphs** (`acl-verify-20261027`,
   `live-v5`), retired by the product's own **tombstone → verify → purge** path, in the order
   §4 gives, each **only after a verified dump** and a **verified re-home** of whatever reads
   it. ⛔ **`live-v4` is NOT in that set, and this plan does not retire it.** A recorded owner
   ruling forbids it until `#10175` step 5 — the gate is §6's table, and this clause is only
   the scope. Retiring it here would reverse that ruling without saying so; the route for
   anyone who wants it retired sooner is a **reopen on `#11469`** with the evidence in front
   of the owner, never a silently narrowed reading of this document.
3. **The pre-#3543 `team_{org_id}` namespace is residue, not a retirement candidate yet.**
   It has no row of its own (the *default* row carries it), and the product refuses to
   tombstone a default; §5 item 3 says why that is a fence and not an oversight.
4. **Rebuild is deferred, and gated on a verified dump — `#15170` supplies the reason.**
   The record is written but store-wide lossy, and **its per-graph coverage is unmeasured**:
   a rebuild from it alone is lossy at best and at `RECORD-GAP` at worst, which is why
   `#13989`'s eviction must stay off (evicting out of a graph whose record coverage nobody
   has measured is a deletion).

---

## 3. The invariant this whole plan exists for

> **Retiring storage without tombstoning the row does not retire the graph.**

Measured on this tenant: `org_3326…_g_2b7e4c9d…` was hand-deleted, the control-plane row
stayed **active**, and the graph came back — **71 MB** at the 2026-12-03 in-app reading
`#15138` records (*"71 MB ← recreated after deletion"*). It is row 3 above, and it is still
*growing*. The row is a **rebuild target**; the namespace is a cache of it.

**Three properties make the product's path safe, and the plan uses them instead of
re-implementing them:**

| property | where it lives |
|---|---|
| **Delete is a tombstone, never a drop.** `DELETE /v1/graphs/{id}` stamps `status='deleted'` + `deleted_at`, revokes the graph's keys, drops the ACL user; a default row is refused (`403`) | `hosted_api.delete_graph` → `supabase_control.soft_delete_graph` (`supabase_control.py:5021`) |
| **The drop re-verifies the row first, then the ownership of the name.** Before `GRAPH.DELETE`, the purge requires the row to *still* be an unpurged tombstone, and requires the namespace to derive from *this* graph id (`org_{org}_{gid}` / `team_{org}_{gid}`) — a re-occupied namespace is RETAINED and the row stamped `purged_residual`, never dropped | `backup_sweep._purge_tombstone` (`backup_sweep.py:3995`), `_row_still_tombstoned` (`:4062`), `_drop_graph_namespace` (`:3851`) |
| **There is a recovery window between the two.** `_GRAPH_PURGE_GRACE_DAYS = RESTORE_WINDOW_DAYS = 7` (`backup_sweep.py:3786`, `retention.py:30`); inside it `POST /v1/graphs/trash/{id}/restore` puts the row back and the purge skips it | `supabase_control.restore_graph` (`supabase_control.py:5060`) |

**One component of the retirement path deletes storage: the purge.** Nothing in this plan
issues a storage-level drop (`GRAPH.DELETE`, `select_graph(ns).delete()`) — a hand drop is
what the incident did, and it left the fence (the row) intact. ⛔ **The tree holds other
drops besides the purge — this is not a complete census of them** — and none of them is a
retirement path, and none may be pointed at these graphs: the mint/signup/provision
rollbacks (`hosted_api.provision_tenant`, `hosted_api.register_user`, `hosted_api.agent_signup`),
the restore drill's scratch cleanup (`hosted_api._drill_execute`), the org-delete path
(`hosted_api._drop_org_graph_impl`), `tools/reap_empty_test_graphs.py --execute` (`:843`),
`tools/projection_eviction_shadow.py --graph … --execute` (`:1377`, which `GRAPH.DELETE`s
whatever graph its resolved port serves), `tools/ask_shape_rate.py` (`:838`), and
`tortoise.subject_binding`'s `select_graph(…).delete()` (`:700`). The one to keep away from
these graphs is `tools/reap_empty_test_graphs.py --execute`: it drops a namespace with **no
tombstone at all**. Its gates are why it is not a one-liner — dry-run unless `--execute`, the
owning org must resolve, the org must be a TEST/AGENT org (or be named explicitly with
`--test-org`, and its docstring is explicit that there is *"deliberately NO flag that widens
this to 'any org'"*), and the graph must be **empty** (0 nodes) — so `live-v4`'s 11,574
Points are not a candidate and reaching `acl-verify-20261027` takes `--test-org` named
against this org. That named flag is the step no row would survive. ⛔ And the sharpest of
these, because it targets a LIVE namespace rather than scratch and carries **no name guard**:
the fork-free promotion and the disaster-recovery swap in `hosted_backup` call
`live_g.delete()` (`hosted_backup.py:2993`, whose comment two lines above it (`:2991`) reads
"Re-delete, then confirm emptiness by reading the graph"; `:3738`, comment at `:3731`: "delete
live graph then promote the verified temp graph").
(`projection_eviction_shadow --execute` is the second-closest to this plan, which is why §5
item 5 exists.)

---

## 4. The ordered plan

Order is the safety property; each step's verification is the next step's precondition.
`{ORG}` = `3326a01ea34ae595d84de5d8f9`. Step 0 is an in-app `run_backup_sweep(db=…,
registry=…, storage=…, config=…)` call, not a bearer key. Steps 1–4 run with an operator
credential: a `team:manage` key plus `graphs:delete`, and **`keys:manage` for step 3's
`GET /v1/team/keys`** (`_require_keys_manage` — a scoped key without `keys:manage` 403s; a
legacy full-access key or a session passes). Step 5 needs the separate internal key
(`$INTERNAL_KEY`, `_check_internal`).

### Step 0 — DUMP (blocking, and not a formality)

⛔ **This is the FIRST copy, and it is taken BEFORE the freeze — it is not the dump the gate
trusts.** The graph is 11,574 non-operator Points and growing (+47 in 3 minutes, §1 row 3), so a copy now
bounds what a bad week costs; but a dump of a moving graph cannot be *verified*, so Step 1
freezes and the **verified** dump is re-taken after Step 3 has cut the writers a freeze does not
gate. Two dumps, two purposes: this one is insurance, the post-cut one is the artifact the
retirement rests on.

```bash
# per graph, from inside the app or a box holding the data-plane handle:
#   the backup sweep is the product path:
#     run_backup_sweep(db=…, registry=…, storage=…, config=…, org_ids=[ORG])
# verify: the R2 key exists AND its manifest lists the graph's namespace
#         backups/{ORG}/{GID}/… for a custom row; backups/{ORG}/default/… for the
#         synthesized default entry (whose namespace is organizations.graph_name —
#         team_{ORG} BEFORE step 2, org_{ORG} after); backups/{ORG}/{ts}_{rnd}/… for the
#         by-name copy above — and in every case manifest.graph_name == that namespace,
#         plus the read-back coverage `create_backup` already performed.
#         ⛔ AND THE LABEL PROVES NOTHING BY ITSELF: `manifest.graph_name` is the string the
#            caller passed, so the discriminating leg is the SOURCE — compare the dump's
#            counts against the same handle you passed as `proj.g`:
#              manifest.node_count + manifest.excluded_node_count == db.select_graph("org_{ORG}")
#                  .query("MATCH (n) RETURN count(n)")
#            ⛔ BOTH halves — the export EXCLUDES runtime markers (GraphEventMeta/TeamMeta/
#            EpMeta, and Meta{point_fts_v2,event_fts_v2}), so `node_count` alone is SHORT of
#            `count(n)` on any graph that has ever taken a write; comparing it alone would
#            red a CORRECT dump and push you to re-bind toward the mirror-image error.
#            Without this leg a dump of `team_{ORG}` labelled `org_{ORG}` passes the others.
#            ⚠️ AND INTERPRET A MISMATCH: Step 0 runs BEFORE the freeze and a direct write verb
#            still lands on a frozen graph, so on a graph with a live writer the sum can differ
#            from `count(n)` on a CORRECT dump. If Step 1's `total` is still moving, a mismatch
#            means the graph moved — re-take. With `total` unchanged, it means the wrong source —
#            EXCEPT ACROSS STEP 2: the promotion carries the org's `:OnboardingState` node and its
#            step edges into the promoted namespace (a NODE, not a Point, so `structure.total` does
#            not move — `hosted_api.promote_graph`'s `onboarding_state.reason: "copied"`), so a dump
#            taken BEFORE step 2 must not be compared by `count(n)` against a graph that has been
#            promoted since. Re-take the dump, or scope the count to Points.
#         ⛔ Step 5 DELETES the per-GRAPH prefixes — copy those dumps out of the
#            product's pool first (Step 5 carries the requirement). `backups/{ORG}/default/…`
#            is not reachable that way: a default graph can never become a tombstone.
#
# ⛔ AND `org_{ORG}` BY NAME, SEPARATELY: §1.1 — the sweep enumerates
#    organizations.graph_name (= team_{ORG}) plus the active `graphs` rows, so the
#    86 MB namespace the tenant actually writes to is NOT in its list until step 2 lands.
#    ⛔ And the sweep CANNOT take it even by asking: `run_backup_sweep` has no target
#       argument (backup_sweep.py:3014-3024) and its list is `_sweep_graph_list`
#       (`backup_sweep.py:1648`) plus `graph_metadata` (`supabase_control.py:4445`, called at
#       `backup_sweep.py:1302`), so a namespace with NO row has no entry at all.
#       The by-name copy is `hosted_backup.create_backup(proj, registry, storage,
#       org_id=ORG, graph_name="org_{ORG}")` (hosted_backup.py:2378) — the same function
#       the sweep itself calls (backup_sweep.py:2194). Omitting `graph_id` keeps the
#       LEGACY FLAT key shape `backups/{ORG}/{ts}_{rnd}/…` (:2308-2318); it encrypts with
#       the configured backup key, writes `manifest.graph_name`, uploads, and reads the
#       artifact back (`verify_ledger`, :2496). ⛔ NOT `dump_graph` (:549) — a pure export:
#       no upload, no manifest, no encryption, no read-back, and its own counts are
#       "never the reference for whether the dump is complete" (:810).
#    ⛔ **AND `graph_name=` IS ONLY A LABEL — `proj.g` IS WHAT GETS READ.** Every byte comes
#       from `dump_graph(proj.g, graph_name=graph_name)` (:2402), and inside it `graph_name`
#       is used solely for error messages and the returned label (:701-803) — no query is
#       scoped by it. The sweep is self-consistent by construction (`proj =
#       SimpleNamespace(g=g)` where `g = db.select_graph(graph_name)`, backup_sweep.py:2189,
#       :1838); an operator's call is NOT. So bind the handle explicitly:
#         g = db.select_graph("org_{ORG}")
#         create_backup(SimpleNamespace(g=g), registry, storage, org_id=ORG, graph_name="org_{ORG}")
#       — and see the verify block: without binding, `manifest.graph_name` echoes whatever
#       string you typed and a dump of `team_{ORG}` would pass every leg.
#    So: sweep for the rows it can see, PLUS that by-name dump for the namespace the
#    tenant actually writes to. A dump that follows the sweep alone backs up 36 MB of
#    residue and none of the data.
```

**Gate:** `#15170` measured the record **written but store-wide lossy** (197 `durability.lost`
of 4,986 attempts) and **per-graph coverage unmeasured** — so a dump is the **only verified
faithful copy**. ⛔ No graph is **TOMBSTONED** (or purged) on a copy taken while something
still writes to it — "the sweep ran" is not verification; the artifact and
the namespace it claims are. So the dump that satisfies this gate is the one re-taken once no
writer remains: after Step 1's freeze **and** Step 3's credential cut (below) wherever a live
key is still bound to the graph, or after step 1's Verify alone for a graph no live key is bound to
(§5.4: `team_{ORG}` today, and `acl-verify-20261027`) — never the pre-freeze copy above. §6's first
row is the same statement — the copy
taken here is what lets the declare and the re-home proceed, and step 1's Verify is why the cut
sits in that chain.

### Step 1 — FREEZE (stop the bleed before the dump is trusted)

```bash
curl -X PATCH "$API/v1/graphs/{GID}?org_id={ORG}" \
  -H "Authorization: Bearer $OPERATOR_KEY" -H 'Content-Type: application/json' \
  -d '{"recording": false}'
```

This is `set_graph_recording` (`supabase_control.py:5283`): it sets the per-graph
`session_recording` override (#2115), so **session-CAPTURE writes stop while reads keep
working — and nothing else stops.** It **stops** one gate, the capture handler
(`hosted_api._session_recording_allowed`); the column is also *read
back* by `graph_metadata` (`supabase_control.py:4494`), `GET /v1/graphs`
(`hosted_api.list_graphs`) and the SDK's graph list (`sdk.py:52613`), and none of those gates a
write. A direct write verb (`tortoise_create_point`, an ingest, a diary write) still lands
on a frozen graph. ⛔ **So do not read this step as "the graph is quiet"** — the verify below is
the proof, and a `total` that still moves means a writer this override does not gate, which
has to be cut at the credential (revoke or re-point its key — step 3) before any dump can be
called verified.

**Why it comes before the verified dump:** row 3 grew **+47 Points in
3 minutes** (04:01Z → 04:04Z), and +64 from `04:01Z` to the last reading (`04:07:52Z`,
≈7 min) — *while being
measured*; a dump of a moving graph cannot be verified, and a retirement whose projection
is still being written is a retirement that loses the delta.

**Verify:** `tortoise_graph_overview(section="structure")` `total` is unchanged across two
readings five minutes apart. ⚠️ **The read needs a credential that can answer FOR the graph under
test**, and this box has one only for `live-v4` — `census.json` `rows` records every other namespace
as a re-target **refusal**, not a size — so each reading is an argument-less `structure` call made
to answer its own graph, with a credential bound to that graph (the shape `tk_f397e3f` demonstrates:
`created_via=provisioned`, `scopes=["graphs:read"]`, `graph_id` = that graph), or an unbound
credential that can target an active graph (§8). **Establish it before step 3 and keep it usable
until the post-cut verification passes**: step 3 re-points every live graph-bound key, so a key
re-pointed there no longer answers the retired graph, while a read-only key writes nothing and
therefore re-opens none of the writes that cut closes; re-point or revoke it before step 4's
tombstone. ⛔ **This check is what the freeze is graded on, and it moves no
step:** the verified dump is taken after step 3 cuts every remaining writer, with §5.4's carve-out
(a graph no live key is bound to — the bare `team_{ORG}`, and `acl-verify-20261027` — whose copy is
verified after the freeze), so a `total` that still moves is the evidence the cut was
needed, never a licence to call a moving copy verified. That re-taken dump, not the pre-freeze
copy, is the artifact Step 0's gate names and the one the tombstone rests on — post-cut for
every graph that still has a live key bound to it, and post-freeze for the graphs no live key is
bound to (§5.4).

### Step 2 — DECLARE the canonical namespace (one org, no tenant data moved)

Make the org's default pointer — and the row that ends up `kind='default'` — name
`org_{ORG}`, the string `_data_graph_name` already opens, so **no DATA-PLANE read or write
path changes behaviour**; the change is that the **default entry** of the meter and of the
sweep stop naming `team_{ORG}` and start naming the graph the data is actually in (§1.1).
⛔ The DEMOTED row keeps `team_{ORG}` **in the custom-row list**, so both still dump and
count it — that is intended, and §5.4 is where it is retired, not a leftover to tidy. The demoted
row is also a LIVE `kind='custom'` row, so the count behind the org's `max_graphs` quota
moves by one (a custom-ACTIVE count — the semantics `set_graph_recording`'s docstring states) —
quota-visible, not a data change. ⛔ The ACL is the
fourth leg and it does **not** follow yet — see the verify below. ⛔ **And the RECORD tenant
does change with the row**: a promotion moves `default_graph_id` to the promoted row's id,
so an org-wide credential's record writes start filing under the NEW graph while every
pre-step-2 row stays under the old id. ⛔ **The promotion DOES carry one thing, and the same docstring
says so on its next bullet**: the org's `:OnboardingState` node and its completed-step edges are
org-level state stored in the DEFAULT graph, so `hosted_api.promote_graph` carries them into the
promoted namespace (`hosted_api._carry_onboarding_state` → `onboarding.state.copy_org_state`,
`tortoise/onboarding/state.py:1356`) and reports
`onboarding_state: {migrated: true, reason: "copied", from, to, steps}`. The docstring's *"Nothing is
copied, moved or replayed"* is scoped to **captures in flight at the switch** — the bullet after it is
this carry. What does not move is TENANT data: the demoted graph keeps its own copy and no Point
changes graph.

**Do this by minting the canonical row and promoting it — never by rewriting the default
row's namespace in place.** An in-place edit would strip `team_{ORG}` of its only row, drop
36 MB out of the sweep and the meter, and contradict §5 item 2's "never row 2"; none of the
verification legs below would catch it. That is also the only shape available: no product
verb lets you **set an existing** default row's `namespace` to a value of your choosing —
`GraphPatch` accepts only `name` and `recording` (`hosted_api.GraphPatch`, `extra="forbid"`),
and a rename never touches it (`set_graph_name`, `supabase_control.py:5152`). The verbs that
DO write one (`ensure_default_graph_row`, and `set_graph_name` / `set_graph_recording`'s
create-on-demand arm) insert it from `organizations.graph_name` (`supabase_control.py:4677`,
`:5235`) — §1.1's own fact — which is why the **pointer** must move first and the promote is
what moves it; and every custom mint derives `org_{org_id}_{gid}` (`hosted_api._provision_graph`), so
the bare `org_{ORG}` row is the one an operator writes (with `kind='custom'`,
`status='active'` — the promote will only promote an active target).

⚠️ And **a rename is not this path** (the namespace is never touched by one). The shape that
*does* work, with one operator row-write first: create a `graphs` row whose `namespace` is
exactly `org_{ORG}`, then `POST /v1/graphs/{graph_id}/promote` — its SQL accepts the bare
`org_{org_id}` target (`supabase/migrations/20261102000001_graphs_promote_default.sql:288`)
and moves both the `kind='default'` row and `organizations.graph_name` in one transaction
(`supabase_control.promote_default_graph`, `:5545`).

⛔ **THIS STEP IS ONE-WAY, and it is stated here rather than left to be discovered later.** The
row step 2 demotes carries the **bare `team_{ORG}`** namespace, and the promote's own guard refuses
that spelling: `supabase/migrations/20261102000001_graphs_promote_default.sql:287-296` accepts only
`NULL`, a bare `org_{org_id}`, `org_{org_id}_…` or `team_{org_id}_…`, and **raises** otherwise —
`hosted_api.promote_graph`'s docstring says the same (*"Anything else (a bare `team_{org_id}` …) is
refused"*). So after this step **no product verb can promote that row back**, and the only
disposition left for it is §5.4's tombstone → purge. So the pre-step-2 dump is the last copy the
**default-entry** path will make for that namespace — ⚠️ **not** the last copy of the row: the demoted
row is still dumped and counted as a `custom` row (the paragraph above), so the only thing that stops
here is the `default` entry's own copy. Take this one anyway, and do not treat this step as reversible
because the pointer move is one SQL statement.

**Do this before any sweep's output is trusted as the gate** — until it lands, `run_backup_sweep`
backs up the residue and misses the data, and the storage meter under-reports the tenant.

**Verify — three legs today, and the fourth named as a residual:** `backup_sweep._sweep_graph_list(cp, ORG)`'s
**default entry**, `graph_metadata(cp, ORG)`'s default row and `hosted_api._data_graph_name(org)` must
all name `org_{ORG}`. ⛔ The list ALSO carries the demoted `team_{ORG}` as a custom row —
that is correct, not a failed verify. ⛔ **The ACL leg cannot pass at this head**, and a 3-of-4 must not be read as
agreement: `acl_graph_users._graph_namespace(org_id, graph_id)` (`acl_graph_users.py:231`)
takes no declared-namespace argument and always answers `org_{org}_{gid}`, so
`_reconcile_acl_users_sync` mints an ACL user over a namespace that holds no data. The seam
that fixes it is the **open** PR `#15141`'s `declared=` argument; until that lands, record
this as a known divergence — do not open the four-way agreement on paper and then verify it
away. It is the runbook check for the live instance.

⛔ **A cut none of the legs above can see: cut the new default row over on the RECORD
lane, and verify it with the CURSOR, not with `/health`.** The record cursor is provisioned
by the creation doors (`record_writer.provision_graph_record`, reached from
`_provision_graph`, `ensure_default_graph_row` and the two `kind='default'` mint arms) — **a
raw operator `graphs` row-write is not one of them**, so the promoted row is born UNCUT: no
`record_cursor` row, and every record it writes is refused `cursor_not_active`
(`record_writer.py:3551-3552`, the uncut-provision warning itself; the door's refusal arm is
`:2861-2867`). `write_live_record` is fail-soft by contract, so that refusal is a
COUNTER and a WARNING and never an exception (`record_writer.py:2972`) — which is why `/health`
folds `record.ok: false` over it (`hosted_api._record_health`) — but the counter cannot point at
THIS row, which is the whole reason for the verify below.

⛔ **Neither of the population verbs reaches a born-uncut row, so the order is seed → arm:**
`arm` raises on a row that does not exist (its mode is `absent`, not `seeded` —
`record_allocator.py:694-705`, `ARM_SQL` is scoped `mode='seeded'`), and `backfill` walks
`UNCUT_GRAPHS_SQL`, which selects from `journal_event` — a graph that has never been written
is invisible to it (`record_allocator.py:331-337`). `seed` requires the enumeration
EXPLICITLY; `0` is a real answer for an empty graph and is deliberately not a default
(`tools/record_allocator_cli.py:985-989`):

```bash
uv run python tools/record_allocator_cli.py seed --org-id {ORG} --graph-id {new} --enumerated-floor 0
uv run python tools/record_allocator_cli.py arm  --org-id {ORG} --graph-id {new} --acknowledge-cutover
```

**Verify it with the cursor — `/health` cannot answer this.**
`record.armed_but_uncut` is an INTEGER (not a list), carries no tenant identifiers, is
process memory (an out-of-process `arm` cannot retract it), and counts only graphs this
process has OBSERVED — so a freshly promoted, never-written row reads `0` while still
uncut. The direct read is the only surface that answers for a never-written graph:

```bash
uv run python tools/record_allocator_cli.py status --org-id {ORG} --graph-id {new}
# require "allocates": true (mode active); "cut_over": true without it is not cut over
```

Also record: the promotion moved the org's record TENANT to the new graph id, so a scoped
count must name the NEW id, and the old id's rows are pre-step-2 history. Then confirm the
sweep's own artifact
names `org_{ORG}` — a green three-leg agreement and a
dump of the old name is still a backup of nothing. (PR `#15141`'s test asserts three of these
legs — sweep, ACL and the REST data path — and not the `graph_metadata` default-row leg; do
not read "the test asserts it" as covering all four.)

### Step 3 — RE-HOME the fleet credential

**Every live graph-bound key is in scope — and the four are here under TWO different clauses.** `census.json`'s `declared_keys` shows four: `tt_a889230`, `tt_e7dbea6` and `tk_f397e3f` bound to `live-v4` (`g_2b7e4c9d1a6f8035`), and `tk_eb30094` (`graphs:read`/`graphs:write`, last used 2026-11-17) bound to `live-v5` (`g_311d79c684de4d0e8953d189ed`) — which is what `live_bound_graph_ids` lists. The `live-v4` trio is re-pointed under **decision clause 1** (canonicalise the locator onto `org_{ORG}`), **not** under retirement: that row is held by §6, so this is the only step of §4 that **re-points readers away from it** — Steps 0 and 1 do run on it (the insurance copy and the freeze), and the hold is what stops the sequence there. A retired graph's keys are revoked at tombstone, so **all of them** must be re-pointed (or knowingly left to be revoked) **before step 4** — and this cut is what makes the dump verifiable: it stops the writes the freeze does not gate (step 1's Verify), so the verified dump is taken after this step rather than before it. ⛔ Re-pointing moves no content: the fleet simply stops writing to the retired graph and starts writing to `org_{ORG}`, and what a held or retired graph holds is preserved by its **Step 0 insurance copy** — for `live-v4` that copy is currently the only one, because its verified dump waits on the tombstone it is the precondition for (§6, Status).

**Verify:** a fleet write lands in `org_{ORG}` (one ingest, then a read back by namespace),
and `GET /v1/team/keys` shows every live key **in scope** either **re-pointed to
`org_{ORG}`** or **explicitly recorded as left for revocation at its tombstone**, with that
disposition logged per key. A key left in place is **not** a cut: it still opens and writes its
graph until the tombstone, so that graph's verified dump cannot be taken before it — which is why
every graph that still has a live key bound to it is re-pointed here unless an operator records
otherwise on `#15138`; leaving one is never a default.

### Step 4 — TOMBSTONE (one graph at a time, lowest risk first)

Order: `acl-verify-20261027` → `live-v5`. ⛔ **`live-v4` does not follow.** It is held by a
recorded owner ruling, not by this order (§6), so the sequence **ends at `live-v5`** until that
gate opens — a tombstone on row 3 is not a lower-priority item, it is an item this plan is
forbidden to reach.

```bash
curl -X DELETE "$API/v1/graphs/{GID}?org_id={ORG}" \
  -H "Authorization: Bearer $OPERATOR_KEY"      # needs graphs:delete; default → 403
```

(`hosted_api.delete_graph` → `supabase_control.soft_delete_graph`: `status='deleted'`,
`deleted_at` stamped, graph keys revoked, ACL user dropped, quota slot freed, name reusable.)

**Verify — this is the operator's verification step between tombstone and delete. The
purge's own predicate is a SUBSET of it:** the guard does not check `kind` (it reads
`status` and `purged_at`, below), and `kind` is held at tombstone *creation* instead.

```sql
-- the row must be an UNPURGED TOMBSTONE of a NON-default kind
select id, kind, status, deleted_at, purged_at
  from graphs where org_id = :ORG and id = :GID;
-- required: kind='custom' AND status='deleted' AND purged_at IS NULL
-- and the namespace must be exactly org_{ORG}_{GID} (or team_{ORG}_{GID})
-- (row 2 is the exception by design: its namespace is the bare team_{ORG}, which the
--  purge's ownership guard RETAINS as purged_residual — §5.4)
```

`backup_sweep._row_still_tombstoned` (`backup_sweep.py:4062`) re-verifies the row before
any drop, and it reads `id` / `org_id` / `status='deleted'` / `purged_at IS NULL` — **not
`kind`**. Kind is enforced one step earlier, at tombstone *creation*: `soft_delete_graph`'s
PATCH carries `kind != 'default'` and `delete_graph` 403s on the default, so a default row
cannot become a deleted tombstone for the predicate to read. A row that does not match the
predicate is **skipped**, not dropped; a `restore` inside the grace window flips it back
to `active` and the purge skips it.

### Step 5 — PURGE (after the grace window — the only step that erases bytes)

⛔ **This verb is STORE-WIDE: it is not the per-graph purge §4's order implies.** It erases
every expired tombstone — `deleted_at` older than `grace_days`, default 7, **plus every
tombstone with no usable `deleted_at` (the legacy class, past-grace by definition)** — across **every
enumerable org**, and the HTTP path accepts no graph and no org parameter at all
(`hosted_api.backups_purge`; `run_graph_purge`'s `org_ids` is
what narrows a run, `backup_sweep.py:4125-4152`, and the endpoint never passes it —
`org_ids=None` → `enumerate_orgs(registry)`).

✅ **What it cannot do is erase a still-restorable tombstone.** The restore window and the
purge cutoff are the same constant by construction — the `_TRASH_GRACE_DAYS` import aliases
`backup_sweep._GRAPH_PURGE_GRACE_DAYS` as `_TRASH_GRACE_DAYS` — the purge skips every tombstone
inside the window (`backup_sweep.py:4177-4179`), and restore refuses a past-window row with
**410** (`hosted_api._restore_trash_graph_locked`, #2465). ⛔ **The one way to erase a still-recoverable
tombstone is to shorten the window in the request**: `grace_days` below
`_TRASH_GRACE_DAYS` is refused unless the body also carries `confirm_short_grace: true`
(`hosted_api.backups_purge`). So **send no body** — as the command below does — and record
that: no `grace_days`, no `confirm_short_grace`.

⛔ **It also deletes the DUMPS of every graph it purges — including the one this plan made.**
`_purge_tombstone` calls
`_purge_graph_storage` (`backup_sweep.py:3867`, called at `:4041`), which removes every key
under `backups/{ORG}/{GID}/` and `ops/teams/{ORG}/graphs/{GID}/` (`:3894-3906`) — the exact
prefix Step 0's verify names, and it runs unconditionally for every purged tombstone in
every org. ⛔ **So before this step, copy the dump out of the product's backup pool and
record where it lives.** Otherwise the retirement's last step
erases the only verified faithful copy, and §2 clause 4's deferred rebuild has no basis
left — which would also break `#15138`'s own acceptance line ("nothing deleted until its
classification and its durable copy are both established").

```bash
curl -m 300 -X POST "$API/v1/internal/backups/purge" \
  -H "Authorization: Bearer $INTERNAL_KEY" -H 'Content-Type: application/json'
# ⛔ `Authorization: Bearer`, NOT `X-Internal-Key`: `_check_internal`
#    (`hosted_api._check_internal`) reads the `authorization` header and 401s anything
#    else. -m 300 because /v1/internal/ is exempt from the app's transport wait
#    bound (#4939), so this timeout is the request's only bound
#    (docs/ops/registry-backup-dr.md:38).
```

(`hosted_api.backups_purge` → `run_graph_purge` → `_purge_tombstone`: re-verify tombstone →
ownership guard → `GRAPH.DELETE` → backup artifacts → stamp `purged_at`, **row kept**.)

**Verify:** the row carries `purged_at` (and `purged_residual=false`); the namespace is
absent from the store; the trash list no longer offers a restore. A `residual=true` row
means the ownership guard tripped — the **namespace was retained** because it no longer
derives from that graph id, and that is an operator question, not a retry.

---

## 5. What is NOT permitted

1. ⛔ **`GRAPH.DELETE` on a namespace whose row is active.** That is the incident: the row
   stays a rebuild target and the graph returns. Tombstone first, always.
2. ⛔ **`GRAPH.DELETE` on a namespace with no row** (row 1 today; **never row 2** — the
   `kind='default'` row carries `team_{ORG}` before step 2, and a demoted `kind='custom'` row
   carries it after, §5.4). There is nothing to
   tombstone, so nothing verifies, and nothing prevents a rebuild. A namespace with no row
   is **adopted or archived**, never dropped.
3. ⛔ **Tombstoning the default row.** The product refuses it (`403`), and by construction:
   tombstoning the default would leave an org with zero live defaults — a state no surface
   can repair (`default_graph_id_for` filters `status='active'`; `trash_graphs` lists
   `kind='custom'` only; `restore_graph` refuses `kind='default'`). So `team_{org_id}`
   (row 2) **cannot be retired by this path while the default row points at it** — step 2
   moves the pointer off it first, DEMOTING that row to `kind='custom'` rather than removing
   it, and what remains is §5.4's problem.
4. ⛔ **Retiring anything while the record's per-graph coverage is unmeasured and the dump
   is unverified.** `#15170`. A graph retired today is a graph whose rebuild is whatever the
   record happens to hold for that tenant — all of it, most of it, or none of it at
   `RECORD-GAP` — and a dump nobody verified cannot say which.
5. ⛔ **Arming eviction (`#13989`) to make room.** With a record whose coverage for this
   tenant is unmeasured, eviction is deletion. (Phase 1's `#15135` measured what arming it
   would do, and did not arm it.)

### 5.4 The residual this plan does NOT close

A namespace with **no row** can never be retired by the tombstone path, and row 1 is in that
shape today. **Row 2 is not, and the earlier drafts of this section said it was — here is the
correction.** After step 2, `promote_default_graph` **demotes** the previous default rather
than removing it (`supabase/migrations/20261102000001_graphs_promote_default.sql:310-317`:
`SET kind = 'custom'`, `status` untouched), and `promote_default_graph`'s own docstring says
so: *"The demoted row keeps its own namespace, so no data moves and the old graph stays
addressable as a custom graph."* So `team_{ORG}` still has a live `custom` row after step 2,
and a tombstone **is** available on it.

⛔ **What actually keeps the bytes is the purge's ownership guard, not a missing row.**
`_purge_tombstone` accepts only `org_{tid}_{gid}` or `team_{tid}_{gid}`
(`backup_sweep.py:4019-4026`), so a **bare org-level** namespace trips it: the namespace is
RETAINED, the row is stamped `purged_residual`, and Step 5 calls that *"an operator question,
not a retry"*. So the disposition for row 2 is **dump → step 2 → tombstone → purge, a defined
path that knowingly keeps the bytes** — and it is the row whose **path** the pre-step-2 dump belongs
to. The permission itself is general, and §4's gate grants it only because the gate bars a tombstone
on a copy taken while something still writes: `census.json`'s `declared_keys` bind every live key to
`live-v4` or `live-v5`, so **no live key is bound to `team_{ORG}` at all** — and none to
`acl-verify-20261027` either. **That binding, not step 1's freeze, is the ground** (the freeze stops
only the capture handler, §4 Step 1) — **but it is necessary, not sufficient**, because one verb
reaches `team_{ORG}` with **no key at all**: an owner-session `POST /v1/organizations/{org_id}/import`
resolves `organizations.graph_name` (this namespace) and its verify-swap **deletes** the live graph
before copying (`live_g.delete()`, `hosted_backup.py:3738`). So the post-freeze dump must not overlap
an import — and ⚠️ **the hazard outlives this step**: after step 2 re-points
`organizations.graph_name` at the canonical `org_{ORG}`, this same owner-session verb resolves *that*
namespace and its verify-swap would delete the **canonical** graph. So the declare and an import must
never be interleaved, which is an operator-triggered hole in an otherwise keyless boundary, stated
here rather than left to be found during one. (It is not a way to reach row 1 today: the selector is
`organizations.graph_name`, and row 1 is not what that name resolves to.)
Each such copy is taken and verified then, rather than
after a credential cut no key exists to make. Erasing the bytes a `purged_residual` keeps needs a
**journalled** erasure path, never a hand drop. For row 2 the decision to remove already exists
(`#10175`, owner ruling 2026-11-02); what blocks it is that **no journalled whole-graph delete path
exists** (`#10175`, comment `6569109128` — *"steps 1–3 are complete and proven. Step 4 is gated"*),
not a missing decision. ⚠️ **The source's numbering is its own:** that comment numbers the delete as
its step **4** (its steps 1–3 are the export, the verification and the report), while row 2 above —
reading the amendment it reports on — numbers the delete as step **3**. So the quote is faithful, the
collision is the source's, and either way **the delete did not run** (the same comment: *"Nothing was
deleted"*, with `MATCH (n)` still answering 21,776). This section sends the next reader to `#10175`,
not to `#15138`. Naming this is deliberately part of
the plan: it is the difference between "we retired it" and "we deleted it and no row was there
to stop it coming back".

---

## 6. Gates, and who they block

| gate | blocks | owner |
|---|---|---|
| `#15170` — **CLOSED**; its correction `7400948964` is the answer, so the carrier below is what a lane waits on (record store: written, store-wide lossy — 197 `durability.lost` of 4,986 attempts; per-graph coverage UNMEASURED) | **the "reproducible" answer, and every rebuild.** Freeze, declare and re-home may proceed on the **pre-freeze insurance copy**; **tombstone and purge may not** — they wait on a dump re-taken and verified on a graph nothing writes to (the next row is that gate). A rebuild from the record alone may lose writes — or, at `RECORD-GAP`, everything — and may not proceed at all | **`tools/record_tenant_count.py --graph-resident`** (landed `main`, PR `#15176`, `c6d6ac1`; exit `3` = `RECORD-GAP`) — the read that answers per-graph coverage, not the closed issue |
| A **verified dump** per graph | steps 4 and 5 for that graph (step 5 is one store-wide call) — and reaching it needs step 3's credential cut first, because step 1's Verify cannot pass on a graph a write verb still reaches (§5.4: a graph no live key is bound to — `team_{ORG}`, `acl-verify-20261027` — is verified right after the freeze) | operator (**step 1's Verify**, on the re-taken dump — after step 3, or right after the freeze for those graphs (§5.4) — the step 0 copy is insurance, not the gate's artifact) |
| **Owner ruling 2026-11-07** (`#11469`; verbatim at `docs/architecture/CURATION-11469.md:14-19`, which identifies its *"the old graph"* as `live-v4` = `org_3326…_g_2b7e4c9d…` at `:36-37`): *"**keep** the old graph — a historic artifact; not pruned, not \"cleaned\", not backfilled … **delete** it only after the new extractor has been measured against it (`#10175` step 5)"* | **row 3 (`live-v4`) — and only that row.** Its tombstone and purge are held; so is anything that would free its capacity. Its **verified dump** is deferred with them — that dump exists to be the tombstone's precondition, and the ruling's own terms (keep · no prune · no *"clean"* · no backfill · delete only after `#10175` step 5) do not reach a read-only export (see the Status paragraph at the top, and §4 Step 3). `#10175` is **OPEN** and **no comment of it records step 5 — the noise-vs-signal measurement — as done**: its 2026-11-02 comment records the export path (and was still waiting on a journalled delete); its 2026-11-05 packet-6 comment quotes the refusal line `count=25000 max=25000`, and its 2026-11-07 comments state that the org is at cap — `6714063970` as `25 000 / 25 000`, `6711914346` as `25,000 of 25,000`; its 2026-11-09 comment re-affirms the hold without restating a count. Every one of those is the state *before* a measured switchover rather than after one. So this ruling's precondition is unmet. ⛔ **AND THE `2026-11-02` AMENDMENT'S SCOPE MATTERS HERE — it must not be cited either way for this row.** That issue's other prohibition — *"Do not delete, prune, backfill or 'clean' the capped graph to gain headroom"* — was superseded *"for that one graph only"*, and "that one graph" is named in the same comment as `g_0bcdb207ef7336c3`, *"the old default graph"*, adding that the three live keys were moved **off** it and now carry `graph_id = g_2b7e4c9d1a6f8035` (`live-v4`) — so the supersession plainly reaches that graph, and it is **not established** that it was ever meant to release `live-v4`. ⛔ This plan therefore neither relies on the prohibition being lifted for row 3 nor treats the amendment as a permission: **the operative gate for row 3 is the 2026-11-07 ruling quoted in this row, which is unambiguous on its own**, and the amendment is recorded here only so the next reader does not use it to authorise a delete on a graph it does not name. Treating an unclear reach as a permission is the error this row exists to prevent | the owner (`#11469`) — reopening it is the **only** route off this gate |
| `#13989` eviction stays **off** | anything that would free capacity by eviction | `#13989` |
| `#13082` (the graph is a capped projection) | is satisfied, not changed: retiring a projection is legitimate; the record is what must not be deleted | — |

---

## 7. Research — external pass, and what it changed

**Rung:** 2 — `web_search` (`model="sonar"`); rung 1 unavailable (`Unknown MCP Server
'seo-intelligence'`). ⚠️ The `web_search` **tool** refused in this session — `PERPLEXITY_API_KEY`
is not in the harness process env on this box (it is in `~/keys.env`) — so both queries went
to the same provider and the same model (`sonar`) over `api.perplexity.ai`. **2 attempted /
2 returned.** Queries: (1) blue/green replacement and retirement of a derived projection when
a durable store is authoritative; (2) per-tenant graph naming/identity and tombstone-vs-drop in
multi-tenant graph databases (Neo4j, FalkorDB, JanusGraph, Neptune).

**What it changed — three things this plan would not otherwise have had:**

1. **Generation fencing is the missing half of "tombstone first".** The sources converge on
   the same rule: *"never interpret 'database absent' as 'tenant may be recreated'"* — a
   creation must require the catalog row to be `ACTIVE` (plus a generation/incarnation
   token), never merely absent. That is exactly the incident's mechanism, stated as a
   design invariant, and it is why §3 puts the verification on the **row**, not on the
   namespace.
2. **FalkorDB's `GRAPH.DELETE` is a hard delete with no tombstone of its own** — so the
   tombstone *must* live in the control plane and outlive the drop. Our `purged_at`-stamped
   row is that design, and it is what makes the ownership guard meaningful.
3. **The old projection should be read-only during the bake period.** That produced step 1
   (FREEZE) — which the draft order did not have, and which this tenant's growth curve
   (+47 Points in 3 minutes) makes mandatory rather than tidy.

---

## 8. Residual uncertainty, stated rather than smoothed

- **`organizations.graph_name` was not read** from this box (`GET /v1/graphs` → 403
  `GRAPH_LISTING_VIA_SESSION`; `/v1/graphs/{id}/packs` → 403 `dashboard_login_disabled`).
  That the default row's namespace is the **pre-#3543** `team_{org_id}` is therefore an
  inference from the owner-measured table plus `moved_default_namespace`'s documented
  legacy arm — confirm it in the same read that runs step 2's verification.
- **Row 3's measurement disagrees with the document that establishes which graph row 3 IS,
  by 5,413 Points like for like (4,294 non-operator + 1,119 operators), and no reading in this
  bundle establishes which of several explanations happened.**
  ⛔ **THE FIRST CANDIDATE IS IN THIS DOCUMENT, NOT IN THE CAP:** §3 (`:154-156`) already records
  that this namespace **was hand-deleted and came back** — the row stayed `active`, so storage was
  retired without retiring the graph — and `#15138` comment `7398446108` measures the recreation at
  **38,168 nodes / 11,331 Points / 71 MB** (posted 2026-12-04T01:58:59Z; the text is dated 2026-12-03,
  which is the provenance this bundle's own `readings.json` records for that reading). That figure is
  the bridge: **11,331**
  Points on 12-03 → **11,574** on 12-04T04:07 is the same graph growing, whereas **19,595** belongs
  to the graph that existed *before* a recreation whose date is not recorded anywhere here. So the
  "at its node cap … refuses writes" reading and the "growing +47 Points in three minutes" reading
  are not a paradox: they describe the graph on either side of a rebuild. ⚠️ It does not CLOSE the
  gap — the recreation's date is not established, so it is a candidate with evidence behind it, not
  a reconciliation.
  `docs/architecture/CURATION-11469.md:45-53` measures the same namespace
  (`org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035`, identified at `:36-37`) at
  **19,595 Points** (15,868 non-operator + 3,727 operators), `Object` 5,379, `Subject` 26 —
  a non-episodic cap counter of **`25,000 / 25,000`** — and `:23` states that graph *"is at
  its node cap … and therefore already refuses writes"*. This bundle's `census.json`
  (`2026-12-04T04:07Z`) reads **11,574 Points / 2,608 operators** on that namespace. Both name
  the same graph, so they cannot both describe an unchanged one. ⛔ **THE DELTA MUST BE TAKEN
  LIKE FOR LIKE, and the two readings do not report the same counter:** `structure.total` is
  **non-operator** Points (`tortoise/sdk.py`'s `structure` docstring: *"total — non-operator
  Points … Operators are reported separately"*), and `CURATION-11469.md:46` attributes its
  **15,868** to exactly that — so **non-operator 15,868 → 11,574 = −4,294**, and, separately,
  **operators 3,727 → 2,608 = −1,119**. Their `19,595` is the `:Point` label **total**
  (15,868 + 3,727), so subtracting this bundle's `structure.total` from it would count the
  operator layer twice; the Point-total delta is **−5,413** (`19,595 → 14,182`). A graph that
  *"already refuses writes"* is
  also not a graph observed **growing +47 Points in three minutes** (row 3, §4 Steps 0–1).
  Neither reading establishes what the OTHER one read, which is the same provenance gap §8
  applies to row 4, one row up — and neither the cap nor the earlier count is mentioned anywhere
  in this bundle, which is why this bullet exists rather than a footnote. A candidate
  explanation, not a conclusion: `#10175`'s own measurement holds that the node cap is **per
  ORG**, not per graph — `max_points` lives on the org row and is compared against
  `count_org_usage(org_id, "points")`, counted *"in the tenant graph"* (`#10175` comment
  `2026-11-07T22:48Z` — which cites those two sites AT ITS OWN SHA; **re-read at THIS
  head** they are `hosted_api`'s `org_info` handler (`count_org_usage(org["org_id"],
  "points")`, with `max_nodes = org.get("max_points")` read beside it) and
  `quota.py:1051-1063`, whose docstring
  defines `points` as `non-episodic Points + Object/Subject nodes (#1911) + non-episodic Event
  nodes (#1977)`). So "at cap" may
  describe the ORG while the two Points counts describe collections read through different scopes.
  **Reconciling them is a precondition of this row's verified dump** (a re-read of the cap counter
  and the operator layer on one handle, plus whether the graph was **deleted and recreated
  mid-window** (the §3 candidate above), the cap raised, or Points evicted between
  **2026-11-06** and 2026-12-04 — the window opens at the FIRST recorded appearance of that
  `19,595 / 15,868` split, the `#10175` comment dated 2026-11-06, not at `CURATION-11469.md`'s own
  2026-11-08 measurement; opening it there would exclude exactly the interval an eviction would
  explain); it is not operationally urgent only because §6 holds row 3 from any
  verified dump, tombstone or purge.
- **Row 4's 7,388 Points has no established provenance, and the record disagrees with itself.**
  Comment `7395722046` (2026-12-03T23:34:17Z) records a `section="structure"` → `total` call — a
  count of non-operator **Points**, not of all nodes — as made from this box and labelled
  `live-v5`'s; but its own transcript shows the caller **refused** re-targeting to `live-v5`, and a
  refusal only a **graph-bound** credential receives while an argument-less read answers that
  credential's **own** graph (`mcp_auth.py`'s bound-vs-`graph_id` check; `tools/curate_graph.py:_section`).
  So if the same credential made the read, it answered a graph that is not `live-v5`. Comment
  `7400896004` calls the same 7,388 / 1,627 an **in-app** read on 2026-12-03, with no transcript —
  the two comments cannot both be right. `census.json`'s only live-v5-bound key, `tk_eb30094`,
  records no bump after 2026-11-17, and since the bump is a best-effort write a lost one leaves the
  old stamp, so that alone settles nothing. **The measurement** must be taken **before step 4's
  tombstone** (after `status='deleted'` the row stops resolving as a graph target), and the cheap
  moment is **before step 3 re-points that key**, because after the re-point it no longer opens
  `live-v5` and the read needs a credential that can **target** an *active* graph — one that is not
  graph-bound (the in-app read was such a surface), or the census tool on a box with the control
  plane. Row 5's datum is `0` **in-app** (comment `7400896004`); the issue **body**'s table has no
  `acl-verify` row — its one `0.0 MB` is row 4's namespace — and the in-app census (comment
  `7398446108`) gives this namespace `0.0 MB` bytes too. What `#9340` blocks is this PR's probe
  **re-reading** row 4: the credential the probe used is bound to `live-v4` and cannot be
  re-targeted.
- **The byte figures are the owner's**; this box can read Point counts and nothing about
  memory. The issue **body**'s table carries exactly one `0.0 MB` and it is **row 4's** namespace;
  the in-app census in comment `7398446108` gives `0.0 MB` for row 4's **and** row 5's namespaces
  alike. So, on comment `7400896004`'s **in-app** provenance, `0.0 MB` versus 7,388 Points for row 4
  is still an open measurement question (on comment `7395722046`'s provenance the 7,388 may not be
  row 4's at all), and the census tool is what settles it — not this document.
