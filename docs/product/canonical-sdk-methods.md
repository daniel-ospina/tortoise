---
title: "Canonical SDK method surface — the inventory, de-duplicated (NOT the target)"
type: synthesis
domain: capability
doc_status: live
created: 2026-09-19
ownedBy: epistemic-team
aboutSubjects: tortoise-memory
aboutObjects: sdk-method-surface
approval_status: pending-owner-approval
issue: 1521
related:
  - "#3863"
  - "#4120"
  - "#3994"
  - "#4035"
  - "#4114"
  - "#4176"
---

# Canonical SDK method surface — an inventory, not the target

**Read this for coverage, not for names.** This document is two things: an **inventory of the
method surface as it was partitioned**, placed in exactly one group, duplicates collapsed and gaps
named; and, alongside that, an **earlier target sketch** (32 groups over the 124 members live when
it was written; the live surface is **48 today** — see *The count*, and the `#12901` FINAL batch
section below). ⛔ **The groups answer a HISTORICAL question — they partition the surface as it
stood before the retirement waves** — and every name that has left is accounted for in a
*Removed from the surface* section below rather than in a group: the 26 names that left on
2026-10-27, the sixteen control-plane members `#12901` wave 2 closed, and the 66 the FINAL batch
privatised on 2026-11-18.

> ⛔ **The SDK target is `docs/product/beta-sdk-surface.md` (48 methods / 49 approved entries), not this document.**
> Where the two disagree, that doc governs. They really do disagree: this sketch says
> `write_knowledge` and `stabilize_beliefs` where the current target says
> `write_knowledge_batch` and `refresh_confidence`. Note also that this file's second table
> ("What we have that competitors do not") reuses the R/W/N labels for *different* groups —
> cross-reference by method name, never by label.

**Status: pending owner approval on the inventory.** The MCP side of the surface is the
owner-approved `docs/product/canonical-mcp-tools.md`.

> This document changes no code. The generated view of the surface *as it is today* is
> `docs/product/mcp-sdk-surface.md`, rendered from `config/surface-manifest.yml`; the freeze from #3863 covers the tool
> surface, and nothing here is implemented until the owner approves.

## The count

| | |
|---|---|
| Public methods on `TortoiseSDK` (parsed by `ast`, no leading underscore) | **48** |
| Rows in `config/surface-manifest.yml` (`counts.sdk_public_methods`) | **48** |

*2026-12-22 amendment (#16915):* owner approved adding `bulk_delete_knowledge` and
`bulk_retract_knowledge` to the **public SDK only** (not MCP). After the #17543 MCP
v2 parity cleanup and the #17543/#17545 parity promotions the class carries **48 public methods** and **49 approved entries**
(48 methods + the `Tortoise(...)` entry point).

The two agree exactly. The count moved 150 → 149 in #4282 phase 2.3, then 149 → 147 on
2026-10-25 (the plan-quota counter `graph_count` went internal as `_graph_count`; the
unscoped tenant list `org_list` was deleted), then 147 → **150** in phase 2.2 (#10053,
the four surface merges: `link_entities`, `update_knowledge` and `delete_knowledge` were
approved rows of `tortoise/__all__.py` that had no `def` yet — implementing an approved
name is not a surface addition, and the declaration stays at 40). The arithmetic is
the migration's own shape rather than drift: four legacy names retired
(`graph_list`, `graph_restore`, `graph_set_name`, `graph_set_recording`) for three
canonical targets (`list_memory_graphs`, `restore_memory_graph`, `update_memory_graph`),
because the two per-field setters fold into ONE partial update. `TortoiseSDK.ask` and `TortoiseSDK.ask_assembled` were removed at
the SDK layer by #3849 (PR #3929) — the ask pipeline moved to `tortoise/ask_lane.py`, so
the SDK exposes **no** `ask` method. Nothing is unaccounted for in the manifest.

The 150 → **124** move on 2026-10-27: the owner ruled that the surplus public methods
**nothing calls** may be deleted (#4282, amendment in `canonical-mcp-tools.md`, PR #10187), and the
**26** with no caller under `tortoise/**` — including `sdk.py` itself — were deleted, with their code
archived at tag `archive/4282-surplus-sdk-methods`. The 111 that DO have callers are untouched here;
privatising them is the remaining half of the migration. Then 124 → **125** on 2026-11-14, when
approved row 28 `get_organisation_account` gained its `def` (#10015) — an IMPLEMENTATION of an

already-approved name, not an addition to the approved 40. **TWO waves landed in one week and they
are disjoint**, so the merged count is one subtraction from each side rather than either side's
number:

- **125 → 120 on 2026-11-15** — `#12901` wave 1 retired five off-surface methods
  (`backfill_v25`, `calibration_passed`, `list_relations`, `membership_get`, `quarantine_batch`),
  none of them an approved row, so the declaration stays at 40.
- **120 → 119 on 2026-11-16** — #11609 Phase 2's WRITE/MUTATE batch: three approved rows gained
  their `def` (`supersede_knowledge`, `write_question`, `record_decision` — `update_knowledge`
  already had one) while four absorbed doors were retired (`supersede`, `file_decision`,
  `file_human_approval`, `update_entity`), a net −1. Four names stay live for stated reasons
  (`update_point`/`supersede_point` for their §17.1 write-lane declarations, `retract_point` for
  its instant-free retraction, `invalidate_point` for `valid_to_precision='unknown'`), and
  `update_entity`'s Point-lifecycle behaviour — the `restatus` journal record and the
  transition-naming refusal — is CARRIED by `update_knowledge`, not dropped with the name.

- **110 → 94 on 2026-11-16** — `#12901` wave 2 retired the SIXTEEN members of this document's own
  control-plane partition (`N1`–`N6`) that are off the approved 40 and bound by no MCP tool. Every
  one was PRIVATISED rather than deleted (each body has a caller in the hosted API, the CLI or
  `mcp_auth`), so the declaration stays at 40 and no capability moved.

- **94 → 105 on 2026-11-18** — `#11609` P3 IMPLEMENTED the eleven approved names that still had
  no `def` (`create_memory_graph`, `delete_memory_graph`, `create_key`, `list_keys`, `revoke_key`,
  `add_member`, `list_members`, `remove_member`, `adjust_relationship`, `refresh_confidence`,
  `write_knowledge_batch`). Implementing an approved name is not an addition to the approved 40,
  so the declaration stays at 40 — the count moves UP here for the first time in this list,
  because the move delivers approved surface instead of removing surplus.

- **105 → 39 on 2026-11-18** — `#12901`'s FINAL batch privatised the whole remaining off-surface
  set (66 methods, in ONE batch). 36 is the approved METHOD-ROW count, and the 37th approved entry
  is the `Tortoise(...)` entry point, which is a class and not a method — so the class now carries
  exactly the approved method rows, 0 off-surface, and the declaration stays at 49 entries (after #17545 adds rows 38-49). Every body is
  kept: `def name` became `def _name` (two took `_name__svc` because the plain private spelling was
  already taken: `audit`, `delete_entity`). The 29 departures are tabulated in *Removed from the
  surface* below; the other 37 are renames recorded in `tortoise/sdk_retired.py` with their hint.
  ⚠️ The GROUP tables above are deliberately left as the HISTORICAL partition this document
  described (a group table is a map of a surface that no longer exists, and re-cutting it would
  destroy the record the departure sections cite); `tools/sdk_rename_table.py` reads those groups
  as its canonical partition and therefore reds on the dropped names until it is re-cut against
  the 39-method surface — tracked separately, and it is not in the required CI gate.

The overlap is chosen rather than assumed: wave 1 admitted a name only when NO `tool_registry` entry
(live or retired) bound it, and the four doors that batch re-keyed were live MCP tools at that time,
so the waves could not have consumed each other's candidates. Wave 2 rests on the same gate plus the
partition: it is `N1`–`N6` minus the approved rows minus the one MCP-bound member, and the three
waves are disjoint by construction (the wave-1 and wave-2 candidate lists share no name — wave 1's
members were checked against every `tool_registry` entry, wave 2's are checked against the partition
AND against wave 1's recorded set). **48 is the count today**, and it is derived, not typed: `ast`
over `tortoise/sdk.py`, `tools/sdk_surface.py --check` and `counts.sdk_public_methods` in
`config/surface-manifest.yml` all read 48. (Wave 2 was written against a main that predated
`#12951`'s READ/QUERY containers, so the derivation it recorded — 118 → 102 — is that branch's
BEFORE/AFTER; on the tree this landed in, the same sixteen departures read 110 → 94.) *Removed from the surface* below is the per-method
record.

> A previous draft reported 152 and explained the two-method gap as the manifest excluding
the eval lane. That was wrong, and how it arose is worth naming: the method count was
extracted from the **hub working copy** of `tortoise/sdk.py`, stale at a pre-#3929 state,
while the manifest row was read from `origin/main`. Mixing two revisions produced a
discrepancy that does not exist. Every **method** figure here is now derived from
`origin/main` (the competitor figures are prior analysis — see Verification notes).

## Removed from the surface — 2026-10-27 (#4282)

**These 26 methods are gone from `TortoiseSDK`.** They were the public methods with **no caller
anywhere under `tortoise/**`** (the selection rule and its three wrong predecessors are recorded in
[`archived-sdk-methods-2026-10.md`](archived-sdk-methods-2026-10.md)); the owner ruled on 2026-10-27
that they may be deleted rather than merely made private, with the code archived
(`docs/product/canonical-mcp-tools.md`, "Amended 2026-10-27", PR #10187).

**The code is archived, not lost:** tag `archive/4282-surplus-sdk-methods` → `17f604b054` holds the
whole `TortoiseSDK` class as it was, and that file carries the per-method restore recipe. Re-adding any
of these to the public surface is a **new** surface change and needs the owner again.

| Removed method | What it did | The 40-method target it was recorded against |
|---|---|---|
| `apikey_list` | List API keys for an org (no plaintext or hashes). | `list_keys` |
| `backfill_about_entities` | Keyword-match Points against Subject/Object/Event/Document names → about edges. | — |
| `backfill_sources` | Additive reconciliation for legacy Events of both eventKinds. | — |
| `batch_create_points` | Create multiple points in one call. | `write_knowledge_batch` |
| `capture_session` | Capture an agent session into the graph (#312, #822). | `ingest_knowledge` |
| `cleanup_expired_invitations` | Expire invitations and delete the fake membership rows. | — |
| `commit_session` | The hosted production commit path (epic #909, #1350). | `ingest_knowledge` |
| `complete_source` | Populate Source node fields: contentHash, version, externalId. | — |
| `create_or_update_point` | Idempotent create/update, matched by content hash. | `create_entity` |
| `get_org_structure` | Return organisational structure: members, roles, sub-orgs. | `explore_connections` |
| `get_provenance_chain` | Return the full provenance chain for a Point. | `get_entity` |
| `index_file` | One idempotent index unit operation (epic #900 T3). | `index_sources_from_directory` |
| `invitation_accept` | Accept an invitation and create a membership. | — |
| `invitation_create` | Create an invitation with 7-day expiry. | — |
| `invitation_get_by_token` | Look up an invitation by its plaintext token. | — |
| `list_drafts` | Draft queue for promotion review (J-5 companion). | `list_knowledge` |
| `membership_delete` | Delete a membership. Idempotent. | `remove_member` |
| `membership_list` | List all memberships for an org. | `list_members` |
| `membership_update_role` | Update a membership's role. | — |
| `migrate_orgs_to_registry` | One-shot: move Org nodes to the control-plane graph. | — |
| `operator_action` | Consolidated operator write action (#888 W2). | `adjust_relationship` |
| `org_delete` | Delete an org and its control-plane entities. | — |
| `org_update` | Update mutable org fields. | — |
| `record_calibration` | Record the Gate B calibration milestone as a `:Meta` marker. | — (delete verdict **unstaked**) |
| `retrieval_legs` | Probe the hybrid read surface and declare its legs (#2952). | `check_confidence` |
| `traverse` | Traverse relationships from a Point. | `explore_connections` |

`test_guard` is **not** in this list and was **not** deleted: `beta-sdk-surface.md` rules it *"Kept
and relocated … it guards the production-wipe incident, so the code must survive"*. ⚠️ **But it is
still ON the public surface today** — it is one of the 94 (`config/sdk-surface.json`,
`sdk.py::TortoiseSDK.test_guard`), and `tools/sdk_surface.py --check` counts it. The
`beta-sdk-surface.md` ruling is about the approved 40-method TARGET, where it is relocated rather
than deleted; on the live surface it remains a *removal candidate* (see the "Candidates for
removal" row below), not something that has already left.

### Removed from the surface — 2026-11-15 (#12901 wave 1)

**These 5 methods are gone from `TortoiseSDK`.** Each was OFF the approved 40. **Four had no
production caller anywhere under `tortoise/`.** The fifth, `calibration_passed`, had exactly
one — `tortoise/gates.py`'s Gate B CLI — so its **body went private** as
`_calibration_marker_recorded()` and that CLI reads the seam instead: the
`capture_session` → `_capture_session` precedent already in `tortoise/sdk_retired.py`, where a
surplus-but-referenced method goes private rather than out. The unapproved public door closes
in every case; the capability survives in the one case that was still wired to something.

⚠️ **A receiver-keyed scan does not see that caller**: `TortoiseSDK().calibration_passed()`
has a CONSTRUCTOR CALL for a receiver, not a name, so a walk keyed on `sdk.<name>` /
`self.<name>` reports zero callers and is wrong. Match the ATTRIBUTE, then judge the receiver.

The remaining `callers: engine` cells the manifest recorded are **three, of two kinds**: two are
`scan_callers`' DOCUMENTED receiver-blind name collisions (`registry.list_relations()`,
`from .mining import quarantine_batch`) — different objects, not calls on the SDK — and the third
was `calibration_passed`'s **real** caller in `tortoise/gates.py`, which is exactly why that one's
body went private rather than simply out. Sweeping all three into the "collision" bucket is the
error this paragraph exists to prevent. All code is
archived under `archive/sdk-methods/b2-sdk-retirement-wave-1/` and every departure is recorded
in `tortoise/sdk_retired.py::REMOVED_SDK_METHODS`.

| Removed method | What it did | The 40-method target it was recorded against |
|---|---|---|
| `backfill_v25` | One-shot ONTOLOGY v2.5 status/pointKind migration. | — |
| `calibration_passed` | Read the Gate B calibration-milestone marker. **Body went PRIVATE** (`_calibration_marker_recorded()`), which `tortoise/gates.py` now calls. | `check_confidence` |
| `list_relations` | List the pack-declared relation declarations. | `graph_overview` |
| `membership_get` | Read one membership row by id. | — |
| `quarantine_batch` | Quarantine a batch (thin delegate to `tortoise.mining`). | `update_knowledge` |

### Removed from the surface — 2026-11-16 (#12901 wave 2 — **the control plane**)

**These 16 methods are gone from `TortoiseSDK`.** They are exactly the members of the control-plane
partition above (`N1`–`N6`) that are off the approved 40 and bound by no MCP tool. The five
N-members that STAY do so by the same rule and not by preference: `check_connection`,
`get_organisation_account`, `list_memory_graphs`, `restore_memory_graph` and
`update_memory_graph` are approved target rows, and `org_create` is bound by a live MCP tool.

**Every one of the 16 was PRIVATISED, not deleted.** Unlike the 26-name block (whose members had no
caller anywhere) and wave 1 (one of whose five had a single production caller), every wave-2 name is
called from `tortoise/hosted_api.py`, `tortoise/__main__.py`, `tortoise/mcp_auth.py` or one
`graph-scripts/` entry point. Each body therefore survives under a leading underscore (`_org_get`,
`_apikey_create`, …) and its callers were re-pointed at it — the `capture_session` →
`_capture_session` precedent, applied to a whole partition: **the public SDK door closes and the
capability does not move.**

**This is not a capability deletion, and it is not a rename either.** The owner-approved beta surface
puts these capabilities on the TENANCY block (`get_organisation_account`, `create_key`, `list_keys`,
`revoke_key`, `add_member`, `delete_memory_graph`) — or rules them "our maintenance" / "console
plumbing" and off the surface entirely. The destinations below are the ones
`tools/sdk_rename_table.py` records; a `—` means the ledger records that the name never belonged on
the surface, not that a judgement was made here.

All code is archived under `archive/sdk-methods/12901-wave-2/` and every departure is recorded in
`tortoise/sdk_retired.py::REMOVED_SDK_METHODS` with its destination in
`WAVE2_DELETION_DESTINATIONS`.

⚠️ **One disagreement is recorded rather than smoothed over.** The competitor-evidence table lower in
this document (the N1–N6 rationale row) argues that `signup_token_*` is *product* capability because
we intend agents to self-sign up with an API key. The owner-approved `beta-sdk-surface.md` rules the
same three names *"Operator-side agent self-signup — our provisioning, not product surface"*, and the
approved 40 contain no signup verb. **The approved document wins** — this inventory is not the
owner — and the disagreement is left visible here so that a later reader reopens the DOOR (an owner
approval) rather than re-adding the names to the surface on this document's authority. Nothing was
deleted: `_signup_token_lookup` / `_signup_token_recover` / `_signup_token_revoke` still implement the
path for the hosted signup route.

| Removed method | What it did | The 40-method target it was recorded against |
|---|---|---|
| `apikey_create` | Mint a control-plane API key. **Body went PRIVATE** (`_apikey_create`). | `create_key` |
| `apikey_revoke` | Revoke a key (soft delete). **Body went PRIVATE** (`_apikey_revoke`). | `revoke_key` |
| `apikey_verify` | Verify a presented key against the stored hashes. **Body went PRIVATE** (`_apikey_verify`). | — |
| `graph_active_key_count` | Count a graph's non-revoked keys. **Body went PRIVATE** (`_graph_active_key_count`). | `list_keys` |
| `graph_delete` | Soft-delete a Graph node (tombstone). **Body went PRIVATE** (`_graph_delete`). | `delete_memory_graph` |
| `graph_key_ids` | The APIKey ids bound to a graph (delete cascade). **Body went PRIVATE** (`_graph_key_ids`). | `list_keys` |
| `invitation_get_by_id` | Read one invitation row. **Body went PRIVATE** (`_invitation_get_by_id`). | — |
| `invitation_list` | List an org's pending invitations. **Body went PRIVATE** (`_invitation_list`). | — |
| `invitation_revoke` | Revoke a pending invitation. **Body went PRIVATE** (`_invitation_revoke`). | — |
| `membership_create` | Add a user to an org with a role. **Body went PRIVATE** (`_membership_create`). | `add_member` |
| `org_get` | Read one org row from the control-plane registry. **Body went PRIVATE** (`_org_get`). | `get_organisation_account` |
| `signup_token_lookup` | Resolve an agent self-signup token. **Body went PRIVATE** (`_signup_token_lookup`). | — |
| `signup_token_recover` | Re-mint the bootstrap key for a signup token. **Body went PRIVATE** (`_signup_token_recover`). | — |
| `signup_token_revoke` | Revoke a signup token. **Body went PRIVATE** (`_signup_token_revoke`). | — |
| `sweep_invite_ghost_memberships` | Scheduled repair of membership rows whose invite never completed. **Body went PRIVATE** (`_sweep_invite_ghost_memberships`). | — |
| `trash_graphs` | List an org's tombstoned custom graphs. **Body went PRIVATE** (`_trash_graphs`). | — |

## The principle

Same as the tool list, and for the same reason — a caller should be able to hand
read access to an agent without handing it a way to destroy something:

> On the customer-grantable surface, a method is **either** read or write.
> Operator-only and eval-only methods are exempt.

That principle is **not yet honest on the SDK layer**, and this document records where.
Three read-named methods write the main graph, and the entire control plane writes on a
cold handle. Both are itemised under **Declaration defects**.

## The groups (the earlier sketch)

> ⛔ **This is the 32-group sketch, not the 40-method target.** It is kept for its coverage and its
> rationale. For the target names, read `docs/product/beta-sdk-surface.md`.

**The names are the approved MCP names.** A capability has one name across both layers —
the MCP tool and the SDK method behind it. An earlier revision of this document invented a
second vocabulary (`search`, `get`, `traverse`, `dream`, `create_source`), which meant the
same capability answered to two names depending on which layer you were reading. That is
corrected here: every group whose capability has an approved MCP tool **carries that tool's
name**, and only the SDK-only groups (no tool exposes them) have names of their own.

Members are the current method names — this is a collapse of names that already exist, not a
design of new ones. Names are verb-first, 2–3 words, no internal jargon.

### The naming rules

Three rules, each of which caught a real error in this document.

1. **One name per capability, across both layers.** Every group whose capability has an
   approved MCP tool carries that tool's name. An earlier revision invented a second SDK
   vocabulary (`search`, `get`, `traverse`, `dream`, `create_source`), so the same capability
   answered to two names depending on which layer you were reading — and the generic SDK
   `get`/`delete`/`update` collided with real methods of those names.
2. **No node types in method names.** A name says what is done, not what it is done to.
   `retract_point` implied `retract_object`, `retract_subject` and so on; it is folded into
   `revise_knowledge`. The same rule retired `create_point`, `delete_point`, `update_point`,
   `supersede_point` — if we later retract a Source, the name already works.
3. **Verb-first, 2–3 words, no internal jargon.** `stabilize_beliefs` not `dream`;
   `adjust_relationship` not `operator_action`; `write_knowledge` not `ingest`. Three words are
   fine when they remove an ambiguity — `capture_session_local` / `capture_session_hosted`
   are worth the extra length because the choice is then unmissable at the call site. The
   cost is a few tokens in a tool list; the prefix/suffix length effect on agent selection is
   measured as negligible and model-dependent.

### READ

| # | Canonical | MCP tool | Members (current names) | Action |
|---|---|---|---|---|
| R1 | `search_knowledge` | #1 | `search_knowledge`, `tortoise_fts_query`, `issue_insight`, `topic_summarize`, `annotate_ask_hits` | keep, collapse — `suggest_entry_points` and `search_sessions` were re-privatised into this container by #11609's READ/QUERY family A (#12951) |
| R2 | `list_knowledge` | #2 | `list_knowledge`, `query`, `paginated_query`, `query_points_by_tag` | keep, collapse |
| R3 | `recall_beliefs` | #3 | `check_confidence`, `recall_state`, `recall_gaps`, `recall_subgraph`, `volunteer_context`, `session_context`, `get_confidence`, `calibrate_summary`, `belief_timeline`, `get_historical_knowledge` | keep, collapse — absorbs the confidence reads (`check_confidence` is the approved name they resolve to, and it landed in #11609 family A); `provenance` was re-privatised into this container by #12951; `retrieval_legs` and `get_provenance_chain` were deleted on 2026-10-27 (#4282 — see *Removed from the surface*) |
| R4 | `get_entity` | #4 | `get_point`, `get_entity`, `get_session`, `get_events`, `resolve_id` | keep, collapse |
| R5 | `explore_connections` | #5 | `explore_connections`, `get_owned_entities` | keep, collapse — `expand_relationships` was re-privatised into this container by #11609 family A (#12951); `traverse` and `get_org_structure` were deleted on 2026-10-27 (#4282 — see *Removed from the surface*) |
| R6 | `graph_overview` | #6 | `graph_overview`, `list_graphs`, `stale_points`, `summarize_structure`, `check_structure`, `audit`, `dream_health_check`, `dream_health_state`, `test_guard` | keep, collapse — `test_guard` is test infrastructure kept for the safety guard, not a capability. `status`, `taxonomy`, `list_pointkinds`, `list_sources`, `list_tags`, `list_namespaces`, `list_topics` and `validate_domain` were re-privatised into this container's `section=` arm by #11609 family A (#12951) |
| R7 | `review_link_candidates` | #7 | `review_link_candidates`, `review_connections`, `get_cross_lens_candidates` | keep, collapse — `list_dedup_candidates` was re-privatised into this container's `kind='dedup'` arm by #11609 family A (#12951) |
| R8 | `poll_events` | #8 | `poll_events` | keep |
| R9 | `inspect_batch` | #9 | `list_batch`, `list_batches` | keep, collapse |

### WRITE

| # | Canonical | MCP tool | Members (current names) | Action |
|---|---|---|---|---|
| W1 | `create_entity` | #10 | `create_entity`, `create_point`, `create_subject`, `create_object`, `create_event`, `create_document` | keep — `create_point` and `create_event` are **retired to a failing name that names `create_entity`**; there is no SDK alias layer (#3836 (c) ruling). The eval harness calls them by name, so its call sites migrate in Phase 2 |
| W2 | `write_knowledge_batch` | #13 | `ingest`, `write_knowledge_batch` | keep — **SDK-only name.** The batch call: one bundle writes points + entities + sources + connections atomically, with local `ref` labels so connections can address nodes created in the same call. #11609 P3 landed `write_knowledge_batch` as the approved spelling of this capability (it delegates to `ingest`, so there is one implementation). Not to be called `ingest_bundle` (jargon) or `write_graph` (collides with `graph_overview` and the graph admin namespace) |
| W3 | `register_source` | #11 | `register_source` | keep — **not foldable**: the URL is the node identity. `create_source` was retired into this name in #4282 Phase 2 (`#11609`): same signature, same body, one surface name |
| W4 | `index_files` | #12 | `index_sources_from_directory`, `mine_knowledge_from_directory`, `ingest_corpus`, `reconcile_sessions`, `session_index_health` | keep — **1 self-declared DEPRECATED** (`ingest_corpus`; measured over the five members this row lists). `index_directory`, `index_sessions` and `mine_corpus` were retired in #4282 Phase 2 (`#11609`): the first into `index_sources_from_directory` (itself renamed), the second into that same name with `file_type='agent_session'`, the third into `mine_knowledge_from_directory` — the beta row's own split, since mining is not a kind of indexing. The two legacy names remain reachable through their RETIRED MCP tools |
| W5 | `capture_knowledge` | #13 | `ingest_knowledge`, `diary_write` | **superseded — see the amendment below the split table (owner ruling 2026-10-09)**; each member retires to its OWN destination, so they no longer share one. `checkpoint` was retired into `mine_knowledge_from_session` in #4282 Phase 2 (`#11609`) as that method's `items=` arm, and #15761 widened/renamed row 16 into `ingest_knowledge` |
| W6 | `capture_session_local` | — | — | **no live PUBLIC member** — `capture_session` was retired on 2026-10-27 (#4282, code archived at tag `archive/4282-surplus-sdk-methods`); the body survives as the private `TortoiseSDK._capture_session`, and the capability returns publicly under row 16 — `mine_knowledge_from_session` at the time, `ingest_knowledge` since #15761/#15842 |
| W7 | `capture_session_hosted` | — | — | **no live member** — `commit_session` was deleted on 2026-10-27 (#4282, code archived at the same tag); the capability returns under row 16 — `mine_knowledge_from_session` at the time, `ingest_knowledge` since #15761/#15842 |
| W8 | `manage_source_trust` | #14 | `manage_source_trust`, `get_source_reliability` | keep — **`get_source_reliability` writes**. `assess_source` and `set_source_tier` were retired into `manage_source_trust` in #4282 Phase 2 (`#11609`), which dispatches on the argument (`score=` vs `tier=`) |
| W9 | `link_entities` | #15 | `link_entities`, `create_edge`, `create_derivation`, `link_source_to_entity`, `create_operator`, `create_direct_edge` | keep, collapse — **one call, dispatching internally on `kind=`**: epistemic relations build a reified operator node, structural ones a bare edge. The caller never sees the split |
| W10 | `record_decision` | #16 | `write_question`, `record_decision` | keep, collapse — `file_decision` and `file_human_approval` were retired on 2026-11-16 (#11609 Phase 2) into the two rows they now name |
| W11 | `revise_knowledge` | #17 | `update_knowledge`, `update`, `update_point`, `supersede_knowledge`, `supersede_point`, `invalidate_point`, `retract_point`, `promote_point`, `set_point_baseline`, `bulk_retract_knowledge` | keep, collapse — **the widest group; see Open items**. `update_entity` and `supersede` were retired on 2026-11-16 (#11609 Phase 2) into `update_knowledge` and `supersede_knowledge`; `quarantine_batch` left in `#12901` wave 1 |
| W12 | `delete_knowledge` | #18 | `delete_knowledge`, `delete`, `delete_point`, `delete_entity`, `delete_point_wrapped`, `bulk_delete_knowledge` | keep, collapse |
| W13 | `stabilize_beliefs` | #19 | `dream`, `compute_confidence`, `compute_reputation`, `refresh_confidence` | keep — **`compute_confidence` mislabelled read**; `refresh_confidence` is the approved row-26 name for the recompute and delegates to it (#11609 P3) |
| W14 | `approve_merge` | #20 | `approve_merge` | keep |
| W15 | `adjust_relationship` | #21 | `mitigate_operator`, `annotate_operator`, `adjust_relationship` | keep, collapse — the approved row-25 name landed in #11609 P3 and delegates to `annotate_operator` for the graded terms, so a partial adjust reads the current annotation instead of resetting it |
| W16 | `manage_deployment` | #22 | `org_*`, `graph_*`, `membership_*`, `apikey_*`, `invitation_*`, `signup_token_*` | keep, **namespaced** |
| W17 | utilities | — | `ulid`, `close` | `close` is core lifecycle; **`ulid` is a removal candidate** |

### Control plane — the `manage_deployment` members, namespaced

Operator/admin surfaces. **Not** part of the agent-facing read/write guarantee.

| # | Namespace | Members |
|---|---|---|
| N1 | `org` | `org_create`, `get_organisation_account`, `check_connection` |
| N2 | `graph` | `list_memory_graphs`, `restore_memory_graph`, `update_memory_graph`, `create_memory_graph`, `delete_memory_graph` |
| N3 | `membership` | `add_member`, `list_members`, `remove_member` — the three approved rows #11609 P3 landed. The wave-2 removals below are the OFF-SURFACE members, which stay private |
| N4 | `apikey` | `create_key`, `list_keys`, `revoke_key` — the three approved rows #11609 P3 landed. Same note: the wave-2 removals below are the off-surface members |
| N5 | `invitation` | — (every member left the surface; see the wave-2 removals below) |
| N6 | `signup_token` | — (every member left the surface; see the wave-2 removals below) |

**`check_connection` is the one member of this block that is a BETA TARGET, not a console
verb.** It is beta row 40 — the owner's replacement for the dropped `run_onboarding`
(`canonical-mcp-tools.md`, settled 2026-09-22): *"What does this credential reach?"* — and
it landed as a public method in #4282 Phase 2 (`#11609`). It reads the caller's own account
and, given a `key_id`, that credential's declared reach; that is why it is grouped with the
account/key verbs rather than with the memory surface.

### Archived

| Method | Why it is not on the target surface |
|---|---|
| `backfill_v25` | A one-shot migration setting `status='live'` where NULL and backfilling `pointKind` — targeting `ONTOLOGY_v2.5` while the schema is **v3.13**. Zero customers, pre-beta. The approved MCP list proposes the same archive for its tool (`tortoise_backfill_v25`), and this is no longer a proposal: **#12901 wave 1 (2026-11-15) retired the method**, so the baseline records no `backfill_v25` row at all — it is gone from `config/sdk-surface.json`, from `sdk-surface-baseline.md`, and from `TortoiseSDK`. The body is archived under `archive/sdk-methods/b2-sdk-retirement-wave-1/`. A migration written against a schema several versions old is a liability, not a capability. |

## What each group does

One line each, in plain language. Read/write is stated because it is a guarantee, not a
label — a read tool can be handed to an agent without handing it a way to destroy something.

### READ

| Canonical | What it does |
|---|---|
| `search_knowledge` | **Find things by text.** Full-text and hybrid search, plus suggesting where to start, searching past sessions, and summarizing a topic. |
| `list_knowledge` | **Browse and filter without searching by text** — enumerate by kind, tag, or page through results. |
| `recall_beliefs` | **Ask what the system currently believes, and how strongly.** Returns confidence, the gaps (what it does *not* know), a subgraph, provenance (who decided it, where it came from), and how a belief changed over time. |
| `get_entity` | **Fetch one node by id**, whichever kind it is — a claim, an entity, a session, an event. |
| `explore_connections` | **Walk outward from a node** — what it links to, and what those link to. Includes the governance views (what your org owns). |
| `graph_overview` | **The state of the whole graph** — taxonomy, counts, tags, sources, namespaces, topics, stale items — plus integrity checks, ontology validation, audit, and belief-engine health. |
| `review_link_candidates` | **Suggested connections the system found but has not made.** Read-only; nothing is merged. |
| `poll_events` | **Read the event log** since a point in time. |
| `inspect_batch` | **Look at a batch of items held for review.** |

### WRITE

| Canonical | What it does |
|---|---|
| `create_entity` | **Add one node** — a claim (Point), or a referent (subject, object, event, document). Creating a Point is the variant that affects beliefs; the rest do not. |
| `write_knowledge` | **Add many interconnected things in one call** — points, entities, sources, *and the connections between them*, written nodes-first so links can reference things created in the same call. |
| `register_source` | **Declare that a source exists and how much to trust it.** The URL *is* the node identity; carries a credibility tier and a date. **Reads no content.** |
| `index_files` | **Read files from disk and turn their content into memory** — points, entities, embeddings. Batched, with resume. |
| `capture_knowledge` | **An agent's own journal** — save a batch of session notes (deduped), write a diary entry, read entries back. ⚠️ **Misnamed, and it mixes a read with writes — see below.** |
| `capture_session_local` | **Turn a conversation into memory in your own graph.** Turns become points; an LLM extracts beliefs and the links between them. |
| `capture_session_hosted` | **The same, against the hosted service** — extracts locally, validates, then sends. Needs an API key and a reachable endpoint. |
| `manage_source_trust` | **Score and set how reliable a source is**, and read the cached reliability back. |
| `link_entities` | **Connect two nodes.** Epistemic relations (supports, contradicts) build an operator; everything else a plain edge. The caller does not need to know which. |
| `record_decision` | **Record a human decision or approval** as a first-class node that later retrieval can find. |
| `revise_knowledge` | **Change something already stored** — edit it, replace it with a successor, withdraw it, promote a draft, or set its starting confidence. |
| `delete_knowledge` | **Remove a node.** |
| `stabilize_beliefs` | **Recompute confidence across the graph** so beliefs settle after a change. |
| `approve_merge` | **Approve merging two things the system thinks are the same.** |
| `adjust_relationship` | **Change an existing epistemic link's strength, or annotate it.** |
| `manage_deployment` | **Administration** — orgs, graphs, members, API keys, invitations, agent signup. |
| utilities | `close` tears down connections; `ulid` generates an id. |

### Removed from the surface — 2026-11-18 (#12901 FINAL batch — **the engine surface**)

**These 29 methods are gone from the public `TortoiseSDK`, and the surface reaches its approved
size.** With them, the live class carries **48 public methods** — the approved method rows —
plus the row-1 `Tortoise(...)` entry point, which is a class and not a method: **49 approved entries, 48 methods +
the entry point, 0 off-surface.** The `#12901` batch retired all 66 off-surface names at once; the other 37
are RENAMES into approved targets and are recorded in `tortoise/sdk_retired.py::RETIRED_SDK_METHODS`
with the hint that names their replacement. This section records the **29 departures** — the names
whose owner-ledger row does not authorise a single replacement.

**Every one was PRIVATISED, not deleted** — `def name` became `def _name` and the body is
unchanged, so nothing the engine does was lost. Two of them needed a different private spelling
because `_name` was already taken: `audit` → `_audit__svc` (it would have shadowed the audit-EVENT
logger, swapping two bodies) and `delete_entity` → `_delete_entity__svc` (it would have shadowed
the DETACH-DELETE primitive it delegates to, making it infinitely recursive). Both are recorded in
the reason cells of `REMOVED_SDK_METHODS`.

**Why these are departures and not renames.** Eleven of them have a destination the ledger records
but do not have an *approval*: their owner row names **two** approved targets (a choice — the
annotate/strength split, the confidence/timeline split, the promote/baseline/drafts split, the
recall row) or states that the name is *dropped, not folded*. A hint on such a name would assert an
approval nobody wrote, so the destination is recorded here and in
`FINAL_DELETION_DESTINATIONS` and **no hint is emitted** (`#3836` (c)). The remaining eighteen are
engine primitives, utilities and one relocation for which the ledger records no destination at all:
`compute_confidence`, `compute_reputation`, `create_edge`, `delete`, `delete_entity`, `diary_write`,
`dream`, `get_confidence`, `get_point`, `ingest`, `org_create`, `reconcile_sessions`, `resolve_id`,
`stale_points`, `test_guard`, `tortoise_fts_query`, `ulid`, `update`.

⚠️ `test_guard` is **kept and relocated**, in the ledger's own words — it guards the production-wipe
incident, so its code survives, but it is test infrastructure and it leaves the product SDK.

| Removed method | What it did | The 40-method target it was recorded against |
|---|---|---|
| `annotate_operator` | Annotate an operator Point with its four epistemic dimensions. **Body went PRIVATE** (`_annotate_operator`). | `update_knowledge` |
| `belief_timeline` | The dated belief chain for a topic. **Body went PRIVATE** (`_belief_timeline`). | `poll_events` |
| `calibrate_summary` | Audit graph calibration state, per-point. **Body went PRIVATE** (`_calibrate_summary`). | `check_confidence` |
| `mitigate_operator` | Create a mitigation Point that dampens an operator's edges. **Body went PRIVATE** (`_mitigate_operator`). | `adjust_relationship` |
| `promote_point` | Reviewer-gated draft to live promotion (promotes its operators too). **Body went PRIVATE** (`_promote_point`). | `update_knowledge` |
| `recall_gaps` | The \"gaps\" recall — load-bearing claims with no support. **Body went PRIVATE** (`_recall_gaps`). | `check_confidence` |
| `recall_state` | The \"state\" recall — what is true and how strongly held. **Body went PRIVATE** (`_recall_state`). | `check_confidence` |
| `recall_subgraph` | The \"subgraph\" recall — the complete connected component. **Body went PRIVATE** (`_recall_subgraph`). | `explore_connections` |
| `session_context` | \"What happened last session\" — diary, Points, Events, confidence. **Body went PRIVATE** (`_session_context`). | `poll_events` |
| `set_point_baseline` | Set the Beta prior evidence for a claim. **Body went PRIVATE** (`_set_point_baseline`). | `update_knowledge` |
| `volunteer_context` | Volunteer memory context for a turn window. **Body went PRIVATE** (`_volunteer_context`). | `poll_events` |
| `compute_confidence` | Run EP belief propagation and return convergence data. **Body went PRIVATE** (`_compute_confidence`). | — |
| `compute_reputation` | Derive a Subject's reputation from event outcomes. **Body went PRIVATE** (`_compute_reputation`). | — |
| `create_edge` | The typed structural-edge writer the link verbs dispatch into. **Body went PRIVATE** (`_create_edge`). | — |
| `delete` | One delete dispatch for a Point OR an entity. **Body went PRIVATE** (`_delete`). | — |
| `delete_entity` | Delete any entity by ID (the entity-shaped arm behind `delete`). **Body went PRIVATE** (`_delete_entity__svc`). | — |
| `diary_write` | Write an agent diary entry. **Body went PRIVATE** (`_diary_write`). | — |
| `dream` | The whole-graph EP stabilization pass. **Body went PRIVATE** (`_dream`). | — |
| `get_confidence` | Read one claim's EP confidence. **Body went PRIVATE** (`_get_confidence`). | — |
| `get_point` | Read a Point by ID. **Body went PRIVATE** (`_get_point`). | — |
| `ingest` | Heterogeneous bulk write with granularity and promotion policy. **Body went PRIVATE** (`_ingest`). | — |
| `org_create` | Provision an org with its own graph namespace. **Body went PRIVATE** (`_org_create`). | — |
| `reconcile_sessions` | Scan for unindexed sessions and reconcile them. **Body went PRIVATE** (`_reconcile_sessions`). | — |
| `resolve_id` | Resolve a legacy/numeric/ULID id to the canonical Point id. **Body went PRIVATE** (`_resolve_id`). | — |
| `stale_points` | Points not updated in N days. **Body went PRIVATE** (`_stale_points`). | — |
| `test_guard` | Assert the connected graph is safe for destructive test teardowns. **Body went PRIVATE** (`_test_guard`). | — |
| `tortoise_fts_query` | The full-text (RRF-fused) search leg. **Body went PRIVATE** (`_tortoise_fts_query`). | — |
| `ulid` | A ULID generator. **Body went PRIVATE** (`_ulid`). | — |
| `update` | One update dispatch for a Point OR an entity. **Body went PRIVATE** (`_update`). | — |

### Two problems this exposes

**1. `capture_knowledge` mixes a read with writes.** Its members are `checkpoint` and
`diary_write` (writes) and `diary_read` (**a read**). That breaks the rule the rest of this
list is built on: a tool on the customer-grantable surface is either read or write, never
both. It has to split.

**2. `capture_knowledge` does not describe what it does.** The members are an agent's own
journal, not knowledge capture. `capture` also now collides with
`capture_session_local` / `capture_session_hosted`, which *do* capture sessions.

**Proposed split** (owner decision) — ⛔ **SUPERSEDED (owner ruling 2026-10-09, #4282). Do not action this table.**

| Was | Becomes | Kind |
|---|---|---|
| `checkpoint`, `diary_write` | `write_journal` | write |
| `diary_read` | `read_journal` | read |

**⛔ Amendment — owner ruling 2026-10-09 (#4282).** The split above was never adopted. When the two
owner-approved docs were reconciled, they disagreed about these three names and the owner ruled
— *"The approval wins; the table is the defect"* — that **`canonical-mcp-tools.md` governance
governs** (2026-10-09). That doc **absorbs** each member into the replacement that already exists
for it, so **no `write_journal` / `read_journal` names are created** — and the three no longer
share **one** W5 destination. Each retires to its own:

| Was | Becomes instead | Authority |
|---|---|---|
| `diary_write` | `create_entity` (W1) | `canonical-mcp-tools.md` row 10 |
| `checkpoint` | `mine_knowledge_from_session` (beta's name for canonical row 13 `capture_knowledge`) | `canonical-mcp-tools.md` row 13 |
| `diary_read` | `list_knowledge` (R2) | `canonical-mcp-tools.md` "Removed entirely" |

**They remain W5 members**, and that is not a contradiction: this partition is keyed by each
method's *current* name, so a group records where a method IS, never where it GOES. The rendered
rename table lists all three under W5, each against its own target — which is exactly the split
the group's single action row no longer supplies. Do not read W5's membership as a shared
destination; read the per-member rows.

**OVERRIDES:** this doc's `write_journal` / `read_journal` split — the canonical menu's absorptions govern, so each journal method retires into the replacement that already exists for it rather than becoming a new name. The reconciled destinations are recorded in `docs/product/bridge-table.md` and `docs/product/beta-sdk-surface.md`; the marker and the ruling reasoning are in the `OVERRIDES:` comment in `tools/bridge_table.py`, and the plan of record is the mapping comment on #4282.

What **survives** the amendment: the diagnosis below (the read/write mix and the name collision are
real, and they are *why* the group dissolves), and the ontology flag (`wing` / `room` appears
nowhere in `docs/ONTOLOGY.md`) — the retirement settles the **names**, not that vocabulary, so
whether the parameters survive the absorption remains open and is recorded on **#4282**, which owns
the replacements' parameter surface.

**Also observed:** `checkpoint` and the diary methods take `wing` / `room` parameters.
That vocabulary appears nowhere in `docs/ONTOLOGY.md`, which models graphs, namespaces and
containment differently. These three methods may descend from an earlier memory model and
should be checked against the ontology before they are carried forward — flagged, not
concluded.

## What collapses — and what the discriminator is

Most rows below are genuine duplicates: the members differ by nothing, by a type, or by a
flag — rarely by capability. Where the discriminator **already exists** the row says so;
where it does not (a parameter that must first be forwarded, or a name that has to be
invented) the row says that instead, because those are not renames.

| Members | Discriminator | Evidence |
|---|---|---|
| `create_or_update_point` → `create_point` | `dedup` — a `**props` key popped with default **`False`** (not a declared parameter) | single-statement delegate |
| `batch_create_points` → `create_point` / `ingest` | — | comprehension, no batch semantics |
| `create_subject` / `create_object` / `create_document` → `create_entity` | `type ∈ {subject, object, event, document}` | explicit raise on anything else |
| `create_derivation` → `create_edge` | `relation = 'wasDerivedFrom'` | already in the edge allowlist |
| `delete_point_wrapped` → `delete` | return shape | MCP-layer adapter |
| `index_sessions` / `ingest_corpus` → `index_directory` | `file_type` | both self-declared DEPRECATED in their own docstrings |
| `supersede_point` / `invalidate_point` → `supersede` | `transfer_edges: bool` — **but `supersede_point` also carries `valid_from`** (kw-only, the bi-temporal window stamp) that `supersede` does not forward. The collapse is **lossy**: `supersede(old, new, valid_from=…)` raises `TypeError` | dispatcher exists; `valid_from` must be added to it |
| `mitigate_operator` / `annotate_operator` → `operator_action` | `action ∈ {mitigate, annotate}` — **but `mitigate_operator` takes `credibility`**, which drives the mitigation's Beta baseline and which `operator_action` does not forward. Because `operator_action` accepts `**kwargs`, passing it is **accepted and ignored** — a silent behaviour change | dispatcher exists; `credibility` must be forwarded first (the MCP handler has the same hole) |
| `update_point` / `update_entity` → `update` | node label, auto-resolved | dispatcher exists |
| `delete_point` / `delete_entity` → `delete` | node label, auto-resolved | dispatcher exists |
| `invitation_get_by_token` / `_by_id` → `invitation_get` | **no discriminator yet — `invitation_get` is a new name.** The two paths are not interchangeable: one verifies a salted hash, the other matches a ULID in the registry | the two lookups differ; merging is a design decision, not a rename |

**The highest-leverage item in this document.** Four of the group canonicals — `search`,
`get(type=)`, `overview(section=)`, `recall(mode=)` — are *already implemented in the MCP
handlers* (`mcp_server.py` dispatches `tortoise_search`, `tortoise_get` over 7 types,
`tortoise_overview` over 12 sections, and `tortoise_recall` over 4 modes). The SDK never
grew the mirror for any of them. Adding those four dispatchers to the SDK is **purely
additive** — it breaks no caller, notably not the eval harness, which drives `TortoiseSDK`
by method name. It presents the consolidated surface without touching a single existing
call site. All four are **new SDK names**, so all four need explicit approval under the
#3863 freeze.

## What does *not* merge

We have been wrong about this twice already, so the blockers are recorded explicitly.

| Pair | Blocker |
|---|---|
| `create_source` ↛ `create_entity` | the **URL is the node identity**; plus tier canonicalisation, conditional MERGE on `contentHash`, evidence-age clock, and its own journaling contract |
| `create_operator` ↔ `create_direct_edge` | operator **node** vs bare edge — different EP factor extraction; a `reify` flag would silently change semantics |
| `retract_point` ↔ `supersede` | retract has **no successor** |
| `promote_point` ↔ `update_point(status='live')` | promote also promotes incident operators, under reviewer gating |
| `capture_session` ↔ `commit_session` | local extraction vs extractor-v2 + Layer-1 POST |
| `provenance` ↔ `get_provenance_chain` | different edge chains: who-decided vs extracted-from |
| `list_graphs` ↔ `list_memory_graphs` | raw DB graph names vs control-plane rows — **same problem as the tool layer's `get_entity`** |
| `compute_confidence` ↔ `get_confidence` | eager run vs lazy read — both write (below) |
| control-plane CRUD families | different labels, validation and audit per family |

## Competitor evidence

Fourteen comparable products were surveyed on one question: **how do they structure their
public SDK/API surface?** Counts were derived by parsing source with `ast`, not from prose.

| Product | Public methods | Structure | Read/write split |
|---|---|---|---|
| Graphiti | 13 | one flat class | by verb |
| Mem0 | 14 | one flat class | by verb |
| MemOS | 26 | flat class + facade | by verb |
| Pinecone `Index` | 27 | two flat objects by plane | by plane |
| Chroma | 17 + 17 | two flat objects | by object |
| Cognee | ~40 exports | free functions | by **phase** (`add` → `cognify`) |
| Neo4j GraphRAG | 6 retrievers × 1 | class-per-strategy | by class role |
| MS GraphRAG | 11 | free functions | by search strategy |
| Letta | 16 resources | 2–3 level resource tree | by resource |
| Supermemory | 36 across 5 resources | namespaced | by resource |
| Zep Cloud | 95 across 8 namespaces | 2-level tree | by namespace |
| Weaviate v4 | per-namespace | namespace per operation class | by namespace |
| Basic Memory | 29 MCP tools | tool-first, no client class | explicit `readOnlyHint` |
| LangMem | 9 exports | factory functions | by factory kind |

**Converged patterns** (counts are of the 14 surveyed):

1. **Small closed verb vocabulary — 14/14.** Nobody invents a domain verb for the happy path.
2. **Verb-first, snake_case — 13/14.** The exception is the tool-first product, because an LLM selects from its list.
3. **Above ~30 methods, the pattern is to namespace** — Zep (95), Letta (16 resources), Supermemory (36 across 5 resources) and Weaviate all use namespaces or resource trees. Cognee is the counterexample on this table's own evidence: ~40 exports exposed as **free functions**, flat and untenanted. This is a tendency, not a rule — and it is this document's reading of the table, not a finding of the source.
4. **Flat classes cluster at 13–27 — 5/5.** The largest flat *memory* client is MemOS at 26. (Pinecone's `Index` carries 27 names but is one of **two** flat objects by plane, so whether it counts as a single flat surface is ambiguous — **UNVERIFIED**.)
5. **One high-level call with many effects is the default; primitives stay public — 11/14. Nobody hides them.**
6. **Read/write separation is by naming or namespace — 14/14. Never separate client classes.**
7. **Every retirement observed involved a warning or a parallel surface — never a silent rename.**
8. **A raw escape hatch exists in the majority — 9/14**.

**Where this lands for us.** 150 public methods on one flat class was ~5.6× the largest flat
surface observed (Pinecone's `Index`, 27). But the
evidence does **not** say "delete 128 methods" — it says **namespace**, and it says
**collapse the aliases**. The sketch above does exactly that: **32 groups over the 124 members
live when it was written** (149 when the sketch was first drawn; the 26 deleted names took 26
members with them) — 26 memory-facing
(R1–R9, W1–W17) and 6 control-plane namespaces (N1–N6) —
reached by grouping and merging; the retired primitives stop resolving — a call raises with the
hint naming its replacement (#3836 (c)) — and `backfill_v25` is archived. The
control plane is what moves behind namespaces; the memory surface
is what mirrors the approved 23-tool list.

## Declaration defects

Found while building this list. None is fixed here — this document changes no code.

1. **Three read-named methods write.** `get_confidence` refreshes and stores the score: its own
   docstring says the lazy-dream path "WRITES `n.confidence`", and it calls
   `dream(dirty_only=True, ...)`, which runs `SET n.confidence = p.c`. `compute_confidence`
   writes the same property eagerly. `get_source_reliability` writes a reliability cache.
   **Resolved for the MCP surface by #4122 (2026-10-21):** the three `_ro()` read-only
   declarations are gone — `get_confidence`, `compute_confidence` and `packs_list` are
   `risk="maintenance"` in `tortoise/tool_registry.py`, which keeps `graphs:read` (KEY SCOPE is
   unchanged, so `recall_beliefs` may still absorb them) and derives `readOnlyHint: false`, so no
   client auto-approves them as a read. The store-and-return behaviour is the tier's defining
   behaviour, recorded in the `OVERRIDES:` note under *reads and writes never share a tool* in
   `docs/product/canonical-mcp-tools.md`. What remains is the METHOD-name half (a name beginning
   `get_`/`compute_` that writes), which the rename pass below owns.
2. **The control plane writes on first use.** Every registry-backed read (`org_get`,
   `list_memory_graphs`, `apikey_list`, `membership_list`, `invitation_list`, and others) calls into
   a registry helper that on a cold handle issues `CREATE INDEX` statements. Idempotent, but
   a read that writes.
3. **Five registry `sdk_method` values resolve to no method on `TortoiseSDK`** — their
   handlers reach the projection or a module function directly. Each is annotated in-source
   as deliberate (`# navigation.entityProfile — not a direct SDK method`, `# pack_state
   helper, not an SDK method`), and `tools/surface-guard.py` treats `sdk_method` as part of
   the frozen baseline. So the annotations and the defect coexist: the *comment* is
deliberate, the *unresolvable binding* is still wrong — the manifest itself carries
`recommendation: fix-declaration` on all five, and the open item below folds them into
#4035's class. Listed here so the bridge table knows those five bindings are by handler,
not by method name.
4. **Exactly one method has no code caller:** `complete_source` — no call site in
   `battery/`, `tools/`, `tortoise/`, or `tests/`. It is named in the generated manifest
   and in docs, but a mention is not a caller. Every other method on the surface is reached
   by the eval harness, tooling, the hosted REST layer, or tests.

## Callers that must be migrated first

The eval harness drives `TortoiseSDK` **by method name** — no eval or benchmark invokes an
MCP tool. So a *tool* rename is invisible to it and an *SDK* rename is not. Every name below
is **retired**, not aliased: after Phase 2 a call to it **fails and names its replacement**
(#3836 (c) ruling — no SDK alias layer, no warning shim, no call telemetry). The two names that
are themselves targets — `create_entity` and `close` — do **not** retire and need no migration;
they are listed because the harness calls them and their signature must not drift under it. So
this is not a set of names to preserve; it is a migration order, because these in-repo callers
are the only callers that exist:

`create_point` · `create_operator` · `create_event` · `create_entity` · `get_point` ·
`ingest` · `recall_state` · `promote_point` · `mitigate_operator` · `compute_confidence` ·
`retract_point` · `dream` · `tortoise_fts_query` · `close`

## What we have that competitors do not — and why

> **⚠️ This table uses its own W/N numbering, which is NOT the numbering of the 32-group target
> list above.** The labels `R1–R9`, `W1–W17`, `N1–N6` are reused here for different groups: above,
> `W2` is `write_knowledge`; here, `W2` is `create_source`/`complete_source`. This table also uses
> `W18`, `W19` and `N7`, which exist nowhere in the target list. **Cross-reference by method name,
> never by label.** Reconciling the two schemes is part of Phase 0.3b, which owns the per-name SDK map.

Every method outside the **consensus core** needs a justification strong enough to survive
review. The core, measured across 13 competitors, is only **six capability buckets** —
*add · search · get/list · delete · update · namespace-scoping* — each held by 10–13 of 13
products. Anything else on our surface is differential and must earn its place.

Justification strength is graded honestly, including where it is weak. "Nobody else does
this" is **not** by itself a strong justification, and several entries below fail that test.

| Group | Members | Nearest competitor capability | Justification | Strength |
|---|---|---|---|---|
| R1 | `tortoise_fts_query`, `query`, `paginated_query`, `query_points_by_tag`, `suggest_entry_points`, `search_sessions`, `issue_insight`, `topic_summarize`, `annotate_ask_hits` | search (13/13) | **Core — table stakes.** | — |
| R2 | `recall_state`, `recall_gaps`, `recall_subgraph`, `retrieval_legs`, `volunteer_context`, `session_context` | none for gaps | Belief-propagation recall. `recall_gaps` — *what the graph does not know* — has **no analogue in any surveyed product**. | **strong** |
| R3 | `get_point`, `get_entity`, `get_session`, `get_events`, `resolve_id` | get/list (12/13) | **Core.** | — |
| R4 | `expand_relationships`, `traverse`, `get_owned_entities`, `get_org_structure` | Graphiti search, Neo4j retrievers | Graph-native traversal reachable *without* an LLM. Competitors fold traversal into search. The two governance members are ours alone. | adequate |
| R5 | `status`, `taxonomy`, `list_*`, `audit`, `check_structure`, `validate_domain`, `stale_points`, `summarize_structure`, `dream_health_check`, `dream_health_state`, **`test_guard`** | `cognee.validate` | Graph structural validation — **Cognee has this**, so the claim is *"we differ in kind"*: ours is ontology-aware (`docs/ONTOLOGY.md`) where Cognee checks orphaned edges and identity mismatch generically. **`test_guard` is kept — see the note below the table.** | adequate |
| R6 | `get_cross_lens_candidates`, `list_dedup_candidates` | `detect_contradictions` (Cognee, internal) | A **read-only** review queue for link candidates — surfaces the candidate, never auto-merges. No competitor exposes candidate review as public API. | adequate |
| R7 | `get_provenance_chain`, `belief_timeline`, `get_historical_knowledge` | provenance graph (Cognee) | Cognee also has provenance, so ours must differ in kind: ours is **who decided** (Point→authoredBy→Subject→delegation) to their **where it came from**. `belief_timeline` — how a belief itself changed over time — has no analogue. | adequate / strong |
| R8 | `poll_events`, `list_batch`, `list_batches` | `history` (Mem0), `runs` (Letta) | A graph-native event log with batch containment. | adequate |
| R9 | `get_confidence`, `calibrate_summary`, `calibration_passed` | PSL, OpenCog PLN, NARS, Knowledge Vault | Belief propagation over a graph. **Not novel as a mechanism** — PSL, PLN and NARS all do BP with evidence revision, and Knowledge Vault fused probabilistic claims at web scale. **Novel only as a shipped product surface**: no commercial graph database found that ships belief propagation (Neo4j, Neptune, ArangoDB, TigerGraph, Memgraph, FalkorDB treat confidence as an ordinary property). | **strong as product, not as method** |
| W1 | `create_entity`, `create_point`, `create_subject`, `create_object`, `create_event`, `create_document`, `create_or_update_point`, `batch_create_points` | add (13/13) | **Core.** | — |
| W2 | `create_source`, `complete_source` | `write_note`, `add` | A **source with a credibility tier** whose URL *is* its identity. No competitor models source trust; credibility is not a field anywhere in the survey. | **strong** |
| W3 | `create_edge`, `create_derivation`, `link_source_to_entity` | `add_triplet` (Graphiti) | Typed edges constrained to an ontology allowlist, versus a free-form triplet insert. | adequate |
| W4 | `create_operator`, `create_direct_edge` | `rdfs:subClassOf`, `owl:disjointWith` | ⚠️ **Corrected.** Typed entailment AND incompatibility as first-class relationships are **standard RDF/OWL** (`subClassOf`, `disjointWith`, `complementOf`) — a novelty claim here would be **false**. What is *not* standard: the relation itself as a **weighted, mitigatable graph object with mutation history**. That narrower claim is the defensible one. | **narrow — see correction** |
| W5 | `index_file`, `index_directory`, `ingest_corpus`, `index_sessions`, `mine_corpus`, `reconcile_sessions`, `session_index_health`, `backfill_about_entities` | ingest (13/13) | **Core**, with file-hash resume — Cognee has `sync`, so this is table stakes rather than differential. | — |
| W6 | `ingest` | add (13/13) | **Core — and the single most capable call on the surface**: one bundle writes points + entities + sources + connections atomically, with local `ref` labels so edges can reference nodes created in the same call. It is currently folded into `capture_knowledge`; see Open items. | — |
| W7 | `capture_session`, `checkpoint`, `diary_write`, `diary_read` | Letta conversations, Cognee session | Turn a session into memory with LLM extraction. Episodic-memory bucket is real (6/13). | adequate |
| W8 | `commit_session` | same | Same user action, **different backend**: it extracts locally (5-stage v2 pipeline), Layer-1 validates, then POSTs to `/v1/sessions/commit`. `capture_session` writes to the local graph. The distinction is real — commit needs a hosted endpoint and an API key — but a caller thinks *"capture this session"* either way. | adequate, **badly named** |
| W9 | `update`, `update_point`, `update_entity` | update (11/13) | **Core.** | — |
| W10 | `delete`, `delete_point`, `delete_entity`, `delete_point_wrapped` | delete (12/13) | **Core.** | — |
| W11 | `supersede`, `supersede_point`, `invalidate_point` | Graphiti `invalid_at`/`expired_at` | Supersession is **implicit in theirs** (an ingest side effect they never expose) and **explicit in ours** — a first-class operation with edge transfer. | **strong** |
| W12 | `retract_point` | none | A claim is **withdrawn without a successor**. Every competitor either deletes or supersedes; none retracts. | **strong** |
| W13 | `promote_point`, `list_drafts`, `quarantine_batch` | Cognee write proposals | Draft→live promotion that also promotes incident operators, under review gating. Nobody else has a draft lifecycle for claims. | adequate |
| W14 | `operator_action`, `mitigate_operator`, `annotate_operator` | none | `mitigate_operator` dampens an operator's effective weight — **no surveyed system has a mitigation-bearing operator object**, in RDF/OWL, PSL, Cyc, PLN or any graph DB. This is the narrowest defensible novelty in the operator family. | **strong** |
| W15 | `set_point_baseline` | **none** | Declares a claim's **starting belief** (the Beta prior) with provenance on who set it. No product has a per-claim prior. | **strong** |
| W16 | `dream`, `compute_confidence`, `compute_reputation`, `record_calibration` | `mem_scheduler` (MemOS) | Ours recomputes **beliefs** over a graph; MemOS reschedules **storage**. Different in kind, not degree. | **strong** |
| W17 | `assess_source`, `set_source_tier`, `get_source_reliability`, `backfill_sources` | none | Source credibility is a first-class, scored, cached property. Absent from every product surveyed. | **strong** |
| W18 | `approve_merge` | TerminusDB (claimed) | Every surveyed **memory** product resolves entities automatically. ⚠️ **Corrected:** TerminusDB *claims* change-request/approval on merge (vendor prose, **unverified** — API docs not read), and Cyc historically required human adjudication of contradictions. Our novelty is narrower: the gate is keyed to **epistemic state** (belief deltas, contested claims), not structural field conflicts. | **moderate — trigger differs, shape does not** |
| W19 | `file_decision`, `file_human_approval` | `propose_sql_write` (Cognee) | Decisions are **graph nodes** that participate in retrieval, not a pending queue beside the graph. | **strong** |
| N1–N6 | `org_*`, `graph_*`, `membership_*`, `apikey_*`, `invitation_*`, `signup_token_*` | Chroma AdminClient, Weaviate users/roles, Letta access_tokens | Multi-tenant SaaS control plane. **Two sub-blocks, and they are not the same thing.** `signup_token_*` (3) is the **agent self-signup path** — `agent_signup` (#1709) mints org + membership + API key in one transaction, and `signup_token_recover` is documented keyless recovery ("mint a NEW key on the token's org"). Since we intend agents to sign themselves up with an API key, **this is product capability, not admin** — justification upgraded to strong. `invitation_*` (8) is admin: inviting *humans* into an org, which no competitor models as API. | `signup_token_*` **strong**; `invitation_*` adequate / **weak on size** |
| N7 | `ulid`, `close`, **`test_guard`** | `close` (7/13) | `close` is core lifecycle. **`ulid` is an ID utility no competitor exposes; `test_guard` is a test helper.** | **weak** |

### What does not survive review

Evidence, not taste. These are the entries whose justification is weak on its own terms:

| Entry | Why it fails |
|---|---|
| **`ulid`** | An internal ID utility. Nothing competitor-side exposes one; callers can generate ULIDs. |
| **`invitation_*`** (8 methods) | Absent across the field because nobody *invites* — they create users directly. Eight public methods for an administrative flow no competitor models. |
| **`commit_session`** — *the name, not the method* | A distinct backend is a fine distinction to keep; the name does not convey it. A caller cannot tell it means "commit to the hosted service" rather than "finish capturing". |
| **`test_guard`** — *withdrawn, kept* | Its docstring is *"Assert the connected graph is safe for destructive test teardowns… Raises RuntimeError if the graph appears to be a production graph"* — it guards the exact incident this project already suffered (the FalkorDB production wipe). Nothing is wrong with the method; its **classification** is wrong: test infrastructure on the product surface, which should be documented as test-only rather than marketed as a capability. |
| **`signup_token_*`** — *withdrawn, kept* | Reclassified as the **agent self-signup path**, not admin CRUD: `agent_signup` (#1709) mints org + membership + API key in one transaction, and recovery is keyless by token. If agents are meant to sign themselves up with an API key, this is core product capability. |
| `complete_source` | Zero code callers. |
| `backfill_v25` | Already archived — targets a schema several versions old. |
| The five unresolvable `sdk_method` values | Declarations that do not resolve (`recommendation: fix-declaration` in the manifest). |

### The honest headline

⚠️ **A prior revision of this section was wrong, and the correction matters.** It compared us
against **memory** products and concluded that two capabilities — belief propagation and
epistemic operators — were "genuinely unprecedented". That comparison set cannot support the
claim. Against **graph, knowledge-graph and reasoning systems**, most of it does not survive:

- **Typed entailment and incompatibility as first-class relationships are standard RDF/OWL**
  (`rdfs:subClassOf`, `owl:disjointWith`, `owl:complementOf`), long before us. Claiming novelty
  there would be **false**.
- **Belief propagation over a graph is not novel as a mechanism** — PSL, OpenCog PLN and NARS
  all propagate belief with evidence revision; Knowledge Vault fused probabilistic claims at
  web scale; provenance semirings (PODS 2007) handled provenance *of a probability*.
- **Contradiction detection is built into production systems** — GraphDB (on the commit path),
  Stardog (with inconsistency proof trees), Cyc (a Contradiction Resolver).
- **Approval on merge is at least marketed** — TerminusDB claims change requests, though on
  **structural** conflicts rather than epistemic ones.

**What survives is narrower, and it is an integration claim, not a capability claim:**

> No documented knowledge system ships belief propagation whose factors are **user-authored
> epistemic operators**, surfacing contradiction as a **probabilistic contestedness signal**,
> gated by **human approval**, and driving **confidence-weighted retrieval** — in one product,
> applied to agent memory.

Each column exists somewhere — Cyc (entailment + contradiction resolver + TMS), PSL and PLN
(probabilistic BP over typed implication links), Stardog and GraphDB (production entailment,
inconsistency detection, proof trees). **None ships them together**, and none is a graph store
with an agent-memory API. Confidence-weighted retrieval is the least crowded of the six.

**The three closest systems**, and why they are not the same thing:

| System | Why it comes close | Why it is not us |
|---|---|---|
| **Cyc** | Entailment + disjointness, a Contradiction Resolver, truth maintenance, human adjudication | Its truth model is **five-valued and explicitly non-probabilistic** — Lenat's paper states Cyc "eschews numeric certainty factors" and reasons by argumentation |
| **PSL / OpenCog PLN** | Probabilistic inference over typed implication links; PLN's Revision merges conflicting evidence | **Frameworks, not stores** — rules live in a program file, not as graph objects; no approval gate, no retrieval layer, no API to a memory product |
| **Stardog + GraphDB** | Production entailment, built-in inconsistency detection on commit, proof trees showing rule and premises | **Monotonic, two-valued logic.** No belief, no propagation, no confidence-weighted ranking |

**And a gate on making the claim at all:** our own eval spec records that before #855
contradiction was **invisible** (variance 0.006 against a 0.04 threshold) and attacks *raised*
confidence. The epistemic differentiator is therefore true **only of the post-#855 engine with
the thresholds re-calibrated** — otherwise it describes a design aspiration the product does
not yet exhibit.

Everything else that looks differential is really an instance of the six core buckets with
our own semantics attached, which is defensible — but it is not a moat, and should not be
justified as one.

## Open items

| Item | Needs |
|---|---|
| The **four** new dispatchers (`search`, `get(type=)`, `overview(section=)`, `recall(mode=)`) | approval — additive, but they add names to a frozen surface |
| `invitation_get` | approval — a new name; the two lookup paths differ (salted-hash verify vs ULID match), so this is a design decision, not a rename |
| `supersede` parameter forwarding | `valid_from` must be forwarded before the collapse is safe — today it is either a `TypeError` or silently ignored. (`operator_action`, the other half of this row, was DELETED by #4282, so its forwarding question is moot) |
| **`ingest` needs its own MCP tool name** | It is the only call that writes points + entities + sources + connections atomically — the batch-and-relationships upload — yet it is folded into `capture_knowledge` alongside two session workflows. Rename it out, or rename the container. |
| `test_guard`, `ulid` | No product justification exists for either. Candidates for removal from the public surface. |
| ~~`commit_session`~~ | **MOOT — #4282 retired both it and the public `capture_session`** (2026-10-27). The question ("a distinct user action, or an internal pipeline split?") is answered by history: it was a split, and the surviving doors are the hosted `_capture_session_impl` and the private `TortoiseSDK._capture_session`. |
| `invitation_*` (8), `signup_token_*` (3) | 11 public methods for administrative flows no competitor models as product API. Keep as namespaced admin, or reduce. |
| `get_confidence` / `compute_confidence` | **✅ RESOLVED for the MCP surface by #4122** — both are `risk="maintenance"` in `tortoise/tool_registry.py`: `graphs:read` still reaches them (KEY SCOPE unchanged) and the served `readOnlyHint` is now `false`, so no client auto-approves them as a read. What remains is the METHOD-name half (a `get_`/`compute_` name that stores), owned by the rename pass above. |
| `get_source_reliability` | a decision: fix the declaration, or add a `write_back: bool` parameter — it is `risk="write"` today (a write-through cache refresh), so the read/write guarantee holds for the PERMISSION but a read-named method still writes |
| The control-plane cold-handle write | approval of a fix, or an explicit exemption for operator-only surfaces |
| Five phantom `sdk_method` registry values | folded into #4035's class of defect |
| 26 memory-facing groups vs the approved 23 tools | whether the SDK mirrors the tool list 1:1 or stays a superset |
| `list_graphs` vs `list_memory_graphs` | a naming decision — raw DB graph names vs control-plane rows |
| `ulid`, `close`, `test_guard` | whether utilities belong on the public surface at all |

## Sequencing

1. **This list** → owner approval.
2. **The bridge table** (each tool's `type=`/`mode=` → the SDK method behind it) — the pre-flight.
3. **The SDK dispatchers**, which are additive and unblock the mirror.
4. **Collapse the aliases**, then **retire the old names to a failing name that names the
   replacement** (#3836 (c) ruling — no SDK warning shim). The in-repo callers listed above
   are the only callers, so migrating them is what makes this step safe.
5. **Namespace the control plane.**

## Verification notes

- Method count and membership were derived by parsing `tortoise/sdk.py` with `ast`, not
  from documentation or from the manifest's prose.
- The merge verdicts were checked against the method bodies, following delegation one level
  into helpers — not inferred from names. This is how `get_confidence`'s write was found.
- Caller evidence is a repo-wide search for each method name across every tracked file.
- Competitor counts come from a **prior external analysis pass** — an `ast` parse of each
  project's source on its default branch. They are **UNVERIFIED in this repo**: nothing here
  reproduces them, and the per-product figures should be treated as reported rather than
  confirmed. The *converged patterns* drawn from them are this document's inference, not the
  source's conclusion. Where a figure is approximate, or a namespace makes a flat integer
  misleading, the table says so.
