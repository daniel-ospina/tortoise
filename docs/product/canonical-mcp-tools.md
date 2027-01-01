---
title: "Canonical MCP tool list — the owner-approved target surface"
type: synthesis
domain: capability
doc_status: live
created: 2026-09-18
ownedBy: epistemic-team
aboutSubjects: tortoise-memory
aboutObjects: mcp-tool-surface
approval_status: approved
approved: 2026-09-18
approvedBy: daniel-ospina
approval_pr: 4120
issue: 3863
related:
  - "#3994"
  - "#3883"
  - "#4113"
  - "#4114"
---
**Deferred authoring and confidence reads (#17544, AD-6c and AD-6f, 2026-12-27).**
Call `tortoise_write_tool(name="commit_subgraph", arguments={"bundle": ...})`
to submit up to 100 items across `sources`, `points`, `entities`, `connections` and
`choice_sets`. Each additional connection target or choice member counts toward
the limit. Use local `ref` labels in the bundle and resolve them through the
receipt's `refs` map. The tool has write risk and uses `write_knowledge_batch`.
This overrides the former SDK-only restriction in the beta SDK proposal.
Search and get return `confidence_freshness` as `fresh` or `pending`.
For an immediate read-only calculation, pass `fresh=true` to `tortoise_get`.

**Amended 2026-12-27 (#17543 — MCP v2 Hybrid 2-Layer Surface, AD-6 / AD-6b / AD-6e / AD-6g / AD-6h):**
The owner-approved MCP v2 surface replaces the flat 29-tool surface with an 8-tool
always-on Layer 1 core plus deferred atomic domain toolsets (`author`, `decide`,
`history`, `workspace`) served at 0 upfront tokens behind `tortoise_discover_tools`
and three risk-tier dispatchers. The **MCP target count is 8**:
`tortoise_search`, `tortoise_get`, `tortoise_explore`, `tortoise_ingest`,
`tortoise_discover_tools`, `tortoise_read_tool`, `tortoise_write_tool`, and
`tortoise_admin_tool`. Layer 2 toolset members (`commit_subgraph`, `create_entity`, `link_entities`,
`link_evidence`, `link_provenance`, `annotate_evidence`, `update_entity`,
`retract_entity`, `supersede_entity`, `delete_entity`, `manage_choices`,
`adjust_relevance`, `rank_options`, `find_knowledge_gaps`, `conclude_decision`,
`get_at_date`, `belief_timeline`, `graph_overview`, `show_goal_map`,
`list_workspace_sources`, `check_connection`, `check_ingest_status`,
`register_source`, `capture_session`, `configure_workspace_source`,
`set_source_trust`) are reachable only through discovery and the tier dispatchers,
never in the default `tools/list` schema (schema budget <= 2,000 tokens). The 83
`#3883` warning shims are replaced by a clean break: every removed pre-v2 name returns
an actionable error naming its replacement and asking the client to refresh
`tools/list_changed`. `#4122` risk-derived hints/permissions, `#9660` 2-step
`dry_run` -> `confirmation` token, `#10084` optional `graph`, `#15147 S9`
read-only `rank_options`, `#16596` visibility redaction, and `#329` CLI-only
`index`/`mine` are preserved.
status: approved · principal: daniel-ospina · issue #17543 · decisions AD-6, AD-6b, AD-6e, AD-6g, AD-6h · date: 2026-12-27.


**Amended 2026-12-27 (#17545 — Symmetric Probabilistic Drift Evidence + Deferred `reconcile` & `attention` Toolsets, owner-approved AD-6i / AD-5):**
The deferred MCP surface grows from 4 toolsets / 26 tools to **6 toolsets / 38
tools**. `reconcile` (10 tools: `list_merge_candidates`, `list_link_suggestions`,
`list_drift`, `review_reconciliation`, `add_drift_evidence`,
`corroborate_supersession`, `triage_drift`, `merge_entities`, `unmerge_entity`,
`writeback_drift`) and `attention` (2 tools: `list_attention_items`,
`confirm_or_snooze_attention`) are deferred Layer-2 toolsets reached only
through `tortoise_discover_tools` and the three risk-tier dispatchers. The
MCP core stays **8** tools. Destructive/external mutations
(`merge_entities`, `unmerge_entity`, `writeback_drift`) are admin-tier;
`unmerge_entity` and `writeback_drift` require the #9660 2-step
`dry_run` → short-lived `confirmation` token. Public SDK parity adds rows
38–49 (49 approved entries / 48 public methods).
status: approved · principal: daniel-ospina · issue #17545 · decisions AD-6i, AD-5 · date: 2026-12-27.

# Canonical MCP tool list — 8 core tools (historical: 23 proposed tools; the pre-v2 beta target was 29 after the 2026-12-08 merge of the 2026-12-04 #15147 amendment and the 2026-12-07 #15195 amendment, 27 at the 2026-10-17 #3540 amendment, 26 before that)

**Owner-approved 2026-09-18.** This is the target MCP surface. Everything not on this
list is retired, folded into a member below, or archived. The surface is frozen in both
directions until this list is executed — see `docs/product/mcp-sdk-surface.md` (the
generated view of the current baseline) and the gate in `tools/surface-guard.py`.

**Amended 2026-09-22** (owner ruling, recorded on #4282): the four placement items this
document left **OPEN** are settled — `manage_deployment` is **off the MCP**,
`run_onboarding` is **dropped for `check_connection`**, and `packs_list`/`pack_install` are
**SDK/REST, post-beta** (#4663). The **23** is this list's own proposal count; the **MCP
target was 26 at that ruling** (27 since #3540, 2026-10-17). `approved: 2026-09-18` above stays the original ruling date; this paragraph
records the amendment.

**Amended 2026-10-12** (owner ruling, recorded on **#7852**): `create_operator`
(the SDK method) and `tortoise_create_operator` (the MCP tool) gain a
**`semantics`** input — the Layer-2 meaning vocabulary §8 already records. The
parameter is **additive and defaulted** (`semantics=None`), so every existing
caller keeps its behaviour; when it is supplied the direction the edge records
follows the declared meaning (a one-way meaning recorded `unidirectional`, a
mutual one `bidirectional` — the runtime's interim pair at W1; since **v3.25**
the declared meaning's own model value is recorded verbatim, see the correction
below), and the basis the resolution used is recorded on
the operator as **`direction_basis`** (`explicit` / `semantics` / `default`) — the token
names the layer that produced the value (`semantics` = the declared Layer-2 meaning
resolved it), never the Layer-3 `label` predicate, which is a different input. An
out-of-vocabulary word **warns and the write proceeds** — it never refuses
(warn-not-block). This is **W1** of #7852's three-layer relation model, which
the owner approved verbatim: *"w1 yes approved"* (2026-10-09), relayed into
this document by **PR #8283**.
`approved: 2026-09-18` / `approval_pr: 4120` above stay the original ruling's;
this paragraph records the amendment.

> **Correction, 2026-10-12 (v3.25 — same issue #7852).** The W1 sentence above
> describes W1's interim behaviour, when the runtime could store only the pair
> `unidirectional` / `bidirectional`. The **four-value direction storage**
> vocabulary that change named has since landed: the runtime records the
> declared meaning's own model direction verbatim — `->` (one-way), `<-`
> (reverse one-way), `<->` (mutual), `-` (none: the connection exists and no
> confidence transfers) — and interprets it on every path (`create_operator`,
> `create_direct_edge`, the ingest contract, EP and the analyze BFS).
> `bidirectional` / `unidirectional` remain **accepted and readable aliases**
> (`bidirectional` ≡ `<->`, `unidirectional` ≡ `->`); storage is verbatim, so no
> data migration was required. The `w1 yes approved` ruling above is unchanged.
>
> This document is the **approval record**, not the generated baseline. The generated
> list of what exists *today* is `docs/product/mcp-sdk-surface.md`, rendered from
> `config/surface-manifest.yml`. This file records what the surface is *approved to become*.

**Amended 2026-10-14** (owner-directed on the **#2104** write-path lane, **PR #8563**): the
frozen baseline is re-cut for `tortoise_session_capture` because its docstring was corrected
— the stale gate-order list that named a removed pre-#3892 provider 503 as a pre-write gate
now records the actual order plus the separate inner extractor-provider 503. **No tool is
added, removed or renamed; the served schema, parameters and bindings are unchanged** — only
the description text, and hence the handler digest, changes. status: approved · principal:
daniel-ospina · PR #8563 · date: 2026-10-14.

**Amended 2026-10-17** (owner ruling on **#3540**, **PR #8863**): **one tool is added and two
are retired — a net REDUCTION of one**, which is the ruling's own requirement. The TARGET count
moved the other way **at that ruling**: it **became 27** (from 26) — and it stands at **29** today, after the 2026-12-04 **#15147** amendment and the 2026-12-07 **#15195** amendment below each added a door with no retirement, because the two retired
switches were never ON this target list: the
merged list gains `tortoise_manage_sources` while the SERVED surface loses one net (**82 → 81**).
Both pairs are stated because they move in opposite directions, and a generated table that prints
"27" must not be read as contradicting this record. Owner's words:
*"b sounds good because we enable agents to configure the system (assuming they have
permission) and that's better UX than clicking on the UI"* (2026-10-12).

`tortoise_manage_sources(action=list|enable|disable,
source=github_issues|github_documents|agent_sessions)` is ONE consolidated source-management
operation. It replaces the two per-source switches `tortoise_onboarding_github_index` and
`tortoise_onboarding_session_recording`, which are **retired through `RETIRED_USE_INSTEAD`**
(#3883), not deleted — a caller still resolves them and is handed the replacement. It also
closes the tracked `github_documents` gap, which had no tool at all.

`tortoise_onboarding_github_connect` is deliberately **not** folded in: it is the OAuth
handshake, and the ruling's own *"credentials never pass through the model"* condition is
what keeps it out of an agent-callable list/enable/disable operation. **It has since left the
MCP surface entirely (#4282 Phase 3.2)** — the handshake's only door is
`POST /v1/onboarding/github/connect`, called from the dashboard.

Permission is the condition the owner attached to the ruling and is enforced at the tool
boundary: the entry declares `risk="admin"` (#4122 — `writes` is derived from it), so
`_enforce_mcp_tool_scope` requires `graphs:write` and denies an unresolvable name. Agent
session recording keeps its recorded `#1927` default (ON — the optional off-switch, ToS-covered);
the ruling's "deny-by-default"
is taken to govern what the assistant may DO, not to reverse what the product ALREADY does.

> **OVERRIDES:** the "reads and writes never share a tool" principle stated immediately below,
> and `beta-sdk-surface.md`'s "account tenancy is not on the MCP" — the owner ruled for **one**
> consolidated operation that both lists and switches sources, over per-source tools
> (2026-10-12, on #3540). The permission condition is what makes the departure safe rather than
> the split: `risk="admin"` (and the `writes` permission derived from it, #4122) means a
> read-only key is refused even for `action="list"`, so the
> read inside a write-gated tool can never be reached by a read-scoped caller. A future lane
> that "fixes" this by splitting `list` into its own read tool would restore the principle and
> **undo the ruling's single-tool arithmetic** — reopen #3540 instead of editing this tool.

status: approved · principal: daniel-ospina · PR #8863 · date: 2026-10-17.

**Amended 2026-10-22** (owner-filed and owner-scoped on **#9575**, **PR #9582**): the
`tortoise_packs_list` description no longer claims *"Read-only;"*. The handler reaches
`pack_state.get_tenant_packs`, whose `ensure_tenant_packs` MERGEs a missing starter
`:PackInstall` activation, so a `graphs:read` caller can cause a write — which is why **#4122**
re-tiered that entry to **`maintenance`** and stopped it declaring `readOnlyHint: true` (PR #9573
landed the tier; PR #9546 then rewrote the axis so every hint is *derived* from `risk`), and why it
deliberately left the description — the other string an agent
reads before deciding to call — asserting the opposite (#9575). The new text states what the call
does instead of asserting a read-only guarantee: a
graph carrying no `PackInstall` record at all gets its starter set re-seeded before the answer,
skipped when the graph's pack set was deliberately configured (#8648). The rule is enforced by a
test, not by prose: `tests/test_tool_registry.py` holds **every** entry whose `risk` is not `read`
to the description it publishes, so a future non-read tool cannot claim *"Read-only;"* either.
**No tool is added,
removed or renamed; the served schema, parameters and bindings are unchanged** — only the
description text, and hence that row's `job` and the baseline's `cut_at_commit`, change.
status: approved · principal: daniel-ospina · PR #9582 · date: 2026-10-22.

**Amended 2026-10-25** (owner ruling, recorded on **#9660**; the owner's words in the thread were
*"confirmation step"*, and on fragmentation: *"every agent that ever connects the mcp has to read the list of
tools on every single session = multiplying cache costs"*): **permanent deletion gains a preview-then-confirm
protocol, and it stays ONE tool.** No tool is added, removed, or renamed; `tortoise_delete` (registry id
`surface.delete`) keeps `sdk_method="delete"` and gains one optional parameter:

- **The FIRST call changes nothing.** With `dry_run=True` — or with no `confirmation` at all — the call
  resolves the target, reports every edge that would go with it, and returns a short-lived `confirmation`
  token (`tortoise/deletion.py`, ten-minute default) plus the plain-language summary. `deleted` is `False`.
- **The second call carries the token** (`confirmation=<token>`) and performs the delete, then calls
  `TortoiseSDK.delete`, so every kind keeps its own path: a Point, a relation (operators are Points), a
  Source, an Object, a Subject, an Event. **Whole graphs are not covered** — the dashboard deletes those.
- **A token is bound to one id and expires.** An invalid, foreign, or expired token RAISES and destroys
  nothing; it never degrades into a bare delete, which is what makes the protocol more than advice. Binding
  it to the id is what stops consent from drifting onto a different object between the preview and the write.
- **Why a token, not a `confirm=True` flag** (the owner's reason for the ruling): an assistant can set a flag
  in the same breath as the call, so a flag leaves nothing between a misread instruction and a destroyed
  claim.
- **Why not a family of per-kind delete tools** (the owner's reason, quoted above): the tool list is re-read
  by every connecting agent every session, so each extra tool is a cost every customer pays forever. This
  document's `delete_knowledge` row (18) is therefore **executed by keeping the single entry and widening
  what it deletes** — the absorbed names stay retired-forward entries, not new siblings.
- **Permission compatibility, inert today:** `tortoise.deletion.CAPABILITY = "knowledge:delete"` names the
  capability a later permission system can key on, and the entry keeps the single `risk="destructive"`
  declaration from which every client hint is derived. Nothing enforces the capability yet, by design — it
  exists so "deletion requires an administrator" has a stable key to attach to later.
- **The old description had drifted:** it promised a `dry_run` preview that the tool did have, but described
  the tool as deleting by default with no confirmation at all — so the promise was in prose only. The
  behaviour now matches the warning, and `tests/test_deletion_confirmation.py` pins the protocol while
  `tests/test_dry_run_preview.py` re-pins the one tool whose DEFAULT path is now a preview.
status: approved · principal: daniel-ospina · issue #9660 · date: 2026-10-25.

**Amended 2026-10-27** (owner ruling in answer to the two questions posted on **#4282**, **PR #10187**):
**what may be deleted, and that a retiring tool does not need a no-replacement warning.** Both
answers are **relayed verbatim by the lane that asked them, not posted by the owner** — the relay is
comment `6451…` on #4282 (search the issue for *"cna re-use"*). Neither answer is a word in the
owner's own post; treat the relay comment as the source of record for the quotation.

**(a) The surplus SDK methods that nothing calls may be DELETED — not merely made private — with the
code archived.** Owner: *"1 yes (archive the code so we cna re-use it later if needed)"*. Measured on
`origin/main` @ `17f604b054`: of the 138 public `TortoiseSDK` methods off the approved 40, **111 are
referenced somewhere under `tortoise/**`**, **27 have no caller anywhere** under `tortoise/**`, and
of those **1 is `RELOCATED`, not deleted** — leaving **26 deletable**. The 111 become **private**
(`_name`) with their call sites re-pointed — the `graph_count` → `_graph_count` precedent of
2026-10-25 — and keep their capability. The **26** are deleted, and their code is archived at tag
**`archive/4282-surplus-sdk-methods`** (points at `17f604b054`; **pushed**, verified with
`git ls-remote --tags origin`) with a per-method index, the recorded disposition of each, the work
order for the deleting PR, and a restore recipe in
[`archived-sdk-methods-2026-10.md`](archived-sdk-methods-2026-10.md). Deleting them is *not* a
licence to re-add them: a restored method returning to the public surface is a new surface change
and needs this document amended again.

⛔ **`test_guard` is the one the scan finds dead and a ruling forbids deleting.**
`beta-sdk-surface.md:390` (owner-approved) says it is *"Kept and relocated … it guards the
production-wipe incident, so the code must survive"*, and `tools/sdk_rename_table.py:709` records
`RELOCATED`. It leaves the public surface; it stays in the tree. A scan that finds no caller is
not licence to delete code a ruling says must survive — which is why the count is **26, not 27**.

**The 111 include six methods that look unreferenced to any scan that skips `sdk.py`** —
`delete_point`, `create_direct_edge`, `create_derivation`, `compute_reputation`,
`dream_health_state`, `resolve_id` — because the only caller is the class itself
(`self.<name>(...)`). They are load-bearing: deleting them breaks six live tools (`tortoise_delete`,
`tortoise_delete_point`, `tortoise_ingest`, `tortoise_assess_source`, `tortoise_dream_health`,
`tortoise_review_connections`) and the approved target method **`link_entities`**. The selection
rule therefore reads `sdk.py` as well; see the archive doc's correction table for the three wrong
counts that preceded **26**.

**Callers and artifacts outside the scanned population.** `tools/purge_test_residue.py:133` calls
`store.delete_point(...)` — that method is in the **111**, so the call site re-points to the private
name. And **all 26 are referenced from `tests/`**, while **17** are per-method keys in
`tools/sdk_rename_table.py` and all 26 are members of the canonical partition in
`docs/product/canonical-sdk-methods.md` — and that file's **rows are quoted verbatim by the rename
table's citation anchors**, so editing a row breaks them too. Leaving any of it stale reds
`tests/test_sdk_rename_table.py::test_check_mode_is_clean`. The deletion lane follows the archive
doc's work order; `tortoise/**` is not a safe list of unreferenced names.

**(b) A retiring tool does not need a no-replacement warning.** Owner: *"2 we dont have customers
other than 2 guys using it self-hosted so let's not worry about migration and rather focus on
delievrign the end result propelry and cleanly"*. This settles the question actually asked — whether
the **9** tools that leave the MCP with **no destination** need a warning naming a replacement. They
do not: a warning that names nothing serves a caller who does not exist. The **9** are
`tortoise_analyze`, `tortoise_backfill_v25`, `tortoise_onboarding_state`,
`tortoise_onboarding_seed`, `tortoise_onboarding_demo_create`,
`tortoise_onboarding_github_connect`, `tortoise_onboarding_github_status`, `tortoise_packs_list`,
`tortoise_pack_install` (all nine were live in `TOOL_REGISTRY` at the 2026-10-27 measurement).

> ⚠️ **Measured again at #4282 Phase 3.2:** the five `run_onboarding` names in that list have
> since been REMOVED — `tortoise_onboarding_state`, `tortoise_onboarding_seed`,
> `tortoise_onboarding_demo_create`, `tortoise_onboarding_github_connect`,
> `tortoise_onboarding_github_status` are no longer in `TOOL_REGISTRY` (76 live tools then).
> **This branch's `graph_overview` container then moved the live surface from 76 to 72 at that
> head**, so 72 was the figure there until #11609 batch 1 moved the live surface 72 → 68;
> **#11609 lane B's six WRITE/MUTATE containers then took it 68 → 60**, **#12948's
> SOURCES/MINE/SESSION containers then took it 60 → 59**, **#12951's
> READ/QUERY containers took the live surface 59 → 55**, **#11609's door-retirement wave
> (#4282 Phase 2, the seven doors whose containers the three waves above had already
> advertised) took the live surface 55 → 48**, then **#11609 lane P1 built the POINT and DIARY
> arms on `create_entity` and took it 48 → 46** by retiring `tortoise_create_point` /
> `tortoise_diary_write` into them, and then **#11609 P2's confidence arms took it 46 → 44**,
> and then **#11609 P6's `rest_spec` retirements took it 44 → 42**, and then **P6's DELETE pair
> took it 42 → 40**, and then **#11609 lane P7 registered the four approved target names that had
> no entry and retired five doors forward in the same change, took it 40 → 39**, and then
> **#11609 lane P11 gave the FOUR read/query containers the list envelope at the handler
> (`_row_section_envelope`) and retired the nine doors that had been held for it, so it took it 39 → 30**,
> and then **#11609 lane P12 ARCHIVED the last two of the batch's three doors, one commit at a time** —
> `tortoise_org_create` took it 30 → 29 and `tortoise_query` took it 29 → 28**, and then
> **#14919 BUILT the destination the batch's THIRD door needed
> (`POST /v1/graphs/{graph_id}/ingest`), moved its only caller onto it and ARCHIVED
> `tortoise_ingest`, so it took it 28 → 27**, and then **#15540 registered the choice-set door
> the owner approved on 2026-12-07 (`tortoise_choices`), so it took it 27 → 28** — **which was
> the live advertised count at that head** (⛔ not at this one: #15147 S9's `tortoise_rank_options`
> merged on top and carried the advertised half to the owner's approved target of **29**, recorded
> as its own movement in the 2026-12-04 amendment below — one movement per paragraph, so the chain
> composes)
> (`uv run python tools/surface_manifest.py check` is the live count). ⛔ That third door is the one case in this whole chain where the archive
> could not be a deletion: the destination had to be BUILT first, because the approved SDK row
> needs a DATABASE HANDLE the calling CLI does not hold — which is why the door existed at all.
> An archive is the third movement shape and the
> only one that moves the OTHER way for the population: a forwarded door leaves the advertised half
> and arrives as a shim, so the served total holds, while an archived name (`archive/`, for a door
> with no approved destination at all) leaves both halves, so served fell with it. Each of the two CONFIDENCE-ARM moves above retires doors by GROWING a container
> rather than by landing one: `tortoise_check_confidence` gained a `recompute=True` arm
> (absorbing `tortoise_compute_confidence`) and a `recall=True` arm (absorbing
> `tortoise_recall`), so the two doors' whole argument sets are parameters on a tool that was
> already advertised and no container row arrives with them. P6 is the other shape: its two
> doors were held by a SURFACE claim (*the registry row IS the REST route*) that lane P4
> measured FALSE, so they retire into arms the containers already had; its DELETE pair retire
> into the entry row 18 KEEPS, per the #9660 ruling recorded there.
> **The five REMOVED tools'** capabilities survive as hand-written REST
> routes in `tortoise/hosted_api.py` (`POST /v1/demo`, `GET|PATCH /v1/onboarding/state`,
> `POST /v1/onboarding/seed`, `POST /v1/onboarding/github/connect`,
> `GET /v1/onboarding/github/status`); `tortoise/selfhost_api.py` serves only the state and
> seed routes, so the other three are hosted-only.
>
> ⚠️ **Measured again at #11609 batch 1:** the remaining four — `tortoise_analyze`,
> `tortoise_backfill_v25`, `tortoise_packs_list`, `tortoise_pack_install` — are now REMOVED as
> well, and unlike the five above they are **ARCHIVED** rather than merely deleted:
> `archive/mcp-tools/b1-removed-no-destination/<tool>.py` holds each one's verbatim
> `ToolDefinition` + handler, per the owner ruling of 2026-11-12
> ([comment `6831894340`](https://github.com/daniel-ospina/tortoise/issues/11609#issuecomment-6831894340)):
> *"Anything outside the target gets removed — archived code, so not available … but ultimately
> outside the product because we don't want it."* No replacement is named, because there is
> none (the ruling above: no warning that names nothing). Their capabilities survive on
> SDK/REST where one exists — `GET /v1/packs` and `POST /v1/packs/manifests` for the two pack
> tools — and the live surface is **68** MCP tools after this batch (`surface_manifest.py
> check` is the live count; the target was 27 at that ruling, and batches 2+ are the containers).

**What this does NOT authorise — stated because the answer was broader than the question.** The
**18** existing `RETIRED_USE_INSTEAD` forward entries are a *different population*: every one of them
names a **live** replacement (`tortoise_get` → `tortoise_get_entity(id, type=...)`,
`tortoise_health` → `tortoise_overview(section="health")`, … — 18 of 18 verified). They are neither
"machinery serving a caller who does not exist" nor covered by the question that was asked, and they
carry two recorded decisions **in this document**: the 2026-10-17 amendment (retired *"through
`RETIRED_USE_INSTEAD` (#3883), not deleted — a caller still resolves them and is handed the
replacement"*) and the 2026-10-25 one (*"the absorbed names stay retired-forward entries"*).
**Removing them is a separate decision** and would need its own argument naming #3540 and #9660; it
is not done here. The end state of the epic was then **27 advertised tools** (28 since the
2026-12-07 amendment below, and 29 since #15147 S9's ranking door landed on top of it — see the
2026-12-04 amendment), but that is reached by
the full consolidation (**68 → 27** after #11609 batch 1's archive of four no-destination tools;
72 before it, 76 before this container, 81 before #4282 Phase 3.2), **not** by this amendment —
these two answers remove 0 tools and 0 methods on their own.

> **OVERRIDES:** the plan item `1.4` (`#3883`) requirement that *nothing is removed from the MCP
> surface until a caller of a retired tool name gets a warning naming its replacement* — for the
> **9 tools that have no replacement to name**, the warning is dropped. The owner removed that
> premise on 2026-10-27 (2 self-hosted users, no customer callers), so a warning that can only say
> "gone" is optional machinery rather than a precondition. **Scope of this override:** the 9
> no-destination retirements only. It does **not** touch the 18 replacement-naming forward entries
> (#3540, #9660), and it does **not** touch the SDK half (`2.5`, the #3836 (c) ruling), which already
> ships a clean hard failure that names the replacement. The 18 keep answering exactly as recorded.

**Correction carried by this amendment — the count was wrong three times, and each error is a
different trap.** The number first published on #4282 was **26** (a non-recursive **regex** over
`tortoise/*.py` — it never read the subpackages, and a regex counts prose like
`` `sdk.capture_session` `` in a docstring as usage). It then read **34** (AST, but with **`sdk.py`
excluded** from the readers, which hid the seven methods the class calls on itself — the six
load-bearing ones listed above, plus `membership_get`). It then read **27** (AST, `sdk.py` included)
— and the owner-approved `RELOCATED` disposition of `test_guard` brings it to **26**. The archive doc
carries the table of how each reading was produced plus the single command that reproduces 27→26.
Any deletion PR must use **26 / 111**.

status: approved · principal: daniel-ospina · PR #10187 · date: 2026-10-27.

**Amended 2026-11-03** (execution record, #4282): the **first container batch has landed**, so the

surface was **72 advertised tools** at that head, carrying the 23 retired-forward entries
recorded above
plus five more. `tortoise_graph_overview` (row 6) absorbs `tortoise_overview`, `tortoise_summarize_structure`,
`tortoise_validate_domain`, `tortoise_audit` and `tortoise_dream_health`.

**Amended 2026-11-13** (execution record, #11609 batch 1): the four remaining no-destination tools
(`tortoise_analyze`, `tortoise_backfill_v25`, `tortoise_packs_list`, `tortoise_pack_install`) were
REMOVED and their code ARCHIVED under `archive/mcp-tools/b1-removed-no-destination/`, per the owner

ruling quoted below — that head held **68 advertised tools** and the 23 retired-forward entries
recorded above.
Nothing was retired-forward into a replacement: a name with no destination gets no shim.

**Amended 2026-11-15** (execution record, #11609 lane B — #4282 Phase 2): the **WRITE/MUTATE
containers have landed**, so the surface at that head was 60 advertised tools with 37 retired-forward
entries (composed with this lane's wave it is now **59 advertised tools** with **44** retired-forward
entries — see *Composed at this head* below). SIX approved target names (`tortoise_update_knowledge`, `tortoise_supersede_knowledge`,
`tortoise_adjust_relationship`, `tortoise_refresh_confidence`, `tortoise_write_question`,
`tortoise_record_decision`) absorb FOURTEEN doors: `tortoise_update`, `tortoise_update_point`,
`tortoise_update_entity`, `tortoise_retract_point`, `tortoise_supersede`, `tortoise_invalidate`,
`tortoise_annotate_operator`, `tortoise_mitigate_operator`, `tortoise_operator_action`,
`tortoise_dream`, `tortoise_promote_point`, `tortoise_set_point_baseline`,
`tortoise_file_decision`, `tortoise_file_human_approval`. Each container's handler DELEGATES to the
handler it absorbs, so a retired name still answers through the #3883 shim with the same body — which
means the SERVED population GROWS rather than staying put: it was **91** (68 live + 23
retired-forward) and at that wave it was **97** (60 live + 37 retired-forward), because the fourteen absorbed
doors keep their rows and stay served while the six containers are added (91 − 14 + 14 + 6 = 97).
Only the ADVERTISED set moved, and its arithmetic is 68 − 14 + 6 = 60. The SDK half of the same
batch is FOUR stated renames, not six: `supersede` → `supersede_knowledge`, `update_entity` →
`update_knowledge`, `file_decision` → `write_question`, `file_human_approval` → `record_decision`
(`update_knowledge` already existed, so it is +0), **120 → 119** public methods — the base had already
moved 125 → 120 in #12901 wave 1, which retired five OFF-SURFACE methods this batch does not touch,
and the two waves are disjoint (wave 1's rule excluded any name a `tool_registry` entry bound).
⛔ `update_point` and `supersede_point` are NOT retired and must not be read as retired: both are
still public, because each carries a §17.1 write-lane declaration keyed by the door's name, and
`sdk_retired.py` says so in its own block. Each retired name's body is
kept as the internal door its container calls, so no code was deleted. Two recorded consequences, not
tidy-ups: `tortoise_refresh_confidence` is `http_policy=False` because it reaches whole-graph EP
(#329) — so `promote`/`baseline` are no longer ADVERTISED over tenant HTTP MCP though the handler
still answers them by name — and `invalidate_point` / `retract_point` / `promote_point` /
`set_point_baseline` / `annotate_operator` / `mitigate_operator` STAY on the SDK surface, because
each carries a state or an approving row this batch cannot retire without deleting a capability or
inventing a destination (see `docs/product/bridge-table.md` §D2c).
ruling quoted below, so the surface moved **72 → 68 advertised tools**, carrying the same 23
retired-forward entries it had at the previous head. Nothing was retired-forward into a replacement: a name with no destination gets no shim.

**Amended 2026-11-14** (execution record, #11609 batch 2 — the SOURCES/MINE/SESSION containers):
rows 14–18 and row 40 landed as `tortoise_register_source`, `tortoise_manage_source_trust`,
`tortoise_index_sources_from_directory`, `tortoise_mine_knowledge_from_session`,
`tortoise_mine_knowledge_from_directory` and `tortoise_check_connection`, and **seven** advertised
members retired INTO them — `tortoise_create_source`, `tortoise_assess_source`,
`tortoise_set_source_tier`, `tortoise_index_files`, `tortoise_checkpoint`, `tortoise_session_capture`
and `tortoise_mine_conversations`. Six in, seven out, so the surface at that head was 67 advertised
tools with 30 retired-forward entries — every one of the seven still ANSWERS
on its retired name (#3883), which is why the advertised count falls while the served count does
not, and **none of them is archived** — a name with a destination keeps its shim.

**Amended 2026-11-18** (execution record, #11609 lane P1 — the POINT/DIARY door retirement):
`tortoise_create_point` and `tortoise_diary_write` retired FORWARD into `tortoise_create_entity`'s
newly built `type="point"` / `type="diary"` arms, which is what makes the two `PROTECTED` reasons
(*"create_entity has no point arm"* / *"…no diary arm"*) false in the same batch the doors leave
that table. The frozen baseline is re-cut in the same PR for `tortoise_create_entity`, because
**the container had to absorb more than the node write**: the retired door's handler carried the
server-side onboarding completion signal (`_maybe_onboarding_auto_complete`), and leaving it behind
would have made "file your first memory" stop flipping the dashboard to Connected for every harness
that follows the advertised call — #394's lesson (`create_document`'s `_linkSource` half was lost in
its move). The `type="diary"` arm records NO onboarding step, exactly as `tortoise_diary_write` did
not: a retirement may not widen an observation as a side effect. The door's `#329` tag cap/value
validation and its R1 `point_create` abuse event moved with it too. Its description also had to stop
naming the doors it absorbs, because a live description naming a retired tool hands a tool-grant
client a call absent from its own `tools/list`.
**No CAPABILITY is removed; two advertised NAMES retire forward**, which is the change class this
record exists to state plainly: `tortoise_create_point` and `tortoise_diary_write` leave `tools/list`
(**48 → 46 advertised**) and keep answering on their retired names through the #3883 shims
(**60 → 62 retired-forward**), so the SERVED population does not move — **108 rows (46 live + 62
shims)** — and no parameter, schema or SDK method changes: `create_point`/`diary_write` stay on the
SDK surface as the methods the arms relay to. The digest moves with the handler body and the
description. status: unchanged (the surface remains the approved one) · principal:
daniel-ospina · PR #13556 · date: 2026-11-18.

**Amended 2026-11-18** (execution record, #11609 P2 — the CONFIDENCE-ARMS wave):
`tortoise_check_confidence` (row 5) grew the two arms its targeted doors were held for, and
they retire INTO it rather than beside it — `tortoise_compute_confidence` becomes
`recompute=True` (factors / evidence / anchors / max_hops / rel_filter / direction) and
`tortoise_recall` becomes `recall=True` (query / mode / kind / limit / min_confidence and the
rest of the four-intent argument set). **No container ROW arrives**: both are PARAMETERS on a
tool that was already advertised and already derived the `check` keyword, so — measured against the
MERGED tree, where the POINT/DIARY wave above had already landed — the arithmetic is
46 → 44 advertised and 62 → 64 retired-forward with nothing added, and the served population stays
**108** (44 + 64), which is what makes this a consolidation rather than a removal. Only
`fetch` 10 → 9 and `check` 6 → 5 move in `config/surface-order.yml`.
⛔ Two properties this wave commits to, recorded here because a later lane will be tempted to
"simplify" them: (a) ONE ARM PER CALL — `recompute`/`recall` together, or either beside
`claim_id`/`topic`/`session`/`calibrate`, is REFUSED at both layers rather than partly
answered, and an arm-only ARGUMENT with no arm named is refused too (a call that copied
`query=` but lost `recall=True` would otherwise have returned the calibration audit and read
as a successful migration); (b) `limit` is resolved PER ARM — the `topic` arm keeps 50 and the
recall arm keeps `recall_state`'s 10 — because one shared default would have widened every
migrating recall caller's answer 5× with no error. The SDK count is NOT moved by this wave —
both arms are parameters, not methods (it reads **105** at this head only because main's P3
implemented its eleven approved names; the composed figure below is the authority).

**Amended 2026-11-18** (execution record, #11609 P6 — the `rest_spec` pair):
`tortoise_issue_insight` and `tortoise_session_context` retire FORWARD into container arms that
already existed — `tortoise_search_knowledge(mode="issue_insight")` (which dispatches to
`TortoiseSDK.issue_insight`, the very body the door ran) and
`tortoise_check_confidence(session=True)` (which dispatches to `TortoiseSDK.session_context`).
Their recorded reason was that *retiring the registry entry deletes its REST route with it*, and
lane P4 measured that FALSE on `main` (`docs/architecture/11609-STRUCTURAL-BLOCKERS.md` §1.5):
`FastAPIRouterAdapter.register_all` — the only thing that would derive a route from a
`rest_spec` — is instantiated in no product module, and `GET /v1/issue-insight` / `GET
/v1/context` are hand-written decorators in `tortoise/hosted_api.py` that reach the SDK
directly. **Both routes stay served, unchanged**; only the two MCP names leave `tools/list`
(**44 → 42 advertised**) and keep answering through the #3883 shims (**64 → 66
retired-forward**), so the SERVED population does not move — **108 rows (42 live + 66
shims)** — and no parameter, schema or SDK method changes. status: unchanged (the surface
remains the approved one) · principal: daniel-ospina · date: 2026-11-18.

**Amended 2026-11-18** (execution record, #11609 P6 second unit — the DELETE pair):
`tortoise_delete_point` and `tortoise_delete_entity` retire FORWARD into `tortoise_delete`.
Their `NO_CONTAINER_YET` reason was *"`delete_knowledge` not live"*, and this document's own
row 18 states how that row is EXECUTED (#9660, owner ruling 2026-10-25): *"by keeping the
single entry and widening what it deletes — the absorbed names stay retired-forward entries,
not new siblings"*. `TortoiseSDK.delete` dispatches by LABEL (Point → `delete_point`, every
other entity → `delete_entity`), so the kept entry carries both doors' whole capability and
adds the preview-then-confirm protocol neither had. **No tool is added** (the kept entry is
already advertised) and no route moves: **42 → 40 advertised**, **66 → 68 retired-forward**,
served unchanged at **108**. ⛔ The pointer names `dry_run`/`confirmation` deliberately: the
kept entry's DEFAULT is a preview, so a pointer at a bare `tortoise_delete(id)` would leave a
migrating caller believing it had deleted something. status: unchanged (the surface remains
the approved one) · principal: daniel-ospina · date: 2026-11-18.

**Amended 2026-11-20** (execution record, #11609 lane P7 — the last mile): the four approved
target names that had **no registry entry at all** (#13391) are now live MCP doors —
`tortoise_link_entities` (row 19), `tortoise_poll_events` (row 8),
`tortoise_delete_knowledge` (row 18) and `tortoise_get_historical_knowledge` (row 5) — and the
five doors whose only recorded reason was *"<destination> not live"* retired FORWARD in the
same change: `tortoise_create_edge` and `tortoise_create_operator` → `tortoise_link_entities`,
`tortoise_events_poll` → `tortoise_poll_events`, `tortoise_delete` →
`tortoise_delete_knowledge`, and `tortoise_list_graphs` →
`tortoise_graph_overview(section="graphs")`. Two of those are worth naming precisely:
**row 18 is now executed by the entry's own target spelling** — #9660's ruling keeps ONE delete
entry behind preview-then-confirm, and that entry is `tortoise_delete_knowledge`, with
`tortoise_delete` a forward entry rather than the live name; and `tortoise_list_graphs`'s
recorded reason was already false, because `graph_overview`'s `graphs` section has dispatched
to that very body (including the #9340 HTTP tenant filter) since #4282.
**40 → 39 advertised** (four in, five out), **68 → 73 retired-forward**, served **108 → 112**
(the four new rows are genuinely new declarations; the five retirements moved rows from
advertised to shims and changed the served total by nothing). ⛔ What this amendment does NOT
claim: the remaining twelve off-target doors are still live — ten on the `PROTECTED` envelope /
paged-destination contract and two (`ingest`, `org_create`) with no MCP destination at all, which
need an archive batch rather than a forward pointer
(`docs/architecture/11609-STRUCTURAL-BLOCKERS.md` §1.4/§1.6). status: unchanged (the surface
remains the approved one) · principal: daniel-ospina · date: 2026-11-20.

**Amended 2026-12-04** (owner surface approval on **#15147**, **PR #15520**): the served tool
surface follows the design of record for the decision process and its options
(`docs/plans/2026-12-03-decision-process-and-options.md`) — a decision **is** an event with a
lifecycle, its options are **entities**, and ranking is a **read-only scenario**. **One tool is
ADDED and three are RESHAPED in place; no name is retired**, so the retired population is unchanged
at 82, the merged list gains `tortoise_rank_options`, and the **MCP target count at this amendment was 27** (28 after the 2026-12-07 #15195 door — whose own `+1` STACKS with this one rather than
competing with it). On its own base this change added the one door and left the served population at
110 rows; merged ON TOP of the 2026-12-07 choice-set door the live surface took it 28 → 29, and the
tree derives **29 live / 111 served**. Under the #17543 MCP v2 clean break the surface took it 29 → 8 advertised tools (0 retired-forward).

`tortoise_rank_options(decision)` is the 29th and the only addition, and it is its own tool rather
than a mode of `tortoise_check_confidence` for one reason: **that tool persists** (`recompute=True`
writes posteriors) and this one **writes nothing** — no posterior, no edge message, no journal
record, no dirty flag — so a non-writing contract cannot live on a writing tool. It refuses anything
that is not a decision (`eventKind: decision`) by name, ranks that decision's options with
`TortoiseEP.scenario()` over the committed neighbourhood plus that decision's drafts, and puts a
**mandatory `basis`** on every row (the number came from a scenario, and the marker says which state
it stood on) so a what-if cannot be read as stored confidence. It declares `risk="read"`.

`tortoise_write_question` writes entity options instead of `pointKind: "option"` Points: a new
defaulted `option_entities` list names existing ids (a *use* decision — nothing is minted), and when
it is omitted one draft `WorkItem` entity per description is created (a *do* decision, the common
one); each option joins the menu through the one participation predicate `consideredIn` (#15173),
and the reply is `{decision_id, outcome, option_ids, evidence_ids}`.

`tortoise_record_decision` keeps its `humanApproval` Event, its `approvedBy` fan-out and its
Beta(10,1) prior, and **stops creating the decision Point** — `decision_point_id` stays in the reply,
valued `None`, because dropping the key is a different (breaking) change from making it null.
`tortoise_belief_timeline` serves **concluded decision Events** (`endedAt` set **and** at least one
`selectedIn` edge — #15195 retired the `outcome` field, so the concluded test keys on the EDGE — with
`aboutObject` linking the topic, oldest first, `limit` a newest-end window; each row serves
`selected`, a LIST of the chosen option ids) instead of
`pointKind: "decision"` Points; its parameters and its `{"result": […]}` envelope are unchanged.

The descriptions of all four are inside the 300-character budget #9660 implies (every connecting
agent re-reads the tool list every session), pinned by `tests/test_tool_registry.py`.

- `tortoise_write_question` — **CHANGED**. status: approved · principal: daniel-ospina · PR #15520 · date: 2026-12-04.
- `tortoise_record_decision` — **CHANGED**. status: approved · principal: daniel-ospina · PR #15520 · date: 2026-12-04.
- `tortoise_belief_timeline` — **CHANGED**. status: approved · principal: daniel-ospina · PR #15520 · date: 2026-12-04.
- `tortoise_rank_options` — **ADDED**. status: approved · principal: daniel-ospina · PR #15520 · date: 2026-12-04.

**Amended 2026-12-10** (owner surface approval on **#15761** — Option A, Net 0 tools):
row 16 (`tortoise_mine_knowledge_from_session`) is widened and renamed to
**`tortoise_ingest_knowledge`** (`sdk_method="ingest_knowledge"`), adding a mutually
exclusive `text=` arm (plain text / Markdown <= 100 KB sync cap in Slice 1, with optional
`title`, `source_url`, `source_kind`, `date`, `domain`; PDF/DOCX/HTML/URL in Slice 2
via #14718; CSV/XLSX two-layer ingestion in Slice 3) alongside existing `conversation=` and
`items=` arms. `tortoise_mine_knowledge_from_session` retires forward via
`RETIRED_USE_INSTEAD` (#3883) and keeps answering as a shim; retired predecessors
(`tortoise_checkpoint`, `tortoise_session_capture`, `tortoise_mine_conversations`)
re-point 1-hop to `tortoise_ingest_knowledge`. Advertised count stays at 29 (Net 0).

- `tortoise_ingest_knowledge` — **ADDED (replaces `tortoise_mine_knowledge_from_session`, Net 0)**. status: approved · principal: daniel-ospina · issue #15761 · date: 2026-12-10.
- `tortoise_mine_knowledge_from_session` — **RETIRED FORWARD** → `tortoise_ingest_knowledge`. status: approved · principal: daniel-ospina · issue #15761 · date: 2026-12-10.

**Landed 2026-12-12** (PR #15930): the arms this 2026-12-10 approval named are now
all served — Slice 1 `text=` (#15842), Slice 3 `content_base64=` tabular (#15885),
and Slice 2 `content_base64=` PDF/DOCX/HTML plus `url=` (#15930). Counts are
unchanged and unchanged-by-construction: **29 advertised tools, 39 SDK methods**,
no tool and no method added in any of the three slices. This line records the
landing of an approval already given; it is not a new one.

**Composed at this head — ALL THREE waves.** The records above describe waves that are now on the
SAME tree, so they COMPOSE rather than replace one another, and no single wave's number is the
answer (each was measured on its own base). They retire DISJOINT door sets — the READ/QUERY
wave's nine, the WRITE/MUTATE wave's fourteen and the SOURCES/MINE/SESSION wave's seven share no
name — so the composed surface is:

- the surface is now **8 advertised tools** with **0** retired-forward entries: the three
  container waves, the door-retirement wave, the POINT/DIARY wave, the confidence-arms wave, the
  `rest_spec` pair, the NINE-DOOR ENVELOPE wave and the two P12 ARCHIVE waves compose on ONE tree —
  each wave was measured on
  its own base, so
  (68 − 9 + 5 − 14 + 6 − 7 + 6 = 55, then the door wave's −7 with no container row arriving =
  48, then the POINT/DIARY wave's −2 with no container row arriving = 46, then the confidence-arms
  wave's −2 with no container row arriving = 44, then the P6 wave's −2 with no container row arriving =
  42, then the P6-delete wave's −2 with no container row arriving = 40, then the P7-registration
  wave's +4 = 44, then the P7-retirement wave's −5 with no container row arriving = 39,
  then the envelope wave's −9 with no container row arriving = 30, then the P12-archive wave's −1
  with no container row arriving = 29, then the P12-query wave's −1 with no container row arriving
  = 28, then the 14919-archive wave's −1 with no container row arriving = 27, then the 15540-choice-set wave's +1 with no container row arriving = 28, then the 15147-surface wave's +1 (a SEPARATE approval landing on top of the choice-set door rather than a term competing with it) = 29, then the 15761-ingest wave's +0 (Net 0 row-16 widening: `tortoise_mine_knowledge_from_session` retired forward into `tortoise_ingest_knowledge`) = 29, then the mcp-v2 wave's −21 with no container row arriving = 8, and
  23 + 9 + 14 + 7 + 7 + 2 + 2 + 2 + 2 + 5 + 9 + 1 = 83, then the mcp-v2 clean-break wave's +0 = 0, and 0 + 0 = 0) over a
  SERVED population of **8** rows (8 live + 0 shims) — MCP v2 clean break (#17543), and
  `surface_manifest.py check` re-derives the 8/0 split.
  ⛔ The SERVED total is unchanged by those last four waves, which is the property that makes them
  consolidations: the doors stopped being advertised and started being shims, and the capability
  each named moved into an arm of a live tool (48 + 60 = 46 + 62 = 44 + 64 = 42 + 66 = 40 + 68 = 108);
  P7 is the wave that ADDS rows, so the served total moves for the first time in that chain —
  30 + 82 = 112. ⛔ THE ARCHIVE WAVES ARE THE OTHER CASE: an ARCHIVED name is neither advertised
  nor a shim (`archive/` is for a door with no destination to forward to), so `tortoise_org_create`
  and `tortoise_query` left BOTH halves and the served total fell 112 → 110 — the only move in the
  chain that shrinks the population rather than the split. ⛔ AND #14919 IS THE SAME CASE ONE
  MORE TIME, and the LAST: `tortoise_ingest` was archived — not forwarded — after the REST
  destination it needed (`POST /v1/graphs/{graph_id}/ingest`) was BUILT and its only caller
  (`tools/curate_graph.py`'s `IngestWriter`) moved onto it, so the served total fell 110 → 109
  and the advertised 28 → the approved **27**. ⚠️ **#15540 moved it back up by one, by the
  owner's own ruling**: the 2026-12-07 amendment above approved a 28th door (`tortoise_choices`),
  so at that wave the advertised half was **28** again and the served total **110** (28 live + 82
  shims); #15147 S9's ranking door then added one (29 live / 111 served); and #15761 Option A
  widened/renamed row 16 (`tortoise_mine_knowledge_from_session` → `tortoise_ingest_knowledge`,
  retiring the old name forward via #3883), so this tree derives **29 live / 112 served**.
  The target moved WITH the surface — the migration's shape (one door per question, every served
  name with exactly one destination) is what is COMPLETE, not the count.
  ⛔ THE ENVELOPE WAVE IS THE PUREST CASE OF THAT PROPERTY: nine doors left the
  advertised surface, nine shims arrived, and NOT ONE container row was added, because the
  capability was already reachable — what was missing was the WIRE SHAPE, and it was added at the
  container (`_row_section_envelope`) rather than by anything on the registry.
  ⛔ NOT `config/surface-order.yml`: that file is the ordering / keyword table (its header says
  the lint "must not be satisfiable by editing the rows it checks"), and its `baseline_counts`
  sum to the **advertised 8**, not the served 8, so it cannot total a served population;
- **48 public SDK methods** (49 approved entries incl. the `Tortoise` entry point), composed the same way:
  125 → 120 (#12901 wave 1) → 112 (#11609's READ/QUERY family A, #12951: six containers in,
  fourteen read methods re-privatised) → 111 (lane B: four retired, three delivered) → 110
  (batch 2: six approved in, seven retired out) → **94** (#12901 wave 2: sixteen control-plane
  doors closed, their bodies kept private) → **105** (#11609 P3: the eleven approved names with
  no `def` implemented) → **39** (#12901's FINAL batch, PR #13899, which retired the remaining
  sixty-six control-plane methods and landed the count this tree derives). The door-retirement wave retires MCP names only, so
  it contributes no SDK term; the P3 term is +11 and moved the count UP, which is the one
  direction this list has otherwise never run.

Every number here is MEASURED off the merged registry, not added by hand — `tools/bridge_table.py`,
`tools/surface_manifest.py` and `tests/test_tool_risk_tiers.py` read the same three.

Three consequences for readers of the paragraph below, which is left as written because it records
the 2026-10-27 ruling, not the current state:

1. The count there (**18**) and its `18 of 18 verified` are that day's measurement; the population was
   **83** at that pre-v2 head (the composition this document works out above), and it was 83 of 83 verified —
   every pointer named a call that resolved. Under the #17543 clean break the retired population is **0**.
2. `tortoise_health` no longer redirects to `tortoise_overview`: that name is itself retired, and
   `RETIRED_USE_INSTEAD` resolves ONE hop (aliases are not transitive — the same limit GitHub's own
   `DeprecatedToolAliases` records). The pointer is `tortoise_graph_overview(section="health")`, and
   the seven inbound pointers that named `tortoise_overview` were re-pointed in the same change so
   none of them dead-ends. **A future container batch must do the same for every pointer that names
   the container it retires** — a two-hop pointer resolves nowhere while the warning shim still serves
   both names, which is why it fails silently.
3. **Row 6 lists seven names; the batch accounts for all seven.** Five retire into the container
   (`overview`, `summarize_structure`, `validate_domain`, `audit`, `dream_health`).
   `tortoise_check_structure` was absorbed as the `structure_check` **section** while its own door
   stayed **live**, until the container could carry the same **envelope** — that read declared a
   wrap envelope (`-> list[dict]`) and shipped `{"result": [...]}`, while a `-> Any` container's list
   arm shipped a bare text block. **It retired in #11609 lane P11**, in the batch that gave the
   container the envelope by building it at the handler (`_row_section_envelope`) rather than by
   re-annotating a live tool — so the section and the door had already been answering the same rows,
   and are now the same door.
   `tortoise_issue_insight` is **not** part of this batch: its Phase-0.1 destination
   (`tools/bridge_table.py` `DESTINATION`) is **`search_knowledge`**, so it retires with that
   container. Folding it in here as a section would also have given one SDK method two different
   `limit` defaults — the door's own `2` against a container-wide `50`. **It retired in #11609
   lane P6**, into `tortoise_search_knowledge(mode="issue_insight", ...)`, which preserves the
   door's own `limit=2` default at that arm.

No SDK method is added, removed or renamed by that batch (150 public methods before and after); the
SDK leg of this list is a separate change.

## Principle: reads and writes never share a tool

On the customer-grantable surface, a tool is either **read** or **write** — never both, so
read permission can be granted generously with no path to a destructive action.

> **OVERRIDES:** the read-or-write binary stated just above, and NIST SP 800-53 AC-6's
> read-low / write-high default — the owner ruled (2026-10-21, on #4122) that a tool is
> classified by **user-perceived risk**, not by whether its handler writes, so a confined,
> idempotent, **derived-value write is permissioned as read** (`maintenance`). The precedent
> is PostgreSQL **17**'s `MAINTAIN` privilege (`GRANT MAINTAIN ON <table>` plus the
> `pg_maintain` role, added in 17 — a SEPARATE grant from SELECT/INSERT/UPDATE/DELETE).
> PostgreSQL mints its own grant; we deliberately do not, because a new scope would be a
> surface change, so the read key stays and only the read-only CLAIM is dropped.
> `tortoise_get_confidence` and `tortoise_compute_confidence` are `maintenance`: a
> `graphs:read` key may call them, they never require `graphs:write`, and they do NOT declare
> `readOnlyHint: true` (that literal hint is what clients auto-approve on). **They are the
> whole tier today — `tortoise_packs_list` was the third member until #11609 batch 1 archived
> it** (`archive/mcp-tools/b1-removed-no-destination/tortoise_packs_list.py`), so
> `MAINTENANCE_TOOLS` is TWO, pinned by
> `tests/test_tool_risk_tiers.py::test_the_maintenance_tier_is_exactly_the_ruling`. The
> RULING is unchanged. The declaration is `risk` on the registry entry; `writes`,
> `readOnlyHint`, `destructiveHint` and `idempotentHint` are **derived** from it
> (`tortoise/tool_registry.py`) and pinned by `tests/test_tool_risk_tiers.py`, so a hint
> cannot be "fixed" in one place and left wrong in the other. A future lane that wants these
> to be writes must reopen #4122 — `writes=True` would also stop the expensive recompute
> being metered as a read, which is the cost lever OWASP API4 asks us to watch.

**Operator-only tools are exempt.** They are never handed to a tenant, so they may mix
reads and writes — `index_files` is the clean example: both of its members (`index_files`,
`mine_conversations`) are excluded from tenant HTTP.

**The general rule: containers may be on the MCP; account tenancy is not.** A container that
mixes reads and writes is fine when it is operator-only and never handed to a tenant
(`index_files`). What is *not* fine is a container whose members live on the customer-grantable
surface: a tenant-served read or write inside an operator-only tool either loses that capability
or smuggles an exemption into the read/write guarantee.

**`manage_deployment` was the worked case, and it is now OFF the MCP** (settled 2026-09-22).
`org_create` is account tenancy — putting it on the MCP would contradict the recorded tenancy
ruling — and its two tenant-visible members are rehomed rather than lost: the packs operations
move to the SDK/REST pack surface. See **Open items**.

## READ — 9 tools

Grantable freely. The one item that used to block this — `recall_beliefs` absorbing
`get_confidence`, which is read-labelled but writes — is **resolved by the #4122 ruling**
(the maintenance tier is `risk="maintenance"`: a `graphs:read` key may call the two confidence
tools and they no longer claim `readOnlyHint: true`). See **Open items**.

| # | Tool | Absorbs |
|---|---|---|
| 1 | `search_knowledge` | search, suggest_entry_points, search_sessions |
| 2 | `list_knowledge` | query |
| 3 | `recall_beliefs` | recall, belief_timeline, provenance, session_context, get_confidence, calibrate_summary |
| 4 | `get_entity` | get, get_session, get_entity |
| 5 | `explore_connections` | expand_relationships, entity_profile, traverse |
| 6 | `graph_overview` | overview, check_structure, validate_domain, audit, issue_insight, dream_health, summarize_structure |
| 7 | `review_link_candidates` | review_connections, find_cross_lens_candidates, list_dedup_candidates |
| 8 | `poll_events` | events_poll |
| 9 | `inspect_batch` | list_batch, list_batches |

## WRITE — 14 tools

| # | Tool | Absorbs |
|---|---|---|
| 10 | `create_entity` | create_point, create_entity, create_event, create_object, create_subject, create_document, diary_write |
| 11 | `register_source` | create_source |
| 12 | `index_files` | index_files, mine_conversations *(operator-only)* |
| 13 | `capture_knowledge` | session_capture, ingest, checkpoint |
| 14 | `manage_source_trust` | assess_source, get_source_reliability, set_source_tier |
| 15 | `link_entities` | create_edge, create_operator |
| 16 | `record_decision` | file_decision, file_human_approval |
| 17 | `revise_knowledge` | update, update_point, update_entity, supersede, invalidate, retract_point, promote_point, set_point_baseline — the beta target **splits this into `update_knowledge` + `supersede_knowledge`**; promote/baseline become **fields on `update_knowledge`** |
| 18 | `delete_knowledge` | delete, delete_point, delete_entity |
| 19 | `stabilize_beliefs` | dream, compute_confidence |
| 20 | `approve_merge` | approve_merge |
| 21 | `adjust_relationship` | operator_action, annotate_operator, mitigate_operator |
| 22 | `manage_deployment` | org_create, packs_list, pack_install — **OFF the MCP (settled 2026-09-22)**; account tenancy is not on the MCP. See Open items |
| 23 | `run_onboarding` | the seven `onboarding_*` — **OFF the MCP (settled 2026-09-22)**, dropped for `check_connection`. See Open items |

**Rows 22 and 23 are settled OFF the MCP (2026-09-22).** `manage_deployment` is account tenancy
(`org_create`) plus two tenant-served pack operations; `run_onboarding` mixed a write with two
tenant-served reads. Neither container ships on the MCP target. The rehomed members and the
dropped capability are recorded in **Open items**; the **MCP target count stayed at 26 for
that ruling** (27 since #3540, 2026-10-17 — see the amendment above) —
the beta list already carries `check_connection` in `run_onboarding`'s place and the tenancy
surface outside the MCP. Nothing below is a silent deletion: every member is either rehomed or
listed as retired.

## Removed entirely

| Name | Why |
|---|---|
| `analyze` | spends LLM tokens at read time. Write-time LLM cost is ours; read-time LLM is not offered |
| `diary_read` | dissolves into `list_knowledge(kind="diary")` |
| `backfill_v25` | proposed for archive — a one-shot migration to ONTOLOGY **v2.5**; the ontology is now **v3.14** (`docs/ONTOLOGY.md:2`, which itself supersedes v2.5). Zero customers, pre-beta: no legacy graphs exist to migrate. The baseline records it `lifecycle: active` with `recommendation: review`, so archiving is a proposal here, not a recorded status. Rebuild against the then-current schema if ever needed |

**Already gone before this list:** `ask` — eval-only, removed by issue #3849 / PR #3929.
It is not a row above because this table lists tools *this change* removes.

**Reading the "Absorbs" columns:** some baseline tools are not named individually
because a container already absorbs them transitively — `get_point`, `get_events`,
`get_operator`, `get_governance` sit inside `get`; `health`, `status`, `stale`,
`taxonomy`, `list_pointkinds`, `list_sources`, `list_tags`, `list_namespaces`,
`list_graphs`, `list_topics` sit inside `overview`; `paginated_query` and
`query_points_by_tag` sit inside `query`; `index_sessions` and `ingest_corpus` sit
inside `index_files`.

⛔ **`query` was ARCHIVED on 2026-12-01 (#11609 lane P12), so it is no longer a row.**
The sentence above keeps naming it because the closure it describes is what routes the two
retired pointers, and both still map: they name
`search_knowledge`'s `mode="full_text"` / `mode="tag"` arms — the `full_text` arm delegates to
row 2's `list_knowledge` (which runs `_paginated_query`), while the `tag` arm runs
`_query_points_by_tag` — the same two accessors the archived door bound to. Archiving
`query` removed a CONTAINER, not a capability.

Two names that appear in earlier drafts of this list — `index_source` and
`manage_confidence` — were **proposed container names that never shipped**. Neither has
ever existed as a tool in this repo, so neither is a row above. `index_source`'s job is
done by `register_source`; the confidence tools are split across `recall_beliefs`,
`stabilize_beliefs` and `revise_knowledge`.

## Design decisions

1. **Cost policy:** write-time LLM cost is ours; **read-time LLM is not offered**. If a
   question needs an LLM, it is answered from data (search / list / recall), never by
   spending tokens at the customer's request.
2. **Operator-only tools stay separate** where merging would force a choice between
   exposing a privileged capability and losing a customer-visible one.
3. **A writer never shares a read-only name.** `approve_merge` is split out of
   `review_link_candidates` for exactly this reason.
4. **Points, Events, Sources, Subjects, Objects and Documents are all entities**
   (ontology §1), so one `create_entity` with `type=` covers the whole creator family
   with the right fields per type. `create_source` is the exception: a Source is a
   provenance anchor whose **URL is its node identity**, with tier canonicalisation,
   upsert-by-content-hash and its own journaling — so it stays `register_source`.
5. **Naming:** verb + object, 2–3 words, no internal jargon. `get_entity` not `get`;
   `explore_connections` not `explore_graph`; `adjust_relationship` not `operator_action`.
6. **Two shapes for ingesting files, deliberately:** `index_files(dir)` for a
   self-hoster with files on the server's disk; `capture_knowledge` / `ingest` for a
   hosted customer sending content. Both are needed; neither is redundant.

## Open items

| Item | Status |
|---|---|
| **Confidence reads currently WRITE.** `get_confidence` refreshes and stores the score (for a dirty root it calls `self.dream(dirty_only=True, ...)` inside `TortoiseSDK.get_confidence`, `tortoise/sdk.py`, which writes `SET n.confidence = p.c` in `tortoise/dream.py`). | **✅ RESOLVED 2026-10-21 (#4122) — the LABEL half.** The entry is `risk="maintenance"`: it keeps `graphs:read` (so `recall_beliefs` may absorb it without breaking the read guarantee for KEY SCOPE) and it declares `readOnlyHint: false`, so no client auto-approves it as a read. The read path still stores a derived score — that is the tier's defining behaviour, recorded in the `OVERRIDES:` note under *reads and writes never share a tool*. *(Cited by symbol, not line: line numbers go stale on every rebase.)* |
| **`tortoise_get_entity` must NOT be retired** by the #3883 warning shim. The map must retire `tortoise_get` → `tortoise_get_entity(id, type=...)` instead, because `list_tools` strips retired names *by string* — so retiring `get_entity` while re-declaring it would hide it from agents entirely. | **✅ RESOLVED — PR #4031 retires `tortoise_get` into `tortoise_get_entity` and keeps `get_entity` live; the tool gained the `type=` dispatch (`point`\|`entity`\|`operator`\|`events`\|`governance`), so the named replacement call resolves, and `TortoiseSDK.get_entity` is untouched. The earlier inverse (retiring `get_entity` into `tortoise_get`) was the must-fix this row raised.** |
| **`compute_confidence` is mislabelled in the same way.** It persists: `TortoiseSDK.compute_confidence` (`tortoise/sdk.py`) runs `MATCH (n:Point {id: p.id}) SET n.confidence = p.c`. | **✅ RESOLVED 2026-10-21 (#4122) — `risk="maintenance"`** (keeps `graphs:read`, drops `readOnlyHint`; explicitly `idempotent=False` because call 2 starts from call 1's stored value). The earlier plan to move it to `stabilize_beliefs` is superseded by the ruling. |
| **`packs_list` is tenant-facing and NOT on the MCP.** Described as *"List this team's active packs … another tenant's packs are never observable"* (`tortoise/tool_registry.py`). Its read classification is `risk="maintenance"` since #4122 (the `get_tenant_packs` self-heal MERGE) — it keeps `graphs:read` and no longer claims `readOnlyHint`. **Settled 2026-09-22: it is SDK/REST only and POST-BETA** — the tenant read is preserved there, and no competitor exposes pack installation on its agent API, so the agent-facing MCP does not carry it. Per-graph curation is tracked by **#4663**. | **✅ RESOLVED 2026-09-22 — SDK/REST post-beta (#4663)** |
| **`pack_install` is tenant-facing too — an unflagged write.** It has `http_policy=True` and is described as *"Install a custom expansion pack on the **HOSTED surface** … stores the manifest in the tenant graph and activates it"* (`tortoise/tool_registry.py`); the baseline records it `served: http`. **Settled 2026-09-22: SDK/REST only and POST-BETA**, so the tenant-visible write survives instead of being destroyed by folding it into an operator-only tool. (Its `hosted_only=True` flag is separately dead — see #4114.) Per-graph curation is tracked by **#4663**. | **✅ RESOLVED 2026-09-22 — SDK/REST post-beta (#4663)** |
| **`run_onboarding` absorbs two read-only tenant-served tools** — `onboarding_state` and `onboarding_github_status` are `risk="read"`/`readOnlyHint` and `http_policy=True`. So it is both read and write on the customer-grantable surface, which the principle above forbids. **Settled 2026-09-22: the container is DROPPED** for `check_connection` (*programmatic, returns a result — not a wizard*), and its two tenant-visible reads are **rehomed to the tenancy block (SDK/REST)**. The MCP surface therefore **loses both reads by design** — the capability is reachable, just not through the agent API. The other five setup members are not on the MCP target. | **✅ RESOLVED 2026-09-22 — dropped for `check_connection`; two reads rehomed to SDK/REST** |
| **`graph_set_recording` — dropping it removes an agent's self-heal path.** The registry says the capture `409` (*"Session recording is disabled for this graph"*) *"routes agents here; call this tool to turn recording back on, then retry the capture"* (the `tortoise_graph_set_recording` entry in `tortoise/tool_registry.py`). REST exposes the same operation at `PATCH /v1/graphs/{graph_id}`, but **an MCP client cannot reach REST** — so dropping it would leave an agent that hits a 409 with no recovery path inside MCP. **Owner ruling 2026-09-21: KEEP IT.** It becomes a **24th approved tool** — this list's own count, not the beta target's, which becomes **26** after its other deltas (a write; needs a `team:manage`-scoped key, so it is not a universal self-heal path). Its SDK method is the builder-only `update_memory_graph`; the SDK's own per-field `graph_set_recording` stays discarded, consistent with the ruling that deleted `set_memory_graph_name`/`set_memory_graph_backend`. | **✅ RESOLVED — kept; the MCP target became 26 at that ruling (27 since #3540, 2026-10-17)** |
| **SDK method `TortoiseSDK.get_entity`** keeps the narrow meaning while this tool takes the broad one — same name, two meanings, one layer apart. | resolve in the SDK pass |
| **Bridge table** — every `type=`/`mode=` value in these 23 mapped to the SDK method behind it, before implementation starts. | pre-flight |

## Sequencing

1. Approve this list. *(done)*
2. **Publish the bridge table** (MCP `type=`/`mode=` → SDK method).
3. Implement the MCP list with the **SDK frozen** (method names + capabilities unchanged)
   so the handlers are written once.
4. Then the **SDK canonical list** (`config/surface-manifest.yml` declares **48** public
   methods — a number DERIVED from the class, never typed; it moved 147 → 150 at #4282
   phase 2.2 because `link_entities`, `update_knowledge` and `delete_knowledge` were
   approved rows with no `def` yet, 150 → 124 on 2026-10-27 when the surplus methods
   nothing calls were deleted under the owner's ruling on this issue (26 methods, code
   archived at tag `archive/4282-surplus-sdk-methods`), and 124 → 125 on 2026-11-14 when
   approved row 28 `get_organisation_account` was implemented on #10015, then 125 → 120 on
   2026-11-15 when #12901 wave 1 retired five off-surface methods no production code called,
   then 120 → 112 on 2026-11-16 when #11609's READ/QUERY family A (#12951) landed six containers
   while re-privatising the fourteen read methods they cover, then 112 → 111 when the SAME epic's
   WRITE/MUTATE lane retired four public names into containers and delivered three, then 111 → 110
   when its SOURCES/MINE/SESSION lane composed on top of it (six approved methods in —
   `register_source`, `manage_source_trust`, `index_sources_from_directory`,
   `mine_knowledge_from_session`, `mine_knowledge_from_directory`, `check_connection` — and seven
   retired out, for a net −1), then 110 → 94 when #12901 wave 2 closed the sixteen control-plane
   doors of the canonical `N1`–`N6` partition (every body kept PRIVATE, so no capability left),
   then 94 → 105 when #11609 P3 IMPLEMENTED the eleven approved names that still had no `def`
   (`create_memory_graph`, `delete_memory_graph`, `create_key`, `list_keys`, `revoke_key`,
   `add_member`, `list_members`, `remove_member`, `adjust_relationship`, `refresh_confidence`,
   `write_knowledge_batch`) — the ONE move in this list that runs the other way, because it
   delivers approved surface instead of removing surplus — and then 105 → 39 when #12901's
   FINAL batch privatised the whole remaining off-surface set (every body kept PRIVATE on the
   class as `_name`, every departure recorded in `tortoise/sdk_retired.py` and frozen under
   `archive/sdk-methods/12901-sdk-final/`), which leaves the class holding exactly the approved
   method rows;
   and then 39 → 41 on 2026-12-22 when the owner approved adding
   `bulk_delete_knowledge` and `bulk_retract_knowledge` to the public SDK only
   (not MCP; #16915), moving the declared SDK surface 40 → 42 while MCP stays
   at 29; in none of the other moves did the DECLARED surface change — and
   `docs/product/canonical-sdk-methods.md` agrees; reconcile the per-name mapping when
   that pass starts). Renames there are mechanical for the
   MCP handlers; only a *capability* removal can force an MCP change — which the bridge
   table will have flagged.

## Verification that produced this list

Checked against `origin/main`: **every baseline tool but one is absorbed by exactly one target
or explicitly removed**, **zero double-absorption**, **no collisions with REST routes**,
and **17 of the 23 names appear nowhere else in the repo** — the six that do are
`get_entity`, `create_entity`, `register_source`, `index_files`, `approve_merge` and
`run_onboarding`, and in every case the match is a different identifier or the existing
tool of the same name. The one unplaced tool is `graph_set_recording`, whose disposition is
**RESOLVED by owner ruling 2026-09-21: kept** — see the row above. The unplaced tool is now the
**24th** approved tool (the beta target became 26 at that ruling; 27 since #3540, 2026-10-17), so "zero orphans" holds.
Six breakages were found and
folded into the list above; two were filed as issues: **#4113** (surface guards assert tool
names by string, so they go vacuous on any rename) and **#4114** (`hosted_only` is declared
in the registry and never read).

**Amended 2026-12-16** (owner approval recorded on **#13173**,
`issuecomment-7775963781` — Step 2, Option A): the write surfaces gain an optional,
additive **`idempotency_key`** on `tortoise_create_point`, `tortoise_link_entities`, and
REST `POST /v1/points` (body field or `X-Idempotency-Key` header). An unkeyed call
(`idempotency_key=None`) keeps 100% of its existing behavior, including distinct
unkeyed operators; only calls carrying the same key fold/replay. No tool or public SDK
method was added or removed, and the parameter is defaulted `None`, so the target
surface and counts are unchanged. The keyed point-creation door is the
retired-forward shim `tortoise_create_point` (the name the owner approved, served
through the #3883 shim); the live `tortoise_create_entity` point arm is unchanged in
Step 2.

**Amended 2026-12-07** (owner ruling, granted in session and relayed here by **PR #15519**) —
**the target grows 27 → 28.** Two approvals:

1. **`tortoise_choices`** — the ONE write door for the choice-set primitive of **#15195**:
   `operation` (`add`/`retire`/`merge`, **defaulting to the additive `add`**), `word` (six, closed),
   `members`, `retire`, optional `set`. A 28th tool may not arrive unmeasured
   (`evals/mcp-surface/cases.py`), so its served path is measured in the change that lands it.
   So **the merged list gains `tortoise_choices`** — the sentence `tools/mcp_surface_approval.py`
   reads to take an amendment's added name, so the approved NAME and the stated count move
   together rather than one stepping ahead of the other.
2. **`graph_overview(section="choices")`** — one section value plus four addressing parameters
   (`read`, `source`, `set`, `decision`) on an existing approved door. `read` **defaults to
   `browse`**: "show me the choices" *is* the orientation question, so an omitted selector answers
   it rather than failing the call.

**The approved surface landed in PR #15519; the 28th door lands in its own change**, and that change
is what raises `high_water_counts.tools` 27 → 28. ⛔ Recording the approval is not the same as
executing it: the target stayed **27 served** until that change, and the `tortoise_choices` row was
absent from the baseline on purpose until it.

**Why a door rather than an arm of an existing one** (evaluated, then rejected): `hasMember` sits in
the structural write vocabulary, so `tortoise_link_entities` could already mint a membership edge —
with **no journal record**. The fold cannot see it, so the result was a set that has edges, prices
nothing and never appears in `browse`. That door now **refuses** `hasMember` with AX rule 2's three
parts and names this one, so membership has exactly ONE writer. Overloading `tortoise_link_entities`
was rejected on the recorded #4282 shape (one door per question) and because it is recorded in
`docs/product/mcp-sdk-surface.md` as **never called** by agents — the least-discoverable door is the
wrong home for a primitive that needs teaching. `tortoise_write_question` keeps its own meaning (IMPL
support edges) and is named in the new door's description so the two are not confused: it records
*support*, this records *pick-one belief*.

**Counts after this amendment**: MCP tools **27 → 28** at this amendment, then **28 → 29** once #15147's
approved `tortoise_rank_options` merged on top, so the **MCP target count at this change was 29** (the current target is 8 under the #17543 amendment); SDK public
methods unchanged at **39** (the door is served by the SDK's private `_choice_set_write` seam, so no
40th public method is minted);
retired-forward unchanged at 82. `high_water_counts.tools` is raised 27 → 28 **explicitly** in the
change that lands this door, and 28 → 29 in the change that lands #15147's ranking door on top of it,
with the reason recorded in the manifest, because a re-cut cannot raise that pin silently.
`approved: 2026-09-18` / `approval_pr: 4120` above stay the original ruling's; this paragraph
records the amendment.
