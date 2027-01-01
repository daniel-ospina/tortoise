---
title: Vision — the MCP and SDK surface
status: approved-scope
type: synthesis
domain: capability
doc_status: live
created: 2026-09-21
ownedBy: epistemic-team
aboutSubjects: tortoise-memory
products: [tortoise]
aboutObjects: [tortoise-mcp, tortoise-sdk]
---

# Vision — the MCP and SDK surface

## The vision, in one paragraph

**A developer should be able to read our entire surface in a sitting and know what to call.**
Today they cannot: the MCP server serves **8 tools** (8 of them advertised, 0 retired shims — the `graph_overview`
container retired five names into one, #4282 Phase 3.2 deleted five `run_onboarding` tools, the
batch-1 archives of #11609 removed four no-destination tools, #11609 Phase 2's READ/QUERY
containers retired nine more, its WRITE/MUTATE containers retired fourteen more into six, its
SOURCES/MINE/SESSION containers retired seven more into six, #11609's door-retirement wave
retired seven more into containers that were already advertised, and #11609 lane P1 built the
POINT and DIARY arms on `create_entity` and retired `tortoise_create_point` /
`tortoise_diary_write` into them, #11609 P6 retired the two `rest_spec` doors into arms
their containers already had and its DELETE pair into the kept delete entry, and #11609 lane P7
registered the four approved target names that had no entry and retired five doors forward into
them), and
the SDK **48 methods** (26 surplus names deleted by
`#4282`, five more retired by `#12901` wave 1, fourteen READ/QUERY re-privatised plus four
WRITE/MUTATE and seven SOURCES/MINE/SESSION doors retired into containers by `#11609`, sixteen
control-plane doors closed by `#12901` wave 2 — each body kept, privately — then eleven
approved names delivered by `#11609` P3, and finally the remaining 66 off-surface methods
privatised by `#12901`'s final batch, 105 → 39), with five
overlapping ways to search, four ways to revise, seven ways to create a node, and a
lifecycle nobody owns. The target is a surface small enough to hold in your head, where every
name says what it does, every operation says what it will do to your data, and

> **anything that changes what happens to the caller's data is legible at the call site.**

That is the single principle the whole list is derived from — not a size target. Size is the
measurement, not the goal.

**Two audiences, two halves:**

| | Who | What it is |
|---|---|---|
| **The memory API** | An agent, or code acting for one | Read and write **one memory graph**. This is the MCP surface, mirrored in the SDK. |
| **The tenancy API** | A **builder** — code running an app where every end-customer has private memory | Provision a memory graph per end-customer, scope a key to it, destroy it on churn. **Not on the MCP.** |

**Canonical terms:** an **organisation account** (the billing and plan boundary) owns many
**memory graphs** (the unit of memory). An end-customer is a memory graph inside the builder's
account — the builder pays; an end-customer never has an organisation account of their own.

## The two canonical documents

| Document | What it is |
|---|---|
| **`docs/product/canonical-mcp-tools.md`** | **The approved MCP list — 8 core tools + deferred toolsets** (the pre-v2 23-tool list, merged as `8375c7921`). This is the **naming authority** for the SDK. |

| **`docs/product/beta-sdk-surface.md`** | **The approved SDK surface — 49 entries (48 methods + the Tortoise entry point)** (the 150 it was written against, minus the 26 surplus names `#4282` deleted, plus the one `#10015` added, minus the 5 `#12901` wave 1 retired, minus the fourteen `#11609` READ/QUERY re-privatised plus its four WRITE/MUTATE retired, plus the three approved ones that lane delivered, minus the seven SOURCES/MINE/SESSION doors it retired plus the six it landed, minus the sixteen control-plane doors `#12901` wave 2 closed, plus the eleven `#11609` P3 delivered, and finally minus the 66 off-surface methods `#12901`'s final batch privatised), from the builder's and the agent's actual work. Includes the discarded-name ledger and the rationale for each. |
| `docs/product/canonical-sdk-methods.md` | The full inventory of all 48 with descriptions (150 before `#4282` deleted the surplus set, 125 at `#12901`'s base, 120 after wave 1, 112 after `#11609` family A's READ/QUERY, 111 after its Phase 2, 110 after its SOURCES/MINE/SESSION batch, 94 after wave 2, 105 after `#11609` P3 implemented the eleven approved names, 39 after `#12901`'s final batch privatised the off-surface set), plus an earlier 32-group sketch over 149 names. **It is an inventory and an earlier target sketch, not the target.** Where it disagrees with `beta-sdk-surface.md`, `beta-sdk-surface.md` governs. |

**These documents are the vision.** This file is the bridge from them to implementation.

**Which target governs, stated once so no lane has to guess:** `canonical-mcp-tools.md` is the
authority for **MCP names** (8 core tools + deferred toolsets; historical 23-tool list merged as `8375c7921`), and **`beta-sdk-surface.md` is the
authority for the SDK target (49 approved entries / 48 methods)**. `canonical-sdk-methods.md` is the *inventory of what exists
today* plus an earlier 32-group target sketch; its names are superseded wherever the two disagree
— e.g. it says `write_knowledge` and `stabilize_beliefs` where the current target says
`write_knowledge_batch` and `refresh_confidence`. Read it for coverage, not for names.

## Scope of the freeze

The freeze is on **tools and endpoints** — nothing is added, removed, renamed or deprecated on
either surface without explicit human approval. A **response field** that is off by default and
leaves the response unchanged is **not** a gate failure, but must be recorded.

## The reconciliation — MCP 91 → 29

> Every figure below is the MERGED surface (**8 live + 0 retired shims = 8 served**), not either
> wave's own measurement: the vision started at **99**, the five `run_onboarding` deletions removed
> five (#4282 Phase 3.2, 81 → 76 advertised), the `graph_overview` container added one served name
> while retiring five (#4282, 76 → 72 advertised), #11609 batch 1 archived four no-destination
> tools (72 → 68 live, names gone rather than retired), the WRITE/MUTATE containers retired
> fourteen doors into six (68 − 14 + 6 = **60** live, 37 removed-forward), the
> SOURCES/MINE/SESSION containers retired seven into six (60 − 7 + 6 = **59** live, 44
> removed-forward), the READ/QUERY containers retired nine doors and landed five rows
> (59 − 9 + 5 = **55** live, 53 removed-forward), and #11609's door-retirement wave retired seven
> doors into containers the earlier waves had ALREADY landed — no new row, so 55 − 7 = **48** live
> and 60 removed-forward; then #11609 lane P1 built the POINT and DIARY arms on `create_entity` and
> retired `tortoise_create_point` / `tortoise_diary_write` into them — again no new row, so
> 48 − 2 = **46** live and 62 removed-forward; #11609 P2's confidence arms retired two more
> doors into `tortoise_check_confidence`, which was already advertised and grew a `recompute=` and
> a `recall=` PARAMETER instead of a row — again no new row, so 46 − 2 = **44** live and 64
> removed-forward; #11609 P6 retired the two `rest_spec` doors into
> `search_knowledge(mode="issue_insight")` / `check_confidence(session=True)`, both arms on
> containers that were already advertised — again no new row, so 44 − 2 = **42** live and 66
> removed-forward; and its DELETE pair retired `delete_point` / `delete_entity` into
> `tortoise_delete` (the entry the #9660 ruling KEEPS, whose `TortoiseSDK.delete` dispatches by
> label) — again no new row, so 42 − 2 = **40** live and 68 removed-forward. ⛔ A retirement never leaves the served
> population — the door count falls while the shim count rises by the same number — so only the
> CONTAINER rows move it: 91 (68 + 23) → 97 (60 + 37) → 103 (59 + 44) → 108 (55 + 53) →
> **108** (48 + 60) → **108** (46 + 62) → **108** (44 + 64) → **108** (42 + 66) → **108** (40 + 68)
> → **112** (39 + 73), the last move being the only one since batch 1 that ADDS rows (lane P7
> registered four approved target names and retired five doors). ⛔ TWO waves then moved the split
> WITHOUT moving the served total, then moved it: lane P11 retired nine doors FORWARD (39 − 9 =
> **30** live, 73 + 9 = **82** shims, still 112 served), and lane P12 ARCHIVED `tortoise_query` and
> `tortoise_org_create` — names GONE rather than retired — 30 − 2 = **28** live with the 82 shims
> untouched, and then #14919 ARCHIVED `tortoise_ingest` (28 − 1 = **27**, its REST destination
> BUILT first), and #15540 added the choice-set door the owner approved as the 28th target
> (27 + 1 = **28**), #15147 S9 added the read-only ranking door (28 + 1 = **29**,
> a SEPARATE approval landing on top of the choice-set door), and #15761 Option A widened/renamed
> row 16 (`tortoise_mine_knowledge_from_session` retired forward into `tortoise_ingest_knowledge`),
> so at this head it is **8 served = 8 live + 0 retired-forward shims**.
> So the served arithmetic is 99 − 5 + 1 − 4 + 6 + 6 + 5 + 4 = **112**, and the live arithmetic is
> 68 − 14 + 6 − 7 + 6 − 9 + 5 − 7 − 2 − 2 − 2 − 2 + 4 − 5 = **39** at lane P7; after lane P11's nine
> forward retirements it is **30** live, and after lane P12's two archives **28** live / **82** shims =
> **110**. Four later moves — #14919's archive, #15540's `choices`, #15147 S9's `rank_options`, and
> #15761's row-16 widening — take it to **8** live / **0** shims = **8**, the target, reached.

**GENERATED — see `docs/product/bridge-table.md`**, produced by
`uv run python tools/bridge_table.py`.

An earlier version of this section carried a hand-built bucket map. It has been **deleted**, not
corrected: it drifted from the registry in three separate ways (it named `run_onboarding` as a
destination after the same document dropped it; it listed a target that is not in the 25; and it
could not be checked). The generator replaces it, and unlike the map it **fails the build** when
the map and the registry disagree — a mismatch is a finding, not something to reconcile by hand.

**What it establishes, from the registry at build time:**

| | |
|---|---|
| Registry tools | **8** |
| Absorbed into the 8 MCP targets | **8** |
| Absorbed into a builder-only SDK method (not on the MCP) | **0** |
| Tenancy (SDK/REST only) | **0** |
| Retired | **0** |
| MCP target tools | **8** |

**The four bucket rows sum to 8.** (The last row is the target *surface*, not a bucket —
8 targets received those 8 absorbed tools many-to-one, so it is not part of the sum.)

> ✅ **These bucket rows are the GENERATED split, not a hand cut.** They are read out of
> `docs/product/bridge-table.md`'s headline by
> `tests/test_bridge_table.py::test_vision_doc_buckets_match_generated_doc`, which fails if any row
> disagrees with what `tools/bridge_table.py` computes — so a stale figure here is a build failure
> rather than a silent drift. The note that used to sit here — that the split had **no generator**
> and so could not be re-derived without re-bucketing by hand — is false: the generator emits
> exactly this split.
> What the counts are OVER: the **served** registry, i.e. the **8** live core tools plus **0** retired-forward names (deferred toolsets add 25 on demand; 8 + 0 = the 8 above). Those
> two halves are what #11609's door-retirement waves and its confidence-arms wave moved (55 live /
> 53 retired shims before any of them), so read them from
> this tree, not from an earlier wave's arithmetic. `Retired: 0` is the no-destination sense
> (`archive/mcp-tools/`), NOT the shim sense — every retired-forward name has a destination, which
> is why it is absorbed rather than retired.

The **Retired** row fell **4 → 0** in #11609 **batch 1**: the last four
no-destination tools — `tortoise_analyze`, `tortoise_backfill_v25`, `tortoise_packs_list`,
`tortoise_pack_install` — left the served registry entirely, per the owner ruling of
2026-11-12 (comment
[`6831894340`](https://github.com/daniel-ospina/tortoise/issues/11609#issuecomment-6831894340):
*"there is no per-tool destination … Anything outside the target gets removed — archived
code, so not available"*). They are **archived**, not retired-forward: each one's verbatim
`ToolDefinition` + handler is in `archive/mcp-tools/b1-removed-no-destination/`, so a
removal is inspectable and reversible without a serving shim, and the reasons are recorded
in `tools/bridge_table.py`'s `REMOVED_IN_BATCH_1`. The registry fell **95 → 91** (72 live +
23 retired shims → 68 live + 23 retired shims). The absorbed, SDK-only and tenancy buckets
are unmoved — a removal absorbs nothing. #11609 **batch 2** then moved the same population
to 67 live + 30 retired shims (97 served at that wave): the SOURCES/MINE/SESSION containers put SIX
approved names in and retired SEVEN advertised ones into them (#3883 keeps every retired
name answering, which is why the served count RISES while the advertised count falls).
Composed at this head with lane B (#4282's WRITE/MUTATE wave, which landed on `main` first), the
same population reads **8 live + 0 retired shims = 8 served** — measured off the merged
registry, not added by hand (the pre-v2 bridge-table generator is retired by the v2 clean break; `surface_manifest` derives 8 core rows). The
door-retirement waves move the SPLIT only: seven advertised doors left the surface in #13052's
wave, two more in #11609 lane P1 and two more again in #11609 P2's confidence-arms wave, and
each kept answering on its retired name, so the served population is unchanged at 108 across those
retirement waves while the split goes 48/60 → 46/62 → 44/64 → 42/66 → 40/68 — and lane P7's four
new rows take it to 39/73 = 112, then #11609 lane P11 retired the nine envelope doors into
containers that were already advertised and takes the SPLIT (never the population) to 30/82 = 112.

The **Retired** row fell **9 → 4** in #4282 **Phase 3.2** (2026-11-04): five of the nine were
DELETED from the served registry rather than retired into nothing, because the owner's
2026-09-22 ruling drops the whole `run_onboarding` container (`tortoise_onboarding_state`,
`tortoise_onboarding_seed`, `tortoise_onboarding_demo_create`,
`tortoise_onboarding_github_connect`, `tortoise_onboarding_github_status`). The registry fell
**99 → 94** with them (81 live + 18 retired shims → 76 live + 18 retired shims), the first
movement of the advertised surface since #3540. The `graph_overview` container then moved the
same population to 72 live + 23 retired shims = 95 served, #11609 batch 1 moved it to
68 live + 23 retired shims = 91 served, the WRITE/MUTATE containers to 60 live + 37 retired
shims = 97 served, the SOURCES/MINE/SESSION containers to 59 live + 44 retired shims =
103 served, the READ/QUERY containers moved it once more to 55 live + 53 retired shims =
108 served, #11609's door-retirement wave retired seven doors into containers already
landed — no new row — then #11609 lane P1 built the POINT and DIARY arms on `create_entity` and
retired `tortoise_create_point` / `tortoise_diary_write` into them, and #11609 P2 retired
`tortoise_compute_confidence` / `tortoise_recall` into `check_confidence`'s new arms — three
waves that move the SPLIT and never the population — and then #11609 lane P7 registered the four
approved target names that had no entry and retired five doors forward into them, which moves
both (108 -> 112 served), and #11609 lane P11 retired nine envelope doors into containers already
advertised — a SPLIT move only, so the population holds at 112; then #11609 lane P12 **ARCHIVED**
two doors (`tortoise_org_create`, `tortoise_query`), which is the one move that takes rows OUT of
both halves — an archived name is neither advertised nor a shim — so the population fell
112 -> 110 at that wave. Four later moves bring it to this head's figure (#14919's archive of
`tortoise_ingest`, #15540's `choices`, #15147 S9's `rank_options`, and #15761's row-16 widening):
**8 live + 0 retired shims = 8 served** — the figures the table above records, the
population the MCP server serves today, and the numbers `config/surface-manifest.yml` derives
(`tools: 8`, `sdk_public_methods: 48`, `retired: []`).
(#14919 archived `tortoise_ingest` on top of the 112 -> 110 move described here, #15540 added the
28th door and #15147 S9's ranking door took it to 29, so the advertised half is the v2 **8 core tools** plus 38 deferred tools across 6 toolsets — the target, reached.) Every
capability those five carried survives
on REST — each route is hand-written in `tortoise/hosted_api.py` — and the two tenant-visible
reads are rehomed to the tenancy block. Their recorded reasons live in
`tools/bridge_table.py::REMOVED_IN_PHASE_3_2`.

The three journal names (`checkpoint`, `diary_write`, `diary_read`) moved from the *Retired*
bucket to the *Absorbed* bucket on the owner's 2026-10-09 ruling: the two owner-approved docs
disagreed about them, and the owner ruled that the canonical menu's absorptions govern (#4282).
They still **retire as names** — the “Not in beta” bullet below records that, and it is not a
contradiction: an *absorbed* name retires **into** a replacement, while a `Retired` row in the
table above retires into nothing. Each of these three now has a destination — rows 10 and 13 of
`docs/product/canonical-mcp-tools.md` and its “Removed entirely” table — recorded per name in
`tools/sdk_rename_table.py` (`w5_diary_write` / `w5_checkpoint` / `w5_diary_read`) and in
`tools/bridge_table.py::DESTINATION`. None is a `REMOVED` row, so none carries a `REMOVALS`
reason.

† **`run_onboarding` is in the approved 23-tool list — it is tool #23, absorbing the seven
`onboarding_*` tools — and the beta target drops it in favour of `check_connection`.** That is not a
contradiction with the bridge table, which describes the **28-tool target** (26 before #3540, 27 from
it, 29 since the #15195 and #15147 amendments merged): `run_onboarding` was
a proposed merge of seven registry tools, the target drops it, so those seven have no destination and
are correctly `REMOVED`. **They are one of the genuine retirements** — `check_connection` replaces
the proposed entry point and absorbs none of them. Two of the seven were **tenant-visible reads**
(`onboarding_state`, `onboarding_github_status` — both `_ro()`, `http_policy=True`); they are
**rehomed to the tenancy block (SDK/REST)**, so the capability survives while the MCP surface
loses both reads.

**`98 − 26 = 72 retired` is wrong** (the pre-#3540 numbers) and circulated in earlier drafts: 9 retire, 2 are tenancy-only,
1 is absorbed into a builder-only SDK method that is not on the MCP, and 88 are
absorbed into the 27 targets (the plan's own figures; the pre-v2 112→29 table is retired; the v2 core has 8 tools and 0 absorbed). Many current tools map onto one target, so the two numbers are
not complements.

## The reconciliation — SDK 150 → 40

The starting figure in this heading is **historical**, the same way the MCP heading's is: the public
SDK surface measured **150** when this heading was written — it now measures **48**: `#4282` deleted

26 surplus names (150 -> 124), `#10015` added `get_organisation_account` (124 -> 125), `#12901` wave 1
retired the first five off-surface methods with no production caller (125 -> 120), then `#11609`
family A's READ/QUERY containers landed six and re-privatised the fourteen read methods they cover
(120 − 14 + 6 = 112), then Phase 2 retired four names into the containers it added AND delivered
three approved ones, re-cutting the count (112 − 4 + 3 = 111), then the SOURCES/MINE/SESSION batch
retired seven more into the containers while delivering six approved ones (111 + 6 − 7 = 110), and
then `#12901` wave 2 closed
the sixteen control-plane doors of the canonical `N1`–`N6` partition (110 − 16 = 94; see the
`canonical-sdk-methods.md` row above — the same split `tortoise/__all__.py` records as off-surface
82 → 66, with the overlap unchanged at 28 because no approved name moved), and finally `#11609` P3
IMPLEMENTED the eleven approved names that still had no `def` (94 + 11 = 105 — the one move in
this list that runs TOWARD the target: it takes the overlap 28 → 39 and the implement set 11 → 0,
leaving the off-surface 66 untouched, because an implemented approved name is not surplus), and
finally #12901's FINAL batch privatised that whole off-surface set (105 − 66 = 39: every body
survives on the class as `_name`, each departure is recorded in `tortoise/sdk_retired.py` and
frozen under `archive/sdk-methods/12901-sdk-final/`, and the class now holds exactly the approved
method rows).
The target — 40 — is
unchanged. The 149 sketch predates one method.

The ledger of the departing names — grouped, with the rationale for each group — is the
**"Discarded — and why"** section of `docs/product/beta-sdk-surface.md`.

**Exactly four target names are reused verbatim from the current SDK:** `create_entity`,
`get_entity`, `approve_merge` and `close`. Everything else on the 40 is a new name, a renamed
name, or a merge — which is why the per-name old→new mapping matters and is a **Phase 0.3b
deliverable that does not exist yet**. (`list_sources` is *not* one of the four: it is a current
name that folds into the target `list_knowledge(kind='source')`, so the question it asks survives
but the name does not.) The ledger is written per group, not per name — a group-level ledger is the
honest form, and the per-name completeness check is deferred to Phase 0.3b.

**40 rows**, of which the table's rows 1–2 are the `Tortoise(...)` constructor and
`close()`.

**The SDK count is 40 and the MCP count is 28** (26 at the 2026-09-21 ruling; 27 since #3540,
2026-10-17; 28 since #15195, 2026-12-07). Start from the approved canonical MCP list of
**23**. The owner's 2026-09-21 ruling added `graph_set_recording` — an unplaced tool — bringing the
approved surface to **24**. The beta target then adds four, drops three and splits one:

| | |
|---|---|
| **+4** | `get_historical_knowledge` · `mine_knowledge_from_directory` · `write_question` · `check_connection` |
| **−3** | `inspect_batch` → `list_knowledge(kind='batch')` · `manage_deployment` (tenancy is not on the MCP) · `run_onboarding` → `check_connection` † |
| **±1** | `revise_knowledge` splits into `update_knowledge` + `supersede_knowledge` |
| **renames** | `recall_beliefs`→`check_confidence` · `stabilize_beliefs`→`refresh_confidence` · `capture_knowledge`→`mine_knowledge_from_session` · `index_files`→`index_sources_from_directory` · `manage_source_trust` unchanged |

`23 + 1 (owner ruling) + 4 − 3 + 1 = 26`, plus `tortoise_manage_sources` from #3540 (2026-10-17)
and the choice-set door from #15195 (2026-12-07)
= **28**. ✓

**The one ruling this rests on** (owner, 2026-09-21 — `graph_set_recording` was an unplaced tool, so it is
not one of the 23's rejects but a separate decision): **KEPT.** It is an agent's only in-MCP recovery
from the capture 409, because REST is unreachable from an MCP client. It is the target's one deliberate
exception to "tenancy is not on the MCP" — its SDK method is the builder-only `update_memory_graph`,
and it needs a `team:manage`-scoped key, so it is **not** a universal self-heal path.

## ⛔ Cross-artifact tensions — an owner-open item is closed by the owner, not by a draft

`docs/product/canonical-mcp-tools.md` is **owner-approved and merged**, and it carried five items
left **open**. **All five are now settled by an owner ruling:** `graph_set_recording` on
2026-09-21, and the remaining four on **2026-09-22** (both recorded on **#4282**). The beta target
had already made a call on the four; the ruling is what made it the surface, and the approved doc
is updated to match. **A draft making a call does not resolve an owner-open item — an owner ruling
does.**

The rule the four applied: **containers may be on the MCP; account tenancy is not.** A container
is fine on the agent surface when it is operator-only and never handed to a tenant
(`index_files`). What is not fine is an operator-only container whose members live on the
customer-grantable surface — merging those either loses a tenant-visible capability or smuggles
an exemption into the read/write guarantee.

| Owner-open item (in the approved doc) | What the beta target does | Status |
|---|---|---|
| `graph_set_recording` — *keep it as a 24th tool, or accept the loss?* Dropping it leaves an agent that hits a 409 with **no recovery path inside MCP** (REST is unreachable from an MCP client). | **RESOLVED by owner ruling 2026-09-21: KEPT.** Then the 26th MCP tool (27 now, #3540); the SDK's own per-field `graph_set_recording` stays discarded and the override folds into `update_memory_graph`, consistent with the ruling that deleted `set_memory_graph_name`/`set_memory_graph_backend`. | **✅ resolved — the count was 26 at that ruling (27 since #3540)** |
| `manage_deployment` — *placement OPEN* (`org_create`, `packs_list`, `pack_install`). | **RESOLVED 2026-09-22: OFF the MCP.** `org_create` is account tenancy (SDK/REST/console); the two pack members are SDK/REST. Putting account tenancy on the MCP would contradict the recorded tenancy ruling, so no MCP tool carries it. | **✅ resolved — not on the MCP** |
| `packs_list` — *does a tenant need to list its own packs?* Folding it into an operator-only tool **removes a tenant-visible read**. | **RESOLVED 2026-09-22: SDK/REST only, POST-BETA.** The tenant read is preserved on the SDK/REST pack surface; no competitor exposes pack installation on its agent API, so the MCP does not carry it. Per-graph curation is tracked by **#4663**. | **✅ resolved — SDK/REST post-beta (#4663)** |
| `pack_install` — same question for a **write** (`hosted_only`, `http_policy=True`). | **RESOLVED 2026-09-22: SDK/REST only, POST-BETA** — the tenant-visible write is preserved there, never lost to an operator-only tool. Per-graph curation is tracked by **#4663**. | **✅ resolved — SDK/REST post-beta (#4663)** |
| `run_onboarding` — it absorbs two read-only tenant-served tools, so it is both read and write on a customer-grantable surface, which the read/write principle forbids. | **RESOLVED 2026-09-22: dropped for `check_connection`.** Its two tenant-visible reads (`onboarding_state`, `onboarding_github_status`) are **rehomed to the tenancy block (SDK/REST)**; the MCP surface therefore loses both reads **by design**, not by accident. | **✅ resolved — dropped for `check_connection`; two reads rehomed** |

**None of this blocks the docs.** It blocks Phase 1.2 (cutting the surface manifest) and Phase 3.2
(removing anything). With all five settled, those phases are unblocked on this axis.

## Implementation plan

Phases are ordered so nothing is written twice. **The SDK is frozen while the MCP list is
built**, because the MCP handlers call the SDK — building them in the other order writes each
handler twice.

### Phase 0 — the pre-flight (blocks everything)

| | Deliverable | Why |
|---|---|---|
| **0.1** | **The bridge table.** Every MCP `type=` / `mode=` / `section=` discriminator → the exact SDK method and argument it resolves to. | The merged tools dispatch internally. Until that mapping is written down, nobody knows whether the 28 names can be implemented on the frozen SDK — or whether a `type=` value has no SDK method to call. **This is the check that prevents a rewrite.** |
| **0.2** | **Name the target.** A short note in both canonical docs stating that **every name is a target, not a description of today.** | The review found the MCP column reads as present tense. A developer following it today calls tools that do not exist. |
| **0.3** | **The MCP rename table.** old name → new name, per tool. | **Only 6 of the 28 is live at all** — every registered MCP tool carries a `tortoise_` prefix, so no target name matches a served name verbatim; exactly 6 (create_entity, get_entity, approve_merge, graph_set_recording, manage_sources, `choices` ← `tortoise_choices`) have a `tortoise_`-prefixed equivalent, and the other 22 have neither. Without this, implementation silently renames the whole MCP surface with no migration note. |
| **0.3b** | **The SDK rename table.** old name → new name, per method — the SDK pair to 0.3. This exists because 0.3 is the *MCP* table; the SDK half would otherwise have had no owner. `beta-sdk-surface.md` and the SDK reconciliation above both delegate their per-name check here. | 0.1 |
| **0.4** | **`__all__` in `tortoise/__init__.py`.** | The root cause of the 149-method surface of the day (150 when the row was written; 48 today — `tools/surface-guard.py` is the live count). The public surface is declared by *convention*; every design test presupposes a declaration. Without this the surface drifts back. |

### Phase 1 — the declaration and the gate

| | Deliverable | Depends on |
|---|---|---|
| **1.1** | `tortoise/__all__` listing the 40 approved methods | 0.4 |
| **1.2** | The approved-surface manifest, cut **once** from that declaration, frozen | 1.1 |
| **1.3** | The gate: unfiltered `pull_request` check, **fail-closed** on any add/remove/rename | 1.2 |
| **1.4** | **#3883** — a retired **MCP tool** name must **WARN** when called, naming the replacement. This is the MCP half only; the SDK retires to a failing name (2.5). | — |

**1.4 gates every MCP removal.** Nothing is removed from the MCP surface until a caller of a
retired tool name gets a warning that names its replacement. The SDK does **not** inherit this
mechanism — see 2.5.

### Phase 2 — the SDK

| | Deliverable | Depends on |
|---|---|---|
| **2.1** | The 40 methods under their canonical names | 1.1, 1.4 |
| **2.2** | The 4 merges (`create_entity`, `link_entities`, `delete_knowledge`, `update_knowledge`) dispatching internally | 2.1 |
| **2.3** | `update_memory_graph` — **the rename path that is currently missing** | 2.1 |
| **2.4** | The Contracts section enforced: pagination cursors, truncation notice, typed errors | 2.1 |
| **2.5** | The retired **SDK** names → a **failing name that names its replacement**. **No alias layer, no warning shim, no telemetry** (#3836 (c) ruling): `tortoise-graph` is public on PyPI with no users, so there is no caller to protect and no call telemetry to collect. The earlier “146 → warning aliases” plan is WITHDRAWN. | 2.1 |
| **2.6** | `check_connection` (the `check_key` + `verify_connection` collapse) | — |

### Phase 3 — the MCP server

| | Deliverable | Depends on |
|---|---|---|
| **3.1** | The 28 tools implemented **on the frozen SDK** | Phase 2 |
| **3.2** | The **4** tools removed. **2** are tenancy-only and **1** is absorbed into a builder-only SDK method that is not on the MCP, so **88 were absorbed** into the 27 targets at plan time (**112 into the 29** today) — many-to-one. Writing "95 − 27 = 68 retired" conflates the two and is wrong. ⚠️ **The `run_onboarding` slice of this row LANDED 2026-11-04** (`#4282 Phase 3.2`, five tools deleted): after it, and after this branch's `graph_overview` container, the registry is **95** tools (**72** advertised + **23** retired shims), **4** of them remain `RETIRED_USE_INSTEAD`, and the absorbed names still wait on 3.1. | 3.1 |
| **3.3** | The `co_firstlineno` guard defect fixed — see *Coordination* | — |

### Phase 4 — verification

| | Deliverable |
|---|---|
| **4.1** | Every MCP tool exercised end-to-end against a live graph |
| **4.2** | The isolation proof: `create_key` → `check_connection` → a graph it cannot reach |
| **4.3** | The retired-name warning proven by execution, not grep |

## Resolved — applied

Both items that were `Unsure` are now **settled and applied**: the revise rule is stated in the
rows (U1), and `check_key` + `verify_connection` are collapsed into **`check_connection(key_id=None)`**
(U2). Each was a non-decision under our own rule — documentation of existing semantics, and a naming
fix inside an unbuilt surface. Neither is live; both are reversible.

**U1 — the revise triangle.** Applied. The three rows now carry the decision rule: **retract** when
nothing replaced the claim, **supersede** when a specific successor did, **delete** when it must not
be retained. Decidable because the first two differ by exactly one thing — whether a successor exists.

**U2 — `check_key` vs `verify_connection`.** Applied. Both answered "what does this credential
reach"; they are now one **`check_connection(key_id=None)`** — omitting the id checks your own
connection, passing one inspects a specific credential. `key_id` selects *the thing asked about*,
not the operation, so this was one question with one answer all along.

**Neither needed the owner.** U1 documents semantics that already exist; U2 fixes a name on a surface
nobody has built. Both are off by default and reversible, which under our own rule makes them next
steps rather than gates. Applying them cost less than asking.

## Coordination — four lanes are blocked on this

| Lane | Blocked on | Unblocks with |
|---|---|---|
| **B2c** (`01a07161`) | *"I'm out of executable work."* The whole lane waits on the approved list. #3898 is **red by design**, its `xfail` bound to this work. | The approved list (now available) + Phase 1 |
| **B3** (`01a093d5`) | *"The list can only be re-approved all at once"* — it cannot re-cut the surface manifest per-PR without rubber-stamping. | Phase 1.2 — the manifest cut once |
| **B4** (`01a0a7f1`) | Told by the owner to build *under* the redesign, not alongside it. PR #4020 superseded twice. | Phase 0.1, so the route work binds to the new surface |
| **B5** (`01a0b558`) | Found a **defect in `tools/surface-guard.py`** — `_fingerprint` uses `co_firstlineno`, which is *positional, not identity*: 3 comment lines near line 713 shift every baseline row while the digest is byte-identical. | Phase 3.3 |

**B5's finding is a defect in a merged artifact from this lane and is treated as blocking.**

## Not in beta

- **The eval harness.** No vendor exposes its proprietary scenario suite, and the category has
  **no independently reproduced results** — vendor numbers diverge by 8–45 points. Revisit
  post-beta; it is cheap (every harness in the field makes the customer supply their model key).
- **The journal capability** (`checkpoint`, `diary_write`, `diary_read`). Live on the MCP today,
  from the initial commit, with a `wing`/`room` vocabulary that appears nowhere in
  `docs/ONTOLOGY.md`. Post-beta and unlisted, and **settled to retire**: per the owner's ruling
  on **#4667** (2026-10-09), each name retires in the same release that lands its replacement
  (`diary_write` into `create_entity`, `checkpoint` into `capture_knowledge`, `diary_read` into
  `list_knowledge`) — so no retirement signpost ever names a replacement that does not exist yet.
  Until then they stay callable and unlisted; their `tools/bridge_table.py` destinations were
  reconciled to those absorptions under **#4282**, so the table no longer reads `REMOVED` for any
  of the three (see the bucket table above).
