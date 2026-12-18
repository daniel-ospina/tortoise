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
**freeze, declare and the key revocation** may proceed on the pre-freeze insurance copy (Step 0).
For **`live-v4` only**, the **verified dump** is deferred too — **not** because the ruling's terms
reach a read-only export (they do not: it forbids a prune, a *"clean"*, a backfill and a delete
before `#10175` step 5), but because that dump exists to be the **tombstone's** precondition and the
tombstone is held. It stays takeable at any later point: the freeze and the revocation of its keys
leave a graph nothing writes to, which is exactly what a verifiable dump needs. ⛔ **None of them
"proceed now" from this box, but not for one single reason.** The freeze, the declare and the key
revocation are control-plane writes, and §9.3 **measured** `PATCH /v1/graphs/{id}` answering
`403 dashboard_login_disabled` — **one payload**: `DELETE /v1/graphs/{id}` and
`POST /v1/graphs/{id}/promote` take the same dependency with `gate_key_login=True` and are `403`
**by code, not by a second probe** (`hosted_api.py:11852,11892`). The same holds for the other two
verbs in this set — the Step 3 revocation, `DELETE /v1/team/keys/{id}` (`revoke_api_key` → the same
gated `get_current_org_session`, `hosted_api.py:22615`), and the *mint*, `POST /v1/team/keys`: **no
probe exercised either**, so both are `403` **by code** (bundle §4 records the one `PATCH` payload).
The **Step 0 insurance copy is a different
blocker entirely**: it is an in-app `run_backup_sweep(db=…, registry=…, storage=…, config=…)` call
(§4 Step 0), not a bearer key and not a control-plane write, so no `dashboard_key_login` flip makes
it runnable — it needs a box holding the data-plane handle. §9.4's switch gates the first group;
what §6's gate permits is a question about the *decision*, which is independent of both.

Measurement behind it: `docs/evidence/15138-topology-census-20261204/` (what was
measured, with the refusal text for everything that could not be). Resolver and census
tool: PR `#15141`.

> ⛔ **CORRECTED 2026-12-05 — the canonical graph is `live-v4` (`g_2b7e4c9d1a6f8035`),
> NOT `org_{org_id}`. §9 below supersedes §1 row 1 and §2 clause 1, and the per-namespace
> fate in both is replaced by §9.1.** The record, read through the tenant GUC
> (`#15170`/`#15176`), holds **214,810 points for `live-v4`**, 7 for `live-v5`, and **0**
> for `org_{org}` / `team_{org}` / `acl-verify`.
>
> **Where that 214,810 comes from, and what it is not.** It is a `point` count for
> `g_2b7e4c9d1a6f8035`, taken **through the tenant GUC** on **2026-12-04** — the axis an ad-hoc
> read cannot reach at all (an unset GUC answers `0` on a populated record,
> `#15170`/`#15176`), and a **proper subset** of the `node_identity` axis
> `tools/record_tenant_count.py --graph-resident` judges: that tool takes the GRAPH's residency as a
> **supplied operand** and counts the record over six labels (Point, Event, Subject, Object, Source,
> Session), so `rows < resident` is the verdict it can speak and a `point`-only count is not it.
> Two limits are recorded rather than
> smoothed: the reading's instant is known only to the day (the audit trail in `#15138`'s
> `2026-12-05T05:21Z` comment carries no minute), and the 2026-12-05 door-matrix probe wrote **+4**
> confirmed rows to this graph afterwards, so a re-read today is expected to differ by at least
> those (`docs/evidence/15138-live-door-matrix-20261205/README.md` §3.1). Re-derive it before
> relying on the exact integer: `#15138`'s own rule for the `.record` block is *"cite the instant,
> not the number"* (`record-health-20261204T045247Z.json` `_note`). Under `#13082` the graph is a capped
> projection **of the record**, so a namespace with 86 MB and zero record rows is
> **unbacked legacy** — declaring it canonical (as §1/§2 did) would make the product's one
> memory instance a namespace the record cannot reproduce. **The correction reaches further than those two places**, and this is
> where it is named so a reader does not have to find them: §1.1's *former* “step 2 stops the
> divergence”, which that section now corrects in place — step 2 stops it for `live-v4`/`team_{ORG}`,
> while the bare `org_{ORG}` never becomes swept (and the corrected paragraph says exactly that, so the
> phrase is quoted as superseded history, not as live text) — Step 0's
> default-entry namespace note and its “a dump that follows the sweep alone” line, **Step 2**
> (now `POST /v1/graphs/g_2b7e4c9d1a6f8035/promote` — no synthetic row, no allocator seed,
> no ACL residual), **Step 3** (now one key, `tk_eb30094`), and §5.4's `import_org` hazard
> (which now resolves `live-v4`'s namespace, i.e. the canonical graph, not the unbacked one).
>
> **Live state measured the same day** (`docs/evidence/15138-live-door-matrix-20261205/`):
> the meter reads **334 MB** against a **153 MB** hard stop on the plan the `402`
> payload names (`Builder`), so the tenant is 2.2× the 153 MB hard stop; ⛔ **`pro` is
> NOT a second tier** — it is the internal key of the SAME tier (`pricing.py:105`,
> `"pro": "Builder"`; `allowance_gate._plan_phrase` renders `limits["tier"]` through
> the display-name map into the `402`'s "on the Builder plan", #4336), and
> `tortoise_check_connection` reports that same `tier` field (`sdk.py:53271`). What
> differs is the RESOURCE each payload carries — that call's `plan` block is `points`
> (40,622 / 100,000), the `402`'s is `graph_storage` (334 / 153) — so read the two as
> two resources on ONE tier, never as two plan names; the REST points door and the MCP `items=` ingest arm are **refused**
> (`402` / `-32006`); the MCP point-create door is **served with the derived-cache fold
> declined** (`#13829` — verified as: the four probe writes added **0** to the projection, while
> `total` moved `28840 → 28842` over five minutes on writers this lane did not observe); the
> session-capture door is **not gated by `graph_storage` at all**; and the four lifecycle verbs this
> plan needs (13 handlers take `get_current_org_session`; these are the ones that matter here) —
> `PATCH /v1/graphs/{id}` (Step 1), `promote` (Step 2), `DELETE /v1/team/keys/{id}` (Step 3's
> revocation), `DELETE /v1/graphs/{id}` (Step 4) — are closed to API-key auth on this org: `PATCH`
> **measured** `403 dashboard_login_disabled`, the other three the same gate **by code, not by probe**.
> The key **mint**, `POST /v1/team/keys`, is behind the same gate and is a fifth by-code verb — listed
> because it is the obvious alternative Step 3 offers, not because this lane performs it (it does not:
> §4 Step 3 says so). Step 0's copy is not a control-plane write at all. ⛔ **Graph creation, `POST /v1/organizations/{id}/graphs`, is NOT behind this flag** and an
> earlier cut of this list wrongly included it — see §9.3. §9.4 names the single switch that unblocks
> the rest.

---

## 1. The classification — per graph, four facts and a fate

"Reproducible from the record" is the column everything else turns on. **The answer is
`no` for every graph measured to hold data — and `not established` for the one whose only
datum is `0` — but not because the record is empty.** `#15170` **corrected
its own 0-row reading** on 2026-12-04T04:12:41Z: that count was an *unscoped* read through
the tenancy boundary (the `app.current_org_id` GUC is set through ONE seam,
`record_projection.scope_connection` — the two record doors and the in-tree readers and `tools/`
that drive the same seam — so a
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
| 1 | `org_3326a01ea34ae595d84de5d8f9` | *(none — org-SDK default)* | **no row** | **86 MB** (owner-measured inside the app); the namespace an **org-wide** credential opens (`hosted_api._data_graph_name` → `hosted_api._graph_name_for_namespace` = `org_{org_id}`) | **no** | ⛔ **NOT CANONICAL — corrected 2026-12-05 (§9).** The record holds **0 rows** for it: it is **unbacked legacy**, and a fresh projection of it would be empty. Fate: **dump now; NO retirement path exists in this plan** (§5.4: no row means no tombstone, and a hand drop is forbidden — §9.1 records it as *left standing, not declared*). It must not be declared. |
| 2 | `team_3326a01ea34ae595d84de5d8f9` | *(the `default` row's namespace)* | `default` (`g_0bcdb207ef7336c3`) | **36 MB**; the **pre-#3543** org-level spelling, still stored because no data migration rewrote it | **no** | **Legacy residue.** No background writer targets it and no live key from this fleet is bound to it — ⚠️ **but one keyless, owner-session verb still replaces it wholesale**, so "not the write target" is true of *writers*, not of effects: `POST /v1/organizations/{org_id}/import` (`hosted_api.import_org`, owner-session only) resolves `organizations.graph_name` verbatim through `org_graph_name` (`backup_sweep.py:1245-1274`) — which §1.1 records as **this** namespace — and runs `_restore_into_temp_verify_swap`, whose flow **deletes the live graph** before copying (`live_g.delete()`, `hosted_backup.py:3769`; the site §3 censuses as "the disaster-recovery swap"). §5.4 states the consequence for the dump. **Not retirable while the default row points at it** (§5 item 3). After step 2 that row is DEMOTED — `kind='custom'`, still `active`, still declaring `team_{ORG}` — so the tombstone path is open on it, but the purge's ownership guard retains a bare org-level namespace and stamps `purged_residual` (§5.4). ⛔ **AND THE OWNER HAS ALREADY DECIDED THIS ROW'S DISPOSITION — it is not waiting on one:** on **2026-11-02** (`#10175`, first comment) the owner directed that `g_0bcdb207ef7336c3` be **exported to a local file, verified by count, then removed**, and that ruling *"SUPERSEDES the earlier prohibition … for that one graph only"*. Its **export and count-verification are done and verified**; its **journalled delete did not run** — the amendment's own procedure numbers the delete as step 3 and the report as step 4, so naming "steps 1–3" would assert the delete — which is why nothing was deleted and the graph still answered `MATCH (n)` = 21,776 at that time, with the export's path, byte counts and sha256s recorded in `#10175`'s follow-up comment. So read this row as *"the decision exists; this document's tombstone path is not the verb that executes it"* — not as *"a decision is still needed"*. |
| 3 | `org_3326…_g_2b7e4c9d1a6f8035` | `live-v4` (`g_2b7e4c9d1a6f8035`) | custom, **active** | **11,574 non-operator Points / 2,608 operators** (14,182 Point-label total), and **growing while measured** (+47 Points in 3 min, 04:01Z → 04:04Z; +64 from `04:01Z` to the last reading, `04:07:52Z`, ≈7 min); the graph the MCP credential in use from this box is bound to (`tt_e7dbea6`; `tk_f397e3f` and `tt_a889230` are bound here too, and `tk_eb30094` is bound to `live-v5`, row 4) | **no** | ⛔ **HELD — not retired by this plan** (owner ruling 2026-11-07, `#11469`; §6's table is the gate): freeze → declare (promote) → revoke its keys may be **prepared**, but that graph's **tombstone and purge do not run** until `#10175` step 5 has — and its **verified dump** is deferred with them because it is the tombstone's *precondition*, **not** because the ruling's terms reach a read-only export (§6's row-3 cell and the Status paragraph say the same; §4 Step 3 gives the mechanism). The fleet's live memory: the only row **observed growing while measured**, which is why it is the noise sample the new architecture is justified against and the loss nobody can reconstruct — though the delete is not irreversible *only* here (row 1 holds data too, and `live-v5` is writable by a live key though its content is unmeasured). ⛔ **And this row's own figures do not reconcile with `#11469`'s reading of the SAME namespace — read §8's row-3 bullet before treating either as this row's content.** |
| 4 | `org_3326…_g_311d79c684de4d0e8953d189ed` | `live-v5` (`g_311d79c684de4d0e8953d189ed`) | custom, active | 7,388 **Points** / 1,627 operators from a `section="structure"` → `total` call reported in `#15138` comment `7395722046` (2026-12-03T23:34:17Z) as made from this box (its NODE count was not measured), ⛔ **but which graph that call read is NOT established**: phase 1 credited it to `tk_eb30094`, whose `last_used_at` is **2026-11-17**, 16 days earlier (`census.json` `declared_keys`; the bump is a best-effort write, so a lost one leaves an old stamp), and the same comment's own transcript shows its caller *refused* re-targeting to `live-v5` — while a second comment (`7400896004`) calls the same figures an **in-app** reading (§8). **This PR's probe could not re-read `live-v5` at all**: the credential the probe used is bound to `live-v4` and `#9340` refuses re-targeting (§8) | **no** | **Freeze → revoke its key → verified dump → tombstone → purge.** Test residue by name, but no reading recorded here establishes what it holds, so it cannot be called "empty" — the verified dump is what settles it. |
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

⇒ **The sweep's default entry dumps 36 MB and the meter's total omits the 86 MB, and the
largest unbacked chunk — 86 MB — sits in a namespace neither of them names.**
This is the "backup of nothing" class, live. It is a **durability** finding, so it outranks
the tidy-up, and it makes two steps of §4 mandatory rather than tidy: step 0 must dump
`org_{ORG}` **explicitly**, and step 2 fixes the *declared* side for the graph that becomes
canonical.
⛔ **`org_{ORG}` never becomes swept, and the earlier revision of this paragraph promised it
would.** `_sweep_graph_list` enumerates `organizations.graph_name` plus the active `graphs`
rows; under the corrected step 2 the pointer names `live-v4`'s namespace, and no row ever
names the bare `org_{ORG}` — a namespace with no row has no entry at all. So the by-name dump
of step 0 is not a stopgap: it is the only copy that namespace will ever have.

⚠️ PR `#15141` does **not** close this: it makes `org_graph_name` / `_sweep_graph_list`
*validate* the name they resolve (id-shaped → fail closed). It does not change **which** name
they resolve, and it should not — "read the org's declared storage key" is the right rule once
the key is correct.

---

## 2. The decision: **(C) hybrid — canonicalise the locator onto the RECORD-BACKED graph (`live-v4`)**

> ⛔ **SUPERSEDED IN PART (2026-12-05, §9).** This section's *method* — canonicalise the
> locator, do not migrate tenant data, never declare a namespace the record cannot
> reproduce — is unchanged. Its *target* was `org_{org_id}`; the measured record says
> `live-v4`. Read every `org_{org_id}` below as `live-v4`, and read §9.1 as the authority.
> The paragraph's argument against (B) survives and is now stronger (§9.1: a fresh graph
> has a fresh id, and the record is keyed `(org_id, graph_id)` — so a fresh instance has
> **zero** record rows by construction).

Not (A) "pick a scheme and migrate the data": with `live-v4` as the target there is also
nothing to migrate — its data is already in the namespace its own row declares, and the
record already files it under its graph id. Not (B) "one clean graph, rebuilt": **a fresh
graph has a fresh id, the record is keyed `(org_id, graph_id)`, so a fresh instance has zero
record rows by construction** (§9.1) — and the record itself is written but store-wide lossy
(197 `durability.lost` of 4,986 attempts at 2026-12-04T04:52:47Z) with **no per-graph coverage
measurement at all**, so even a re-*projection* re-projects whatever the record happens to
hold for that tenant — all of it, or none of it (`RECORD-GAP`). (B) is not a choice that is
expensive; it is a choice whose fidelity nobody has measured, into a graph the record cannot
naturally reach.

**The decision, in four clauses:**

1. **The canonical graph is `live-v4` (`g_2b7e4c9d1a6f8035`, namespace
   `org_{org_id}_g_2b7e4c9d1a6f8035`)** — the only graph the record covers (214,810 points;
   the reading's provenance and its `+4`-row caveat are in the note under the CORRECTED
   2026-12-05 blockquote at the top of this document)
   and the one every fleet key **in active use** is bound to (the `live-v4` trio; the fourth
   live graph-bound key, `tk_eb30094`, sits on `live-v5` — §4 Step 3) — and the control plane must **declare
   it** (promote it to `kind='default'`) rather than derive `org_{org_id}`. One name, one
   place, no tenant-data migration, no deletion. ⛔ Corrected 2026-12-05; §9.1 is the
   authority and §9.4 names the verb that performs it.
2. **The retirable set is TWO of the three custom test graphs** (`acl-verify-20261027`,
   `live-v5`), retired by the product's own **tombstone → verify → purge** path, in the order
   §4 gives, each **only after a verified dump** and a **verified revocation** of every key
   bound to it (a key cannot be *re-bound* to the promoted default — §4 Step 3). ⛔ **`live-v4` is NOT in that set, and this plan does not retire it.** A recorded owner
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
*growing*. The row is a **rebuild target**; the namespace is a cache of it. ✅ **Target, and reachable with an explicit
operator confirmation:** the re-projection door still refuses a production-named graph by default
(§9.1's `_assert_test_graph` finding), and `record-restore --confirm-production-graph
<EXACT_GRAPH_NAME>` (PR #16817 / #16802) admits one only on an exact-name operator confirmation —
see §9.1.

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
`live_g.delete()` (`hosted_backup.py:3024`, whose comment two lines above it (`:3022`) reads
"Re-delete, then confirm emptiness by reading the graph"; `:3769`, comment at `:3762`: "delete
live graph then promote the verified temp graph").
(`projection_eviction_shadow --execute` is the second-closest to this plan, which is why §5
item 5 exists.)

---

## 4. The ordered plan

Order is the safety property; each step's verification is the next step's precondition.
`{ORG}` = `3326a01ea34ae595d84de5d8f9`. Step 0 is an in-app `run_backup_sweep(db=…,
registry=…, storage=…, config=…)` call, not a bearer key. Steps 1–4 run with an operator
credential: a `team:manage` key plus `graphs:delete`, and **`keys:manage` for step 3's
`GET /v1/team/keys` and its revocation** (`_require_keys_manage` — a scoped key without `keys:manage` 403s; a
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
#         team_{ORG} BEFORE step 2, org_{ORG}_g_2b7e4c9d1a6f8035 AFTER it); backups/{ORG}/{ts}_{rnd}/… for the
#         by-name copy above — and in every case manifest.graph_name == that namespace,
#         plus the read-back coverage `create_backup` already performed.
#         ⛔ AND THE LABEL PROVES NOTHING BY ITSELF: `manifest.graph_name` is the string the
#            caller passed, so the discriminating leg is the SOURCE — compare the dump's
#            counts against the same handle you passed as `proj.g`:
#              manifest.node_count + manifest.excluded_node_count
#                  == g.query("MATCH (n) RETURN count(n)")      # `g` = the handle passed as `proj.g`
#            ⛔ AND `g` IS THE NAMESPACE, NOT THE BARE ORG SPELLING: use the one this dump's
#            moment names in `organizations.graph_name` above (`:309-310`) — `team_{ORG}` before step 2,
#            `org_{ORG}_g_2b7e4c9d1a6f8035` after it. The bare `org_{ORG}` is §1 row 1's
#            86 MB namespace with no control-plane row, which `run_backup_sweep` never
#            targets, so comparing against it can only manufacture a mismatch.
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
#    organizations.graph_name (= team_{ORG}, then live-v4's namespace after step 2) plus the
#    active `graphs` rows, so the 86 MB bare-org namespace is NOT in its list at ANY step:
#    no row ever names it, and step 2 does not create one.
#    ⛔ And the sweep CANNOT take it even by asking: `run_backup_sweep` has no
#       graph/namespace target argument (its parameters are `db`/`registry`/`storage`/
#       `config`/`org_ids`/`lock_for`/`now`/`mirror`, `backup_sweep.py:3014-3024`) and its list is `_sweep_graph_list`
#       (`backup_sweep.py:1648`) plus `graph_metadata` (`supabase_control.py:4445`, called at
#       `backup_sweep.py:1302`), so a namespace with NO row has no entry at all.
#       The by-name copy is `hosted_backup.create_backup(proj, registry, storage,
#       org_id=ORG, graph_name="org_{ORG}")` (hosted_backup.py:2409) — the same function
#       the sweep itself calls (backup_sweep.py:2194). Omitting `graph_id` keeps the
#       LEGACY FLAT key shape `backups/{ORG}/{ts}_{rnd}/…` (:2355-2356); it encrypts with
#       the configured backup key, writes `manifest.graph_name`, uploads, and reads the
#       artifact back (`verify_ledger`, :2527). ⛔ NOT `dump_graph` (:549) — a pure export:
#       no upload, no manifest, no encryption, no read-back, and its own counts are
#       "never the reference for whether the dump is complete" (:810).
#    ⛔ **AND `graph_name=` IS ONLY A LABEL — `proj.g` IS WHAT GETS READ.** Every byte comes
#       from `dump_graph(proj.g, graph_name=graph_name)` (:2433), and inside it `graph_name`
#       is used solely for error messages and the returned label (:701-803) — no query is
#       scoped by it. The sweep is self-consistent by construction (`proj =
#       SimpleNamespace(g=g)` where `g = db.select_graph(graph_name)`, backup_sweep.py:2189,
#       :1838); an operator's call is NOT. So bind the handle explicitly:
#         g = db.select_graph("org_{ORG}")
#         create_backup(SimpleNamespace(g=g), registry, storage, org_id=ORG, graph_name="org_{ORG}")
#       — and see the verify block: without binding, `manifest.graph_name` echoes whatever
#       string you typed and a dump of `team_{ORG}` would pass every leg.
#    So: the sweep for the rows it can see — which today includes **`live-v4` as an active
#    custom row**, so the canonical graph's bytes ARE covered — PLUS that by-name dump for the
#    bare `org_{ORG}`, the one namespace no row names. A dump that follows the sweep alone
#    backs up the canonical graph AND the 36 MB residue, and silently omits the 86 MB
#    unbacked namespace: the one copy that is nobody's default and no row's namespace.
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
taken here is what lets the declare and the key revocation proceed, and step 1's Verify is why the cut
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
(`hosted_api.list_graphs`) and the SDK's graph list (`sdk.py:52810` `list_memory_graphs`, whose
`:52849` reads `"recording": props.get("recording")`), and none of those gates a
write. A direct write verb (`tortoise_create_point`, an ingest, a diary write) still lands
on a frozen graph. ⛔ **So do not read this step as "the graph is quiet"** — the verify below is
the proof, and a `total` that still moves means a writer this override does not gate, which
has to be cut at the credential (revoke its key — step 3) before any dump can be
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
until the post-cut verification passes**: step 3 revokes every WRITE-capable key bound to a graph
being retired, so such a key no longer answers that graph — while a read-only key writes nothing,
therefore re-opens none of the writes that cut closes, and is the one exception that must SURVIVE
step 3 (it is what reads the post-cut `structure.total`). Revoke it once that reading has passed,
and before step 4's tombstone. ⛔ **This check is what the freeze is graded on, and it moves no
step:** the verified dump is taken after step 3 cuts every remaining writer, with §5.4's carve-out
(a graph no live key is bound to — the bare `team_{ORG}`, and `acl-verify-20261027` — whose copy is
verified after the freeze), so a `total` that still moves is the evidence the cut was
needed, never a licence to call a moving copy verified. That re-taken dump, not the pre-freeze
copy, is the artifact Step 0's gate names and the one the tombstone rests on — post-cut for
every graph that still has a live key bound to it, and post-freeze for the graphs no live key is
bound to (§5.4).

### Step 2 — DECLARE the canonical graph: PROMOTE `live-v4`

Make the org's default pointer — and the row that ends up `kind='default'` — name
`live-v4`'s namespace, `org_{ORG}_g_2b7e4c9d1a6f8035`: the graph the record covers, and the
one every fleet key **in active use** is already bound to (the `live-v4` trio — the fourth live
graph-bound key, `tk_eb30094`, is on `live-v5`, §4 Step 3). One product verb performs the whole move.

```bash
curl -X POST "$API/v1/graphs/g_2b7e4c9d1a6f8035/promote?org_id=$ORG" \
  -H "Authorization: Bearer $OPERATOR_KEY" -H 'Content-Type: application/json' -d '{}'
# needs team:manage (a legacy full-access key passes) — NOT graphs:delete
```

`hosted_api.promote_graph` → `supabase_control.promote_default_graph`, one transaction: it
moves `kind='default'` onto the target row **and** writes the target's namespace into
`organizations.graph_name`, so the published default and the record's `default_graph_id`
agree; the previous default row is demoted to `kind='custom'` with its own namespace
untouched. The promote's guard accepts this target spelling — `org_{org_id}_…`
(`supabase/migrations/20261102000001_graphs_promote_default.sql:288-296`) — and refuses only
the bare `team_{org_id}` / pre-#1903 `org_{name}` shapes.

⛔ **What this step deliberately does NOT do — and the earlier draft of it did.** It does not
create a row whose namespace is the bare `org_{ORG}`, and it does not promote one. That
namespace has **no record rows** (§9.1), so declaring it would make the product's one memory
instance a graph the record cannot reproduce; and a raw operator `graphs` row-write is born
**uncut** (no `record_cursor`), so every record it wrote would be refused `cursor_not_active`
— the seeding/arming dance the earlier draft had to add exists only because its target was a
synthetic row. `live-v4`'s row is a normal, already-cut, already-written graph: no allocator
seed, no by-name dump target, no ACL residual.

**Verify — all four legs agree, with no residual on the four the pointer reaches.** `backup_sweep._sweep_graph_list(cp, ORG)`'s
**default entry**, `graph_metadata(cp, ORG)`'s default row, `hosted_api._data_graph_name(org)`
and `acl_graph_users._graph_namespace(ORG, "g_2b7e4c9d1a6f8035")` must all name
`org_{ORG}_g_2b7e4c9d1a6f8035`. ⛔ **The ACL leg passes FOR FREE on this target** — the reverse
of the residual the earlier draft carried: `_graph_namespace` derives `org_{org}_{gid}`
(`acl_graph_users.py:231`), which *is* the promoted row's namespace, so the `declared=`
argument in the open PR `#15141` is not needed for this tenant. The list ALSO carries the
demoted `team_{ORG}` as a custom row — correct, not a failed verify; §5.4 is where that row is
retired.

⛔ **The record tenant moves with the row, and that is the point.** A promotion sets the org's
`default_graph_id` to the promoted row's id, so an org-wide credential's record writes start
filing under `g_2b7e4c9d1a6f8035` — the id that already holds the tenant's rows. Captures in
flight keep the tenant they were admitted with (the `promote_graph` docstring's own scoping:
the switch is visible to the next request, never to work already admitted). Nothing is copied,
moved or replayed, and the only thing carried across is org-level `:OnboardingState`
(`hosted_api._carry_onboarding_state`), reported as `onboarding_state` in the response.

**Verify the cursor is still ACTIVE — a read, not a seed:**

```bash
uv run python tools/record_allocator_cli.py status --org-id {ORG} --graph-id g_2b7e4c9d1a6f8035
# require "allocates": true. This row has been allocating since the record began writing to it;
# if it does NOT, stop and use the seed → arm order rather than assuming.
```

**Verify the artifact, not just the pointer.** After this step the sweep's default entry dumps
`live-v4` — which the sweep already dumps today as an **active custom row**, so the promotion
changes the default entry's *name*, not whether its bytes are covered. Confirm its manifest
names `org_{ORG}_g_2b7e4c9d1a6f8035`; a green four-leg agreement over a dump of the old name is
still a backup of nothing.

⛔ **THE ONE RESIDUAL THIS STEP CREATES, named rather than left to be discovered: after the promote, the canonical graph is UNBINDABLE.** `hosted_api._ensure_graph_exists` refuses any row whose `kind == 'default'` (`hosted_api.py:21469-21470`, answered `404 Unknown graph` at `:21480`), and it guards **both** key-binding paths — a graph-bound mint (`create_api_key` → `:21990-21991`) and `POST /v1/team/keys/{id}/rotate`, which re-validates the `graph_id` it inherits from the displaced key and never lets the body replace (`:22263`, `:22321-22322`). So the `live-v4` trio keeps **working** (its binding is stored, not re-validated per request) but becomes **un-rotatable**: a lost or leaked fleet credential is replaceable only by an **org-wide key** — the same fallback Step 3 already names for `tk_eb30094`. `GET /v1/graphs` also reports that row's `key_count` as **`0`** (`:36173-36174` short-circuits `kind='default'` before the count), so the Graphs tab shows no keys on the row that holds three; their management path is the API-Keys tab (`GET /v1/team/keys`, unfiltered — the code says exactly this at `:36166-36171`), not the graph row. This does not argue for a different canonical: it is the same invariant (`supabase_control.py:5609-5612`, *"keys are REFUSED a binding to the default graph at admission"*) that makes the trio unable to be **re-homed** either, and Step 3's disposal list already rests on it.

⛔ **THIS STEP IS ONE-WAY FOR THE DEMOTED ROW, and it is stated rather than discovered later.**
The demoted row carries the bare `team_{ORG}`, which the promote's guard refuses as a *target*
(`…promote_default.sql:288-296`), so no product verb promotes it back; its only dispositions
are §5.4's tombstone → purge (which knowingly keeps the bytes as `purged_residual`). Its
pre-step-2 dump is therefore the last copy that row will ever have.

### Step 3 — REVOKE the one key that is on the wrong graph (it cannot be RE-HOMED)

Under the corrected decision this step is **small**, and both of the earlier draft's premises
were wrong: its scope was an artefact of the wrong canonical, and the verb it named does not
exist.

`census.json`'s `declared_keys` lists four live graph-bound keys: `tt_a889230`, `tt_e7dbea6` and
`tk_f397e3f` are bound to **`live-v4` (`g_2b7e4c9d1a6f8035`)** — the canonical graph — and
`tk_eb30094` (`graphs:read`/`graphs:write`, last used 2026-11-17) is bound to **`live-v5`**,
which is being retired. So the `live-v4` trio **stays**; there is nothing to re-home — but Step 2
leaves it **un-rotatable**, which that step names as its one residual.

⛔ **`tk_eb30094` cannot be RE-POINTED, and this is the correction that matters:** binding a key
to a graph goes through `hosted_api._ensure_graph_exists`, whose predicate refuses a row with
`kind == 'default'` and answers `404 Unknown graph` (`hosted_api.py:21469-21470` for the predicate,
`:21480` for the raise; the
`supabase_control.py:5610-5612` docstring states the invariant — *"keys are REFUSED a binding to
the default graph at admission"*). Step 2 makes `live-v4` exactly that row. `POST
/v1/team/keys/{id}/rotate` is not an escape either: it inherits the displaced key's `graph_id`
and **422s on any body-supplied graph** (`hosted_api.py:22229-22239`), inheriting the
displaced key's `graph_id` (`:22263`) and re-validating it at admission (`:22321-22322`). So the
executable dispositions are:

1. **REVOKE `tk_eb30094`** (`DELETE /v1/team/keys/{id}` — needs `keys:manage`), which is what
   makes `live-v5` keyless, and therefore dumpable-and-verifiable, and therefore tombstoneable.
   This is the default, and it loses nothing: a key bound to a graph being retired has no future.
2. **If the fleet still needs that capability, mint an org-wide key instead** — one with **no**
   `graph_id`, which resolves through the org's `default_graph_id` (i.e. the promoted
   `live-v4`) for the record and through `organizations.graph_name` for reads — verified:
   `default_graph_row_for` filters `kind='default' AND status='active'`
   (`supabase_control.py:1297-1298`) and `record_writer.record_tenant_for` consumes it, while
   `_data_graph_name` → `_default_graph_name` → `moved_default_namespace` resolves the read
   side, and the promotion writes `organizations.graph_name` in the same transaction. That is
   a NEW key, not a re-bind, and **this lane does not mint it**: a new credential is an
   operator decision, recorded on `#15138` before it is created.

⛔ **Do not choose "leave it for revocation at `live-v5`'s tombstone."** The earlier draft offered
that as a recorded alternative; it is a dead end on this plan, because a graph with a live bound
key cannot be verified-dumped (the freeze does not gate a direct write verb — Step 1's Verify),
so leaving the key in place blocks the tombstone it would be revoked by. A key left in place is
**not** a cut: it still opens and writes its graph.

**Verify:** `GET /v1/team/keys` shows `tk_eb30094` **revoked** (or absent), and — for the graph
being retired — **no live WRITE-capable key is bound to it**. ⛔ The Step 1 read-only verification
credential is the sole exception where it is bound to this graph: it must survive this step (Step
1's post-cut reading depends on it) and is revoked once that reading has passed, before Step 4's
tombstone — so this Verify and Step 1's cannot be read as requiring opposite states. Then take
`live-v5`'s verified dump (Step 0's gate, post-cut) and proceed. A fleet write can be confirmed to land in
`org_{ORG}_g_2b7e4c9d1a6f8035` with an ingest + read-back, but that round-trip proves the
**canonical path** (already true before this step) — it is not evidence that the key moved,
because no key moves here.

### Step 4 — TOMBSTONE (one graph at a time, lowest risk first)

Order: `acl-verify-20261027` (the rehearsal) → `live-v5` → `team_{ORG}` (§5.4's row 2). Row 2's
tombstone is sequenced **here, after Step 2**, because that namespace *is* the default row's
namespace until the promote moves it (§9.4 item 3) — while its **dump** is taken *before* Step 2
at the `default` prefix (§5.4), so only the tombstone sits in this step. ⛔ **`live-v4` does not
follow.** It is held by a recorded owner ruling, not by this order (§6), so the sequence **stops
before row 3** until that gate opens — a tombstone on row 3 is not a lower-priority item, it is an
item this plan is forbidden to reach.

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
absent from the store; the trash list no longer offers a restore. ⛔ **The bare `team_{ORG}` row of
§5.4 is the by-design exception to the first two clauses:** `_purge_tombstone` accepts only
`org_{tid}_{gid}` / `team_{tid}_{gid}`, so a bare org-level namespace is **RETAINED** and the row is
stamped `purged_residual=true` — that is the guard's **by-design residual arm**, which is what
`_purge_tombstone` returns as `status: residual`, `reason: namespace_ownership_guard`
(`backup_sweep.py:4026-4057`): the guard DID fire, on purpose, for a name that cannot derive from
its graph id. It is not an anomaly and not a retry. Read this Verify as `purged_residual=false` for
every row whose namespace derives from its graph id, and `true`-with-bytes-retained for the bare one.
Any **other** `residual=true` row is the same arm firing on a namespace that no longer derives from
that graph id — the **namespace was retained** — and that is an operator question, not a retry.

---

## 5. What is NOT permitted

1. ⛔ **`GRAPH.DELETE` on a namespace whose row is active.** That is the incident: the row
   stays a rebuild target and the graph returns. Tombstone first, always.
2. ⛔ **`GRAPH.DELETE` on a namespace with no row** (row 1 today; **never row 2** — the
   `kind='default'` row carries `team_{ORG}` before step 2, and a demoted `kind='custom'` row
   carries it after, §5.4). There is nothing to
   tombstone, so nothing verifies, and nothing prevents a rebuild. ⛔ **And it cannot be
   "adopted" either** — adopting means giving it a row, i.e. declaring it, which row 1 forbids
   (0 record rows: §9.1) and Step 2 explicitly does not do. So a namespace with no row (row 1)
   is **archived by a hand-taken dump and left standing, never dropped and not adoptable** —
   §9.1 and §5.4 record it as the one item this plan cannot execute.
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
RETAINED, the row is stamped `purged_residual`, and Step 5 calls that outcome **expected** —
*"It is not an anomaly and not a retry"* — reserving *"that is an operator question, not a
retry"* for a FOREIGN-namespace residual row. So the disposition for row 2 is **dump → step 2 →
tombstone → purge, a defined
path that knowingly keeps the bytes** — and it is the row whose **path** the pre-step-2 dump belongs
to. ⛔ **That order is not interchangeable with §9.4's linear list, and the difference is the
PREFIX:** taken *before* the promote, row 2's dump is the synthesized **default** entry
(`backups/{ORG}/default/…`, §4 Step 0); taken after it the row is `kind='custom'` and the dump is
`backups/{ORG}/{gid}/…` — which Step 5 **deletes** (`_purge_graph_storage` removes exactly
`backups/{org_id}/{graph_id}/` and `ops/teams/{org_id}/graphs/{graph_id}/`, `backup_sweep.py:3894-3896`,
and preserves a bare-name path as `ambiguous_flats`). So for **row 2** the dump this plan rests on is
the PRE-promote one, exactly as written here; §9.4's list describes the general path, where the
post-cut dump is gid-keyed and Step 5's own copy-out (§4 Step 5) is the thing that keeps it. The permission itself is general, and §4's gate grants it only because the gate bars a tombstone
on a copy taken while something still writes: `census.json`'s `declared_keys` bind every live key to
`live-v4` or `live-v5`, so **no live key is bound to `team_{ORG}` at all** — and none to
`acl-verify-20261027` either. **That binding, not step 1's freeze, is the ground** (the freeze stops
only the capture handler, §4 Step 1) — **but it is necessary, not sufficient**, because one verb
reaches the *current default* with **no key at all**: an owner-session
`POST /v1/organizations/{org_id}/import` resolves `organizations.graph_name` and its
verify-swap **deletes** the live graph before copying (`live_g.delete()`,
`hosted_backup.py:3769`). That name is `team_{ORG}` until step 2 and **`live-v4`'s namespace
after it** — so ⚠️ **the hazard does not outlive the step, it gets WORSE there: the verb would
delete the CANONICAL graph.** So the declare and an import must never be interleaved, which is
an operator-triggered hole in an otherwise keyless boundary, stated here rather than left to
be found during one. (It is not a way to reach the bare `org_{ORG}` at any point: the selector
is `organizations.graph_name`, and that name never resolves to it.)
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
| `#15170` — **CLOSED**; its correction `7400948964` is the answer, so the carrier below is what a lane waits on (record store: written, store-wide lossy — 197 `durability.lost` of 4,986 attempts; per-graph coverage UNMEASURED) | **the "reproducible" answer, and every rebuild.** Freeze, declare and key revocation may proceed on the **pre-freeze insurance copy**; **tombstone and purge may not** — they wait on a dump re-taken and verified on a graph nothing writes to (the next row is that gate). A rebuild from the record alone may lose writes — or, at `RECORD-GAP`, everything — and may not proceed at all | **`tools/record_tenant_count.py --graph-resident`** (landed `main`, PR `#15176`, `c6d6ac1`; exit `3` = `RECORD-GAP`) — the read that answers per-graph coverage, not the closed issue |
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
  ⛔ **THE FIRST CANDIDATE IS IN THIS DOCUMENT, NOT IN THE CAP:** §3's *“was hand-deleted … came back”*
  paragraph (cited by its WORDS, not by a line number — every insertion above it re-stales a number)
  records that this namespace **was hand-deleted and came back** — the row stayed `active`, so storage was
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
  its node cap … and therefore already refuses writes"*. ⛔ **The same file's `:24`, `:73` and `:75`
  still say *"the Postgres record holds 0 rows for that tenant"* — that is the pre-`#15170`
  **unscoped read**, now refuted (§1: the rows are there and RLS hid them), so it is not a second
  opinion on §9.1 and must not be read as one; `:45-53`'s figures above stand, and only the 0-row
  premise in `:24`/`:73`/`:75` is superseded.** This bundle's `census.json`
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
  applies to row 4, the next bullet down — and neither the cap nor the earlier count is mentioned anywhere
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
  moment is **before step 3 revokes that key**, because after the revocation it no longer opens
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

---

## 9. MEASURED 2026-12-05 — the end state, and the two things that block it

This section **supersedes §1 row 1 and §2 clause 1**, and it is the record the next
lane or operator reads first. Evidence, with verbatim payloads and a re-run recipe:
`docs/evidence/15138-live-door-matrix-20261205/`.

### 9.1 The end state, chosen: **(a) keep `live-v4` and shrink its projection**

`live-v4` = graph id `g_2b7e4c9d1a6f8035`, namespace
`org_{org_id}_g_2b7e4c9d1a6f8035`, whose projection is 293 MB of a 415 MB store, and which is
metered at **334 MB against a 153 MB hard stop** (1.5 × the 102 MB tier cap), where “metered” is the `402` payload's `used` — a different counter from the 293 MB the graph occupies in the store (§9.2 keeps both).

**Why (a) and why not (b), in one paragraph.** The record is keyed
`(org_id, graph_id)`: `record_writer.record_tenant_for` resolves the tenant from the
credential's own `graph_id` or, for an org-wide credential, from the org's
`default_graph_id`; the event journal carries the FK
`(org_id, graph_id) → public.graphs (org_id, id)`
(`supabase/migrations/20261201000001_record_graph_event.sql`); and the measured
per-graph counts are **214,810 points for `live-v4`** (the note under the CORRECTED 2026-12-05
blockquote at the top of this document carries the reading's
provenance and its `+4`-probe-row caveat), 7 for `live-v5`, and **0** for
`org_{org}`, `team_{org}` and `acl-verify-20261027`. A *fresh* graph therefore has a
fresh id and **zero** record rows by construction — option (b) "stand up one clean
instance and let the record feed it" would reproduce exactly the defect this issue
exists to fix (an instance the record cannot reproduce), and the only thing that could
make it reachable is a record-level re-key of 214,810 rows, which no product path
offers and which this lane will not do. `live-v4` is the one graph the record covers,
it is what the fleet's `live-v4` trio is bound to (`tt_e7dbea6…`, `tt_a889230…`,
`tk_f397e3f…` — the fourth live graph-bound key, `tk_eb30094`, sits on `live-v5`, §4 Step 3), and its projection is a **derived layer** of that record under `#13082`
— while retiring it is the one move nothing can undo. **(a) it is.**

⛔ **CORRECTED 2026-12-18 — the restore door NOW EXISTS with an explicit operator confirmation
(PR #16817 / #16802); the earlier revision of this paragraph asserted no door existed.** The
record→graph re-projection door is `FalkorProjection.rebuild_from_record` (unbounded —
`limit=None`), and it runs `_assert_test_graph` (L2 of the destructive-op guard), which
**refuses a graph whose name is not `test_`/`tortoise_test`-prefixed — i.e. every production
name — by default**. `record_restore.restore_from_record_view` pre-flights the same rule and raises
`RestoreRefused` (CLI exit `3`), and `rebuild_all` goes through the same wipe. The explicit
production door is `record-restore --confirm-production-graph <EXACT_GRAPH_NAME>` (API
`allow_production_graph=<exact name>`): the value must be an exact string match for the resolved
graph name (no wildcards, prefixes, booleans or whitespace), is validated pre-wipe (the CLI
validates before `psycopg2`/`FalkorProjection.from_uri`, so a mismatch never opens the target
graph), and the accepted wipe emits an audit WARNING naming the confirmed graph. The confirmation
is scoped to the rebuild's own wipe (`_PRODUCTION_WIPE_CONFIRMATION` ContextVar bound around
`_wipe_all_nodes`), so a raw guarded handle cannot self-authorize a production bulk delete.
⚠️ **Pre-WIPE, not pre-write:** the unconfirmed preflight still runs on an already-**opened**
target projection, and opening one is not side-effect-free — it MERGEs a
`:Meta {key:'point_fts_v2'}` marker and therefore CREATES the graph if it did not exist
(`__main__.py` prints exactly that on this refusal). So the refusal costs a `:Meta` marker, never
restored rows. So `org_{org}_g_2b7e4c9d1a6f8035` **can be re-projected back only by an operator
passing the exact graph name** (`--confirm-production-graph`). ⛔ **The GATE on this plan is
satisfied for that name by the operator-confirmed door, but nothing may shrink, curate or evict
`live-v4`'s projection (§9.5 item 3's arming) on the strength of a restore that loses its
confirmation — the unconfirmed default stays fail-closed.** It does not change the choice (a):
retiring the record is still the only truly final move, which is why `live-v4` is kept.

Consequence: the end state is `live-v4` **promoted to `kind='default'`** (so the meter,
the sweep, the ACL and both write paths resolve it — plan §4 Step 2), its **projection
brought under the 102 MB cap** by curation (`#13989`; ⛔ arming that is `#13103`'s
measured decision, not a lane's — see §9.5 item 3), and the surplus namespaces retired.
⛔ **"Retired" is not one path for all of them, and this section must not imply it is:**
`live-v5` and `acl-verify-20261027` are active `custom` rows (tombstone → purge), and
`team_{ORG}` becomes one at step 2 (tombstone → purge, bytes kept as `purged_residual`,
§5.4). **The bare `org_{ORG}` has no row at all**, so no tombstone can ever be minted for
it — its 86 MB needs a journalled erasure path that does not exist today, and a hand drop
is exactly what §5.4 forbids. It is the one item in this end state that is **left standing** until
such a path exists — **and it is NOT declared**, in this document's product sense of the verb
(Step 2 does not give it a row, §5 item 2 says it is not adoptable) — so it is not a step this
plan can execute.

### 9.2 The numbers this lane measured (not the store's — the product's)

| fact | figure | how |
|---|---|---|
| meter reading the gate refuses on | **334 MB** | the `402` payload's `used` (§9.3) |
| hard stop on the tier the payload names (`Builder`) | **153 MB** (1.5 × the 102 MB cap) | same payload's `limit`; `allowance_gate.HARD_STOP_MULTIPLE` |
| ⛔ the bundle's OTHER payload is a DIFFERENT **resource**, not a different tier | **`pro`** (`tortoise_check_connection`) vs **`Builder`** (the `402`) | **one tier, two resources** — `pro` is the internal identifier whose display name is `Builder` (`pricing.py:105`; `_plan_phrase`, #4336), and both are fed by the same `limits["tier"]` (`sdk.py:53271` sets the account's `tier`; the `402` does not carry the key — `quota_refusal_payload`'s key set has no `tier` — it RENDERS that value through `_plan_phrase` into "on the Builder plan"). The numbers differ because `account.plan` is the `points` resource (40,622 / 100,000) and the `402`'s block is `graph_storage` (334 / 153). Named, not reconciled: nothing here claims the `points` allowance and the 153 MB hard stop are one quantity. |
| store total, five namespaces | **415 MB** | owner-measured in-app 2026-12-04/05 |
| store-minus-meter gap | **81 MB** (415 − 334) | arithmetic over the two rows above |
| the namespace with **no control-plane row** | **86 MB** (in-app read) | `org_{org}`, invisible to `_sweep_graph_list`, hence to the meter **and** the dump (§1.1) |
| `live-v4` projection | `total 28842`, `operators 6530` | `tortoise_graph_overview(section="structure")`, 2026-12-05T05:52Z |

⚠️ **28,842 and 214,810 measure different layers, and their RATIO is unexplained — do not read
it as a cap.** The record's `point` rows are the tenant's persisted history; the graph is a
**projection** of it (`#13082`). But nothing caps the projection at 28,842:
`FalkorProjection.rebuild_from_record` reads **every** record row (`limit: int | None = None`;
the unbounded arm is the default), and the journal-side `record_projection.replay()` is a
**different** function — it applies journal *events* into the *record*, never into the graph
(its own docstring; §9.5 item 4 states the same). The make-room/eviction path is inert
(`projection_eviction.py` — *"It does not run unless a door asks for it"*, `:46-47`;
`allowance_gate.enforce_allowances(make_room=…)` defaults to `None`,
`allowance_gate.py:2082`; §9.5 item 3), and this same document records the projection
**growing** past the only counter it measured (§1 row 3: `+47 Points in 3 minutes` and `+64` in
≈7 minutes, `structure.total` **11,574 → 28,842** between 12-04T04:07Z and this bundle's 12-05
reading — §9.5 item 1 names the *ungated* door, never a measured author). A candidate explanation requiring no cap at all is §3/§8's hand-delete
and recreation of this namespace — a projection younger than the record — but **that is a
candidate, not a reconciliation**, and it matters for the reversibility claim in §9.1: a
rebuild writes whatever the record holds, and how much of the projection the record covers is
exactly what `#15170` measured as **per-graph UNMEASURED** (§6). And even with full coverage,
the rebuild door refuses this graph's production name **unless the operator passes the exact
name** (`--confirm-production-graph`, §9.1), so shrinking the projection is reversible only via
that explicit operator-confirmed restore — a second gate on top of §6's coverage gate. Retiring the *record* remains the one move nothing can undo.

⚠️ **The two figures do not close, and the residual is stated rather than smoothed: 415 − 334 =
81 MB, while the same in-app breakdown attributes 86 MB to the unrowed namespace; 334 − (293 +
36) = +5 MB is also unexplained.** The in-app per-namespace figures are owner-read and rounded
and are not the meter's byte accounting, so a ~5 MB residual is expected between the two
ledgers — but this document does not claim to have reconciled it, and no step depends on the
last 5 MB. What is solid: the meter's total omits the unrowed namespace entirely, by roughly
80 MB, so correcting it would refuse *harder*, not softer. This lane therefore does **not** widen the meter's scope: §1.1's rule —
"read the org's declared storage key" once that key is correct — is the recorded
decision, and a second reader is **not** the fix for the 86 MB: that namespace has 0 record rows
and no control-plane row, so it can neither be *declared* (§9.1) nor *retired* by §4's path
(§5.4) — it needs a declared erasure path that does not exist yet, which is why §9.1 lists it as
left standing rather than as work this plan performs.

### 9.3 The two blockers, both measured, neither of them the gate

**Blocker 1 — the lifecycle verbs are closed to API-key auth on this tenant.**
`PATCH /v1/graphs/{id}` was **probed** and answered (this section's door table below and the bundle's
§4 carry the same one payload; the bundle's rule is *“nothing is inferred from code alone”*, so one payload is one
answer). `DELETE /v1/graphs/{id}`, `POST /v1/graphs/{id}/promote`, `DELETE /v1/team/keys/{id}` and the
mint `POST /v1/team/keys` take the same dependency with `gate_key_login=True`
(`hosted_api.py:11852,11892,22615`) and are therefore `403` **by code, not by a second probe** — stated
as what they are:

```json
{"detail":{"error_code":"dashboard_login_disabled",
 "message":"API-key dashboard login is disabled for this team. Sign in with your
 Tortoise account (GitHub/Google) to manage keys, backups, and billing. API keys
 remain valid for graph operations."}}
```

That is `teams.dashboard_key_login = false` on org `3326…`
(`hosted_api._dashboard_key_login_reason`; the gate is `#1148`'s, applies **only** to
the key credential, and a session JWT always passes). **No step of §4 below Step 0 can run until it
is flipped** — not the freeze (Step 1), not the promote (Step 2), not the key revocation (Step 3, which
needs `keys:manage`), and not a tombstone (Step 4). ⛔ **Step 5 is NOT in that list and this flag does
not gate it:** `backups_purge` calls `_check_internal(request)` and never resolves
`get_current_org_session` (`hosted_api.py:52557-52567`), so the purge runs on the operator key with the
switch still `false`.

⛔ **CORRECTED 2026-12-05 — graph creation is the fifth door and it is NOT behind this flag.** An
earlier cut of this list put `POST /v1/organizations/{id}/graphs` in the 403 set. That handler takes
`get_current_org_gated`, not `get_current_org_session` (`hosted_api.py:33459-33460`), and
`get_current_org_gated` never calls `_check_dashboard_key_login` (`:11684-11700`) — the docstring of
`supabase_control.set_dashboard_key_login` states the split outright: *"key-auth management calls
return 403 dashboard_login_disabled; **graph endpoints keep accepting the key**"* (`:2079-2083`), and
the only call site of the gate is inside `get_current_org_session` (`:11893`). There is also a
measured contradiction on record: `hosted_api.py:33315-33324` reports the 2026-11-13 provisioning
probe that found this route to be *"the ONE working door"*. ⛔ So the evidence bundle's door-5 row
recorded **one** payload and attributed it to five verbs; what is supported is four. This matters for
the plan rather than being a footnote: graph creation is the door a `graphs:create` key could use, and
whether the credential named in the bundle clears its deleg/scope arms was **not measured** — do not
read this correction as "provisioning is available on this tenant".

**Blocker 2 — the state the plan's own gates hold.**
`live-v4` is HELD by the owner's 2026-11-07 ruling (`#11469`; §6's row-3 cell) until
`#10175` step 5; and §2 clause 4 holds `#13989`'s eviction off until per-graph record
coverage is measured. Both are recorded decisions. Neither is reversed by this lane,
and neither is reversed by the owner's 2026-12-04 position ("I don't care much for our
old data") — that position chooses *which* graph to keep (this section's job), it does
not lift a hold on retiring one.

**What the gate is doing meanwhile, per door** (same tenant, same minute; the 402/`-32006`/
served/not-refused rows are measured answers, and the lifecycle rows say which of their cells is a
measurement and which is code):

| door | answer |
|---|---|
| REST `POST /v1/points` | **402** `used 334 / limit 153` |
| MCP `tortoise_create_entity(type="point")` | **served**, derived-cache fold **declined** (`#13829`) — verified: the 4 probe writes added **0** (`total` 28840 → 28842, on writers this lane did not observe) |
| MCP `tortoise_mine_knowledge_from_session(items=…)` | **refused** `-32006`, the same payload |
| MCP `tortoise_session_capture(conversation=[…])` | **not refused** — `graph_storage.resources` is `{"points","documents"}`, so this door is not gated by the storage dimension |
| the four lifecycle verbs this plan needs — `PATCH /v1/graphs/{id}` (Step 1), `promote` (Step 2), `DELETE /v1/team/keys/{id}` (Step 3's revocation), `DELETE /v1/graphs/{id}` (Step 4); 13 handlers take `get_current_org_session` | **403** `dashboard_login_disabled` — `PATCH /v1/graphs/{id}` **measured** (one payload); the other three **by code**, same dependency with `gate_key_login=True` (`hosted_api.py:11852,11892`), not separately probed |
| the key **mint**, `POST /v1/team/keys` | **403** by the same gate **by code** — the fifth by-code verb, and the one §4 Step 3 explicitly does **not** perform |
| `POST /v1/organizations/{id}/graphs` (graph creation) | **not** behind this flag — `get_current_org_gated`, `hosted_api.py:33459-33460`; deleg/scope arms **not measured** |

### 9.4 The exact unblock (one switch, then §4 runs as written)

1. **Flip `dashboard_key_login` for org `3326a01ea34ae595d84de5d8f9`** (`true`), or hand
   the lane an owner/admin **session** for it. That is the whole blocker for **Steps 1–4**: their
   verbs are `PATCH /v1/graphs/{id}` (Step 1's freeze), `promote` (Step 2), `DELETE /v1/team/keys/{id}`
   (Step 3's revocation) and `DELETE /v1/graphs/{id}` (Step 4's tombstone) — all `403`
   `dashboard_login_disabled`: the `PATCH` probe measured it, and the other three follow from the same
   dependency (`gate_key_login=True`, `hosted_api.py:11852,11892`; the revocation's `:22615`) and are
   not separately probed.
   **Step 0 is exempt and
   blocked separately** — its insurance copy is an in-app `run_backup_sweep`, not a bearer key, and
   what it needs is a box holding the data-plane handle.
2. **Step 5 (purge) needs only the operator/internal key** (`_check_internal` on
   `POST /v1/internal/backups/purge`) — it is not a tenant credential, and the login switch above
   does not gate it at all, by design.
3. Then, in order, with the artifacts §4 already specifies:
   Step 0's **insurance copy** (taken *before* the freeze, and UNVERIFIED by design — a dump of a
   moving graph cannot be verified, §4 Step 0) → **freeze** → **declare**
   (`POST /v1/graphs/g_2b7e4c9d1a6f8035/promote`) → **revoke** `tk_eb30094` (a key cannot be bound
   to the promoted default, so it is revoked or replaced by an org-wide key — §4 Step 3; the Step 1
   *read-only* verification credential is the one key that survives this arrow) → **verified dump**
   (the one the gate trusts: taken after the freeze *and* the cut, when no writer remains, §4
   Step 1/§5.4) → **tombstone** → **verify the row inactive** → **purge**, rehearsing on
   `acl-verify-20261027` first. ⛔ This is §4's order; an earlier cut of this list put a *verified*
   dump before the credential cut, which is the one sequence §4 says cannot produce one.
   ⛔ **Promote `live-v4` (Step 2) before touching `team_{org}`** — that namespace *is* the
   default row's namespace today; tombstoning the row while it still carries it is how a
   deleted graph comes back.
4. `live-v4`'s own shrink (curation to under the 102 MB cap) is gated by **three** things, and
   only one of them is `#13103`: (i) ⛔ **the 2026-11-07 owner ruling, which holds "anything
   that would free its capacity" alongside the tombstone and purge (§6 row 3)** — curation
   frees capacity, and §2 clause 4 and §5 item 5 both say evicting out of a graph whose record
   coverage is unmeasured **is a deletion**, so this gate is the owner's (`#11469`) and no
   arming clears it; (ii) `#13103`'s arming decision, once (i) lifts; and (iii) **a restore door
   that admits this graph's name** — now supplied by PR #16817 / #16802: `record-restore
   --confirm-production-graph <EXACT_GRAPH_NAME>` admits a production graph only on an explicit
   exact-name operator confirmation (§9.1), while the unconfirmed default is still refused by
   `_assert_test_graph`; the shrink is reversible via that operator-confirmed restore. It is
   **not** part of the retirement sequence, and it is not the tombstone-and-purge path — but
   "the record holds the nodes" is not by itself a way back, and this item must not be read as
   one.

### 9.5 Findings named here, not fixed here (no new issue; recorded as `#15138` asked)

1. **The session-capture door is not gated by `graph_storage`.** `graph_storage`'s
   `resources` is the dataclass default `{"points","documents"}`
   (`allowance_gate.AllowanceDimension.resources`), while `capture_extraction` declares
   `{"sessions"}`. The module's own prose says *"the storage dimensions are gated on the
   write doors (`points`/`documents`)"* — but a session capture is the door that writes
   the most nodes per call, and it is **a door this tenant's projection can grow through**:
   row 3 measured it growing **+47 Points in 3 minutes** (`04:01Z → 04:04Z`) and **+64 in
   ≈7 minutes**, and `structure.total` reads **11,574** at `2026-12-04T04:07Z` → **28,842** in
   this bundle's 12-05 reading, while the tenant is already 2.2× the 153 MB hard stop
   (`structure.total` is
   non-operator Points, not nodes — §9.2's table row reports `operators 6530` separately, and the
   same document measures 38,168 *nodes* on 12-03). ⛔ **Named here as the UNGATED CANDIDATE, not
   as a measured author:** this bundle's own five-minute reading (`total` 28840 → 28842) states
   *"**Which writer produced those 2 is NOT observed here**"* (`README.md` §3), so nothing here
   attributes that growth to the capture door. **This is a bypass of the cap
   on the door the cap exists to bound.** ⛔ It must not be closed by adding `"sessions"`
   to the set before retirement/curation exists: that would refuse the fleet's own
   ingestion with no way back under the cap, i.e. an outage in place of a hole. Sequence
   it after Step 4.
2. **Two more doors disagree with the cap and with each other:** the MCP container
   (`create_entity`, truth-carried) serves while the REST `POST /v1/points` refuses on
   the *same writer* (`sdk._create_point`) — because the REST door never declares
   `truth_carried`, and it *cannot* with today's seam: the MCP lane's gate runs in the
   request's own context (so a published `CacheFoldDenial` reaches the fold), while the
   REST lane submits the gate through `_graph_offload`/`_check_org_limit_off_loop`,
   where a `ContextVar` published on the worker is invisible to the fold that runs on a
   *different* submission. Declaring it without a context hand-off would publish a
   denial nobody consumes = a **silent cache-cap bypass**. The fix is a verdict
   hand-off from the off-loop gate back to the request context, plus the same fold
   proof `#13829` requires — a scoped change, not a flag.
3. **`#13989`'s make-room hook still has no production caller** (`allowance_gate._make_room`
   is inert unless a door passes `make_room=`), and §2 clause 4 / `#13103` hold it there
   on purpose: arming it is a measured decision. Recorded so the next lane does not read
   "curate, don't refuse" as an invitation to arm it.
4. **`graph_event` is 0 rows for this org** while `point` holds 214,817+
   (`#15170`/`#15176` corrected the earlier 0-row read as RLS, not emptiness). The
   journal table itself is empty — a replay from *events* would reconstruct nothing,
   while the record *does* hold rows to project. **Reported, not
   fixed** (`#14746`/`#14273` family); it is why every "rebuild" in this document means
   *re-project the record rows*, never *replay the journal*. ⚠️ **That is a statement about which
   source a rebuild reads, not a claim about coverage:** the record **has rows to project**, while
   how much of any graph they cover is `#15170`'s **unmeasured** read (§1: *"per graph
   unmeasured, i.e. total loss for a tenant is possible and not excluded"*) — so nothing here says
   the rows are *complete*.
5. **`tortoise mcp-status` grades the credential store, not the operator credential.**
   It prints `DOWN [auth-rejected]` because `~/.tortoise/credentials.json` holds a dead
   key for another org (`tt_32289f7…`, org `a28284790cff`), while the fleet key in
   `~/keys.env` answers `200` to the same URL. A lane that reads that `DOWN` as "no
   credential exists" reports a blocker that is not there — that is what `#15245` did.
