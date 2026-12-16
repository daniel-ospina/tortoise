---
title: "Human Sense-Making UI (Goal Cascade, Decision Argument Graph & MCP Apps)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
updated: 2026-12-16
ownedBy: epistemic-team
aboutObjects: tortoise-dashboard, tortoise-mcp, tortoise-ontology
governingIssue: "#15703"
---

<!-- research-path: /Users/danielospina/Documents/GitHub/premise-labs/docs/handoffs/2026-12-13-agy-to-t3/sense-making-ui-15703-ux-analysis.md -->
<!-- plan-review: cycles=5, status=clean, version=2.3.0 -->

# Human Sense-Making UI (#15703) Implementation Plan

> **For execution:** Implement task-by-task in an isolated issue worktree (`git worktree add`), keeping `tortoise/__all__.py` (40 public SDK methods), `config/surface-manifest.yml` (29 MCP tools), all existing MCP tool handler fingerprints (`served_from` / `served_attributes`), and `tools/hosted_api_cite_census.py --check` green.

**Goal:** Build Tortoise's ontology-native human sense-making UI — a filtered spatial **Goal Cascade Map**, a **Decision Argument Graph** with edge-attached relevance mitigations, a universal **query-first Connect & relation-picker** backed by Tortoise's existing ontology oracle + Jev/LLM closed-choice ladder, and **inline MCP App (`ui://`) cards + direct UI deep links** — sharing one zero-dependency React component module across the hosted dashboard and MCP clients.

**Team:** epistemic-team

**Architecture:** All reads compose existing canonical Tortoise read seams (`entity_reads`, `why.assemble_why_blocks`, `goal_judgement`, `derived_invalidation`, `decision_lifecycle`, `decide_wiring`, `sdk._rank_options`, `weights`, `navigation`, `belief_value`/`ep_state_resolve`) in a core, auth-free read module (`tortoise/sense_making.py`) whose own Cypher uses `ro_query` exclusively, isolates `#15705` SKOS `:Concept`/`:ConceptScheme` nodes/edges, preserves `#15702` dual `id`/`eventId` compatibility, and accepts an optional core-neutral `ReadVisibilityPolicy` hook (`#15824` forward seam, zero hosted imports in core). Relation narrowing and v1 suggestion reuse `declared_relations`, `relation_guards`, `pack_registry`, `weights.MITIGATION_MODULATOR_LADDER`, and the shipped Jev/LLM closed-choice seam (`s2_decision_seam` + `llm_choice.as_escalate`) in `tortoise/relation_candidates.py`. All REST routes live in a dedicated `tortoise/sense_making_routes.py` (`APIRouter(prefix="/v1")`) mounted at the **end** of `tortoise/hosted_api.py` (`>L60173`, preserving cite-census line numbers and enabling future `selfhost_api.py` `#15905` reuse), gated by one hosted authorization helper (`_authorize_workspace_access`) with dual-auth (`get_current_org_session_ungated`), multi-org `?org_id=` & graph scoping, role-based write checks (`capabilities.can_write`), and canonical SDK writes (`link_entities`, `_create_operator`, `_mitigate_operator`, `adjust_relationship`, `create_entity`, `update_knowledge`, `_promote_point`, `delete_knowledge`). A single React 19 + SVG Bezier module inside `website/apps/dashboard/src/sense-making-ui/` compiles both into the Dashboard's **`Map`** tab (avoiding `#1997` banned `"workspace"` copy) and into two CSP-locked single-file HTML resources served via FastMCP 4.2.7 (`fastmcp.apps`) without touching any MCP tool handler body.

---

## 1. Anti-Duplication Audit & Cross-Plan Dependencies

Every capability below was verified against the live codebase (`HEAD`) and sibling plans (`#11934`, `#15702`, `#15705`, `#15824`, `#15900`, `#15910`, `#15899`, `#16013`–`#16034`). **No task may re-implement any of these mechanisms:**

| Capability / Dependency | Existing Canonical Home | Verified Contract & Constraints to Honour |
|---|---|---|
| **Entity, layer & directed-edge reads** | `tortoise/entity_reads.py` (`list_layer`, `entity_relations`), `tortoise/projection/entities.py::publishable_payload`, `tortoise/navigation.py::is_operator_node`, `tortoise/live.py::epistemic_identity` | Compute `ep_state_resolve` on **raw** properties **before** `publishable_payload` / `filter_source_props` (`#14593`). All new Cypher in `sense_making.py` & `relation_candidates.py` uses `proj.g.ro_query` exclusively, returns `coalesce(n.id, n.eventId, n.url)` (`#15702`), matches `WHERE d.id = $id OR d.eventId = $id` on `:Event`, and excludes the 5 `#15705` SKOS rels from `entity_reads.py:713-714` (`['HAS_KIND','HAS_GENRE','BROADER','RELATED','EXACT_MATCH']`) plus `TAGGED` (keeping `:Concept`, `:ConceptScheme`, and `:Tag` nodes out of cascades). |
| **Belief & three-valued `ep_state`** | `tortoise/search_engine.py` (`belief_value`, `ep_state`, `ep_state_resolve`), `tortoise/live.py` (`EPISTEMIC_LABELS`, `is_terminal_status`, `status_as_reported`) | Three-valued `ep_state`: `measured` \| `baseline` \| `absent`. Compute `ep_state_resolve(ep_state(...), measured=not is_terminal_status(..., is_closed=..., stage_slot=...))`. **Never fabricate `50%` for `absent` or `baseline` nodes** — render `"% confidence"` only when `measured`, `"Starting estimate"` when `baseline`, `"Unmeasured"` when `absent`. |
| **Goal readings, targets, invalidation & feeds (`#11934` / `#15900`)** | `tortoise/goal_judgement.py` (`latest_readings`, `definition_boundary`, `canonical_comparator`, `judge_and_record`), `tortoise/derived_invalidation.py::invalidate_stale`, `tortoise/why.py::assemble_why_blocks`, `tortoise/hosted_api.py::list_connectors` (`GET /v1/connectors`), `tortoise/demand.py::demand_tile_inventory`, `config/connector_manifest.yaml` | Reuse `goal_judgement.latest_readings(sdk, indicator_id, limit=12, since=definition_boundary(...))`. Read canonical `comparator`/`threshold`/`dwell` on `target` Objects and `value`/`unit`/`startedAt` on reading Events first, with `amountMinor`/`currency`, `basisPoints`, `quantity`, and `verbatim` fallback (`#15910`/`#15899` seam). Because `#7860` D13 has no automatic trigger, target create/update handlers explicitly invoke `derived_invalidation.invalidate_stale` + `goal_judgement.judge_and_record(...)` when readings exist. |
| **Decision listing, ranking & wiring** | `tortoise/decision_lifecycle.py` (`_KIND_PREFILTER`, `names_a_decision`, `concluded_decisions`, `finished_decisions`, `selected_count`), `tortoise/decide_wiring.py` (`SELECTION_PREDICATE`, `participation_roles`, `resolve_or_create_operator`), `tortoise/sdk.py:42851::_rank_options` | Decisions are `:Event {eventKind: 'decision'}` (`consideredIn`/`selectedIn`), never legacy `pointKind: decision` Points. Ranking is read-only what-if (`TortoiseEP.scenario`) with mandatory `basis` marker — never persisted to `n.confidence`. Handle retired `pointKind: 'decision'` `ValueError` and `UnaddressableClaimError` / `CalibrationError` cleanly. Upstream `#15824` seam: statement-level EP scoping inside `_rank_options` belongs to `#15824`. |
| **Relation legality, SKOS kinds & orientation (`#15705`)** | `tortoise/declared_relations.py::declared_relations`, `tortoise/relation_guards.py` (`declared_write_plan`, `relation_pair_verdict`, `orient_declared_pair`, `canonical_predicate`), `tortoise/pack_hierarchy.py::declared_hierarchy`, `tortoise/pack_registry.py` (`read_filter_kinds`, `expand_kind`, `CORE_ALIASED_KINDS`, `bare_edge_refusal`, `SEMANTICS_DIRECTIONS`), `tortoise/relation_write.py::_direction_for` | Read paths use `PackRegistry.read_filter_kinds(...)` (backed by `#16068` `ConceptCache` — respects detached `feature`/`requirement` and `Subject`-typed `customer`/`competitor` and survives `#15784` Phase 4 cutover). Resolve kind display labels via SKOS Type Concept `prefLabel` first. Pair probing normalizes bare `CORE_ALIASED_KINDS` to `core:<k>`, passes `from_label`/`to_label`, and walks upward ancestors (`dev:doraMetric` → `core:indicator`). Exclude `bare_edge_refusal` predicates (`access`). Enforce all 3 closed mechanisms (`IMPL`, `NAND`, `coherence`) AND `serves`/`dependsOn` inverse suppression. |
| **Mitigation ladder & read-side math** | `tortoise/weights.py` (`MITIGATION_MODULATOR_LADDER`, `mitigation_multiplier`, `mitigation_modulator_for_row`) | Single source of truth for §3.9 geometric ladder (`decrease`: slight/moderate/strong/decisive; `increase`: slight/moderate/strong; `increase × decisive` refused), confidence attenuation `ε = clamp(2 × c, 0, 1)`, legacy `mitigation_strength`, and `max \|ln m\|` winner selection. |
| **Fast closed-choice suggestion (Jev + LLM)** | `tortoise/s2_decision_seam.py` (`dispatch_decider`, `nli_choose`, `_decide`, `_choice`, `UNTRUSTED_STATE_FRAMING`) + `tortoise/llm_choice.py` (`as_escalate`, `ask`, `NLI_OFFERED`) + `tortoise/model_adapters.py::build_reader_model` | **No new LLM client and no hardcoded vendor/model.** Claim↔claim uses `NLI_OFFERED` on `dispatch_decider()` mapped into `legal_ids`; non-NLI declared relations use a focused `relation_choose` helper in `s2_decision_seam.py` (`batch_size=1`, avoiding `#10176` & `classify_tail`). LLM fallback uses `llm_choice.as_escalate(confirm_on_write=False)` with `item_id="declared:..."` / `"nli:..."`. |
| **Canonical write doors & retract/delete** | `tortoise/sdk.py` (`link_entities`, `_create_operator`, `_mitigate_operator`, `adjust_relationship`, `create_entity`, `update_knowledge`, `_promote_point`, `delete_knowledge`) | `link_entities` **refuses `direction=` on structural/`create_edge` arms** — pass explicit `direction` ONLY on `create_direct_edge`/`create_operator` arms and `direction=None` on structural predicates (`ownedBy`, `hasPart`, `dependsOn`, `related`, `selectedIn`). For carrying operators: `link_entities(mechanism, ..., operator=True, label=verb, direction=dir)` for `IMPL`/`NAND` and `_create_operator("coherence", ...)` for `coherence`. Draft Points MUST promote via `_promote_point` (quarantine + R16 incident operator promotion); Objects/Subjects via `update_knowledge(status="live")`. Claims/mitigations retract via `update_knowledge(valid_until=now_iso)`; operator links delete via `delete_knowledge(operator_id)`. *(Honest SDK boundary: plain structural edges have no `EdgeRemoved` journal primitive in `sdk.py:26480-26483`; UI-created `addresses`/`measuredBy` links mint carrying operators up front so they are cleanly removable.)* **0 new public SDK methods.** |
| **Hosted-only authorization & `#15824` seam (zero permission UI)** | `docs/authorization-architecture.md`, `tortoise/hosted_api.py` (`_session_user_org`, `get_current_org_session_ungated`, `_require_scope`, `_data_sdk_offloaded`, `_resolve_graph_data_namespace`, `_async_audit`), `tortoise/mcp_auth.py` (`OrgResolutionMiddleware`) | Permission management (`#15824`) is hosted-only (`TORTOISE_ACL_LAYER="off"`, app-layer isolation). `sense_making.py` & `relation_candidates.py` stay 100% free of hosted-auth imports, accepting only an optional core-neutral `visibility: ReadVisibilityPolicy \| None = None`. All hosted REST routes route through **one** `_authorize_workspace_access` seam (stamping `org["membership_role"]` in `_session_user_org` with 0 extra DB queries; denying non-write roles like future `"viewer"` with `403 INSUFFICIENT_ROLE`; locking bound `tk_` keys with `403 GRAPH_SCOPE_LOCKED`; resolving `graph_id` via async `_resolve_graph_data_namespace`; returning `capabilities: {"can_write": bool}`; passing server-resolved `actor_user_id` to `_async_audit`). Never leak internal storage namespaces (`org_{org_id}_{gid}`) in responses or URLs. |
| **Dashboard routing, multi-org, BFF & CI (`#1997` / `#16013`)** | `website/apps/dashboard/functions/api/v1/[[path]].ts`, `website/apps/dashboard/src/main.jsx`, `website/apps/dashboard/src/{overviewSettings,wizardFlow,harnesses}.test.js`, `tools/hosted_api_cite_census.py` | BFF proxies `/api/v1/*` with `__Host-session` + Origin CSRF. `workspaceApi.js` MUST append `?org_id=${encodeURIComponent(orgId)}` on every GET/POST call (matching `main.jsx::onboardingTeamQ`) so multi-org users never silently target `memberships[0]`. Visible top-nav tab & CTA is named **`Map`** (never `"Workspace"` — avoiding `#1997` copy bans across Overview/Settings/Wizard/Harnesses). Routes live in `tortoise/sense_making_routes.py` mounted at the **end** of `hosted_api.py` (`>L60173`, preserving cite-census pivot `L32153`). Shared UI lives in `website/apps/dashboard/src/sense-making-ui/` (0 new top-level `website/` dirs). |
| **MCP Apps (`ui://`) & self-host boundary (`#15905`)** | `fastmcp==4.2.7` (`fastmcp.apps`), `tortoise/tool_registry.py::FastMCPAdapter`, `tortoise/mcp_server.py` (`_scoped_dispatch`, `_await_under_mcp_wait_bound`), `tortoise/selfhost.py` | Pass `meta={"ui": app_config_to_meta_dict(AppConfig(resource_uri=...))}` in `FastMCPAdapter.register_all`. Build `_meta["ui"]` and `workspace_url` inside `_scoped_dispatch` / `_await_under_mcp_wait_bound` while `graph_ref` ContextVars and wait deadline are active — leaving tool handler bodies 100% untouched (`surface_manifest.py check` & `surface-guard.py` GREEN, 29 tools). Emit `workspace_url` / `_meta.ui.workspaceUrl` ONLY in hosted mode or when `TORTOISE_DASHBOARD_URL` is explicitly configured (return `None` in unconfigured self-host/stdio so local users aren't sent to `app.premiselabs.co`). `tortoise/sense_making_routes.py` is router-ready for future `#15905` self-host UI mounting. |

### Legacy Surface Disposition

- `apps/graph-viz/` (`ForceGraphView.jsx`, `react-force-graph-2d`, `d3-force`): Retired as the default visualization surface per `#15703` & owner UX sign-off. Do not extend `apps/graph-viz/`.

---

## 2. Pattern Research & Signed-Off UX Decisions

> **Findings date:** 2026-12-15 (UX paradigm analysis + owner rulings & sign-off recorded on `#15703`).

1. **Filtered Spatial Lenses ("Third Way"):** Combines Palantir Vertex selective typed traversal, Tana live ontology queries, Capacities query-first polymorphic linking, Vistaly/Count goal-metric trees, and Negation Game truth-vs-relevance argument graphs.
2. **Recursive Goal/Initiative Cascade + Three Orthogonal Axes:** Every initiative acts as a delivery goal at the next level down; zooming in pins all parent goals' current metrics/targets above (`parent_contexts: list[...]`) so **Lifecycle** (`Draft`/`Active`/`Retired`), **Measurement** (`Met`/`Unmet`/`No target set`, D5 no roll-up from children), and **Epistemic Belief** (`% confidence` when `measured`, `"Starting estimate"` when `baseline`, `"Unmeasured"` when `absent`) never collapse into one badge. Goal cards expose `related_decisions` (1-click handoff to Decisions), an expandable **Sources & History** drawer (`#15703` Indicator #1), and an **Indicator & Target + Connect data feed** flow (`#15703 c7739093601`).
3. **Canonical Plain Language Only:** Zero backend jargon on screen (`measuredBy`, `addresses`, `IMPL`, `NAND`, `EP`, `Point`, `Bind`, `w_eff`, `T0`-`T4`, raw camelCase pack verbs). Approved vocabulary from `docs/ONTOLOGY.md`: **`Supports`**, **`Refutes`**, **`Contradicts`**, **`Counterargument`**, **`Mitigates` / `Boosts` relevance**, **`Related`** (dashed, neutral, zero EP weight), **`claim`**, **`Connect`**, **`% confidence`**. Retired/unapproved verbs (`opposes`, `challenges`) are forbidden. Never display raw argument counts (`+2 / -1`); show weighted epistemic signal (`Strong support`, `Strong · mitigated link`, `Mixed evidence`, `Contested`) and line weight.
4. **Universal Query-First Connect + Ontology-Constrained Relation Picker (v1) + Direct Editing:**
   - Every node and edge supports search-first connecting of existing memory entities (creating a new draft entity is the secondary fallback), plus inline Rename/Edit, **Publish / Make Active** (`draft` → `live`), **Create Initiative under Goal →** on chosen decision options (preserving `selectedIn` provenance), and **Retract / Remove** with confirmation + Undo toast.
   - Hovering/focusing any node's `+` dock reveals **`Support`** / **`Refute`** icons; clicking `+` on any edge opens **`Add claim to mitigate / boost relevance of X on Y`** (pre-populated as *"Update relevance adjustment"* when already mitigated; lazy-promoting legacy direct edges by neutralizing the superseded direct edge with `direction = '-'`).
   - When `capabilities.can_write === false` (read-only role or `graphs:read` key), mutation controls hide cleanly behind a subtle `"Read-only"` indicator while full exploration and zoom remain usable.
5. **Zero-Dependency Spatial Canvas (`@xyflow/react` Evaluated & Rejected):** A focused React 19 + SVG cubic-Bezier spatial layout engine (~400 LOC, 0 extra runtime deps) natively supports edge-midpoint mitigation junctions + fanned arrowheads, keeps `website/apps/dashboard` zero-extra-dep, and keeps single-file `ui://` MCP App bundles `<50 KB` gzipped with strict deny-all CSP.

---

## 3. Integration Surface Map

| Surface / Boundary | Producer → Consumer | Contract / Invariant | Failure Mode | Test Layer |
|---|---|---|---|---|
| **FalkorDB Read Projections (`ro_query`)** | `sense_making.py` → `ro_query` + `goal_judgement` + `decision_lifecycle` + `why` + `weights` | All new Cypher uses `ro_query`, excludes `#15705` SKOS nodes/edges, uses `coalesce(id, eventId, url)` (`#15702`); `ep_state_resolve` runs on raw props before `publishable_payload`; cycle-guarded DAG dedup (`parent_contexts`, `has_more_children`); honours optional core-neutral `ReadVisibilityPolicy` (fail-closed not-found on denied root) | Absent/denied entity → 404; `absent`/`baseline` → never `"50% measured"`; uncalibrated/retired decision → honest degradation; empty graph → clean empty list | Integration (live embedded FalkorDB + stub `visibility` policy) |
| **Ontology Relation Oracle & Jev/LLM Suggester** | `relation_candidates.py` → `relation_guards`, `pack_registry`, `weights`, `s2_decision_seam`, `llm_choice.as_escalate` | Legal writable predicates only (`bare_edge_refusal` excludes `access`); enforces 3 closed mechanisms (`IMPL`/`NAND`/`coherence`) + `serves`/`dependsOn` inverse; honours `visibility` BEFORE invoking Jev/LLM; runs suggestion outside `_read_offload` with `asyncio.wait_for(..., timeout=1.5)` | Denied endpoint → fail-closed 404 (0 LLM calls); Jev/LLM timeout or invented word → `suggested_id: null, degraded_reason`; deterministic chips stay usable | Integration (real `pack_registry` + mocked Jev/LLM timeout/adversarial reply) |
| **Hosted REST Router (`sense_making_routes.py`) ↔ BFF** | `dashboard` → `functions/api/v1/[[path]].ts` → `tortoise/sense_making_routes.py` (mounted at end of `hosted_api.py` `>L60173`) | Dual-auth `get_current_org_session_ungated`; `?org_id=` honoured; single `_authorize_workspace_access` enforces scopes, `membership_role` (`403 INSUFFICIENT_ROLE` for non-write roles like `"viewer"`), and `403 GRAPH_SCOPE_LOCKED`; returns `capabilities: {"can_write": bool}`; `_data_sdk_offloaded` + `_read_offload`/`_graph_offload` + `finally: sdk.close()`; write routes run quota, kind guard, metering, `actor_user_id` audit, dream enqueue & target invalidation/judgement | 401/403/404/409/422 surfaced cleanly; zero event-loop blocking (`test_read_routes_loop_responsiveness.py`); zero cite-census shift (`hosted_api_cite_census.py --check`) | Integration (`TestClient` + loop-responsiveness AST test + cite-census check) |
| **Shared React UI (`src/sense-making-ui/`)** | `website/apps/dashboard/src/sense-making-ui/` → Dashboard **`Map`** tab & `ui://` bundles | Zero backend jargon; zero `"workspace"` visible copy (`#1997`); `senseMakingSafety.test.js` forbids `dangerouslySetInnerHTML`/`innerHTML`/`outerHTML` (frozen 2-rule `eslint.config.js` untouched); `canWrite` read-only mode; `workspaceApi.js` forwards `?org_id=` + `graph_id` + org-switch staleness guard; `workspaceRoute.js` parses `#/map/(goal\|decision\|entity)/:id?graph=:g` (aliasing `#/workspace/...`) with `try/catch` decode & `/auth` bounce restore | Adversarial XSS rendered strictly as inert text; `403` renders non-destructive read-only banner; empty graph offers Day-1 Goal & Data-sources CTAs | `node --test` + Vitest DOM (`*.test.jsx`) + ESLint |
| **FastMCP 4.2.7 MCP Apps (`ui://`) & Deep Links** | `tortoise/tool_registry.py` + `tortoise/mcp_server.py` → MCP hosts | 0 new MCP tools (29); 0 modified tool handler bodies (`surface_manifest.py check` & `surface-guard.py` GREEN); static tenant-free HTML via `UI_MIME_TYPE` + deny-all `ResourceCSP`; offloaded `_meta["ui"]` + `_resolve_read_visibility` + additive `workspace_url` (using control-plane `graph_id`, never storage namespace; omitted on unconfigured self-host stdio) run inside `_scoped_dispatch`/`_await_under_mcp_wait_bound`; existing JSON fields unchanged + 1 additive `workspace_url` key (~15 tokens) when hosted; `postMessage` checks `event.source === window.parent` + schema + allowlisted `https://` origin | Plain MCP client ignores `_meta` and receives clean JSON + clickable `workspace_url`; custom `graph=` projects the requested graph; `graphs:read`-only keys work; bound-key cross-graph calls refused before `_meta["ui"]` | Integration (FastMCP client + `OrgResolutionMiddleware` HTTP check) + `surface_manifest.py check` + `surface-guard.py` |
| **Hosted Workspace & MCP App E2E** | Browser → built `website/apps/dashboard/dist/` + `ui://` bundles | Full Goal Cascade (with indicator feed + target), Decision Argument Graph (mitigate + promote option → initiative), inline edit/promote/retract/undo, Sources & History drawer, strict-CSP XSS verification | Zero console errors; zero CSP violations; zero unescaped markup | Playwright E2E |

### Verification Plan

- **Python integration & contract gates:**
  - `uv run pytest tests/test_15703_*.py tests/test_read_routes_loop_responsiveness.py tests/test_14592_read_parity.py tests/test_pages_bindings.py -v`
  - `uv run python tools/surface_manifest.py check`
  - `uv run python tools/surface-guard.py`
  - `uv run python tools/sdk_privatise.py --check`
  - `uv run python tools/hosted_api_cite_census.py --check`
- **Dashboard JS, DOM, ESLint & MCP App bundle build:**
  - `cd website/apps/dashboard && npm run build:mcp-apps && npm test && npm run test:dom && npm run lint`
- **Playwright E2E:**
  - `uv run pytest tests/e2e/test_15703_sense_making_ui.py -v`

---

## 4. Journey Test Map

### Journey 1: Navigate, Measure & Edit a Recursive Goal Cascade

1. **Open Map on a Goal** (`#/map/goal/<id>?graph=<g>`) → Renders 3 orthogonal axes (Lifecycle, Measurement via `goal_judgement`/`why`, Belief via `ep_state_resolve`), embedded linked indicators + readings + targets, `related_decisions`, expandable **Sources & History** drawer, and toggleable dashed `Related` items with zero backend jargon → `test_goal_cascade_projection_and_zoom`
2. **Zoom into an initiative** (`Zoom ↗`) → Re-centers map on the initiative as its own delivery goal while pinning `parent_contexts` above (D5 no roll-up) → `test_goal_cascade_projection_and_zoom`
3. **Connect existing indicator OR create indicator + set target + connect data feed** → Cross-layer `GET /v1/sense-making/search` auto-selects `"Measured by"` (`measuredBy`, 0 Jev/LLM calls); creating a target (`comparator`/`threshold`/`dwell`) via `POST /v1/sense-making/goals/{id}/targets` invokes `derived_invalidation` + `goal_judgement.judge_and_record` and binds an org connector from `GET /v1/sense-making/indicators/feeds` (or hands off to `Settings → Data sources`) → `test_indicator_target_and_feed_binding`
4. **Inline rename, publish draft, promote `Related`, and undo/retract** → `PATCH /v1/sense-making/entities/{id}` renames inline; `POST .../promote` publishes `draft` → `live`; promoting `Related` moves card to committed branch; Undo toast (`DELETE /v1/operators/{id}` / `POST .../retract`) cleanly reverts mistaken links/claims → `test_direct_edit_promote_and_undo`

### Journey 2: Weigh a Decision, Mitigate Relevance & Promote Winner to Initiative

1. **Open a Decision** (`#/map/decision/<id>?graph=<g>`) → Shows ranked options from `sdk._rank_options` (what-if scenario, never mutating committed belief) with weighted epistemic pills (no `+2/-1` counts) → `test_decision_argument_graph_ranking`
2. **Open Option's Argument Graph & mitigate relevance on an edge** → Clicking `+` on a connecting line opens *"Add claim to mitigate / boost relevance of X on Y"*; `POST /v1/operators/{id}/adjust` (or lazy promotion `POST /v1/relations/mitigate` neutralizing the superseded direct edge) calls `sdk._mitigate_operator` and recalculates scenario score → `test_add_relevance_mitigation_on_edge`
3. **Refute a claim with free text (Jev/LLM suggestion)** → Oracle returns legal epistemic relations; non-blocking Jev/LLM suggests `Refutes` with 1-line preview + `⇄ Flip`; confirming creates claim + canonical edge → `test_jev_relation_suggestion_and_fallback`
4. **Choose option & promote to active Initiative** → `POST /v1/decisions/{id}/select` writes additive `selectedIn`; clicking **"Create Initiative under Goal →"** calls `POST /v1/decisions/{id}/promote-option`, preserving `selectedIn` provenance and navigating to `#/map/goal/<goal_id>` → `test_decision_select_and_promote_option`

### Journey 3: Inline MCP App (`ui://`) & Direct Deep Links

1. **Agent calls `tortoise_rank_options(decision)` / `tortoise_get_entity(id)`** → Existing JSON fields stay unchanged plus 1 concise additive `workspace_url` (when hosted or `TORTOISE_DASHBOARD_URL` is configured; omitted on unconfigured self-host stdio), and `_meta["ui"]` carries `resourceUri`, `workspaceUrl`, and visual payload alongside `_meta["tortoise"]` (scoped to custom `graph=` when passed) → `test_mcp_app_rank_options_and_deep_links`
2. **Host reads `ui://` resource** → Serves static tenant-free HTML (`UI_MIME_TYPE`) with deny-all `ResourceCSP`; validates `postMessage` source/schema and escapes adversarial XSS → `test_mcp_app_csp_and_xss_safety`

### Failure Modes

- **Read-only user (`membership_role="viewer"` or `graphs:read`-only key)** → GET returns `capabilities.can_write: false`, UI hides write actions cleanly, POST write routes return `403 INSUFFICIENT_ROLE` / `403` → `test_readonly_viewer_and_scope_enforcement`
- **Multi-org user switched to Org B** → `workspaceApi.js` appends `?org_id=orgB` on all GET/POST calls and discards stale Org A responses → `test_multi_org_pinning_and_staleness`
- **Restricted entity denied by `ReadVisibilityPolicy` (`#15824` seam)** → Omitted from cascades/graphs/search; denied root/endpoint fails closed as `404` without invoking Jev/LLM → `test_visibility_policy_fail_closed`
- **Jev / LLM unavailable or slow (>1.5s)** → Degrades silently to deterministic chips (`suggested_id: null`) without holding a FalkorDB thread-pool slot → `test_jev_relation_suggestion_and_fallback`
- **Adversarial `<script>`/`<img onerror>` in claim/title** → Inert text in dashboard & `ui://` iframe under strict CSP → `test_xss_escaped_in_workspace_and_mcp_app`
- **Goal has no indicator/target, or `ep_state` is `absent`/`baseline`** → Renders `"No metric linked"` / `"Unmeasured"` / `"Starting estimate"` (never `"50%"`) → `test_unmeasured_and_baseline_never_fabricate_fifty_percent`
- **Graph-bound `tk_` key attempts `?graph_id=<other>`** → Refused `403 GRAPH_SCOPE_LOCKED` before any read/enrichment → `test_graph_scope_lock_enforced`
- **Illegal write (`increase × decisive`, `access`, mixed `IMPL`/`NAND`/`coherence`)** → Excluded by oracle and refused HTTP 422 at write door → `test_illegal_relations_blocked_by_oracle_and_write_door`

**Tech Stack:** Python 3.12 · FastAPI (`tortoise/sense_making_routes.py` mounted on `hosted_api.py`) · FastMCP 4.2.7 (`fastmcp.apps`) · FalkorDB (`ro_query`) · React 19 · Vite 6 · Vitest + Testing Library · Playwright

---

## 5. Implementation Tasks

### Task 1: Core Auth-Free Sense-Making Read Projections (`tortoise/sense_making.py`)

**Files:**

- Create: `tortoise/sense_making.py`
- Test: `tests/test_15703_sense_making_reads.py`

**Design contract (zero duplication, zero hosted-auth imports):**

- **Zero imports** from `hosted_api`, `supabase_control`, `session_auth`, `oauth`, or `mcp_auth` (`#15824` hosted-only boundary).
- Define a lightweight core-neutral `ReadVisibilityPolicy` protocol (`allows_node(entity_id: str) -> bool`, optional `allowed_ids: frozenset[str] | None = None`) accepted as `visibility: ReadVisibilityPolicy | None = None` (default `None` = allow all) by every projection function via centralized `_admit_node` / `_admit_edge` helpers (failing closed as not-found when a root/decision is denied).
- All new Cypher uses `proj.g.ro_query(...)` exclusively, returns `coalesce(n.id, n.eventId, n.url)` (`#15702`), matches `WHERE d.id = $id OR d.eventId = $id` on `:Event`, and excludes the 5 `#15705` SKOS rels from `entity_reads.py:713-714` (`['HAS_KIND','HAS_GENRE','BROADER','RELATED','EXACT_MATCH']`) plus `TAGGED` (`AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag`).
- Reuse `entity_reads.entity_relations`, `why.assemble_why_blocks`, `goal_judgement` (`latest_readings`, `definition_boundary`), `decision_lifecycle` (`_KIND_PREFILTER`, `names_a_decision`, `concluded_decisions`, `finished_decisions`, `selected_count`), `decide_wiring.participation_roles`, `pack_hierarchy.declared_hierarchy`, `weights` (`mitigation_multiplier`, `mitigation_modulator_for_row`), `navigation.is_operator_node`, `projection.entities.publishable_payload`, `search_engine` (`belief_value`, `ep_state`, `ep_state_resolve`), `live` (`is_terminal_status`, `status_as_reported`), and `sdk._rank_options`.
- Compute `ep_state_resolve` on **raw** properties **before** `publishable_payload(props, labels)` (`#14593`). Resolve entity kind display labels from SKOS Type Concept `prefLabel` first (camelCase split fallback).
- Functions (module-level helpers; **0 new public SDK methods**):
  1. `build_workspace_url(route_kind: Literal["goal", "decision", "entity"], entity_id: str, *, graph_id: str | None = None, hosted: bool = False) -> str | None`: reads `TORTOISE_DASHBOARD_URL` (default `"https://app.premiselabs.co"` **only** when `hosted=True` or `TORTOISE_DASHBOARD_URL` is explicitly set; returns `None` in unconfigured self-host/stdio). Uses control-plane `graph_id` only (never storage namespace) and `quote(entity_id, safe="")` → `{base}/#/map/{route_kind}/{encoded_id}` (`?graph={encoded_graph}` when non-default).
  2. `search_entities(sdk, query: str, *, types=None, kinds=None, include_drafts=True, limit=20, visibility=None) -> dict`: cross-layer `ro_query` search across `:Object`, `:Subject`, `:Event`, `:Point` (excluding SKOS `:Concept`/`:ConceptScheme` and terminal/retracted items by default).
  3. `list_sense_making_goals(sdk, *, include_drafts=False, limit=50, visibility=None) -> dict`: lists `:Object` filtered via `registry.read_filter_kinds("goal")` plus legacy `:Point {pointKind: 'goal'}` (§5 overlap).
  4. `goal_cascade_projection(sdk, root_id: str, *, depth=2, include_related=True, include_drafts=False, visibility=None) -> dict`:
     - Embedded measurement surface: `measuredBy` indicators (`registry.read_filter_kinds("indicator")`), `hasTarget` targets (`comparator`/`threshold`/`dwell` first, falling back to `amountMinor`/`currency`, `basisPoints`, `quantity`, `verbatim`), `goal_judgement.latest_readings(..., limit=12, since=definition_boundary(...))`, linked feed metadata (`sourceType`/`feedSlug`/`:Source`), and `why.assemble_why_blocks` `assessment`.
     - Commitment cascade (`addresses`, `hasPart`, `dependsOn`, `pack_hierarchy.declared_hierarchy()`) up to `depth` (`1..3`) with visited-set cycle guard, DAG node dedup, `has_more_children`/`child_count`, `edge_kind: "operator" | "direct"`, `operator_id`, `weights.mitigation_modulator_for_row`, and `display_label`.
     - Separates neutral `related` into `related_neighbors` (`epistemic: false`), populates `parent_contexts: list[...]`, `related_decisions: list[...]`, and optional read-only `topics: list[str]` (`TAGGED` / `HAS_GENRE` labels via `coalesce(c.prefLabel, c.name)`).
  5. `list_sense_making_decisions(sdk, *, include_closed=True, limit=50, visibility=None) -> dict`: delegates to `decision_lifecycle`.
  6. `decision_argument_graph(sdk, decision_id: str, *, visibility=None) -> dict`: calls `sdk._rank_options(decision_id)` (catching `ValueError` on retired `pointKind: 'decision'` Points & `UnaddressableClaimError`/`CalibrationError` cleanly), fetches depth-2 epistemic neighbourhood (`Supports`/`Refutes`/`Contradicts` + `:Source` provenance + `mitigated_by` via `weights.mitigation_modulator_for_row`) and `affected_goals`.
  7. `entity_history_and_sources(sdk, entity_id: str, *, limit=25, visibility=None) -> dict`: returns `:Source` provenance (`title`, `url`, `credibilityTier`), `CORRECTS` revision chain `[validFrom, validTo]`, indicator reading series (`goal_judgement.latest_readings`), and durable `ConfidenceChanged` journal rows (reading from Postgres record log / JSONL journal when present, else honest `confidence_history_unavailable: true`).

**TDD Steps:**

1. Write failing live-FalkorDB integration tests in `tests/test_15703_sense_making_reads.py` covering: 3-level Goal Cascade + cycle/multi-parent DAG + `related_decisions` + SKOS `:Concept`/`HAS_KIND`/`RELATED` isolation + legacy `:Event {eventId}` fallback; `ep_state` `absent`/`baseline`/hybrid `(:Object:Source)`; cross-layer `search_entities`; `decision_argument_graph`; `entity_history_and_sources`; `build_workspace_url` hosted vs self-host `None`; and stub `ReadVisibilityPolicy` omitting denied children/claims & failing closed on denied root.
2. Run `uv run pytest tests/test_15703_sense_making_reads.py -v` → verify FAIL.
3. Implement `tortoise/sense_making.py`.
4. Re-run `uv run pytest tests/test_15703_sense_making_reads.py -v` → verify PASS.
5. Commit: `feat(sense-making): add core ontology read projections, history, and visibility hook`.

---

### Task 2: Entity-First Relation Oracle & Jev/LLM Suggester (`tortoise/relation_candidates.py`)

**Files:**

- Modify: `tortoise/s2_decision_seam.py` (add compact `relation_choose(from_desc, to_desc, criteria: dict[str, str], *, timeout_s: float = 1.5)` using `_decide`/`_choice` with `batch_size=1` and `UNTRUSTED_STATE_FRAMING`)
- Create: `tortoise/relation_candidates.py`
- Test: `tests/test_15703_relation_candidates.py`

**Design contract (zero ontology divergence, zero hosted-auth imports):**

- **Deterministic Oracle (`legal_relation_candidates(sdk, from_id, to_id=None, *, target_operator_id=None, draft_target=None, context_view=None, visibility=None)`):**
  - Checks `visibility` FIRST on `from_id`, `to_id`, and `target_operator_id` endpoints — failing closed (`not_found`) before inspecting edges or returning summaries (ensuring denied nodes never reach Jev/LLM).
  - **Edge-target mode (`target_operator_id`):** Imports `MITIGATION_MODULATOR_LADDER` directly from `tortoise/weights.py` (4 `decrease` + 3 `increase`; `increase × decisive` absent). Queries operator endpoints `(X, Y)` and any active mitigation for `"Add claim to mitigate / boost relevance of {X} on {Y}"` (or `"Update relevance adjustment"`).
  - **Node-to-node mode:** Normalizes bare `CORE_ALIASED_KINDS` to `core:<k>`, passes `from_label`/`to_label` into `relation_guards.relation_pair_verdict`, walks upward ancestors via `registry.expand_kind(kind)` (excluding bare layer labels) so `dev:doraMetric` inherits `core:indicator`'s `measuredBy`/`hasTarget`, calls `orient_declared_pair`, `declared_write_plan`, and `relation_write._direction_for`.
  - Filters out any predicate where `pack_registry.bare_edge_refusal(pred)` is not `None` (`access`).
  - Inspects existing edges/operators via `ro_query`: enforces closed-mechanism across all **three** mechanisms (`IMPL`, `NAND`, `coherence`) AND `Y serves X` → suppress `X dependsOn Y`.
  - Includes all 4 §8 claim↔claim meanings (`supports`, `mutuallySupportive`, `refutes`, `mutuallyExclusive`) + neutral `related`.
  - Emits canonical plain-English `display_label` (SKOS `prefLabel` / gloss table, zero `opposes`/`challenges`) + sentence preview + `flippable: bool`; prefers `measuredBy` (`"Measured by"`, `auto_selected=True`) for `goal + indicator` / `dev:doraMetric`, and `ownedBy` (`"Accountable owner"`, `auto_selected=True`) for `goal + Subject`; partitions into `primary` (3–4) + `more`.
- **Non-blocking Jev / LLM Suggester (`suggest_relation(candidates, from_summary, to_summary, *, timeout_s: float = 1.5)`):**
  - Skipped (`0` calls) when `auto_selected` is `True` or `len(legal_ids) <= 1`.
  - Claim↔claim → `s2_decision_seam.dispatch_decider()` with `llm_choice.NLI_OFFERED` mapped strictly into `legal_ids`; Object/declared pairs → `s2_decision_seam.relation_choose(...)`; fallback → `llm_choice.as_escalate(confirm_on_write=False)` with `item_id="declared:..."` / `"nli:..."`.
  - Fail-closed exact-match validation (`{"suggested_id": None, "degraded_reason": "..."}` on timeout/out-of-set/missing key).

**TDD Steps:**

1. Write failing tests in `tests/test_15703_relation_candidates.py` (real `pack_registry` loaded from `packs/`): `goal + indicator`/`dev:doraMetric` (`auto_selected`, `"Measured by"`), `goal + Subject` (`ownedBy`), `claim + claim` (4 §8 meanings + `related`, zero `challenges`/`opposes`), `access` excluded, `serves`/`dependsOn` inverse, 3-mechanism (`IMPL`/`NAND`/`coherence`) conflict suppression, 7-step `weights.MITIGATION_MODULATOR_LADDER`, mocked Jev/LLM valid/invented/timeout, and denied `visibility` blocking Jev/LLM calls.
2. Run `uv run pytest tests/test_15703_relation_candidates.py -v` → verify FAIL.
3. Implement `s2_decision_seam.relation_choose` and `tortoise/relation_candidates.py`.
4. Re-run `uv run pytest tests/test_15703_relation_candidates.py -v` → verify PASS.
5. Commit: `feat(sense-making): add ontology relation oracle and Jev/LLM suggester`.

---

### Task 3: Hosted Sense-Making Router (`tortoise/sense_making_routes.py`) & End-of-File Mount

**Files:**

- Create: `tortoise/sense_making_routes.py` (`APIRouter(prefix="/v1")`, keeping all route code out of `hosted_api.py`'s cite-census range and reusable by future `#15905` `selfhost_api.py`)
- Modify: `tortoise/hosted_api.py`:
  1. On existing line `L11806` inside `_session_user_org` (`L11711-11925`, `org = {...}` at `L11805-11852`): perform a **net-0-line** inline edit adding `"membership_role": _membership_role_for(memberships, org_id)` alongside `"org_id": org_id, "tier": ...` (defining `_membership_role_for` in `sense_making_routes.py` or after `L60173`), preserving 0 line shifts above `L32153` and 0 extra DB queries.
  2. At the **very end of `tortoise/hosted_api.py` (after line 60173 — zero line shifts above L60173)**: mount `sense_making_routes.router` via `app.include_router(...)`.
- Test: `tests/test_15703_hosted_api_sense_making.py`

**Hosted authorization & async offload invariants:**

- **Single hosted auth seam (`_authorize_workspace_access(org, action, surface, *, graph_id=None)`):**
  - Uses `Depends(get_current_org_session_ungated)` (dual-auth: Session JWT + API key, honouring `?org_id=`).
  - Calls `_require_scope(org, "graphs:write" if action == "write" else "graphs:read", surface)`.
  - Graph scoping (avoiding `"default"` 404 inside `_data_sdk` → `_assert_graph_owned`):
    - If `org.get("graph_id")` is already set (graph-bound `tk_` key): refuse any differing requested `graph_id` with `403 GRAPH_SCOPE_LOCKED`, and pass `org` unchanged.
    - If org-wide/session credential and `graph_id in (None, "", "default")`: treat as default graph and pass `org` unchanged (never stamping `"graph_id": "default"`, which `_assert_graph_owned` rejects with 404).
    - If org-wide/session credential and real custom `graph_id`: resolve via async `await _resolve_graph_data_namespace(org["org_id"], graph_id)` (404 if `None`; never call sync `_assert_graph_owned` inline) and stamp `"graph_id": graph_id, "graph_namespace": resolved_ns` on `scoped_org`.
  - Enforces fail-closed session write roles (`_DATA_WRITE_ROLES = frozenset({"owner", "admin", "member"})`): if `org.get("membership_role")` is present and not in `_DATA_WRITE_ROLES` (e.g., future `#15824` `"viewer"`), denies writes with `403 INSUFFICIENT_ROLE`.
  - Computes `capabilities = {"can_write": bool}` (included on GET goal/decision responses) and calls `_resolve_read_visibility(org) -> ReadVisibilityPolicy | None` (returning `None` in v1; single `#15824` plug-in point).
- **Async offload & write guardrails:** Open SDK via `_data_sdk_offloaded(scoped_org, attach_projection=True)` with `finally: sdk.close()`, execute reads in `_read_offload` and writes in `_graph_offload`; run `suggest_relation` via `asyncio.wait_for(asyncio.to_thread(...), timeout=1.5)` **after** closing the SDK. All write routes enforce `_check_org_limit_off_loop`, `_require_approved_kind`, `_record_write_op`, `_async_audit(..., actor_user_id=org.get("actor_user_id"))`, and background dream enqueue.

**Routes in `tortoise/sense_making_routes.py`:**

- **Reads (`action="read"`):**
  - `GET /v1/sense-making/search` → `sense_making.search_entities`
  - `GET /v1/sense-making/goals` & `GET /v1/sense-making/goals/{entity_id}` → `list_sense_making_goals` / `goal_cascade_projection` (+ `capabilities`)
  - `GET /v1/sense-making/decisions` & `GET /v1/sense-making/decisions/{decision_id}` → `list_sense_making_decisions` / `decision_argument_graph` (+ `capabilities`)
  - `GET /v1/sense-making/entities/{entity_id}/history` → `sense_making.entity_history_and_sources`
  - `GET /v1/sense-making/indicators/feeds` → composes connected org connectors (reusing `hosted_api` connector store; graceful empty list on self-host) + `config/connector_manifest.yaml` / `demand_tile_inventory()` so UI can bind an indicator to a live feed or hand off to `Settings → Data sources` / `#15900` 48h catalog.
  - `POST /v1/relations/candidates` (`?suggest=true`) → `legal_relation_candidates` + optional non-blocking `suggest_relation`.
- **Writes (`action="write"`):**
  - `POST /v1/relations/link` → optional draft creation via `sdk.create_entity(..., status="draft")`; structural arms call `sdk.link_entities(pred, a, b)` with `direction=None`; epistemic arms mint carrying operators via `sdk.link_entities(mechanism, a, b, operator=True, label=verb, direction=resolved_dir)` (or `sdk._create_operator("coherence", ...)` for `coherence`).
  - `POST /v1/sense-making/goals/{goal_id}/targets` → links existing or creates new `indicator` (with optional feed binding `sourceType`/`feedSlug`) + creates `target` Object (`canonical_comparator`, `threshold`, `dwell`) + links `measuredBy` & `hasTarget` (carrying operators) + explicitly invokes `derived_invalidation` & `goal_judgement.judge_and_record` if readings exist.
  - `PATCH /v1/sense-making/entities/{entity_id}` → inline edit of allowlisted fields (`name`, `description`, `content`, `goalState`, `comparator`, `threshold`, `dwell`) via `sdk.update_knowledge`; if `target` threshold/comparator changes, invokes `derived_invalidation` + `goal_judgement.judge_and_record`.
  - `POST /v1/sense-making/entities/{entity_id}/promote` → `:Point` dispatches to `sdk._promote_point` (honouring batch quarantine & R16 incident operator promotion, 409/422 if blocked); `:Object`/`:Subject` dispatches to `sdk.update_knowledge(status="live")`.
  - `POST /v1/sense-making/entities/{entity_id}/retract` → per-kind canonical dispatch (`#13035` goal coherence): Goal `:Object`/`:Subject` → single atomic call `sdk.update_knowledge(id, status="archived", goalState="abandoned")` (passing either alone raises `ValueError`); non-goal `:Object`/`:Subject` → `sdk.update_knowledge(id, status="archived")`; `:Point` (claims, mitigations, legacy `:Point` goals) → `sdk.update_knowledge(id, valid_until=now_iso)`.
  - `DELETE /v1/operators/{operator_id}` → delegates to `sdk.delete_knowledge(operator_id)` (cleanly removes UI-created epistemic links/operators).
  - `POST /v1/operators/{operator_id}/adjust` → delegates to `sdk._mitigate_operator` (relevance modulation, 422 on `increase × decisive`) or `sdk.adjust_relationship` (4 annotator dims), enforcing one arm per call.
  - `POST /v1/relations/mitigate` → lazy promotion for legacy operator-less direct `:IMPL`/`:NAND` edges: resolves/creates carrying operator via `decide_wiring.resolve_or_create_operator`, **neutralizes superseded direct edge (`direction = '-'`, journaled for replay parity so EP Batch 3 never double-counts)**, and delegates to `sdk._mitigate_operator`.
  - `POST /v1/decisions/{decision_id}/select` → verifies `:Event {eventKind: 'decision'}` and calls `sdk.link_entities(decide_wiring.SELECTION_PREDICATE, option_id, decision_id)` (additive multi-select).
  - `POST /v1/decisions/{decision_id}/promote-option` → ensures `selectedIn`, promotes existing `:Object` option to `live` (or creates `:Object` initiative for a `:Point` option + links `selectedIn -> decision` & `related -> option`), links `addresses` (`IMPL ->`) to `goal_id`, and returns `{initiative_id, workspace_url}`.

**TDD Steps:**

1. Write failing tests in `tests/test_15703_hosted_api_sense_making.py` covering Session JWT auth, `?org_id=`, `membership_role="viewer"` (`can_write=False` + `403 INSUFFICIENT_ROLE`), `graphs:read`-only key, `tk_` `403 GRAPH_SCOPE_LOCKED`, target create/update triggering `goal_judgement`, inline `PATCH`, draft `promote` (`_promote_point` R16 + quarantine), `retract` & `DELETE /v1/operators/{id}`, `promote-option`, lazy-promotion direct-edge neutralization, and `history` + `feeds`.
2. Run `uv run pytest tests/test_15703_hosted_api_sense_making.py -v` → verify FAIL.
3. Implement `tortoise/sense_making_routes.py` and mount at end of `tortoise/hosted_api.py` (`>L60173`) + stamp `org["membership_role"]` in `_session_user_org`.
4. Run `uv run pytest tests/test_15703_hosted_api_sense_making.py tests/test_read_routes_loop_responsiveness.py -v`, `uv run python tools/surface_manifest.py check`, and `uv run python tools/hosted_api_cite_census.py --check` → verify PASS.
5. Commit: `feat(api): add hosted sense-making router with auth seam, target/feed/edit/promote/retract routes`.

---

### Task 4: Shared Sense-Making React Module (`website/apps/dashboard/src/sense-making-ui/`)

**Files:**

- Create: `website/apps/dashboard/src/sense-making-ui/tokens.css`
- Create: `website/apps/dashboard/src/sense-making-ui/vocabulary.js` (canonical plain-English glosses + SKOS `prefLabel` passthrough; zero backend jargon, zero `opposes`/`challenges`, zero `"workspace"` copy)
- Create: `website/apps/dashboard/src/sense-making-ui/SpatialEdges.jsx` (SVG cubic-Bezier connector layer with fanned directional arrowheads, edge-midpoint pills with `+` cue, and dashed amber edge-to-edge mitigation arrows)
- Create: `website/apps/dashboard/src/sense-making-ui/HistoryDrawer.jsx` (expandable **Sources & History** panel rendering `:Source` provenance, revision timeline, reading series, and confidence history / honest unavailable notice)
- Create: `website/apps/dashboard/src/sense-making-ui/GoalCascadeMap.jsx` (3-tier spatial cascade, 3 orthogonal axes, D5 no roll-up, semantic zoom `Overview`/`Balanced`/`Detailed`, `Related` & `Drafts` filters, `has_more_children` cue, multi-parent `parent_contexts` bar on `Zoom ↗`, `related_decisions` handoff, inline Rename/Edit, Publish `draft` → `live`, Indicator & Target + **Connect data feed** modal, promote `Related`, retract/undo with confirmation, and `canWrite` read-only mode)
- Create: `website/apps/dashboard/src/sense-making-ui/DecisionArgumentGraph.jsx` (`Argument Graph` + `All Options` toggle, weighted epistemic signal pills — never `+2/-1` counts — hover/focus-expanding `Support`/`Refute` node docks, edge-attached `Mitigates/Boosts relevance` cards, additive `Choose` + **"Create Initiative under Goal →"** handoff, retract/remove link with Undo toast, `HistoryDrawer`, `ranking_unavailable` banner, and `canWrite` read-only mode)
- Create: `website/apps/dashboard/src/sense-making-ui/ConnectComposer.jsx` (query-first search via `/api/v1/sense-making/search` → entity-first narrowing via `/api/v1/relations/candidates` → instant deterministic chips + non-blocking `?suggest=true` highlight + 1-line sentence preview + `⇄ Flip` + `More relations…` + create-draft fallback; edge mode shows `"Add claim to mitigate / boost relevance of X on Y"` / `"Update relevance adjustment"`)
- Create: `website/apps/dashboard/src/sense-making-ui/InlineCards.jsx` (`DecisionRankingCard`, `GoalCascadeCard`, and compact `EntitySummaryCard` fallback; omits `"Open full map ↗"` when `workspaceUrl` is absent)
- Create: `website/apps/dashboard/src/sense-making-ui/index.js`
- Test: `website/apps/dashboard/src/senseMakingSafety.test.js` (`node --test` static tripwire forbidding `dangerouslySetInnerHTML`/`innerHTML`/`outerHTML` in `src/sense-making-ui/`, leaving frozen 2-rule `eslint.config.js` untouched) + `website/apps/dashboard/src/senseMakingUi.dom.test.jsx`

**TDD Steps:**

1. Write failing `senseMakingSafety.test.js` and `senseMakingUi.dom.test.jsx` covering: 3 orthogonal axes, `absent`/`baseline` never `"50%"`, multi-parent `Zoom ↗`, `related_decisions`, Indicator+Target+Feed picker, `HistoryDrawer`, Decision Argument Graph fanned arrows & edge-attached mitigations, `canWrite={false}` read-only mode (write controls hidden), inline Rename / Publish / Retract + Undo toast, ConnectComposer auto-select & suggestion fallback, zero forbidden jargon, and adversarial XSS inert text rendering.
2. Run `cd website/apps/dashboard && npm test && npm run test:dom` → verify FAIL.
3. Implement `website/apps/dashboard/src/sense-making-ui/` modules.
4. Run `cd website/apps/dashboard && npm test && npm run test:dom && npm run lint` → verify PASS.
5. Commit: `feat(ui): build shared sense-making-ui React components with read-only, feed, and history support`.

---

### Task 5: Hosted Dashboard **`Map`** Tab & Deep-Link Integration (`website/apps/dashboard/`)

**Files:**

- Create: `website/apps/dashboard/src/workspaceRoute.js` (`parseMapHash`, `buildMapHash`, `savePendingMapHash`, `consumePendingMapHash` — matches `#/map/(goal|decision|entity)/:id?graph=:g` and aliases legacy `#/workspace/...`, RFC 3986 `[A-Za-z0-9._~:%+-]+`, `try/catch` `decodeURIComponent`, safe `sessionStorage` auth-bounce restore)
- Create: `website/apps/dashboard/src/workspaceApi.js` (same-origin fetch client over `/api/v1/sense-making/*`, `/api/v1/relations/*`, `/api/v1/operators/*`, `/api/v1/decisions/*` **always appending `?org_id=${encodeURIComponent(orgId)}`** + active `graph_id` + org-switch staleness guard)
- Create: `website/apps/dashboard/src/MapView.jsx` (Goal & Decision selector, graph switcher, shareable URL copy `#/map/(goal|decision|entity)/:id?graph=:g`, threads `capabilities.can_write` into canvas components, non-destructive `403` refusal banner, non-leaking `403`/`404` shared-link state, Day-1 empty-graph CTAs: **"+ Create your first Goal"** & **"Connect Data sources →"**)
- Modify: `website/apps/dashboard/src/main.jsx`:
  - Add `'map'` to `KNOWN_TABS` and wire top-nav **`Map`** button (zero `"workspace"` string anywhere in Overview/Settings/Wizard/Harnesses, keeping `#1997` copy tests 100% green).
  - Add an **"Open Goal & Decision Map →"** link in Overview **outside** `<div className="cards">...</div>` (preserving `overviewSettings.test.js`'s closed 3-child `.cards` whitelist `['OverviewConnectionCard', 'OverviewDigestCard', 'OverviewNextActionCard']`, leaving `<OverviewNextActionCard ... />` props untouched, and using zero `/workspace/i` strings or identifiers inside `main.jsx:12937-12961`).
  - Update `initialTab`, `tabSyncRef` effect, and `onHashChange` to use `parseMapHash` so `#/map/(goal|decision|entity)/:id?graph=:g` (and `#/workspace/...` aliases) survive mount, tab sync, Back/Forward, and `/auth` login bounce.
  - Mount `{tab === 'map' && (...)}` **AFTER** `{tab === 'settings' && team && (` (`>L13027`) or after `tab === 'billing'` (`>L14200`), never between `tab === 'keys'` and `tab === 'graphs'` (`L13084-13353`).
- Test: `website/apps/dashboard/src/workspaceRoute.test.js` (`node --test`), `website/apps/dashboard/src/mapView.dom.test.jsx` (Vitest DOM)

**TDD Steps:**

1. Write failing `workspaceRoute.test.js` (RFC 3986 IDs, malformed `%` rejection, `#/workspace/...` alias, `/auth` bounce restore) and `mapView.dom.test.jsx` (`?org_id=` forwarding on GET & POST, org-switch staleness guard, `can_write=false` read-only mode, `403` banner, Day-1 empty-graph CTAs, `#1997` copy compliance).
2. Run `cd website/apps/dashboard && npm test && npm run test:dom` → verify FAIL.
3. Implement `workspaceRoute.js`, `workspaceApi.js`, `MapView.jsx`, and integrate into `main.jsx`.
4. Run `cd website/apps/dashboard && npm test && npm run test:dom && npm run lint` → verify PASS (`overviewSettings.test.js`, `wizardFlow.test.js`, `harnesses.test.js`, `distBundle.test.js` all green).
5. Commit: `feat(dashboard): integrate Map tab with multi-org deep links, read-only mode, and Day-1 CTAs`.

---

### Task 6: Single-File MCP App (`ui://`) HTML Bundles & Wheel Packaging

**Files:**

- Create: `website/apps/dashboard/src/sense-making-ui/mcp-apps/hostBridge.js` (validates `event.source === window.parent` + JSON-RPC 2.0 `ui/notifications/tool-result` schema + safe `"Open full map ↗"` URL check enforcing `encodeURIComponent` and allowlisted `https://` origin)
- Create: `website/apps/dashboard/src/sense-making-ui/mcp-apps/{decision-card,goal-cascade-card}.html` & `*-entry.jsx`
- Create: `website/apps/dashboard/scripts/build-mcp-apps.mjs` (zero-dep Vite sequential single-file build with `cssCodeSplit: false`, `inlineDynamicImports: true`, and `generateBundle` inliner writing static, tenant-free HTML to `tortoise/ui_bundles/{decision-card,goal-cascade-card}.html`)
- Modify: `website/apps/dashboard/package.json` (add `"build:mcp-apps": "node scripts/build-mcp-apps.mjs"`)
- Create: `tortoise/ui_bundles/__init__.py` (`load_ui_bundle(name: str) -> str` via `importlib.resources`)
- Modify: `pyproject.toml` (`"tortoise.ui_bundles" = ["*.html"]` under `[tool.setuptools.package-data]`) & `MANIFEST.in` (`include tortoise/ui_bundles/*.html`)
- Test: `tests/test_15703_ui_bundles.py` + `website/apps/dashboard/src/hostBridge.test.js`

**TDD Steps:**

1. Write failing `tests/test_15703_ui_bundles.py` (HTML AST check for zero external `<script src>`/`<link href>`/`@import`, `<200 KB`, `pyproject.toml` wheel package-data check) and `hostBridge.test.js` (`event.source` guard, `javascript:` rejection, absent `workspaceUrl` hides link).
2. Run `uv run pytest tests/test_15703_ui_bundles.py -v` → verify FAIL.
3. Implement entrypoints, `build-mcp-apps.mjs`, `tortoise/ui_bundles/__init__.py`, and packaging entries; run `cd website/apps/dashboard && npm run build:mcp-apps`.
4. Re-run `uv run pytest tests/test_15703_ui_bundles.py -v` and `cd website/apps/dashboard && npm test` → verify PASS.
5. Commit: `feat(mcp-apps): build and package self-contained single-file ui:// HTML bundles`.

---

### Task 7: FastMCP 4.2.7 MCP Apps & Deep-Link Wiring (`tortoise/tool_registry.py` & `tortoise/mcp_server.py`)

**Files:**

- Modify: `tortoise/tool_registry.py` (`ToolDefinition`: add optional `app_resource_uri: str | None = None`; `FastMCPAdapter.register_all`: merge `meta={"ui": app_config_to_meta_dict(AppConfig(resource_uri=entry.app_resource_uri))}` into `FunctionTool.from_function(..., meta=...)` — never passing `app=`)
- Modify: `tortoise/mcp_server.py`:
  - Register static tenant-free `@mcp.resource("ui://tortoise/decision-card.html", mime_type=UI_MIME_TYPE, app=AppConfig(csp=ResourceCSP(connect_domains=[], resource_domains=[], frame_domains=[], base_uri_domains=[])))` and `@mcp.resource("ui://tortoise/goal-cascade-card.html", ...)`.
  - Set `app_resource_uri="ui://tortoise/decision-card.html"` on `tortoise_rank_options` and `app_resource_uri="ui://tortoise/goal-cascade-card.html"` on `tortoise_get_entity` (polymorphic: renders Goal Cascade for goals/initiatives, compact Entity Summary card otherwise; **do NOT attach a UI URI to `tortoise_check_confidence`**).
  - **Leave `tortoise_rank_options`, `tortoise_get_entity`, `tortoise_write_question`, and `tortoise_create_entity` handler bodies 100% untouched** (`surface_manifest.py check` & `surface-guard.py` GREEN, 29 tools, 0 digest changes).
  - Inside the dispatch task (**`_scoped_dispatch`** `L1702-1752` and symmetric default-graph path inside **`_await_under_mcp_wait_bound`** `L1849-1887`, right after `await _original_call_tool(...)`), guard with an O(1) `if name not in _UI_ENRICHED_TOOLS: return result` fast-path (preserving the 1.5 ms overhead budget in `tests/test_transport_wait_bound.py`), skip enrichment whenever `result.is_error`, payload is non-`dict` (e.g., `tortoise_get_entity(type="events")` list), or `_returned_safe_failure(payload) is not None`, and otherwise run offloaded `asyncio.to_thread` enrichment while `graph_ref` ContextVars and `_WAIT_BOUND_DEADLINE` are active (passing hosted `_resolve_read_visibility` and strictly control-plane `_current_graph_id.get()` — never `_current_graph_namespace.get()`):
    - Attach `_meta["ui"]` (including `workspaceUrl` when hosted or `TORTOISE_DASHBOARD_URL` is configured; `None` on unconfigured self-host stdio) via `result.model_copy(...)`, preserving `_meta["tortoise"]` and `InputRequiredToolResult`.
    - When `workspace_url` is non-None on `tortoise_rank_options`, `tortoise_get_entity`, `tortoise_write_question` (`#/map/decision/<decision_id>`), and `tortoise_create_entity` (goals/initiatives/entities), append 1 concise additive `workspace_url` key (~15 tokens) by updating **both** `structured_content` and `content[0].text` JSON via `model_copy`, while keeping every existing JSON field unchanged and keeping all heavy visual payloads strictly inside `_meta["ui"]`.
- Test: `tests/test_15703_mcp_apps.py`

**TDD Steps:**

1. Write failing tests in `tests/test_15703_mcp_apps.py`:
   - `list_tools()` == 29; `tortoise_rank_options` & `tortoise_get_entity` advertise `meta.ui.resourceUri`; `tortoise_check_confidence` has none.
   - `list_resources()` & `read_resource()` serve both `ui://` bundles with `UI_MIME_TYPE` and deny-all `ResourceCSP` (including over `create_http_app()` with `OrgResolutionMiddleware` for `graphs:read`-only keys, rejecting `deleg=0` keys without data scopes `403`).
   - `tortoise_rank_options` (default + explicit `graph="<custom>"`) preserves all existing JSON fields + adds `workspace_url` (using control-plane `graph_id`, never storage namespace; omitted in unconfigured self-host stdio) + attaches graph-scoped `_meta["ui"]` alongside `_meta["tortoise"]`; bound-key cross-graph calls and errors attach zero `_meta["ui"]`.
   - `tortoise_get_entity` emits `kind: "goal_cascade"` for goals and `kind: "entity_summary"` for plain claims.
2. Run `uv run pytest tests/test_15703_mcp_apps.py -v` → verify FAIL.
3. Implement `tool_registry.py` and `mcp_server.py` wiring.
4. Run `uv run pytest tests/test_15703_mcp_apps.py -v`, `uv run python tools/surface_manifest.py check`, and `uv run python tools/surface-guard.py` → verify PASS.
5. Commit: `feat(mcp): wire ui:// MCP Apps and deep links with zero surface drift`.

---

### Task 8: End-to-End Live-Graph, Role & Security Verification

**Files:**

- Create: `tests/e2e/test_15703_sense_making_ui.py` (Playwright E2E booting built `website/apps/dashboard/dist/` against live local `hosted_api` + embedded FalkorDB seeded with a 3-level Goal Cascade, an Open Decision with `mitigated_by`, a neutral `related` item, an unmeasured goal, SKOS `:Concept` nodes, and an XSS-payload claim)

**Verification Scenarios (coarsest sensible grain per `AGENTS.md`):**

1. **Goal Cascade journey:** Load `#/map/goal/<id>` → assert 3-tier map + 3 orthogonal axes + SKOS isolation, zoom into initiative (`parent_contexts` pinned), create indicator + target (`comparator`/`threshold`) + bind feed, inline rename, publish draft, promote `related`, open Sources & History drawer, verify zero console errors and zero backend jargon.
2. **Decision Argument Graph & Promote journey:** Load `#/map/decision/<id>` → assert weighted options (no `+2/-1` counts), open Argument Graph, click `+` on a supporting line → mitigate relevance, verify live recalculation, choose option, click **"Create Initiative under Goal →"** and verify navigation to `#/map/goal/<goal_id>`.
3. **Read-only role, XSS, Unmeasured honesty & strict CSP:** Verify `viewer` session renders read-only UI (`canWrite=false`), adversarial `<script>`/`<img onerror>` renders as inert text, unmeasured goal renders `"Unmeasured"`, and `ui://tortoise/decision-card.html` under `Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'` renders live `postMessage` payload with zero CSP violations and zero network requests.

**TDD Steps:**

1. Write `tests/e2e/test_15703_sense_making_ui.py`.
2. Run `uv run pytest tests/e2e/test_15703_sense_making_ui.py -v` and fix any discovered integration defects.
3. Run full targeted verification sweep:
   - `uv run pytest tests/test_15703_*.py tests/test_read_routes_loop_responsiveness.py tests/test_14592_read_parity.py tests/test_pages_bindings.py -v`
   - `uv run python tools/surface_manifest.py check && uv run python tools/surface-guard.py && uv run python tools/sdk_privatise.py --check && uv run python tools/hosted_api_cite_census.py --check`
   - `cd website/apps/dashboard && npm run build:mcp-apps && npm test && npm run test:dom && npm run lint`
4. Commit: `test(e2e): add Playwright E2E, read-only role, and strict-CSP XSS verification (#15703)`.

---

## 6. Execution Mode & Delivery Strategy

- **8 tasks** — fits **Subagent-Driven Execution** across a clean 2-PR stack:
  - **PR 1 (Backend — Tasks 1–3):** `tortoise/sense_making.py` + `tortoise/relation_candidates.py` + `tortoise/sense_making_routes.py` (mounted at end of `hosted_api.py`).
  - **PR 2 (Frontend & MCP Apps — Tasks 4–8):** Shared `src/sense-making-ui/` + Dashboard **`Map`** tab + single-file `ui://` bundles + FastMCP 4.2.7 wiring + Playwright E2E.
- **Self-hosted UI follow-up:** Self-hosted web UI serving stays scoped to `#15905` (which can mount `tortoise/sense_making_routes.py` directly once ready).
- **Mandatory before starting implementation:** Create an isolated git worktree off clean `main` (never implement inside the dirty hub checkout).
