---
name: how-to-use-tortoise
description: Create points, operators, relevance modifiers, NANDs, supersede, delete, and annotate on the Tortoise graph. Use when asked to write to the Tortoise graph — creating points, operators, relevance modifiers, NAND edges, superseding points, deleting, or annotating.
domain: capability
type: Workflow
status: live
tags: [tortoise, graph, epistemology, knowledge-graph, operations, search, entity-type, pack, decision-comparison, discovery]
summary: "Safe Tortoise graph write operations — teaches edge semantics (IMPL, NAND, and coherence), the charge/magnitude modulation ladder, supersession cleanup, sourceKind taxonomy, SKOS domain kinds and topics, annotation rules, decision comparison workflow, structural discovery, and ingest workflows. Routed for hosted (MCP tools) and self-hosted (SDK) invocation."
created: 2026-07-14
updated: 2026-12-25
allowed-tools: read write edit bash grep find
---

> ⛔ **This skill MUST be read in full before any Tortoise graph write.** Skipping corrupts the graph.

# How to Use Tortoise

Safe graph write operations for the Tortoise probabilistic inference graph.

## Which Tortoise Are You On?

The graph-write operations in this skill are identical for every Tortoise deployment — only the **invocation** differs. Find your setup:

### Hosted (cloud)

Your agent reaches the graph through the Tortoise **MCP server** at `https://api.premiselabs.co/mcp/`, authenticated via **OAuth 2.1** (keyless sign-in in supported clients) or a Bearer API key (`TORTOISE_API_KEY`). If you installed the skills via the onboarding wizard, the MCP server is already wired. Configuring a project-scoped `.mcp.json` entry by hand with a key? Use `{"type": "http", "url": "https://api.premiselabs.co/mcp/", "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}` — that file is **committable**, so it carries the env reference, never the key. A project-scope server stays **⏸ Pending approval** until you approve it once — start `claude` in the project and allow the prompt, or run `/mcp`. Every operation below maps to a `tortoise_*` MCP tool. No local database, SDK, `.env`, or graph-scripts.

### Self-hosted

You run your own FalkorDB and connect with a local MCP server (same `tortoise_*` tool names) or the Python SDK (`sdk.*`). Local-only details — the Docker URI, `TORTOISE_DB_URI`/`.env`, graph-scripts, and the "never point local tooling at the hosted instance" rule — live in [Self-Hosted Setup](#self-hosted-setup-db-uri-reality) below.


## MCP v2 surface (#17543)

Layer 1 (always on, 8 tools): `tortoise_search`, `tortoise_get`, `tortoise_explore`,
`tortoise_ingest`, `tortoise_discover_tools`, `tortoise_read_tool`,
`tortoise_write_tool`, `tortoise_admin_tool`. Layer 2 atomic domain toolsets
(`author`, `decide`, `history`, `workspace`) are deferred (0 upfront tokens):
call `tortoise_discover_tools` first, then dispatch them through the matching
risk tier — `tortoise_read_tool` for read tools, `tortoise_write_tool` for
additive writes, and `tortoise_admin_tool` for destructive/admin tools (2-step
preview -> confirmation token on deletes). Older single-name MCP tools are
removed; a call to one returns an actionable error naming its replacement.

### Invocation map

The write operations appear once in this skill (by operation name). Invoke them per your setup:

| Operation | Hosted — MCP tool | Self-hosted — SDK |
|---|---|---|
| Create entity / point | `tortoise_write_tool(name="create_entity", arguments={"type": "point"\|"object"\|"subject"\|"event"\|"document"\|"diary", name=..., props={...})` (`document` creates a `:Source` with `sourceKind="document"`) | `sdk.create_entity(type, name, **props)` |
| Ingest a DOCUMENT or note (extract → Points) | `tortoise_ingest(text=..., title=..., source_url=..., source_kind=..., date=..., domain=...)` | `sdk.ingest_knowledge(text=..., title=..., source_url=..., source_kind=..., date=..., domain=...)` |
| Create operator (IMPL / NAND / coherence edge) | `tortoise_write_tool(name="link_entities")(relation="IMPL"\|"NAND"\|"coherence", from_id=..., target_ids=[...], operator=True, semantics=...)` | `sdk.link_entities("IMPL"\|"NAND", from_id, to_id, operator=True)` — ONE target per call (`to_id` is a single id; there is no `target_ids` on the SDK) and no `semantics` parameter: name `"supports"`/`"refutes"` as the relation and the meaning sets the storage (`"coherence"` operators are MCP-only today) |
| Record/edit a choice set (alternatives / collaborators / arena) | `tortoise_write_tool(name="manage_choices")(operation=..., source=..., word=..., members=[...])` | `sdk._choice_set_write(...)` (private — use the MCP tool) |
| Read choice sets | `tortoise_read_tool(name="graph_overview")(section="choices", read=...)` | `sdk.graph_overview(section="choices", read=...)` (`read` = `browse` (default), `competitors`, `participants`, or `decision`; `source`/`set_id`/`decision` address it) |
| Add relevance modifier on operator | `tortoise_write_tool(name="adjust_relevance")(id=..., reason=..., magnitude=..., charge="decrease"\|"increase", credibility=...)` | NOT exposed on the SDK — `sdk.adjust_relationship(operator_id, bias=, precision=, consistency=, directness=)` moves the four graded dimensions, which is the **Rate** row below, not a relevance modifier |
| Rate / annotate operator (SUPPORT) | `tortoise_write_tool(name="adjust_relevance")(id=..., bias=..., precision=..., consistency=..., directness=...)` | `sdk.adjust_relationship(id, bias=..., precision=..., consistency=..., directness=...)` |
| Supersede node | `tortoise_write_tool(name="supersede_entity")(old_id=..., new_id=...)` | `sdk.supersede_knowledge(old_id, new_id)` |
| Invalidate / retract claim | `tortoise_write_tool(name="supersede_entity")(old_id=..., new_id=..., transfer_edges=False)` or `tortoise_write_tool(name="update_entity")(id=..., invalid_at=...)` | `sdk.supersede_knowledge(old_id, new_id, transfer_edges=False)` |
| Delete node (2-step — MCP only) | `tortoise_admin_tool(name="delete_entity")(id=..., dry_run=True)` then `tortoise_admin_tool(name="delete_entity")(id=..., confirmation=<token>)` | `sdk.delete_knowledge(id)` — ONE call, HARD removal, no preview: the two-step preview→token protocol exists only on the MCP door |
| Update node | `tortoise_write_tool(name="update_entity")(id=..., props=...)` | `sdk.update_knowledge(id, props=...)` |
| Check / compute confidence | `tortoise_get(id_or_url=..., include_evidence=True)` / `tortoise_admin_tool(...)` | `sdk.check_confidence(...)` |
| Rank decision options (read-only) | `tortoise_read_tool(name="rank_options")(decision=<decision_event_id>)` | no PUBLIC SDK door — the MCP tool works self-hosted; `sdk._rank_options(decision_id)` exists but is INTERNAL, with no compatibility promise |
| Check structure / overview | `tortoise_read_tool(name="graph_overview")(section="structure_check"\|"status"\|"taxonomy"\|"pointkinds"\|"sources")` | `sdk.graph_overview(section=...)` |

### When the client blocks the call

Some clients refuse a write before it reaches Tortoise. ChatGPT currently blocks deletions: the user allows the call in its consent dialog and the client's own safety check still refuses it. Do not retry it and do not look for a way around it — name the point you could not delete and hand that step back to the user, who can run it from a harness with Tortoise credentials (Claude Code, Cursor, Pi, or Codex) or, for a whole graph, from the dashboard at `app.premiselabs.co`. No other operation in the map above is known to be blocked.

## Hard Gate

**Any graph write** (`tortoise_write_tool(name="create_entity")`, `tortoise_write_tool(name="link_entities")`, `tortoise_write_tool(name="manage_choices")`, `the deferred toolset (via tortoise_discover_tools)`, `tortoise_write_tool(name="adjust_relevance")`, `tortoise_write_tool(name="supersede_entity")`, `tortoise_admin_tool(name="delete_entity")`, `tortoise_write_tool(name="update_entity")`) **MUST** go through this skill. Bypassing it risks:

- EP weights nuked by batch-connected relevance modifiers
- Orphaned NAND edges with no cleanup
- Superseded operators with active edges still propagating
- Label-based content instead of structural claims
- Criteria with no provenance — untethered from the customer needs they serve

## Edge Types

| Type | Semantics | Use When |
|------|-----------|----------|
| **IMPL** | A implies/supports B | Evidence supports a claim or option |
| **NAND** | A contradicts B | Evidence conflicts with a claim or option |
| **coherence** | A is a necessary condition, prerequisite, or part of B | Structural/prerequisite dependency (for example `dependsOn` or `hasPart`) where losing A undermines B |

## Relevance Modifiers & Operator Rating (SUPPORT)

Two independent axes control how much an epistemic connection counts in EP:

1. **Relevance modifier** (`tortoise_write_tool(name="adjust_relevance")(id=<op_id>, reason=<reason>, magnitude=..., charge="decrease"|"increase", credibility=...)`): how much the connection **bears on the matter**, backed by a reason Point. Formula `w_eff = w * m` (neutral `1.0`), scaling smoothly with the reason Point's own EP confidence across `[0, 1]` (`0.0` disproven → neutral `1.0`, `0.5` unargued → half log-effect, `1.0` proven → full declared effect); equal opposing modifiers cancel cleanly to `1.0`:
   - `charge="decrease"` (lowers relevance; never refutes): `slight` ×0.80 · `moderate` ×0.625 · `strong` ×0.50 · `decisive` ×0.10
   - `charge="increase"` (raises relevance): `slight` ×1.25 · `moderate` ×1.60 · `strong` ×2.00 (`decisive` is refused on `increase` because relevance has no ceiling above "fully bearing")
   - Pass `magnitude=` and `charge=` (never a raw numeric strength).
2. **Operator rating / SUPPORT** (`tortoise_write_tool(name="adjust_relevance")(id=<op_id>, bias=..., precision=..., consistency=..., directness=...)`): how **sound** the connection itself is, with no separate reason Point required. All four arguments are required (`bias` is inverted — a one-sided source counts for less). Unset is neutral `1.0`; worst rating is `0.5` and best is `2.0` (multiplies base weight, clamped to `[0.1, 10.0]`, applied before relevance modifiers so the two axes never squeeze each other off the ceiling). Never use a rating to disagree with a connection — that is `NAND`'s job.

## The Critical Semantic: Truth vs Weight

When a claim faces challenge, you have two tools. They address different things:

| | NAND | Relevance modifier (`adjust_relationship`) |
|---|------|-------------|
| **What it says** | "This claim is FALSE" | "This claim is TRUE but bears LESS (or MORE) on the target" |
| **Dimension** | Correctness | Relevance |
| **Effect on EP** | Contradiction propagates through graph | Adjusts operator weight: `w_eff = w * m`, scaled by the reason's EP confidence across `[0, 1]` |
| **Applies to** | The argument Point directly | The operator (`IMPL`/`NAND`/`coherence` connection) between argument and what it targets |

**The golden rule:** Relevance lives on the OPERATOR, truth lives on the POINT.

> **Credibility on `statement` Points:** A `statement` Point receives NO
> automatic system default baseline — pass `credibility="high|medium|low"`
> (ladder `gold`/`high`/`medium`/`low`/`unverified`) when writing authored
> claims, and link a `:Source` (`extractedFrom`) whenever you have evidence
> behind it so EP can evaluate it on the first try.

- An option is an entity; a criterion is a `statement` claim — **never NAND an option or criterion for being a bad fit.** A bad fit is a relevance problem, not a truth problem.
- If a FINDING is factually untrue → NAND the finding Point directly (truth attack).
- If a finding is TRUE but bears LESS or MORE on the option/criterion → add a relevance modifier on the OPERATOR with `tortoise_write_tool(name="adjust_relevance")(id=<op_id>, reason=..., magnitude=..., charge="decrease"|"increase")`, or NAND the operator if irrelevant.
- If an OPTION doesn't satisfy a CRITERION well → attach a signed relevance modifier (`tortoise_write_tool(name="adjust_relevance")(id=<op_id>, reason=..., charge="decrease", magnitude=...)`) on the IMPL OPERATOR between them; use `NAND` on the operator only when the relationship is genuinely irrelevant or directly counter-indicated — never NAND the option or criterion themselves.

### Worked Example: Option ↔ Criterion

**Setup:** "Option:AGPLv3-dual-license" should score well on "Criterion:adoption" (OSI-approved status). Finding says "AGPLv3 is OSI-approved."

| Scenario | What you do | Why |
|----------|-------------|-----|
| "Finding:agpl-osi" says AGPLv3 is OSI-approved (TRUE) | Create IMPL from finding → option entity | Truth + relevance both correct |
| "Finding:agpl-enterprise-risk" says enterprises ban AGPL (TRUE) | Create NAND from finding → option entity | True fact that COUNTERS the option — NAND operator from finding to option |
| "Finding:bsl-osi-gap" says BSL is OSI-approved (FALSE — it's not) | NAND the finding Point directly | The finding is factually wrong — truth attack on the Point |
| Option doesn't fit Criterion:stack-compat well (Apache 2.0 compat question) | Modulate the operator between criterion and option (`charge="decrease"`, `magnitude="moderate"`); use `NAND` on the operator only if directly counter-indicated or irrelevant | Both are true; the RELATIONSHIP is weaker — signed relevance adjustment on the operator, not direct opposition |

### Quick Decision Tree

```text
Challenge received:
├─ Claim is FACTUALLY WRONG? → NAND the Point directly (truth attack)
├─ Claim is TRUE but OVERSTATED / WEAK FIT? → tortoise_write_tool(name="adjust_relevance")(id=<op>, reason=..., magnitude=..., charge="decrease")
├─ Claim is TRUE and BEARS STRONGLY? → tortoise_write_tool(name="adjust_relevance")(id=<op>, reason=..., magnitude=..., charge="increase") or rate via bias/precision/consistency/directness
├─ Claim is TRUE but IRRELEVANT to what it's connected to? → NAND the operator (relevance attack)
└─ Option is a WEAK FIT for a criterion? → tortoise_write_tool(name="adjust_relevance")(id=<op>, reason=..., charge="decrease", magnitude="moderate") on the operator (reserve NAND on the operator for genuinely irrelevant or counter-indicated links); never NAND the option or criterion
```

**Original example (argument↔option):** "A1: Provider cannot read content" supports Option A via IMPL.

- **NAND:** "Metadata reveals topics, so the provider CAN infer some content." → This says A1 is categorically wrong. NAND the A1 point.
- **Modulate (`charge="decrease"`, `magnitude="slight"`):** "Metadata is lossy, like email subjects — visible but not the full content." → This says A1 is true, but the privacy claim bears less strongly than it sounds. Modulate the IMPL operator.

**Rule of thumb:** If you're saying the argument is wrong → NAND. If you're saying it bears less or more strongly → `tortoise_write_tool(name="adjust_relevance")` on the operator.

## SourceKind Taxonomy & Session Provenance

`sourceKind` describes **what kind of source** an artifact is: `document`, `conversation`, `agentSession`, `github_issue`, `github_pr`, `slack_message`, `linear_card`, `linear_cycle`, `meeting_transcript`, `meeting_minutes`, or `meeting_summary`. Pass a credibility tier separately via `tier=` on `tortoise_write_tool(name="register_source")(url=..., sourceKind=..., tier=...)` — never put `T0`–`T4` in `sourceKind`:

| Tier | Label | Description |
|------|-------|-------------|
| T0 | Direct Observation | First-hand empirical evidence / meta-analysis |
| T1 | Primary Source | Peer-reviewed / original document, raw data |
| T2 | Secondary Source | Expert analysis, interpretation of primary sources |
| T3 | Tertiary Source | Anecdotal / synthesis, summaries |
| T4 | Speculative | Hypothetical, unverified claims |

**Session provenance:** When filing a claim from an agent conversation with no external document URL, register the session as a `:Source` (`url="session:<session_id>"`, `sourceKind="agentSession"`) via `tortoise_write_tool(name="register_source")`, then pass the ref as a **props field in the create call**: `tortoise_write_tool(name="create_entity", arguments={"type": "point", name=<claim>, props={"extractedFrom": "session:<session_id>"})`. `extractedFrom` is a props field, **not a link relation** — it creates the `:Source` and the `extractedFrom` edge in the same write. ⛔ **You do not do this by hand for a whole document:** `the deferred toolset (via tortoise_discover_tools)(text=..., source_url=..., source_kind=...)` registers the `:Source` and stamps `extractedFrom` on every Point it extracts (see [Ingest Workflow](#ingest-workflow-the-bundle-surface) → "One document at a time"). The props-field route below is for a SINGLE claim whose source you are naming yourself. ⛔ `tortoise_write_tool(name="link_entities")(relation="extractedFrom", ...)` is REFUSED (`Unknown predicate: extractedFrom`: that door mints the closed declared set of structural edge predicates — the `about*` family, `references`, `wasDerivedFrom`, `consideredIn`/`selectedIn`, the org/part/role predicates (`ownedBy`, `managedBy`, `hasMember`, `holdsRole`, `memberOf`, `reportsTo`, `hasPart`, `participatesIn`), `dependsOn`, `related`, `realises`, `serves`, `access`, and `performs`/`produces`/`uses`/`authoredBy` — and `extractedFrom` is not one of them). Materialization is per node kind, and the distinction matters: `extractedFrom` wires a **Point** and a **document** (`document` materializes as `:Source`), so the `:Source` and the edge are created. There is no top-level `source=` argument (the signature is `(type, name, props, goalState)`), but `source` is accepted inside `props`: `props={"source": {"url": ...}}` is the inline route that wires a `document`/`object`/`subject`/`event` through `references` (`(Source)-[:references]->(Object)`). On an `object`/`subject`/`event` a declared `extractedFrom` is stored as a plain, non-traversable property and the reply carries an `extracted_from_inert` advisory whose remedy names that inline `source`. To attach provenance to an existing **entity** after the fact, use `tortoise_write_tool(name="link_entities")(relation="references", from_id=<source_url>, to_id=<entity_id>, entity_label="Source"\|"Object"\|"Event"\|"Subject")` — note `from_id` is the source side.

## Decision Provenance: Tracing Criteria to Customer Needs

A decision's criteria shouldn't float. They should trace back to who needs them and why. The chain flows from customer-facing needs down to architecture choices:

```text
[domain entities from expansion packs] → Criterion (statement Point) → Argument (statement Point) → Option (entity)
```

Each link is an IMPL connection. Check installed pack namespaces (`tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})`) and active topic concepts (`tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})`), file criteria and findings as `statement` Points, and wire the chain accordingly.

The chain is auditable in both directions:

- **Downward:** "which customer need does this criterion serve?" → traverse IMPL up
- **Upward:** "which decisions does this requirement drive?" → traverse IMPL down

An agent auditing an ADR can walk the full chain: understand not just what was decided, but why the criteria exist, who they serve, and whether the decision holds up if those customer needs change.

## Supersession

When superseding a node — ⛔ **the arm is LABEL-DRIVEN, and only a Point moves edges**:

1. Create the replacement node via `tortoise_write_tool(name="create_entity")(...)`
2. Call `tortoise_write_tool(name="supersede_entity")(old_id, new_id)` (self-hosted: `sdk.supersede_knowledge(old_id, new_id)`). A **Point** gets the full supersede: `status='superseded'`, `supersededBy`, and **every edge moved** from old to new. An **Object**/**Subject** gets the FAMILY supersede: `status='superseded'`, `supersededBy` (the successor's NAME), `supersededAt` — and **NO edge transfer**, deliberately (`transfer_edges` is POINT-ONLY and is REFUSED on an Object/Subject rather than silently dropped).
3. Verify per the arm you took: for a Point, the edges moved; for an Object/Subject there is **nothing to verify** — re-point its edges yourself, or the live `IMPL`/`NAND` edges into it survive as orphaned belief (the audit report calls that **lost belief**).

## Annotation Rules

- Annotations describe WHY an edge exists (rationale, not label)
- Use sentence-case, be specific
- Never annotate with just a label (e.g., "evidence" — say what evidence)

## Common Mistakes

| Mistake | Consequence | Correct |
|---------|-------------|---------|
| Batch-connecting modulations | EP weights cascade-nuked | Connect modulations one at a time, verify each |
| NAND without checking existing IMPL | Orphaned contradiction | Check for existing IMPL edges before adding NAND |
| Superseding without edge cleanup | Stale edges from old point still propagate | Always call `tortoise_write_tool(name="supersede_entity")`, never manually move edges |
| Label-based annotation | Unreadable graph | Write rationale sentences, not keywords |

## Pre-Write Checklist

- [ ] Have I read the target node's current edges?
- [ ] Am I using the correct edge type (`IMPL` vs `NAND`)?
- [ ] If modulating relevance: am I passing `magnitude` + `charge="decrease"|"increase"` (never raw numeric strength)?
- [ ] If NAND: am I attacking truth (NAND the Point) or relevance (NAND/modulate the Operator)?
- [ ] Am I about to NAND an option or criterion for bad fit? STOP — attack or modulate the operator instead.
- [ ] If superseding: will I call `tortoise_write_tool(name="supersede_entity")` (not manually move edges)?
- [ ] Are my annotations sentence-case rationales, not labels?

---
> After writing, verify with `tortoise_read_tool(name="graph_overview", arguments={"section": "structure_check"})` to ensure graph integrity.

# Decision Comparison Workflow

The most common high-value agent operation: comparing candidate options against criteria and evidence, then ranking them read-only with EP scenario propagation (`tortoise_read_tool(name="rank_options")`). See the `tortoise-decide` skill for the full 8-step decision protocol.

## Pattern

```text
1. Create a decision Event: tortoise_write_tool(name="create_entity")(type="event", name=..., props={"eventKind": "decision"})
2. Create/reference options as ordinary entities (draft Objects if not yet real; existing entities as-is)
   and wire an individual `consideredIn` edge for EVERY ranked candidate:
   `tortoise_write_tool(name="link_entities")(relation="consideredIn", from_id=<option_id>, to_id=<decision_id>)`
   (`tortoise_read_tool(name="rank_options")` reads `consideredIn`). Use `tortoise_write_tool(name="manage_choices")(word="mutuallyExclusive", ...)`
   in addition when modeling pick-one / competitor exclusivity — never in place of `consideredIn`.
3. File criteria and findings as statement Points (with credibility and Source provenance)
4. Wire criteria/findings → options via IMPL (supports) or NAND (opposes) using tortoise_write_tool(name="link_entities")(..., operator=True)
5. Modulate/rate operators with tortoise_write_tool(name="adjust_relevance") where fit or quality varies
6. Rank read-only with tortoise_read_tool(name="rank_options")(decision=<decision_id>) — ranks both draft and live options
   without mutating committed graph beliefs
7. Close by recording selectedIn via tortoise_write_tool(name="link_entities")(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>) and endedAt on the decision Event (use tortoise_write_tool(name="manage_choices") for mutually exclusive option sets, not selection)
```

⛔ **Never write `pointKind: "option"`, `"criterion"`, or `"evidence"`.** Those are roles, not kinds. Options are entities; criteria and findings are `statement` Points; the decision is an `Event` with `eventKind: "decision"`.

**Key insight:** `tortoise_read_tool(name="rank_options")` runs a read-only what-if scenario over the decision's committed neighbourhood plus its draft options. More `IMPL` → higher scenario confidence. More `NAND` → lower confidence. Modulated operators → scaled relevance (`w_eff = w * m`).

## Link-Before-Create Rule

Before creating a new claim Point, search whether it already exists:

- Use `the deferred toolset (via tortoise_discover_tools)(query=<claim>)` (self-hosted SDK: `sdk.search_knowledge(...)`)
- `tortoise_write_tool(name="create_entity", arguments={"type": "point", ...)` deduplicates by content automatically
- This prevents duplicate claims that fragment EP propagation

## Worked Examples (self-hosted)

These scripts run against a local FalkorDB via the SDK — the self-hosted path. Hosted tenants run the identical Event + entity + `tortoise_read_tool(name="rank_options")` pattern with the live MCP tools.

### `graph-scripts/decide.py`

Generic decision comparison tool — accepts options/criteria/findings as structured input (`--input file.json|yaml` or `--options/--criteria/--findings/--edges/--truth-edges/--relevance-edges/--decision`) and automates the create→wire→rank pipeline against a local FalkorDB.

## Decision Comparison Checklist

- [ ] Decision created as an `Event` (`eventKind: "decision"`)
- [ ] Options are ordinary entities (`draft` if new candidates, existing id if real) linked via an individual `consideredIn` edge for every ranked candidate (with `tortoise_write_tool(name="manage_choices")` used only in addition for exclusivity) — never `pointKind: "option"`
- [ ] Criteria and findings created as `statement` Points with `credibility` and `:Source` provenance — never `pointKind: "criterion"` or `"evidence"`
- [ ] Each edge wired: finding/criterion → option via `IMPL` or `NAND` (`tortoise_write_tool(name="link_entities")(..., operator=True)`), never targeting the decision Event
- [ ] Ranked read-only via `tortoise_read_tool(name="rank_options")(decision=<decision_id>)`
- [ ] Structure verified with `tortoise_read_tool(name="graph_overview", arguments={"section": "structure_check"})`
- [ ] ✅ CORRECT: modulate the operator (`charge="decrease"` / `"increase"`) when an option weakly or strongly fits a criterion; reserve `NAND` on the operator for genuinely irrelevant or directly opposing relationships
- [ ] ❌ WRONG: NAND on option/criterion themselves for bad fit, or `NAND` as the default for weak relevance

---

# Searching the Graph

Tortoise supports two search modes for different use cases.

## One search door — six modes

`the deferred toolset (via tortoise_discover_tools)` (self-hosted: `sdk.search_knowledge(...)`) is the ONE search door.
`mode=` selects the question, and each mode answers with the rows its own read returned:

| mode | What it answers | Notes |
|------|-----------------|-------|
| `hybrid` (default) | meaning-ranked retrieval: RRF fusion of the full-text, vector and structural legs, EP-annotated | omit `query` and set `kind` to ENUMERATE that kind; takes `scope`, `entity_type`, `min_confidence`, `order_by`, `threshold`, `relationship_filter`, `traversal_path` |
| `full_text` | exact `pointKind` matching, **no ranking**, paged over a total order → `{results,total,hasMore}` | an ENUMERATION, not a search: `query=` is REFUSED here; over MCP it accepts only its declared schema parameters (`kind`, `limit`, `offset`, `include_retracted`) — `entity_type` is `hybrid`-only and a non-default value is REFUSED here — arbitrary property-keyword filters such as `status="live"` are SDK-only and rejected by MCP's `additionalProperties: false` schema |
| `tag` | the Points reachable through one `tag=` | sliced from a full scan, so a walked page is APPROXIMATE; `include_retracted=True` to see ended rows |
| `sessions` | indexed agent sessions | needs `query=`; narrows by `agent`, `topics`, `after`, `before` |
| `entry_points` | entity resolution: a natural-language `query` → matching entities | needs `query=` |
| `issue_insight` | "there is more in the graph" for a would-be issue | takes `title`/`body`/`repo`; call it BEFORE filing |

**Key rule:** no mode filters by confidence **by default** — `min_confidence` is `0.0`, so an enumeration
(`hybrid` with `kind=` and no `query`) returns the low-confidence points too, and that is what a reviewer needs to
see. Narrowing is always YOUR call: `min_confidence=0.5`, or `order_by="confidence"`, on the `hybrid` read.

`scope` names the population: `current` (the live graph — the advertised default; naming it explicitly stops a
history-shaped question from being routed), `history` (the ended records, enumerated — takes no `query`), `all`
(both). Omit `scope` for the default read, which still routes a history-shaped question in `mode="hybrid"`.
`include_retracted=True` is the deprecated spelling of `scope="all"` in `mode="hybrid"`, and the only ended-rows
switch on the enumeration arms (`full_text`/`tag`), which refuse `scope="history"` and `scope="all"`.

⛔ **An argument the selected arm cannot apply is REFUSED, never dropped.** The error tells you which
mode applies it, so read the error instead of retrying the same call: `query=`, `scope=`, and the ranking/filter knobs
belong to `hybrid`; `agent`/`topics`/`after`/`before` to `sessions`; `title`/`body`/`repo` to `issue_insight`.
The read's other knobs (`ended_scope`, `include_terminal`, `fusion_*`, `time_aware`, and arbitrary property-keyword
filters on `full_text`) are SDK-only and are not declared on MCP.

## State questions — which wordings reach the ended population

An ENDING question ("what ended", "is the onboarding flow retired?", "which claims were withdrawn") is answered
from the ENDED records only when the ending word is the question's own **predicate**, and only in `mode='hybrid'`.
Every other phrasing answers the ordinary relevance read — and **an empty reply there is NOT evidence that nothing
has ended**.

The full rule — the wordings that route, the four that look like they should and do not, the nine fixed
determiners, the retrieval knobs that suppress the route, and the `{routed, population, cue}` report contract —
is published in the Tortoise repo alongside the detector it describes:

**→ [`docs/ax/state-question-routing.md`](https://github.com/daniel-ospina/tortoise/blob/main/docs/ax/state-question-routing.md)**

Read it before relying on a state question. In `mode="hybrid"`, passing `scope="current"` explicitly stops a
history-shaped question from being routed (`include_retracted=True` is the deprecated spelling of `scope="all"`,
which searches both populations rather than restricting to ended records).

## EP Breakdown Fields

Every search result includes an `ep` object with:

| Field | Meaning | Range |
|-------|---------|-------|
| `confidence_mean` | EP Beta posterior mean — how confident the graph is | 0.0–1.0 |
| `evidence.impl_count` | Number of IMPL (supporting) edges | 0+ |
| `evidence.nand_count` | Number of NAND (contradicting) edges | 0+ |
| `evidence.total` | Total edge count (impl + nand) | 0+ |
| `contention` | Ratio of NAND to total — how disputed the claim is | 0.0–1.0 |

**Interpreting confidence:**

- 0.50 mean + low total evidence (total < 5) = **uncertainty** — not enough data yet
- 0.50 mean + high total evidence (total > 10) + high contention (> 0.3) = **disagreement** — strong opposing views
- 0.85 mean + high total evidence = **settled** — strong supporting evidence

## Ordering and Filtering

- `order_by="relevance"` (default): Results ranked by RRF fusion score — best semantic + keyword match
- `order_by="confidence"`: Results sorted by EP confidence_mean descending — highest-confidence claims first
- `min_confidence=0.5`: Only return Points with confidence_mean ≥ 0.5 (default: 0.0 = no filter)

**When to filter by confidence:** Use when you need settled claims for decision-making. Do NOT use when reviewing the graph for weak spots — you need to see low-confidence points to identify what needs verification.

## Entity Types

`the deferred toolset (via tortoise_discover_tools)(mode="hybrid")` supports cross-entity search via `entity_type`:

| entity_type | Searches | ID Field | Kind Field | FTS Index |
|------------|----------|----------|------------|-----------|
| `point` (default) | Point nodes | `id` | `pointKind` | `Point` |
| `event` | Event nodes | `eventId` | `eventKind` | `Event` |
| `subject` | Subject nodes | `id` | `subjectKind` | `Subject` |

Non-Point entities skip EP annotation (no confidence breakdown in results).

## Pack-Aware Search & SKOS Taxonomy

Domain kinds, document genres, and topic tags live as W3C SKOS `ConceptScheme` and `Concept` hierarchies registered by active expansion packs. When you filter by a kind (or topic tag), Tortoise automatically expands it across:

- **`broader` / `narrower`:** Narrower concepts registered under a parent concept (e.g., `dev:issue` and `pm:issue` under `WorkItem`)
- **`exactMatch`:** Bidirectional cross-pack equivalences (e.g., `dev:issue` ↔ `pm:issue`)

This means `the deferred toolset (via tortoise_discover_tools)(query="auth bug", kind="WorkItem")` matches both dev and PM work items automatically. Likewise, `the deferred toolset (via tortoise_discover_tools)(mode="tag", tag="<topic>")` expands narrower topics under the same SKOS hierarchy, and `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` lists all active SKOS Topic Concepts in the graph.

Inspect installed pack namespaces and kind counts with `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` (self-hosted SDK: `sdk.graph_overview(section="namespaces")`), active node-label totals with `tortoise_read_tool(name="graph_overview", arguments={"section": "taxonomy"})`, or installed packs via `GET /v1/packs`.

## Degradation Behavior

Hybrid search degrades gracefully when indexes are unavailable:

| Strategy | When Available | Degradation |
|----------|---------------|-------------|
| **FTS** | FalkorDB fulltext index exists | Skipped silently if index missing |
| **Vector** | Embedding model + vector index | Falls back to brute-force Euclidean distance; skips if no embeddings |
| **Structural** | Always available | N/A — uses native property filters |
| **TF-IDF** | Last resort (in-memory) | Only triggered if all FalkorDB strategies fail |

A 500ms timeout caps all strategies. If all FalkorDB strategies fail, the system falls back to in-memory TF-IDF for Point queries. For Event/Subject queries without FTS indexes, only structural (kind) filtering is available.

## Creating Relationships with Semantic Labels

A relationship has **three layers** (ONTOLOGY §8): the **mechanism** (`IMPL`, `NAND`, or `coherence`) and the
**direction** it records (`->`, `<-`, `<->`, or `-`); the **semantics** (the meaning vocabulary); and the **predicate** — the
specific verb, which is the `label` parameter. **Declare the meaning and the write path resolves the
direction automatically:**

| semantics (Layer 2) | mechanism | resolves to | When to Use |
|--------------|-----------|-------------------|-------------|
| **addresses** | IMPL | `->` (A→B) | "Feature addresses Need", "Task implements Feature" |
| **supports** | IMPL | `->` (A→B) | Evidence bears on a claim |
| **refutes** | NAND | `->` (A→B) | The directed attack — attacker's truth penalizes the target, no back-pressure |
| **produces** | IMPL | `<-` (B→A) | Declared edge product → producer (`asset → program`); confidence flows producer → product (`program → asset`) |
| **mutuallySupportive** | IMPL | `<->` (A↔B) | Each reinforces the other |
| **mutuallyExclusive** | NAND | `<->` (A↔B) | "A and B can't both be true" — "Feature competesWith Competitor" |
| **hasPart** / **dependsOn** | `coherence` | `<-` (B→A) | Composition or prerequisite — "Epic hasPart Issue", "Service dependsOn DB" |
| **related** / **transacts** | — | `-` (no transfer) | Neutral association: stored as `-` so the connection exists with zero confidence transfer (or use a plain operator-less `related` structural edge) |

**`semantics` is resolved by the write path, and the basis it used is recorded** on the operator as
`direction_basis` (`explicit` = the caller stated a non-default direction, `semantics` = the declared
meaning resolved it, `default` = neither). An explicit non-default `direction=` still outranks the
meaning; the signature default (`bidirectional`) does not. `label` is a **different input** — the
Layer-3 predicate (the domain verb: `fixes`, `deploysTo`, `bearsOn`) — and it does not affect the
direction. An unknown word **warns and the write proceeds** (warn-not-block, never refuses). (Hosted: `tortoise_write_tool(name="link_entities")(..., operator=True, semantics=...)`;
self-hosted: `sdk.link_entities`.)

**Strength:** Set via `tortoise_admin_tool(scope="baseline", point_id=operator_id, alpha=..., beta=...)`. ⛔ **stdio/operator surface only** — this tool is `http_policy=False`, so it is NOT in the hosted tenant HTTP tool list (`tools/list` never shows it); a hosted agent must reach an operator surface. And it is MCP-only: the SDK's `refresh_confidence(scope="changed"|"graph", claims=...)` RECOMPUTES and cannot set a prior. High alpha = strong support. High beta = strong contradiction.

```python
# The relation carries the meaning; IMPL is the mechanism for "supports".
# ONE target per call — `to_id` is a single id, and there is no `semantics`
# parameter on the SDK: name the meaning as the relation instead.
op = sdk.link_entities("supports", feature_id, need_id,
                       operator=True, label="implements")
```

### Choice sets (`tortoise_write_tool(name="manage_choices")`)

When several items stand in the same relationship to one source entity, record a set with `tortoise_write_tool(name="manage_choices")` — never a bare `hasMember` edge on `tortoise_write_tool(name="link_entities")` (which is refused because it carries no set record):

| `word` | charge | Use When |
|--------|--------|----------|
| `mutuallyExclusive` | `NAND` | Competitors/rivals or pick-one alternatives for a decision (synonyms `competesWith` / `options` normalize here) |
| `hasPart` | `coherence` | The source is made of these members |
| `hasMember` | `none` | Collaborators or arena participants (synonyms `participants` / `partner` normalize here) |

`chosen` is NOT a `word` — record what a decision settled with `tortoise_write_tool(name="link_entities")(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)`. Read sets back via `tortoise_read_tool(name="graph_overview")(section="choices", read=...)`. When comparing options in a decision, still wire an individual `consideredIn` edge for every ranked candidate; use `tortoise_write_tool(name="manage_choices")` only in addition to model exclusivity.

---

# Discovery

Points are organized by `pointKind` (structural type) and source provenance (`extractedFrom` edges). Use `tortoise_read_tool(name="graph_overview")` to discover what's in the graph before searching or filing decisions.

## Listing PointKinds

```python
sdk.graph_overview(section="pointkinds")
# or via MCP: tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})
```

Returns `[{"kind", "count", "pack"}, ...]` ordered by count DESC — what structural types actually EXIST in the graph. (⛔ The key is `kind`, not `pointKind`.)

## Listing Sources

```python
sdk.graph_overview(section="sources")
# or via MCP: tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})
```

Returns ONE ROW PER SOURCE — `[{"url", "sourceKind", "points"}]`, ordered by `points` DESC (NOT grouped by `sourceKind`) — where data came FROM.

## Namespaces, Labels & Topics

Inspect installed pack namespaces, node-label totals, and active SKOS Topic Concepts:

```python
# Installed pack namespaces and kind counts
sdk.graph_overview(section="namespaces")
# or via MCP: tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})

# Node-label totals ({Point, Event, Subject, Object, Source})
sdk.graph_overview(section="taxonomy")
# or via MCP: tortoise_read_tool(name="graph_overview", arguments={"section": "taxonomy"})

# Active SKOS Topic Concepts in the graph
sdk.graph_overview(section="tags")
# or via MCP: tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})
```

## Discovery Checklist

- [ ] Ran `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` / `section="namespaces"` before creating new entities — know what kinds and packs exist
- [ ] Ran `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` if the data has provenance — know where existing data came from
- [ ] Ran `tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})` before tagging claims with new topics
- [ ] For decision comparisons: ranked candidates read-only via `tortoise_read_tool(name="rank_options")(decision=<decision_id>)`

---

# Self-Hosted Setup: DB URI Reality

> **Hosted tenants: skip this section.** Your connection is configured once at MCP registration (Bearer API key) — none of these environment variables or URIs apply to the hosted service.

**The DB target is explicit, never accidental, and local stays local.** A self-hosted/local instance is intentionally local — local tooling (MCP server, SDK, graph-scripts) targets the local FalkorDB, never a remote cloud DB. The **hosted version** is a separate product: the hosted API resolves `FALKORDB_CLOUD_URI` → `TORTOISE_DB_URI` via its entrypoint and refuses to start without it; clients reach it over HTTP with API keys.

> **The committed repo-root `.mcp.json` defaults to the HOSTED endpoint and carries no DB URI.** Its `tortoise` entry is `{"type": "http", "url": "https://api.premiselabs.co/mcp/", "headers": {"Authorization": "Bearer ${TORTOISE_API_KEY}"}}` — the DB target is resolved **server-side** by the hosted API, and the entry has **no `env` block and no `TORTOISE_DB_URI` setting** (its `_comment` names the variable only to point at the self-hosted path below). The `TORTOISE_DB_URI` rules below describe the **self-hosted / stdio** path; to use them, point that entry's `url` back at your own daemon (`http://localhost:8000/mcp` — see `docs/quickstart-selfhosted.md`).

| Source | URI resolution | Behavior when unset |
|--------|----------------|---------------------|
| **MCP server (self-hosted / stdio)** | `TORTOISE_DB_URI` on the **daemon's own environment** — a **stdio** `.mcp.json` entry sets it in its `env` block, and the compose daemon resolves it from its own env; a repo-root `.env` fills only the keys that entry does **not** set (useful for SDK scripts / direct launches — an entry's own `env` always wins). Canonical local form `docker://:<generated-password>@127.0.0.1:6379/tortoise` (compose publishes `127.0.0.1:6379` and GENERATES the password on first boot; `.env.example` — read it with `docker compose exec falkordb cat /secrets/falkordb_password`) — code defaults still fall back to the legacy port `16379`, env-overridable | Fails loud on startup (exit 1) — never silently connects to an empty embedded graph (`TORTOISE_ALLOW_EMBEDDED=1` is the test-only escape hatch) |
| **SDK / graph-scripts** | `os.environ["TORTOISE_DB_URI"]` (or `FalkorProjection.from_uri`) | Embedded redislite (dev/test only) |
| **Hosted API** | `FALKORDB_CLOUD_URI` secret → `TORTOISE_DB_URI` via entrypoint | Refuses to start without it |

Supported URI schemes: `docker://` (local), `redis://` / `rediss://` (accepted so the hosted API can consume cloud connection strings).

> ❗ **Use `127.0.0.1`, never `localhost`, for local FalkorDB (`tortoise#6666`).** On macOS `localhost` resolves IPv6-first (`::1` before `127.0.0.1`). If a second FalkorDB listens on `::1`, `localhost` silently connects and writes to that decoy instead of the canonical instance. Always bind to `127.0.0.1`, and verify by reading back a known point — never by a bare connection check.

## Always Verify First

Before any graph write, confirm you are targeting the intended workspace and graph:

```python
# Via SDK — `status` is the right-database check; `pointkinds` lists the kinds
# actually in use. (Measured: `status` -> {connected, counts, total_entities};
# `pointkinds` -> [{"kind", "count", "pack"}]; `taxonomy` -> {label: count}.
# ⛔ The SDK container has NO graph-name section — the graph name comes from the
# MCP overview's `section="graphs"` (declared transport-only), which is the read
# that actually answers "which database am I about to write to".)
sdk.graph_overview(section="status")
sdk.graph_overview(section="pointkinds")
```

Or via hosted MCP — verify the active graph target first, then confirm its contents (and read back a known anchor point when one must exist, rather than trusting a bare connection):

```text
tortoise_read_tool(name="graph_overview", arguments={"section": "graphs"})   # confirm which graph target this credential reaches
tortoise_read_tool(name="graph_overview", arguments={"section": "summary"})   # confirm counts / total_entities (zero on an empty/wrong graph)
tortoise_read_tool(name="graph_overview")(section="structure")  # returns {total, operators, gateN_*, gate_total}
```

## Common Failure Mode

```text
Agent: "Let me search for licensing evidence..."
       (TORTOISE_DB_URI unset → MCP server refused to start, or a script fell back
        to embedded/empty redislite)
Agent: "The graph has no licensing data. I'll create evidence from scratch."
       (files 20+ duplicate points on the wrong graph)
```

**Fix:** on a **self-hosted** setup, point local tooling at the local FalkorDB — set `TORTOISE_DB_URI` on the daemon / stdio entry, or in the repo-root `.env` (gitignored — never commit credentials). The committed repo-root `.mcp.json` does **not** carry this variable: it defaults to the *hosted* endpoint (see the note above), so a self-hosted agent must first point that entry's `url` at its own daemon.

```bash
# .env (repo root, gitignored) — LOCAL target only, self-hosted/stdio path
# (<generated-password> is what compose generated: docker compose exec falkordb cat /secrets/falkordb_password)
TORTOISE_DB_URI=docker://:<generated-password>@127.0.0.1:6379/tortoise
```

Restart the MCP server after changing the URI — the connection is resolved once at startup. Do **not** point local tooling at the hosted (cloud) instance — the committed repo-root `.mcp.json` is the deliberate hosted default described above, not local tooling re-pointed at the cloud DB.

## Self-Hosted: SDK Props Convention

`sdk.create_entity(type, name, props={...})` accepts properties in `props` (or flattened kwargs) and stores only primitive values in FalkorDB.

---

# Treat Entity IDs as Opaque

- **Always use the returned `id` property** — never construct or guess an ID.
- **Store IDs, do not derive them** — if you need to reference a node later, save its `id` from the response.
- **Search by content, not ID** — content dedup and `the deferred toolset (via tortoise_discover_tools)` handle resolution without knowing the ID format.

---

> Continue following the workflow as mandated by this skill. Do not skip steps.

# Ingest Workflow (the bundle surface)

## One document at a time — `the deferred toolset (via tortoise_discover_tools)(text=...)`

**Before you build a bundle, check whether you have a DOCUMENT.** A README, a
roadmap, a strategy memo, a Notion export, a meeting note: those are text, and
the server has its own extractor for them. Handing it the text is ONE call;
transcribing the same document by hand is N `tortoise_write_tool(name="create_entity")` calls and
an agent's guess at which sentences are claims.

```text
the deferred toolset (via tortoise_discover_tools)(text=<the markdown>, title=<name>, source_url=<url>,
                          source_kind=<SourceKind label>, date=<iso>, domain=<label>)
```

What one call does, in this order:

1. **Scrubs secrets** before anything is stored.
2. **Registers the `:Source`** under a content hash, so re-ingesting a document
   that COMPLETED is skipped (`status: "skipped_already_processed"`, 0 new
   Points) — a retry after a completed call is the safe move. ⛔ It is **not** a
   retry guard for an interrupted or `partial` ingest: the skip is keyed on the
   completed-extraction marker, which a partial run never sets, and the filed
   Points carry no content dedup — so re-sending a partially extracted document
   files a **second** set of Points. Read `status` in the reply; on `partial`,
   re-send only the sections named in `failed_sections`.
3. **Extracts Points + IMPL/NAND operators** and stamps `extractedFrom`
   provenance on what it files, pointing at the `:Source` from step 2. You do
   not pass `extractedFrom` yourself, and you do not call
   `tortoise_write_tool(name="link_entities")` for it (that relation is REFUSED — see
   [SourceKind Taxonomy & Session Provenance](#sourcekind-taxonomy--session-provenance)).

**Caps and errors — the `text=` arm.** One call takes at most **100,000 bytes**
of UTF-8. A larger document comes back `ERR_QUOTA` naming the byte counts: split
it by section and ingest each part. ⛔ **Two different refusals share this code
on this arm — read the MESSAGE, not the code.** The SIZE cap's message names
both byte counts ("exceeds the 100,000-byte synchronous ingest cap"): split it
and re-send. Any other `ERR_QUOTA` from this call is the team's storage cap that
the bundle retry table below describes (pre-write count-then-act): **stop and
escalate** — splitting will never clear it.

⛔ **Dispatch is BY ARGUMENT: exactly ONE of `text=`, `conversation=`, `items=`.**
They are different pipelines, and passing two is `ERR_INVALID`, not a merge.

| arm | what it is | transport |
|---|---|---|
| `text=` | raw plain text / Markdown document | MCP **and** SDK, hosted HTTP included |
| `conversation=` (turn list) | an agent session turn list — the capture arm, carrying the session-capture path's own gates and attribution | **hosted mode only**: it files to Tortoise Cloud's recording plane, so self-hosted returns an honest error over BOTH stdio and HTTP (`session capture requires hosted mode`) — pass `text=` there |
| `conversation=` (transcript STRING, with `source_id=`) | the raw-transcript arm | ⛔ **stdio/CLI only** — a hosted HTTP client is refused and should pass `text=` or the turn-list arm instead |
| `items=` | an already-distilled `{wing, room, content}` batch, two-tier dedup | both |

The batch cap on `items=` is a count (`ERR_QUOTA` past it); `threshold` and
`agent_name` are the dedup knobs there.

**Is this a replacement for the bundle?** They answer different questions. Use
`the deferred toolset (via tortoise_discover_tools)(text=...)` when the source of truth is prose the
server should extract from. Use the bundle / `write_knowledge_batch` below when
you already know the exact Points, entities, sources and edges to write and you
want gated `draft` promotion. Neither one is a directory walker: mining a whole
corpus of staged documents is `tortoise mine-docs --dir <corpus> --db <graph>`, a
**self-hosted CLI verb**, not an MCP tool.

## The Bundle Shape

`POST /v1/graphs/{graph_id}/ingest` (REST) and `sdk.write_knowledge_batch`
(SDK) take ONE heterogeneous bundle with four
sections: `points` (statements — `kind` defaults to `statement`; `event` is
NOT a write kind — use an ENTITY item `type:"event"` for episodic records),
`entities` (subject/object/event/document), `sources` (url + canonical `sourceKind`),
and `connections` (operator/relation edges between them).

```json
{
  "points": [{"ref": "p1", "kind": "statement", "content": "A implies B."}],
  "entities": [{"ref": "s1", "type": "subject", "name": "Acme"}],
  "sources": [{"ref": "src1", "url": "https://example.com/r", "sourceKind": "document"}],
  "connections": [{"ref": "c1", "from": "p1", "to": "s1", "relation": "authoredBy"}]
}
```

`granularity`: `"bulk"` (default — aggregated counts) or `"granular"`
(adds a per-item `results` array). The response is the SAME key set either
way: `{granularity, batch_id, created, deduped, ids, nudges, warnings,
connections, relation_declarations}` (+ `results` for granular); `connections`
carries the per-batch wiring report (`checked`/`wired`/`unwired`) and
`relation_declarations` is ALWAYS present (empty when nothing was reported, so
the key set is stable); `created`/`deduped` count
`{points, entities, sources, connections}`; `ids` carries
`{points, entities, sources, connections, refs}`.

## Promotion policy: gated (default) vs auto

`promotion_policy` is a kwarg-only param, orthogonal to granularity.
**`"gated"` is the DEFAULT**: bundle points stay `draft` — promotion is
explicit, NEVER automatic. An explicit `status:"live"` on a point item
under gated is a VIOLATION (row 9 — case variants, nested `props:{...}`,
and terminal statuses too). The sanctioned promotion routes:

- `tortoise_write_tool(name="update_entity")(id, props={"status": "live"})` or
  `tortoise_admin_tool(scope="promote", point_id=id)` — the guarded
  draft→live promote. ⚠️ `scope="promote"` is **stdio/operator-surface only**
  (`http_policy=False`): a hosted HTTP client does not see this tool, so use
  `tortoise_write_tool(name="update_entity")` there.
- `promotion_policy="auto"` promotes ingested points immediately instead of keeping them as `draft`.

The response carries `warnings` (never fatal) — see the THIRTEEN-key table below.

## Idempotent resubmission

The identical bundle re-submission is SAFE: it derives the SAME
content-derived `batch_id` and returns everything in `deduped` (exactly-once
convergence — no duplicate points/operators/edges). Use it after a transport
death (no response): re-send the identical bundle; the response confirms
presence. Crash-retry semantics: an item that crashed mid-write is absorbed
by the retry (content+kind fallback scan), never duplicated.

## Retry table (error → action)

| Error | Meaning | Action |
|---|---|---|
| `ERR_BUNDLE_INVALID` `{error, code, violations[]}` | Phase-1 validation failed; zero mutations | Fix the bundle; NEVER re-send unchanged |
| `ERR_INVALID` `{error, code}` | Bad param (granularity/promotion_policy) or the row-9 gated guard | Fix the param; the message names valid values |
| `ERR_QUOTA` `{error, code}` | Team cap reached (pre-write count-then-act) | Stop; escalate. Resubmit ONCE after headroom |
| Transport death — no response | The call may have committed anything | Re-send the identical bundle (exactly-once) |

## Route decision table (connections)

| Connection | Route | Result |
|---|---|---|
| Plain `operator: IMPL/NAND` — **any endpoint is a plain `:Point`** | Operator point | `{"operator_id", "deduped"}` |
| Plain `operator: IMPL/NAND` — **both endpoints non-Point** (e.g. `Object↔Object`) | Direct edge (operator-less) | `{"direct_edge", "from", "to", "deduped"}` |
| `mitigation` / `reify: true` | Operator point | `{"operator_id", "deduped"}` |
| `relation` | Structural edge | `{"relation", "from", "to", "deduped"}` |

⛔ **Point↔Point relations are operator-mediated** — an operator-less edge carries no operator node, so it can be neither modulated nor annotated, and it cannot carry the epistemic weighting a Point's relations claim. The direct shape is reserved for `Object↔Object`, where no epistemic weighting is claimed. Write `reify: true` to state the operator route explicitly; a plain spelling that gets re-routed is reported as the `point_mediated_route` warning. Multi-item `to` on a plain `IMPL`/`NAND` connection requires `reify: true` (or a relevance modifier), or splitting into singular connections; same-pair plain connections differing only in `label` likewise require `reify: true` so both labels are preserved.

## Warnings — the THIRTEEN keys (closed set)

`warnings` entries are key-prefixed strings. A key outside this table is a
divergence — report it:

`append_only_items` · `modified_item_residue` · `mitigation_orphan_residue`
· `mitigation_drift_duplicate` · `nfc_straddle_duplicate` ·
`mitigation_strength_change` · `partial_operator_residue` ·
`operator_absorb_completed` · `label_dropped_resubmit` ·
`direction_dropped_resubmit` · `direction_changed_resubmit` ·
`point_mediated_route` · `duplicate_target_deduped`

The set is closed at thirteen and `docs/INGEST_CONTRACT.md` is the canonical table.

## Query-back verification

After ingest, verify what you wrote: `tortoise_explore` /
`the deferred toolset (via tortoise_discover_tools)(mode="full_text", kind="statement")` reach the
ingested knowledge (promoted/live content), and
`the deferred toolset (via tortoise_discover_tools)(kind="batch", id=batch_id)` audits the exact stamped
artifact set (points + direct edges; entities/sources are out of stamp scope).
Keep bundles reasonably sized (large bundles are slower to validate — split
when a bundle exceeds a few hundred items).
