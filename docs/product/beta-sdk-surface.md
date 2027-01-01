---
title: Beta SDK Surface — the recommended set
type: synthesis
domain: capability
doc_status: live
created: 2026-09-18
ownedBy: epistemic-team
aboutSubjects: tortoise-memory
aboutObjects: [tortoise-sdk, mcp-server]
approval_status: approved
approved: 2026-09-21
approvedBy: daniel-ospina

---
> **MCP v2 amendment (2026-12-27, #17543, owner-approved decisions AD-6/AD-6b/AD-6e/AD-6g/AD-6h).**
> The public SDK surface is cleaned to **49 approved entries** (48 public methods plus the row-1 entry
> point): promoted `rank_options`, `manage_choices`, `adjust_relevance`, `find_knowledge_gaps`,
> and `belief_timeline`; dropped the 29-arg `check_confidence`, `diary`/`wing`,
> `write_question`/`record_decision`, and raw BP knobs; `index`/`mine` remain strictly CLI-only.
> The MCP twin is the 8-tool Layer 1 core plus discovered/deferred atomic domain toolsets.
> **MCP: 8 tools** (owner-approved via #17543, 2026-12-27). The table below is the pre-v2
> historical recommended surface kept for citation provenance.

# Beta SDK surface

**The recommended set a beta developer sees.** Designed from who the SDK is for and what
they do — not pruned from the existing 110.

> **Scope of this approval.** The owner settled the **target surface** on 2026-09-21, including the
> ruling that `graph_set_recording` is kept — which is what sets the MCP count at **26** (26 at
> that ruling; amended to **27** by #3540 on 2026-10-17 — see `canonical-mcp-tools.md`). The
> **four** placement questions that were left open in `canonical-mcp-tools.md` (`packs_list`,
> `pack_install`, `run_onboarding`, `manage_deployment`) were **settled on 2026-09-22** (recorded on
> **#4282**) — see
> §"The four open placements — settled". None of the four changes the count: they are all **off the
> MCP target**, which is why the MCP **stayed at 26** for that ruling (it is **27** since #3540,
> 2026-10-17 — see the current-target note below). See `vision-mcp-sdk-surface.md`
> §"Cross-artifact tensions".

**This document is a PROPOSAL, and it is NOT the authority for the MCP target** (⛔). Where it
and `docs/product/canonical-mcp-tools.md` name different MCP tools, **canonical governs**: that
document declares itself canonical, carries the approval PR (`#4120`), and holds every one of
the amendments — and this document already defers to it in the scope note above. The SDK set
below is the recommendation the owner approved on 2026-09-21; its live form is the declaration
in `tortoise/__all__.py`, which is what the surface instruments read. **Do not reconcile the
two documents tool by tool** — #11609 settled that there is **no per-tool destination**: a tool
is either in the target set, or it is removed from the product and its code archived — under
`archive/` by the `#11609` mechanism, and for the 26 SDK methods removed by `#4282` before that
mechanism existed, at the git tag `archive/4282-surplus-sdk-methods`
(`docs/product/archived-sdk-methods-2026-10.md`). A reader who finds the two lists disagreeing
has found a stale proposal, not an open question.

**Canonical terms:** an **organisation account** (the customer's account — the billing and
plan boundary) owns many **memory graphs** (the unit of memory).

## Why the set looks like this

The SDK serves **two audiences**:

- **The memory API** — an agent, or code acting for one, reading and writing *one memory
  graph*. This is what the MCP server exposes, and the SDK mirrors it name-for-name.
- **The tenancy API** — a **builder** running an app where every end-customer has an agent
  with private memory. They provision a memory graph per end-customer, issue a credential
  scoped to it, and destroy it on churn.

**The builder pays for their end-customers.** An end-customer never has an organisation
account — they are a memory graph inside the builder's account. Verified against
`tortoise/pricing.py`: `tier_limits()` exposes `max_graphs_per_team`, whose value is
**`None` = unlimited** on the **Builder** and **Team** plans — `pro` and `team` in
`product/pricing.json`. **Builder *is* the `pro` tier:** the identifier is `pro` and
`Builder` is the name it is sold under (#4336), declared in one place in code as
`pricing.TIER_DISPLAY_NAMES` so a reader does not have to infer it from the website's
label map (#12444).

**The audience labels used below:** *agent* (a model using the MCP surface — it never constructs a
client and never touches tenancy), *builder* (code integrating the SDK for an app), *admin* (a
person managing their own account).

## The recommended surface

**49 approved entries** against **8** served MCP core tools today (48 methods + the Tortoise entry point).

| # | Name | Does | MCP twin | Who needs it |
|---|---|---|---|---|
| 1 | `Tortoise(...)` | Open a connection — the credential determines the account and the memory graph | — | builder |
| 2 | `close()` | Release connections and background work | — | builder |
| 3 | `search_knowledge` | Find things by text, or browse with no query | `tortoise_search` | agent, builder |
| 4 | `get_entity` | Fetch one node by id, eventId, or url | `tortoise_get` | agent, builder |
| 5 | `get_historical_knowledge` | What did a claim say on a given date? | `tortoise_read_tool` | agent |
| 6 | `explore_connections` | Walk outward from a node through its links | `tortoise_explore` | agent |
| 7 | `graph_overview` | What is in this graph and how shaped | `tortoise_read_tool` | agent, builder |
| 8 | `rank_options` | Rank a decision's options (read-only what-if) | `tortoise_read_tool` | agent |
| 9 | `find_knowledge_gaps` | Find load-bearing, under-supported claims | `tortoise_read_tool` | agent |
| 10 | `belief_timeline` | Dated chain of concluded decisions about a topic | `tortoise_read_tool` | agent |
| 11 | `poll_events` | Read the event log since a cursor | — (SDK-only) | agent, builder |
| 12 | `create_entity` | Add one node (point, subject, object, event, document, source) | `tortoise_admin_tool` | agent, builder |
| 13 | `write_knowledge_batch` | Write interconnected things atomically | `author.commit_subgraph` via `tortoise_write_tool` | builder + agent |
| 14 | `register_source` | Declare a source exists (URL is identity) | `tortoise_write_tool` | agent, builder |
| 15 | `ingest_knowledge` | Extract knowledge from text, URL, file, or session | `tortoise_ingest` | agent, builder |
| 16 | `manage_source_trust` | Set how reliable a source is | `tortoise_admin_tool` | agent |
| 17 | `link_entities` | Connect two nodes with a structural edge | `tortoise_write_tool` | agent, builder |
| 18 | `manage_choices` | Record/edit a set of alternatives or members | `tortoise_admin_tool` | agent, builder |
| 19 | `adjust_relevance` | Change how much an evidence link contributes | `tortoise_admin_tool` | agent |
| 20 | `update_knowledge` | Change what a stored thing says, or retract it | `tortoise_admin_tool` | agent, builder |
| 21 | `supersede_knowledge` | Replace a node with a successor, keeping history | `tortoise_admin_tool` | agent |
| 22 | `delete_knowledge` | Permanently remove knowledge | `tortoise_admin_tool` | agent, builder |
| 23 | `check_connection` | What does this credential reach? | `tortoise_read_tool` | builder |
| 24 | `get_organisation_account` | Read the account and plan | — (SDK/REST only) | admin |
| 25 | `create_memory_graph` | Provision a memory graph | — (SDK/REST only) | builder |
| 26 | `update_memory_graph` | Partial update of a graph (rename/recording) | — (SDK/REST only) | builder |
| 27 | `list_memory_graphs` | List the account's memory graphs | — (SDK/REST only) | admin, builder |
| 28 | `delete_memory_graph` | Destroy a memory graph | — (SDK/REST only) | builder |
| 29 | `restore_memory_graph` | Undo a recoverable delete | — (SDK/REST only) | builder |
| 30 | `create_key` | Mint a credential scoped to one graph | — (SDK/REST only) | builder |
| 31 | `list_keys` | List a graph's credentials | — (SDK/REST only) | builder |
| 32 | `revoke_key` | Revoke a credential | — (SDK/REST only) | builder |
| 33 | `add_member` | Grant a person access to the account | — (SDK/REST only) | admin |
| 34 | `list_members` | List who has access | — (SDK/REST only) | admin |
| 35 | `remove_member` | Revoke a person's access | — (SDK/REST only) | admin |
| 36 | `bulk_delete_knowledge` | Bulk delete by selector with explicit dry_run | — (SDK-only) | builder |
| 37 | `bulk_retract_knowledge` | Bulk retract/invalidate with per-ID status | — (SDK-only) | builder |
| 38 | `list_merge_candidates` | Entity and content dedup review queue (read-only) | `tortoise_read_tool` | agent, builder |
| 39 | `list_link_suggestions` | Missing/stale link suggestions plus cross-source vector pairs (read-only) | `tortoise_read_tool` | agent, builder |
| 40 | `list_drift` | Caller-visible canonical drift queue with confirming/contradicting evidence counts | `tortoise_read_tool` | agent, builder |
| 41 | `review_reconciliation` | Unified merge-candidate and active-drift review summary | `tortoise_read_tool` | agent, builder |
| 42 | `add_drift_evidence` | Attach confirming or contradicting weak probabilistic evidence with provenance | `tortoise_write_tool` | agent, builder |
| 43 | `corroborate_supersession` | Attach corroborating/contesting evidence to a probabilistic supersession | `tortoise_write_tool` | agent, builder |
| 44 | `triage_drift` | Reversible drift snooze, dismiss or restore | `tortoise_write_tool` | agent, builder |
| 45 | `merge_entities` | Approve or reject a merge candidate with MergeReceipt provenance | `tortoise_admin_tool` | agent, builder |
| 46 | `unmerge_entity` | 2-step preview-confirm reversible unmerge with never_merge guard (AD-5) | `tortoise_admin_tool` | agent, builder |
| 47 | `writeback_drift` | 2-step preview-confirm external canonical drift writeback | `tortoise_admin_tool` | agent, builder |
| 48 | `list_attention_items` | Daily capped, VOI-ranked optional human-confirmation Attention items | `tortoise_read_tool` | agent, builder |
| 49 | `confirm_or_snooze_attention` | Confirm or snooze one Attention Stream item | `tortoise_write_tool` | agent, builder |

> **Row 24's delivery approval (#10015).** `get_organisation_account` — *read the account and
> the plan it is on* — is approved to be **implemented**, with the plan's used count and limit
> on its reply, by **daniel-ospina** on **2026-11-14**, recorded at
> [#10015 comment `6863608333`](https://github.com/daniel-ospina/tortoise/issues/10015#issuecomment-6863608333).
> No new name enters the surface: row 24 already **is** the name, so this delivers it rather than
> adding to it. Two things are **not** approved and stay refused: `org_list` (or any scoped
> account list — the 2026-10-25 ruling removed the unscoped one) and a `graph_count` name (its
> logic survives as the internal `_graph_count`). `config/surface-manifest.yml`'s
> `high_water_counts` pin does **not** move, and the approved 40 does not grow.

**49 approved entries** against **8** served MCP core tools today (48 methods + the Tortoise entry point).

**Rows 36–37 amendment (2026-12-22, #16915).** `bulk_delete_knowledge` and
`bulk_retract_knowledge` are approved by **daniel-ospina** for the **public SDK only** —
deliberately **not** added to the MCP tool surface (agents needing bulk delete/retract
consult the SDK docs). The approved SDK target is **49 approved entries** (**48** public methods
on `TortoiseSDK` plus row 1 `Tortoise(...)`); the MCP target at that pre-v2 amendment was **29** tools; the v2 clean break later moved it to 8 core tools + deferred toolsets. **MCP: 8 core tools** plus deferred toolsets (the same target was 26 at the 2026-09-21 ruling; 27 since #3540; 28 since #15195, 2026-12-07; 29 since #15147 S9's `tortoise_rank_options` merged on top of it, before the v2 clean break) — every row except the tenancy block (24–35), `write_knowledge_batch`
(builder-only, 13) and the constructor/`close` (1–2) — **plus row 30**, `update_memory_graph`,
which is inside the tenancy block but is the one tenancy method with an MCP twin, because the
owner's 2026-09-21 ruling kept the `graph_set_recording` tool. 40 − 12 − 1 − 2 + 1 = 26. That
arithmetic is the 2026-09-21 derivation and stays as written; the pre-v2 target was **29** (the v2 clean break now advertises 8 core MCP tools plus deferred toolsets),
because #3540 (2026-10-17) added `tortoise_manage_sources`, which was never on this list — the two
switches it retires were not target tools — #15195 (2026-12-07) added the choice-set door
`tortoise_choices`, and #15147 S9 added the read-only ranking door `tortoise_rank_options`. Neither
of the two latter doors has an SDK twin at all (each is served by a private seam — `_choice_set_write`
and `_rank_options` — so no public method is minted), so both are declared in the MCP-only table
below. The **served** surface moved the other way **at the #3540 ruling**, **82 → 81**; at this head
at the v2 clean break it is **8 live core tools + 38 deferred tools across 6 toolsets and 0 retired-forward shims** (`config/surface-manifest.yml` pins `tools: 8`, `retired: 0`).

**Rows 38–49 amendment (2026-12-27, #17545, owner-approved AD-6i / AD-5).**
The deferred `reconcile` toolset (10 tools: `list_merge_candidates`,
`list_link_suggestions`, `list_drift`, `review_reconciliation`,
`add_drift_evidence`, `corroborate_supersession`, `triage_drift`,
`merge_entities`, `unmerge_entity`, `writeback_drift`) and the `attention`
toolset (2 tools: `list_attention_items`, `confirm_or_snooze_attention`) are
approved with their public SDK twins rows 38–49, so agents can operate on
symmetric probabilistic drift evidence and reversibly review merges. The MCP
core remains **8** tools; deferred toolsets grow 4 → **6** and deferred tools
26 → **38**.

> **Every name here is a target, not a description of today.** Only **four** of the 40 exist in the
> current SDK (`create_entity`, `get_entity`, `approve_merge`, `close`). The MCP column names the *target* tool. None of the **29** target tools exists verbatim — every registered MCP tool carries a `tortoise_` prefix — and only **6** (`create_entity`, `get_entity`, `approve_merge`, `graph_set_recording`, `manage_sources`, `choices` ← `tortoise_choices`) have a prefixed equivalent. The other **23** have neither — no target name matches a served name verbatim.
> The old→new mapping is a **Phase 0.3b deliverable and does not exist yet** — do not look for it.
Until it lands, the only per-tool mapping is `docs/product/bridge-table.md`, which maps every
*current* tool to its destination but does not name the target's replacing name.

## Tenancy is not on the MCP

> **On the competitor evidence below:** these figures come from a competitive research pass and
> are **not independently verified in this repo**. Treat them as *reported*, not *confirmed* —
> the same caveat `docs/product/canonical-sdk-methods.md` carries in its Verification notes.

The tenancy block (rows 28–39) is **SDK and REST only.** This follows the competitors: Zep and
Mem0 both put their admin surface on a **separate URL prefix** (`graph/*` vs `user/*`;
`/api/v1/orgs/…` vs `/v1/memories/`) — it is a different API area, not a set of agent tools.
MCP is the model-controlled surface by definition. A solo user has one memory graph and needs
none of it; a team member occasionally reads members; **the builder is a code integration, not
an agent.**

This also settles the split question without needing to answer it — there is no merged
`manage_deployment` to split.

**And it makes the RBAC / ABAC cut cleanly:**

| | Who | Where |
|---|---|---|
| **Member management** — people, roles, access | A human admin | SDK / REST / console |
| **Key scoping** — what an agent's credential reaches | The builder's code | SDK / REST |
| **Anything tenancy-related** | An agent | **Not on the MCP** |

## The four open placements — settled

`canonical-mcp-tools.md` carried four items marked **OPEN**. All four were resolved on
**2026-09-22**, and none of them moves the MCP count — every one is **off the MCP target**:

| Item | Placement | Why |
|---|---|---|
| `manage_deployment` | **Off the agent-facing MCP surface** — the tenancy block (SDK / REST / console) | Putting it on the MCP would **contradict a recorded owner ruling**: this doc states *"Tenancy is not on the MCP"*. A container that mixed organisation creation with tenant pack writes is exactly the account-tenancy shape the ruling excludes. |
| `run_onboarding` | **Dropped**, in favour of `check_connection` | It **violates the recorded read/write principle** (`canonical-mcp-tools.md`: *reads and writes never share a tool*): as designed it absorbed two read-only tenant tools **plus** writes. |
| `packs_list`, `pack_install` | **SDK / REST**, post-beta | No memory/KG product in the comparison set exposes pack *installation* on its agent-facing API. See §"Packs" below. |

The fifth item that was open — `graph_set_recording` — was already settled on **2026-09-21** and is
**kept**, which is the *one deliberate exception* to the rule below (an agent's only in-MCP
recovery from the capture 409). It is on the MCP, unlike the four above.

### The general rule

> **Containers may be on the MCP; account tenancy is not.**

A merged *container* over memory operations (`create_entity(type=)`, `list_knowledge(kind=)`) is a
legitimate agent tool. An **account-tenancy** operation — provisioning, people, plans, keys,
organisation lifecycle — is not: it is the builder's or an admin's code, so it lives in the SDK,
REST or console. `manage_deployment` was the shape that blurred the two, which is why it is off the MCP.

### The two reads `run_onboarding` absorbed — rehomed, not lost

`run_onboarding` also absorbed two **read-only, tenant-visible** tools. Dropping it would have
destroyed two live reads, so both are **rehomed to the tenancy block (SDK / REST)** — they are
**tenant/account-level** reads, not memory-graph reads, and the general rule above puts account
tenancy off the MCP:

| Absorbed read | What it answers | New home |
|---|---|---|
| `onboarding_state` | This team's onboarding progress | Tenancy block — SDK/REST; already served at `GET /v1/onboarding/state` |
| `onboarding_github_status` | This team's GitHub connection status | Tenancy block — SDK/REST; already served at `GET /v1/onboarding/github/status` |

**What is lost, stated exactly:** the **MCP** surface loses both reads. They are *not* rehomed onto
an MCP tool — `check_connection` is *"programmatic, returns a result — not a wizard"*, and
onboarding-progress state is wizard state, so folding it there would contradict this doc's own
description of the row. Both reads remain reachable at the REST endpoints above — their routes are
hand-written in `tortoise/hosted_api.py` (`GET /v1/onboarding/state`, `GET
/v1/onboarding/github/status`), and the registry no longer declares them since #4282 Phase 3.2
removed both tools — so no capability is deleted; what changes is *which
surface* serves it.

### Ruling B (2026-10-12) re-admits ONE consolidated source-management tool

`tortoise_manage_sources(action="list"|"enable"|"disable", source=…)` puts team source
configuration back on the MCP: it lists the three memory sources, and switches each on or off
within the caller's own permission.

> **OVERRIDES:** the general rule above (*"account tenancy is not on the MCP"*) and the read/write
> principle that dropped `run_onboarding` — the owner ruled that agents should be able to configure
> the system themselves *"assuming they have permission"* and chose **one** consolidated operation
> over per-source tools (2026-10-12, on #3540). Approval is recorded in
> `canonical-mcp-tools.md`.

Three things keep this narrower than the dropped container, and the ruling does not change any of
them: it is **`risk="admin"`** (the `writes` permission is derived from that tier since #4122), so
`_enforce_mcp_tool_scope` refuses a read-only key even for `action="list"`; it
**never accepts a credential** (GitHub authorisation stays the separate dashboard handshake,
`POST /v1/onboarding/github/connect` — the `tortoise_onboarding_github_connect` MCP tool that
used to front it left the surface in #4282 Phase 3.2); and it **reverses no recorded default**
(`agent_sessions` stays ON — the `#1927` optional off-switch).

This tool has **no SDK twin** (`sdk_method=""`), so it is declared here rather than as a row in the
method table. `tests/test_bridge_table.py` reads this table, so the two declarations cannot drift.

| MCP-only addition (no SDK twin) | Authority |
|---|---|
| `manage_sources` | owner ruling B on #3540 (2026-10-12) |
| `choices` | owner ruling 2026-12-07 (#15195): the 28th target, served by the private choice-set write seam, so there is no SDK method row to twin |
| `rank_options` | owner approval 2026-12-04 (#15147 S9): served by the private ranking seam, so there is no SDK method row to twin. It landed on a branch whose own base had 28 targets; merged with `choices` the target is 29 |

## Provisioning: primitives, and the credential carries the tenant

Two decisions, applied together.

**Primitives, not a composite.** `create_memory_graph` and `create_key` stay separate, each
with its own retry semantics. No competitor exposes a task-shaped provisioning API — zero of
eight — so a composite would be a deliberate bet, not a convergence.

**The credential carries the tenant.** This is Mem0's shape: the organisation and project are
resolved from the API key, and `MemoryClient` accepts no org or project parameter. So
`create_key` mints a credential scoped to one memory graph, and a client constructed with it
is already addressed to that graph. The builder's code never passes a graph id around.

**Three methods were deleted to make this work:**

| Deleted | Why |
|---|---|
| `set_memory_graph_name` | Single-column setter. AIP-133: the create method sets the resource's fields. `name` moved onto `create_memory_graph`. Supported by **7 of 8** competitors, who use create-with-fields plus one partial update and no per-field setters. |
| `set_memory_graph_backend` | Worse than a setter — it hides a data migration behind a property write. Graphiti makes the backend **immutable at construction** (the driver is chosen in the constructor). Backend is now fixed at creation. |
| `count_memory_graphs` | The plan is unlimited on builder plans, so its stated purpose — checking an allowance — does not exist. `list_memory_graphs` answers "how many" for any real N. |

## Questions and decisions

**A question and a decision are different things.** You do not file a decision — you file a
**question**, and a decision is the **event of resolving it** by picking an option. This is
what the `tortoise-decide` skill means by *"the decision dimension is the decision-as-Event
timeline"*: the decision is a moment, not an object.

That explains the defect in the current code. `file_decision` writes:

```python
decision = self.create_point('decision', f'Decision: {options[choice]}', status='live')
opt_point = self.create_point('option', ...)
ev_point  = self.create_point('evidence', ...)
```

It stores the **question** and calls it a decision. The fix is to split, not rename.

| Method | Creates | Answers |
|---|---|---|
| `write_question(question, options, evidence)` | **Points** — the question, its options, its evidence | "what are we deciding, and what is the case for each option?" |
| `record_decision(question_id, choice)` | **An Event** — the moment of resolution | "what did we choose, and when?" |

`write_question` leaves the question open until something resolves it, which makes the
retrospective case natural. `record_decision` takes either an existing `question_id` **or** the
full question inline. **`list_knowledge(kind='question')` (row 4) is what makes that reachable** —
without it a filed question is invisible unless the caller kept the id out of band.

### The full range of decision processes

| Process | Call sequence |
|---|---|
| **Full epistemic** — options, criteria, findings, IMPL/NAND, mitigations | `write_question` → `create_entity` → `link_entities` → `adjust_relationship` → `refresh_confidence` → `check_confidence` → `record_decision` |
| **Quick** — answer already known | `record_decision(question, options, evidence, choice)` — one call |
| **Question now, decide later** | `write_question` → `list_knowledge(kind='question')` → `record_decision(question_id, choice)` |
| **Pairwise / A-B** | a case of Quick |
| **Human-gated** | `write_question` → `record_decision` → an **approval record** ⚠️ *no approval method exists — see below* |
| **Retrospective** | `record_decision` on an already-answered question |

## Packs — post-beta, with per-graph curation

**`packs_list` and `pack_install` are not in beta, and not on the MCP.** No memory/KG product in
the comparison set (Zep, Mem0, Letta, Cognee, Supertmemory, LangMem, Basic Memory, MemOS) exposes
knowledge-pack *installation* on its **agent-facing** API. The analogues all live in a marketplace /
CLI / content layer outside the product API: Letta's Agent Skills, Zep's plugin marketplace,
Cognee's config-supplied ontology. Pack curation is a **user/builder** concern, not an agent tool.

**But packs are not dropped, and per-graph curation is not foreclosed.** The owner's ruling:

> packs curation doesn't need to be beta, but we do need to enable users to curate the packs they
> have on each graph later on. so they can add their own packs if they want

**Checked: nothing in this design forecloses per-graph pack curation.** The evidence:

- **Activation is already per-graph state, not global config.** The archived MCP tools
  `tortoise_pack_install` / `tortoise_packs_list` (removed in #11609 batch 1) wrote and
  read the tenant graph's `PackInstall` activation records, which is what the surviving
  REST doors do today: `POST /v1/packs/manifests` stores the manifest in the tenant graph
  and activates it, and `GET /v1/packs` reads the shared pack catalog joined with those
  records while masking other tenants (`tortoise/hosted_api.py`). So "the packs on
  **each graph**" is already the storage shape — the curation surface is a control over
  existing per-graph state, not a new model.
- **The tenancy block has room.** It has one partial update (`update_memory_graph`) and **no**
  per-graph pack operation. Nothing about the frozen target precludes adding one post-beta; the
  surface is frozen for beta, not permanently closed.
- **The SDK/REST surface is the natural home.** The pack catalog is *content*, not agent memory, so
  a per-graph pack operation belongs with the tenancy/pack operations (SDK + REST), not the MCP
  tool list (29 targets since #15540's `choices` and #15147 S9's `rank_options`; 27 as of #3540).

**Where a post-beta per-graph pack operation would slot in:** an SDK/REST operation addressed to
**one memory graph** — list / install / remove on that graph, plus authoring a user-supplied pack
(validation of a user-authored manifest is the open design question). Whether it ever earns an MCP
tool is tested against the recorded rule: **containers may be on MCP; account tenancy is not.**

**Tracked in #4663** — "Post-beta: per-graph pack curation — users curate the packs on each graph
and add their own".

## Named but not solved

Recorded so they are not silently dropped. None is required for beta:

- **`reject_merge` / `unmerge`.** `approve_merge` exists with no counterpart. Either the review
  queue is read-only for its own sake, or the reject path is missing.
- **An approval record.** The human-gated row above depends on one and no method provides it.
  Either a row is added or that process is not covered.
- **Multi-party decisions** — several deciders with weights.
- **Reversible / time-boxed decisions** — a revisit date.
- **Narrowing `graph_overview`.** The evidence says a tool whose discriminator selects *distinct
  questions* should split, and 4 of its 12 sections (`structure_check`, `health`, `status`,
  `stale`) have different consumers, return shapes and parameters from the other 8. **Held
  deliberately:** the split point is inference from a proxy, not measurement — no clean A/B of
  "N narrow tools" vs "1 tool with an N-way enum" exists — and a sectioned tool is
  forward-compatible. The tiebreaker is a local eval with an agent in the loop.
- **`check_confidence` may absorb too much.** `recall_gaps`, `calibration_passed` and
  `retrieval_legs` are different questions from "how confident is this" — different consumers
  and return shapes. The row now states it returns the confidence view only; whether gaps
  deserve their own method is the same held question as `graph_overview`, and it gets the same
  treatment rather than being folded silently.
- **Per-source deletion.** You can register a source, index sources and score their trust, but
  nothing removes one. For a builder whose upstream revokes a feed, or an erasure request
  scoped to one source, there is no operation. `delete_knowledge` removes nodes and links, not
  sources.
- **The journal capability** — `checkpoint`, `diary_write`, `diary_read`. They arrived in the
  **initial codebase commit** (`a02ab48c7`) with no design record, and their `wing` / `room`
  parameters appear **nowhere in `docs/ONTOLOGY.md`**. They are **live in the MCP server**
  today. **Post-beta** and **unlisted**, and **settled to retire**: per the owner's ruling on
  **#4667** (2026-10-09), each name retires in the same release that lands its replacement —
  `diary_write` into `create_entity`, `checkpoint` into `capture_knowledge`, and `diary_read`
  into `list_knowledge` — so no retirement signpost ever names a replacement that does not exist
  yet. Until then they stay **callable and unlisted**. Reconciling `tools/bridge_table.py` against
  the approved menu above was done under **#4282**: it now maps all three to their absorptions,
  not to `REMOVED`, so the migration reads a table that agrees with this one.

## Discarded — and why

### Removed

| Name (or group) | # | Rationale |
|---|---|---|
| `create_or_update_point`, `index_sessions` | 2 | Body is a single delegation to another **public** method. No added contract. |
| `backfill_v25`, `backfill_sources`, `backfill_about_entities`, `reconcile_sessions` | 4 | One-shot migrations. Run once, then dead code carrying a public promise. |
| `create_subject`, `create_object`, `create_event`, `create_document`, `create_point` | 5 | Collapsed into `create_entity(type=)`. The ontology models all of them as entities. |
| `delete_point`, `delete_point_wrapped` | 2 | → `delete_knowledge`. |
| `update_point`, `update_entity` | 2 | → `update_knowledge`. |
| `supersede`, `supersede_point` | 2 | → `supersede_knowledge`. They also **disagree** — `supersede_point` carries a `valid_from` the other silently drops. |
| `retract_point`, `invalidate_point` | 2 | → fields on `update_knowledge`. **Zep's shape:** retraction is `invalid_at`/`expired_at` on the existing update, not a separate verb. |
| `withdraw_knowledge` | 1 | **Never existed** — removed from the plan. Retraction is a field on `update_knowledge`. |
| `promote_point`, `set_point_baseline`, `list_drafts`, `quarantine_batch` | 4 | Lifecycle and confidence **state** — a **field on `update_knowledge`** (promote, baseline, quarantine), selected by a **filter on `list_knowledge(kind=…, status=…)`** (drafts). No separate verb. `promote_point` also promotes its incident operators and carries the approval gate, so it is not `update_point(status='live')`. |
| `create_operator`, `create_direct_edge`, `create_derivation`, `link_source_to_entity` | 4 | → `link_entities`, which dispatches on the relation. |
| `mitigate_operator`, `operator_action`, `annotate_operator` | 3 | → `adjust_relationship` for strength, `update_knowledge` for annotation. `operator_action(**kwargs)` **accepted and silently ignored** `credibility` — a bug that #4282 rendered moot by DELETING the method (with `mitigate_operator`/`annotate_operator` surviving as the writes, neither of which takes `credibility` through a `**kwargs` funnel). |
| `file_human_approval` | 1 | → `record_decision`. |
| `ingest_corpus`, `index_file`, `session_index_health` | 3 | → `index_sources_from_directory`. |
| `mine_corpus` | 1 | → `mine_knowledge_from_directory`. It is the **batch form of `mine_knowledge_from_session`**, not a kind of indexing. |
| narrow readers (`get_session`, `get_events`, `get_owned_entities`, `get_provenance_chain`, …) | ~8 | → `get_entity`, except where a genuinely different shape is returned. |
| `audit`, `validate_domain`, `summarize_structure`, `dream_health_check`, `dream_health_state` | ~5 | → `graph_overview` where they are orientation. The diagnostics are the held question above. |
| `recall_gaps`, `recall_subgraph`, `recall_state`, `recall_legs`, `calibrate_summary`, `calibration_passed` | ~6 | → `check_confidence` for the confidence view; **`recall_subgraph` is dropped, not folded** — `explore_connections` answers that question. The gaps question is flagged in "Named but not solved". |
| `provenance`, `belief_timeline`, `session_context`, `volunteer_context` | 4 | → `check_confidence` where they are confidence context; `poll_events` where they are a timeline. |
| `query`, `paginated_query`, `query_points_by_tag` | 3 | → `list_knowledge`. |
| `batch_create_points` | 1 | → `write_knowledge_batch`. |
| `traverse`, `expand_relationships`, `get_org_structure` | 3 | → `explore_connections`. |
| `search_sessions`, `suggest_entry_points`, `topic_summarize`, `issue_insight`, `annotate_ask_hits` | 5 | → `search_knowledge`. |
| `review_connections`, `get_cross_lens_candidates`, `list_dedup_candidates` | 3 | → `review_link_candidates`. |
| `list_batch`, `list_batches` | 2 | → `list_knowledge(kind='batch')`. The batch contents come back inline in the bounded, paged page. |
| `assess_source`, `set_source_tier`, `get_source_reliability` | 3 | → `manage_source_trust` for the setter; reads via `list_sources`. |
| `complete_source` | 1 | **Cut.** Its entire body populates `contentHash`, `version`, `externalId` — fields `register_source` already writes — and it has **zero callers in the repo**. |
| `ulid` | 1 | A ULID generator. Not a memory operation. |
| `graph_key_ids`, `graph_active_key_count` | 2 | Console diagnostics. Both fold into `list_keys`. |
| ~~`graph_set_recording`~~ (SDK method) | 1 | **Discarded as an SDK method, KEPT as an MCP tool.** It is a per-field setter, the same shape as `set_memory_graph_name`/`set_memory_graph_backend`, which were deleted so that fields go on create plus one partial update. The override therefore folds into **`update_memory_graph`** (row 30) — while the **MCP tool** `graph_set_recording` survives, because it is an agent's only in-MCP recovery from the capture 409. |
| `set_memory_graph_name`, `set_memory_graph_backend`, `count_memory_graphs` | 3 | See "Provisioning" above. |
| `invitation_*` (6) | 6 | The invite **UX** belongs to the console, where a human clicks it. |
| `signup_token_*` (3) | 3 | Operator-side agent self-signup — our provisioning, not product surface. |
| `org_update`, `org_delete`, `membership_get`, `membership_update_role`, `apikey_verify` | 5 | Console plumbing. `org_delete` is **settled**: an end-customer must never be able to delete the builder's account. **The builder's own account closure is a console operation** — not in the SDK. |
| `trash_graphs`, `migrate_orgs_to_registry`, `cleanup_expired_invitations`, `sweep_invite_ghost_memberships` | 4 | **Our maintenance.** Never product surface. |
| `index_sources` (bare) | 1 | Renamed → `index_sources_from_directory`, so the index/mine distinction is unmissable. |

### Renamed, relocated, or re-homed — or deleted as a duplicate alias

| Name | Disposition |
|---|---|
| `events_poll` | → row 11 `poll_events`. |
| `test_guard` | **Kept and relocated.** It guards the production-wipe incident, so the code must survive — but it is *test infrastructure* and moves out of the product SDK. |
| `restore_point_at` | → row 7 **`get_historical_knowledge`**. A **read**, not a write — it returns the version of a claim valid on a date and mutates nothing. |
| `file_decision` | → rows 20/21 **`write_question`** + **`record_decision`**. It was filing a *question* and calling it a decision. |
| `graph_delete`, `graph_restore`, `graph_list`, `graph_set_name` | → rows 30–33 `*_memory_graph*`. |
| narrow aliases absorbed by `graph_overview` — `taxonomy`, `list_pointkinds`, `list_tags`, `list_namespaces`, `list_graphs`, `status`, `stale`, `check_structure`, `list_topics` | **Deleted, not folded.** The approved list contains the container and not the aliases; shipping both is the merge failing at its own goal. |
| `list_sources` | **Not discarded.** Present at `tortoise/sdk.py` with an MCP tool and a CLI command (`tortoise/__main__.py`), and it is covered by `tests/test_enumeration_surfaces.py` and `tests/test_connector_sources.py`. It folds into **row 4 `list_knowledge(kind='source')`** — the *question* it asks stays first-class and gains the credibility tier; it no longer needs its own method. |
| `capture_session` / `commit_session` | → row 16 `ingest_knowledge`, one method. The backend is the target graph's configuration. |
| `mine_knowledge_from_session` | → row 16 `ingest_knowledge` (#15761: widened to ingest raw text/markdown documents alongside sessions and items). |
| `file_decision`'s `options`/`evidence`/`choice` | Preserved in `record_decision`'s inline shortcut form. |

## Contracts

Every method on this surface must state these. They are currently unstated for most rows.

- **Pagination.** Every list and search returns a cursor and a bounded page. The competitor norm
  is explicit: Zep's directory takes `page_size` 1–100 and returns `total_count`; Letta's
  archival-memory list takes `after`/`before`/`limit`; Supermemory and Mem0 paginate too.
- **Truncation.** Any response that hits a cap says so and returns a cursor — never a silently
  short list.
- **Errors.** A typed error, not a string. A caller must be able to distinguish "not found",
  "denied", "invalid", and "temporarily unavailable" without parsing prose.

**Pagination is a requirement, not an observation.** Every row in this list is a target: rows 3, 4,
8 and 11 have no `def` on `TortoiseSDK` today, so there is no signature to confirm anything in.
These four *must* state pagination when implemented. **Rows 31, 35 and 38 are lists that must state it too before implementation closes.** Truncation and typed errors are stated here as requirements and are not yet in any signature — that is Phase 2.4 of the plan.

## Not in beta

The **eval harness**. No vendor exposes its proprietary scenario suite; the public harnesses
that exist reproduce *academic* benchmarks and are a different artifact class. Worth revisiting
post-beta — the category has **no independently reproduced results at all**, and vendor numbers
diverge by 8–45 points, so a runnable, honest artifact is a genuine differentiator. It is cheap:
every harness in the field makes the customer supply their own model key.
