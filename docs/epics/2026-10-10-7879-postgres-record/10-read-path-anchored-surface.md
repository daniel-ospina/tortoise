---
title: "The anchored read surface — which reads the record serves (#7970, interface D)"
type: plan
domain: engineering
doc_status: decided
created: 2026-10-24
updated: 2026-10-24
subjects.team: epistemic-team
aboutSubjects: Tortoise Postgres record
aboutObjects: "epic #7879, issue #7970, record_serve.py, STORAGE-ARCHITECTURE.md, hosted API"
---

# W8 — the read path: which anchored reads the record serves

**Decision record for [#7970](https://github.com/daniel-ospina/tortoise/issues/7970)** · epic
[#7879](https://github.com/daniel-ospina/tortoise/issues/7879) · scope item 4 · interface **D** ·
recorded **2026-10-24**.

`#7970` asks one question and this document answers it as a registry in code, not as prose:
*"which of the 697 anchored / 377 whole-graph Cypher sites are served by Postgres directly."*
The artifact is `tortoise/record_serve.py`; its `ANCHORED_READS` table is the answer, and
`tests/test_record_serve.py` pins the table (served reads carry a parity rule; exclusions carry a
reason — a served read without one, or an exclusion without one, is refused at construction).

## 1. The decision, and the three properties that make it an anchoring

**Served — the anchored class: the read NAMES one node, so the record can answer it by its own
interface-E coordinate** (`Point → id`, `Subject`/`Object → id` — they keyed `name` until #9881 —
`Source → id` (until #15735 it was `url`, which is now the lookup property),
`Event → id` (until #15734 it was `eventId`, which is now the
mirrored read alias), `Session → id`; `public.node_identity` is the contract and
`record_projection.key_properties` is its reader, so no consumer should hard-code this list):

| read | the cache-side shape it replaces | where it is reachable |
|---|---|---|
| `point-by-id` | `MATCH (n:Point {id:$id}) RETURN properties(n)` | `GET /v1/points/{id}` |
| `node-by-key` | `MATCH (n:<Label> {<key>:$key}) RETURN properties(n)` | **WIRED as of `#15546`** — it is the fetch a `residency_router` `fetch-record` route performs, and `TortoiseSDK._recall_subgraph`'s seed resolution is its first production consumer (a seed the cache could not see is read by coordinate and returned labelled `residency: "faulted-in"`). The router's decision, this read's fetch — one of each. ⛔ **The consumer is scoped to `ENTITY_UNION_LABELS` (`Point`/`Object`/`Subject`), NOT to every label this read can address** — the parity rule this cell states below is why: `Event` (the #15940 gap — #9721 closed only `eventKind`) and `Source` (a bare id cannot address its `url` key, `ENTITY_UNION_ADDRESS_RESIDUALS`) are read here but not yet WIRED by that consumer, and a seed naming one of them keeps its pre-#15546 answer. Wiring a label is a parity decision, not a loop bound. ⚠️ **its parity claim is measured for `Point` only**: a record-sourced `:Event` that a producer under-filled loses the fold's `ON CREATE` defaults — **PER COLUMN**, not as a fixed count. ⛔ **#9721 CLOSED the ONE name the row can DECIDE** — the ONTOLOGY §4.5-REQUIRED `eventKind` (`cache_projection.FOLD_ON_CREATE_DEFAULTS`, parity-pinned and measured on a live engine), which `parity_difference(label='Event')` now EXPLAINS rather than reddening. The residual is the names the label's OTHER record-producing writers never write, so a NULL column cannot tell them apart from the fold's own default: `subject`, `object`, `startedAt`, `participants`, `format`, with `classificationLevel` sequenced behind them — **#15940**. ⚠️ `id` was in #9721's original list and is never losable: #15734 made it the Event's contract key and a NOT-NULL column (`chk_event_node_key_is_contract_key`). "Served" must therefore not be read as "parity proven for every label"; a consumer wires a label only after the parity rule comes back clean on it. |
| `entity-union-by-id` (`tortoise_get_entity(<id>)` → `TortoiseSDK.get_entity`) | the bare by-id UNION as the cache resolves it: `Point/Subject/Object {id:$v}`, `Event {eventId:$v}`, `Source {id:$v}` **and** `{url:$v}` (`_RESOLVE_BRANCHES`, deduped to `ENTITY_UNION_JURISDICTION`) | **the live MCP entity door** (#13093). Served only for `record_serve.ENTITY_UNION_LABELS` (`Point`, `Subject`, `Object`) — the labels whose record row reproduces the cache answer — and it ABSTAINS (`residency: "not-hot"`) rather than claiming an absence it cannot establish. ⛔ `record_serve.entity_coverage_complete()` is therefore **`False` today** on two separately-declared facts: the parity gaps (`Event` — #15940, `Source` — #9710) and `ENTITY_UNION_ADDRESS_RESIDUALS` (`Source` — the cache resolves one by `id` *and* by `url`, the record only by `url`; #13351, #13347). Consequence, stated so no operator reads it as a bug: on an armed deployment every absent NAMED id answers a TRUTHY `not-hot`, and the `{}` arm stays unreachable until BOTH facts are repaired |

**Not served, each with its reason in the same table** — an exclusion that does not say why is
indistinguishable from an omission:

| excluded | why |
|---|---|
| `anchored-neighbours` | the cache's answer includes operator nodes and an `idx` convention a record row cannot reproduce without re-deciding it. Pinning parity to an answer this unit cannot show is the same one would freeze a decision it has not made. (**#6976** — an operator-hop requirement that returned `[]` for points that had edges, fixed by **#8991** — is the historical member of this defect family, and the reason the anchor must bind or fail.) |
| `anchored-ep-scalars` | `confidence` / `ep_*` / `posterior_*` are **recomputed from the structure** (§2.0 clause (a), §17.5) and the schema refuses them as columns AND as `props` keys. |
| `internal-accessor` (`TortoiseSDK.get_point`) | write paths call it **mid-write**; a record-served answer would read a store the same write has not finished projecting. Its caller-facing surface is `tortoise_get_entity(id, type="point")` (`tortoise_get_point` is its **retired** alias, `tool_registry.RETIRED_USE_INSTEAD`), which was not wired because an MCP call carried no hosted org credential from which to resolve a record tenant — it does now (#9192/#10025/#10046 install the tenant ambiently via `mcp_auth._record_tenant_scope`), so since **#12941** that route honours this seam through the accessor's **opt-in** caller-facing form (`get_point(..., served_out=…)`); the ACCESSOR stays cache-only because of the mid-write hazard above, and no write path passes the sink. |
| `entity-accessor` (`TortoiseSDK._get_entity`, the SDK's **INTERNAL** accessor) | a **second** internal accessor with the **same** mid-write hazard (`_get_entity` echoes a written entity back at **two** write sites — a write echo and a post-write read-back — plus the read accessor's own delegation). Excluded for the same reason as `get_point`, and named separately because it is a different accessor. ⛔ **THIS ROW IS ABOUT THE ACCESSOR, NOT THE DOOR, SINCE #13093**: the caller-facing bare `tortoise_get_entity(<id>)` → `TortoiseSDK.get_entity` is now **SERVED** by `entity-union-by-id` (`record_serve.read_entity`, with `_get_entity` as its cache side), while `_get_entity` itself stays cache-only because the write echoes and the internal read paths (`derived_invalidation`, `goal_judgement`, which pass `cache_only=True`) must not be handed a truthy `{"residency": …}` where they test `or MISSING`. The split is declared at the CALL SITE rather than by a second method name, so an interception by name keeps working. ⚠️ `tortoise_get` is **not** a separate escape: it is a by-id dispatcher, and `tortoise_get(id, type="point")` lands on the point accessor, so it carries a coordinate and is covered here — only a list-shaped call has none. See the registry entry for the SERVED door's own coverage rule (#13093/#15940/#9710 and the `Source` address residual). |
| `selfhost-endpoint` (`GET /points/{id}` in `selfhost_api.py`) | a **second** caller-facing anchored read. Not wired: the record tenant it needs is resolved from a hosted org credential, and the selfhost surface presents none — that needs its own tenant decision, not a copy of this one. |
| `auto-detect-by-id` (the RETIRED bare form `tortoise_get(<id>)` — ⚠️ the LIVE `tortoise_get_entity(<id>)` does NOT reach it, it goes to `TortoiseSDK.get_entity` above) | resolves across five labels with Point priority then an AgentSession lookup, on the cache — a coordinate, but not ONE label's, so a record answer would have to re-decide the resolution ORDER before it could claim parity. A LIVE read-your-writes gap (#12941), filed as such rather than absorbed by a parity claim nothing measures. |
| `session-accessor` (`tortoise_get_entity(id, type="session")` → `TortoiseSDK.get_session`) | a session, down **two lanes in different states**: the indexed AgentSession `:Event` by `session_id` (cache), and the durable `:Session` node (`_read_captured_session`) whose session row is cached but whose **turns already come from both stores** — `_record_turn_answer` → `record_read.session_turns`, union-merged ahead of the graph copy (#3557/#10000). ⛔ Not a missing record capability, and NOT an `:Event` parity job for that lane: a **placement** question about which reader owns the session row (#12941). |
| `whole-graph` (the 377 sites) | no coordinate ⇒ a record answer cannot be shown to be the same SET. Out of this unit's scope by the issue's own wording. |

The three properties that make "no silent fallback" structural rather than remembered:

1. **`read_node` takes no cache handle.** Its signature is `(conn, org_id, graph_id, label, key)`,
   and the module imports no graph driver (pinned by AST, not by grep over prose). ⚠️ The
   **endpoint** must hold the same property, and it did not at first: the route built its data SDK
   *before* reading the mode, and `_data_sdk` runs `_assert_graph_owned`, whose probe failure is a
   **403 GRAPH_NOT_FOUND** — an impairment answered as absence. `record` mode now constructs **no**
   handle at all, so it makes zero cache calls and the epic's *"answers from Postgres with the graph
   engine stopped"* is true of the shipped route and not only of `serve_point`. `off` and `prefer`
   still construct through the #3498 seam (`_data_sdk_offloaded` — pool slot, wait bound, fail-closed
   503); `prefer` additionally **captures** a construction failure and re-raises it only when the
   cache is actually needed, so a stopped graph cannot make the lenient mode answer 403 before the
   record is asked. Pinned by `test_record_mode_builds_no_cache_handle_at_all` and
   `test_prefer_answers_from_the_record_when_the_cache_cannot_be_opened`.
2. **The anchor must BIND.** The row query carries `org_id` + `graph_id` + `node_key` and asks for
   **two** rows; a second row means the predicate did not restrict and raises `AnchorDidNotBind`.
   The cache's own version of this class had no tell at all — #6976 returned an EMPTY list for
   points that had edges (an operator-hop requirement; fixed by #8991). Here the tell is an
   exception an operator sees, and it is deliberately not downgraded to a warning.
3. **A fallback is a named, counted event — on every answer, a 404 included.** `TORTOISE_RECORD_SERVE` has exactly three modes:
   `off` (default — the cache answers; this module is imported, because it owns the flag's parsing
and the caller must not re-parse it, but it is never *consulted*: no connection, no query, no
field),
   `record` (the record answers or the read RAISES; the cache callback is never invoked),
   `prefer` (record first; an outage or a miss falls back, and the answer carries
   `servedFrom` + `fallbackReason` while `fallback_counts()` counts it).

The attribution (`servedFrom` / `fallbackReason`) rides **every armed response**, including **both
404 arms** (no such point, and the retracted tombstone) — a 404 is an *answered* read, and a
fallback whose cache also held nothing was counted (`fallback_counts()`); hiding it there would be
the invisible fallback the design forbids. In `off` mode the detail is the plain pre-#7970
string — no wrapper, no keys — and a test pins that too.

**S4/S5 — the PARITY half, plus (since #12941) the anchored read's own `not-hot`.** The issue's
S4/S5 clause has two halves: *"a read answered from the record must return the same answer as the
cache path"* (**this unit**, §2 below) and *"a read for a non-resident node must return `not-hot`,
never empty"*. The second half was the SEARCH path's (`GET /v1/search`, `#7952`/`#7953`) and this
unit did not touch it; **#12941** gives the anchored point read its own verdict, from one rule in
`record_serve` — **and there are TWO rules, which must not be generalised from each other**: a
SINGLE-LABEL anchored read (this unit's point route) calls an empty answer an established absence when the
record answered it (`served_from == "record"`) or was successfully ASKED first (`record-miss`, the sole
member of `RECORD_ANSWERED_REASONS`) — **no coverage test applies**, because a point's coordinate names one
label and the record either holds that Point or it does not; every other fallback reason means nobody who
could see the node was consulted, and the answer carries `residency: "not-hot"`
(`ServedAnswer.absent_wire`, deliberately a separate method from `as_wire` whose key set is pinned). The
bare **entity UNION** (`entity-union-by-id`, #13093) adds a second, separate condition on top:
`record_serve.entity_absent_wire` answers `{}` only when `absence_established` **AND**
`entity_coverage_complete()` — because a bare id can name any of five labels and a record `no row` settles
only the ones that read serves, so the union abstains while `Event`/`Source` lack parity
(#15940 / #9710) and can
never claim an absence while a `Source` can be named by a bare `id` the record addresses by `url`
(#13351). ⛔ The coverage clause belongs to the UNION door only: adding it to a single-label read would turn
every point 404 into `not-hot`, and dropping it from the union re-opens #13093. The record path's own mirror is unchanged
and still pinned by test: **an impaired record is 503, never 404** — *"the record could not be
asked"* is not "no such point".

`node_key` is the anchor column, not the property column: it is the primary key (indexed) and the
schema's own CHECK pins it to the label's key property (`chk_point_node_key_is_contract_key` and its
siblings). The record row becomes graph properties through **`cache_projection.node_from_row`** —
the cache projection's own row→property map — so the two directions cannot drift about what a column
is called.

## 2. Parity, measured on real stores

`record_serve.parity_difference(cache_props, record_props, label=…)` is the rule: a field the cache
answers and the record does not is **explained** only by one of the FOUR declared asymmetries — the
schema's refused set, a fold `ON CREATE` default, the `#10853` decline (an EPISODIC Source's
`summary`/`_searchText`) or the `#10394` NOT-PROJECTABLE class (`cache_projection.CACHE_FORBIDDEN_COLUMNS`);
anything else reddens, and so does a field the record answers that the
cache does not. A field both sides carry is **always** compared, refused name or not — that is what
keeps the endpoint's own `content_hash` re-derivation honest.

Measured 2026-10-24 on Postgres 16 (record) + a live FalkorDB (cache), the point created by the
production SDK and written to the record by the production projection (`record_projection.replay`):

```text
PARITY MEASUREMENT {"cache_fields": 11, "record_fields": 8,
  "diff": {"clean": true, "changed": [], "invented": [],
           "unexplained_missing": [],
           "explained_missing": ["content_hash", "ep_dirty", "ep_dirty_at"]}}
```

The three absences are exactly the refused names the live point carried; nothing is unexplained.
`S9` — the same read with the cache copy **destroyed** (`DETACH DELETE`, then a cache callback that
raises if touched at all):

```text
S9 {"fields": ["content","createdAt","id","is_operator","key","pointKind","status","updatedAt"],
    "read": "point-by-id", "served_from": "record"}
```

**The differences on a record-served answer, all disclosed at the endpoint**: `content_hash` is
**re-derived** with the writer's own function (#2795 D2 — the schema refuses it as a column), and
**every other name the schema refuses as derived is ABSENT rather than recomputed** — `confidence`,
`ep_*`, `posterior_*`, `version`, `inherited_at`, `c_cal`, `baseline_set`, `lastDreamedAt`, `reason`,
and the EP dirty flags (`ep_dirty`, `ep_dirty_at` — the cache's own fold state, so a record-served
answer must not claim to know it, §17.5). The set is `cache_projection._refused("point")`.

⚠️ **`confidence` is the load-bearing member of that set**, because it is a supported field of this
very route: `off` mode round-trips it (#4032), and the arm this unit adds does not. `servedFrom` says
which STORE answered, never which FIELDS it could not — so the omission is named in
`hosted_api.get_point`'s docstring (where an operator arming the mode reads it) and pinned by
`test_an_armed_read_drops_the_refused_names_the_cache_answer_carries`. Re-deriving it instead is
what §17.5 forbids at this layer.

## 3. Mutation arms — the guards, and the edits that turn them RED

Run 2026-10-24 against `tests/test_record_serve.py` (53 tests, re-derived with `pytest --collect-only`; the file declares no `skip`/`xfail`) and the live file (2 tests):

| edit | result |
|---|---|
| drop `graph_id` from the anchor predicate | 2 RED (`test_the_anchor_predicate_is_in_the_sql`, `…_table_and_key_come_from_the_schema…`) |
| drop the `LIMIT 2` bind refusal | 1 RED (`test_the_anchor_must_bind`) |
| let `record` mode fall back on **both** failure arms | 3 RED (`test_an_unreadable_record_is_not_an_absence[failure0/1]`, `test_the_endpoint_never_turns_an_impaired_record_into_404`) |
| endpoint answers **404** for an impaired record | 1 RED (same endpoint test) |
| `parity_difference` explains every absence | 1 RED (`test_parity_reddens_on_an_unexplained_absence`) |
| **LIVE**: the record answer silently drops `key` | 1 RED (live parity: `unexplained_missing: ["key"]`) |
| the endpoint builds a cache handle in `record` mode | 1 RED (`test_record_mode_builds_no_cache_handle_at_all`) |
| `open_record` raises with the connection open | 1 RED (`test_open_record_closes_the_connection_when_the_bound_fails`) |
| a misconfigured DSN is reported as an outage | 1 RED (`test_a_misconfigured_dsn_is_structural_not_an_outage`) |
| a projection refusal is downgraded to a fallback | 1 RED (`test_an_unprojectable_record_is_structural_not_a_fallback`) |
| the `:Event` parity bound is dropped from the registry | 1 RED (`test_node_by_key_parity_is_declared_measured_for_point_only`) |
| a tenancy misconfiguration is downgraded to a fallback | 1 RED (`test_a_misconfigured_tenancy_is_structural_not_a_fallback`) |
| a permanent missing tenant is answered 503 | 1 RED (`test_a_credential_without_a_record_tenant_is_a_fault_not_an_outage`) |
| `off` mode overwrites a stored `servedFrom` | 1 RED (`test_off_mode_leaks_no_attribution_and_keeps_a_stored_name`) |
| `prefer` lets the handle-construction failure PROPAGATE instead of capturing it | 1 RED (`test_prefer_answers_from_the_record_when_the_cache_cannot_be_opened`) |
| a permanent missing tenant is counted as an outage | 1 RED (`test_prefer_counts_an_unresolved_tenant_under_its_own_reason`) |
| a tenancy misconfiguration escapes the endpoint | 1 RED (`test_the_endpoint_answers_500_for_a_tenancy_misconfiguration`) |
| the documented interface-E coordinate drifts from the schema reader | 1 RED (`test_the_documented_coordinates_match_the_schema_reader` — #9881 moved `Subject`/`Object` from `name` to `id`) |
| the endpoint's docstring claims the record-served differences are exactly two (the pre-fix text: `content_hash` + the EP dirty flags, omitting `confidence`) | 1 RED (`test_an_armed_read_drops_the_refused_names_the_cache_answer_carries`) |
| the tenant-unresolved fallback arm counts BEFORE the cache answers | 1 RED (`test_the_unresolved_tenant_arm_counts_only_when_the_cache_answers`) |

## 4. What this does not decide, and where the decision could overturn it

* **§2.0 still governs the default.** `TORTOISE_RECORD_SERVE` is OFF, the FalkorDB limit stays high,
  and no query has to read both stores (§2.0: *"for now we keep the limit in falkor high so we don't
  need to rush"*). This unit builds the **capability** the epic's acceptance names — *"a read path
  answers from Postgres with the graph engine stopped"* — as an **opt-in arm**, not by re-plumbing the
  1,074 sites. Nothing here widens the read path beyond the two named reads. **THE ARMING SURFACE IS
  `docs/infra-runbook.md` → §"Arming the READ path — `TORTOISE_RECORD_SERVE`"**: the three modes
  (`off` default · `prefer` recommended · `record` strict), **`TORTOISE_RECORD_DSN` as a HARD
  PRECONDITION** (arming without a resolvable DSN is a structural `RecordServeError` — a 500 on every
  read, *not* a fallback), the latency consequence (record-first ⇒ a Postgres round trip per read), and
  the fact that unsetting restores today's behaviour byte-for-byte. ⚠️ **`prefer` is RECORD-FIRST, not
  "cache when warm"** — `_from_record()` runs before any cache consult; the `OVERRIDES:` line on
  #12941 records that decision, so a later lane reading the issue cannot re-derive the opposite.
* **A record miss is an absence; a record OUTAGE is not.** That asymmetry is the mirror of §17.2:
  the record is authoritative, so a miss there is a real absence — **but only where the record is
  complete**, which is a deployment fact, not a property of this code. `record` mode asserts it;
  `prefer` mode does not and pays for the doubt with a named, counted fallback. The endpoint answers
  **503** (never 404) for an impaired record, pinned by test. Two arms are NOT
  impairments: (a) a credential that resolves no record tenant — a permanent
  PER-CREDENTIAL fact, not a fault: `record` mode answers **500** because it has no
  cache branch, while `prefer` mode falls back and names it
  (`record-tenant-unresolved`, the third of the SIX reasons — the other two are
  conditions of the READ LANE rather than of the record: `record-read-lane-refused`, the
  submission never ran so the record was never asked, and `record-read-bound-miss`, the
  submission ran and did not answer inside the lane's bound; the sixth is the entity
  union's own coverage reason, `record-label-not-served` — the fallback NAMES a coverage
  problem rather than being caused by one: `_miss_reason()` branches on
  `entity_coverage_complete()` alone and is handed no label, so a miss on a label that IS
  served names it too (#13093). Coverage itself is TWO facts — parity (#15940 `Event`, #9710 `Source`; AND
  `Source`) and addressability (#13351: `Source` only, on top of that parity gap) — and
  neither alone clears it; the REASON is what is named and counted in `prefer` and absent
  in `record`); (b) a
  role/GUC misconfiguration, which refuses **structurally** (500) in both armed
  modes instead of being counted as `record-unavailable` — an ops reason for a
  value problem.
* **`prefer` never lets the cache's availability decide whether the record is
  asked.** It constructs NO cache handle up front (#10602 review): the handle is
  built on the CONSTRUCTION lane only once the record has not answered, and a
  record-served read therefore opens no projection at all — a stopped graph
  cannot answer `403 GRAPH_NOT_FOUND` before the record is consulted, and a cold
  open never sits in front of the record consult (`_get_proj()` is reached only
  on the fallback arm). `off` keeps constructing eagerly, because there the cache
  IS the only answer.
* **"Armed but no DSN" is a misconfiguration, not an outage.** An armed serve mode
  with no `TORTOISE_RECORD_DSN` never becomes armed by retrying, so it refuses
  structurally (500) like a malformed DSN — `prefer`'s "still incomplete" case is
  a record that ANSWERS with no row (`record-miss`), not one that was never armed.
* **The fallback counter has no EXPORTER yet.** `fallback_counts()` is a process-local dict and
  nothing outside the tests reads it, so the "count it, so it is measurable" argument currently
  reaches the caller through `servedFrom`/`fallbackReason` on the wire — a caller CAN see a fallback —
  but an operator cannot alert on a rate. A metric emit belongs with the deployment that arms the mode,
  and it is named here rather than left to be assumed present.
* **Not built here, named so the absence is visible:** a CLI verb (the FOUR record verbs that exist — `record-reconcile`, `record-backup`,
  `record-restore` and `record-text` — are the precedent; `record-backup`'s
  "artifact already durable" convention and `record-text`'s exit-3-vs-2 split are
  the relevant precedents for a record-READ verb); connection pooling for the endpoint's
  per-request record connection; `anchored-neighbours`; parity for any label other than `Point`
  (**#15940** — `:Event` loses the create defaults its other writers never set; #9721 closed `eventKind`); a **cross-store CI lane** — the live
  parity and S9 legs need Postgres *and* FalkorDB, and no job provides both, so **both legs skip in
  every CI leg today** and the file is registered only so it is classified
  (`.github/actions/postgres-provision` exports no graph URI by design, #9551). It must be run by
  hand on a lane with both stores armed; do not read a green CI run as this file passing.
