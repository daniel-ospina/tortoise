---
title: "Ingest Contract — Bundle Ingest & tortoise_ingest"
type: engineering
domain: platform
doc_status: live
created: 2026-08-13
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-ingest, tortoise-mcp
---

# Ingest Contract (`POST /v1/graphs/{graph_id}/ingest`, `sdk.write_knowledge_batch`, and `tortoise_ingest`)

Tortoise provides two complementary ingest surfaces:

- **Structured bundle ingest** (`POST /v1/graphs/{graph_id}/ingest` over REST, `sdk.write_knowledge_batch(...)` in Python, or `tortoise_write_tool(name="commit_subgraph", arguments={"bundle": ...})` over MCP) writes a complete bundle of **points, entities, sources, and connections** in a single validated call with deterministic zero-mutation Phase-1 validation and `batch_id` tracking.
- **Unstructured & agent MCP ingest** (`tortoise_ingest(...)`) extracts and ingests knowledge from plain text / Markdown (`text=`), documents or spreadsheets (`content_base64=`), URLs (`url=`), conversation turns (`conversation=`), or structured items (`items=`).

This document is the customer contract for structured bundle ingest: bundle shape, worked examples with exact response payloads, warning keys, error codes and retry actions, quota semantics, promotion rules, and recovery tools.

Related docs:

- [Hosted quickstart](quickstart-cloud.md) — sign up, API key, MCP and REST setup.
- [Self-hosted quickstart](quickstart-selfhosted.md) — Docker Compose, `TORTOISE_DB_URI`, and transport modes.
- [Canonical Ontology](ONTOLOGY.md) — entity types, SKOS taxonomy, operators, and edge vocabulary.
- [Expansion Packs](EXPANSION_PACKS.md) — custom kinds, topics, pipelines, and relation declarations.

## 1. Quickstart & authentication

- **Hosted:** Use `https://api.premiselabs.co` with `Authorization: Bearer tt_<key>` (or a graph-scoped `tk_<key>`). Structured bundles post to `POST /v1/graphs/{graph_id}/ingest`; MCP agents connect to `https://api.premiselabs.co/mcp/` and call `tortoise_ingest(text="...", title="...")`.
- **Self-hosted:** Run the Docker Compose stack (`docker compose up -d`) or local daemon (`TORTOISE_DB_URI=docker://:<password>@localhost:6379/tortoise`).

| Variable | Purpose |
|---|---|
| `TORTOISE_API_KEY` | Hosted or self-hosted HTTP authentication. Leave unset for local stdio MCP (stdio cannot carry auth headers). |
| `TORTOISE_DB_URI` | Self-hosted FalkorDB URI (`docker://`, `redis://`, or `rediss://`). |

## 2. Worked first bundle

### 2.1 Bundle shape

Over REST the bundle is wrapped in the request body: `POST /v1/graphs/{graph_id}/ingest` takes `{"bundle": {...}, "granularity": "bulk", "promotion_policy": "gated"}` (the graph is the URL path segment and the tenant is the credential; `granularity` and `promotion_policy` default to `bulk` and `gated`). For MCP, pass `promotion_policy` alongside `bundle` in `arguments`. The default is `gated`. Use `auto` for live evidence in the decision graph. In Python, `sdk.write_knowledge_batch(bundle, granularity="bulk", promotion_policy="gated")` takes the bundle directly.

```json
{
  "points": [
    {"ref": "pA", "kind": "statement", "content": "A implies B"},
    {"ref": "pB", "kind": "statement", "content": "B"}
  ],
  "entities": [
    {"type": "subject", "name": "ACME Corp"},
    {"type": "event", "name": "Deploy #4812", "eventKind": "occurrence"}
  ],
  "sources": [
    {"ref": "src1", "url": "https://example.com/report.pdf", "sourceKind": "document"}
  ],
  "connections": [
    {"from": "pA", "to": "pB", "operator": "IMPL", "label": "supports",
     "direction": "->"},
    {"from": "pA", "to": "src1", "relation": "extractedFrom"}
  ]
}
```

Bundle rules:

- **`ref`** is a unique, bundle-local label usable in `connections[].from` / `to`, entity props (`authoredBy`, `aboutPoint`), and `extractedFrom`. It is never stored as a node property.
- **Connections** carry **exactly one** of `relation` (a plain structural edge) or `operator` (an epistemic mechanism: `IMPL`, `NAND`, or `coherence`), plus optional `label`, `direction`, `mitigation`, or `reify`.
- **Direction values** accept `->` (source → target), `<-` (target → source), `<->` (mutual), and `-` (no confidence transfer), as well as aliases `unidirectional` (`->`) and `bidirectional` (`<->`).
- **Endpoint-aware routing:** Any `IMPL`/`NAND` connection whose endpoints include a `:Point` is automatically operator-mediated (pass `reify: true` to declare that explicitly). Operator-less direct edges are used only for non-Point pairs (`Object`, `Subject`, `Event`) and are the only ingest connections that accept edge-carried `confidence` or `weight` attributes.
- **Multiple targets (`to` as a list):** Supported on operator-routed connections (including any Point-bearing pair, or non-Point pairs with `reify: true` / `mitigation`). Duplicate entries pointing to the same target are collapsed and reported via `duplicate_target_deduped`.
- **Choice sets** use `{"source": "decisionRef", "word": "mutuallyExclusive", "members": ["first", "second"]}` in `choice_sets`. Each entry adds membership through the choice writer and requires a journal. A bare `hasMember` connection is refused.
- **Retries** can supply a stable `key` or `eventId` on Event and Document items. Use a different key for a different occurrence.
- **MCP authoring** accepts up to 100 items, counting each extra target or choice member. The response includes `batch_id`, `refs`, counts and warnings. Use the returned references directly with `rank_options` and `tortoise_get(fresh=true)`.
- **Provenance** uses `references` from the source to the entity with a source version, and `wasDerivedFrom` from the derived item to its origin.
- **Relevance modifiers** accept `reason`, `charge`, `magnitude` and `credibility` in `mitigation`. Optional `annotation` carries `bias`, `precision`, `consistency` and `directness`. Legacy numeric `strength` remains supported. Applied to operator-routed connections by creating a live modifier Point linked via `mitigated_by` and stamped with `batch_id`. Re-submitting with a new `(reason, strength)` updates in place and emits `mitigation_strength_change`; a withdrawn modifier is never silently revived by an identical redelivery. `mitigation` is rejected on structural `relation` connections.
- **Draft-by-default under `gated`:** Under the default `promotion_policy="gated"`, newly created statement Points start as `status: "draft"`. Explicit `status: "live"` on bundle items requires `promotion_policy="auto"`. Modifier Points created by `mitigation` are born `live` so their relevance dampening takes effect immediately.

### 2.2 Bulk + gated response (default)

```json
{
  "granularity": "bulk",
  "batch_id": "01J8…",
  "created": {"points": 2, "entities": 2, "sources": 1, "connections": 2},
  "deduped": {"points": 0, "entities": 0, "sources": 0, "connections": 0},
  "ids": {
    "points": ["01J8…", "01J8…"],
    "entities": ["…", "…"],
    "sources": ["…"],
    "connections": [
      "01J8…",
      {"relation": "extractedFrom", "from": "01J8…", "to": "…", "deduped": false}
    ],
    "refs": {"pA": "01J8…", "pB": "01J8…", "src1": "…"}
  },
  "connections": {
    "stored": {
      "supports": [],
      "contradicts": [],
      "supersedes": {"available": false, "reason": "…"},
      "checked": {
        "rows_scanned": 1,
        "scan_cap": 400,
        "truncated": false,
        "method": "token-overlap over :Point name/content/label",
        "inputs": ["entities[0]", "entities[1]", "points[0]", "points[1]"]
      }
    },
    "batch": {
      "checked": true,
      "wired": ["pA", "pB", "src1"],
      "unwired": ["…", "…"],
      "reason": "…"
    }
  },
  "nudges": [],
  "warnings": [
    "point_mediated_route:01J8…->01J8…:IMPL — Point-bearing IMPL/NAND connections are operator-mediated; reified automatically. Pass `reify: true` to make this explicit."
  ],
  "relation_declarations": []
}
```

### 2.3 Granular mode

Passing `granularity="granular"` runs the same validation and writes, and appends a per-item `results` array:

```json
{
  "granularity": "granular",
  "batch_id": "01J8…",
  "created": {"points": 1, "entities": 0, "sources": 0, "connections": 0},
  "deduped": {"points": 0, "entities": 0, "sources": 0, "connections": 0},
  "ids": {"points": ["01J8…"], "entities": [], "sources": [], "connections": [],
          "refs": {"pA": "01J8…"}},
  "connections": {
    "stored": {
      "supports": [],
      "contradicts": [],
      "supersedes": {"available": false, "reason": "…"},
      "checked": {
        "rows_scanned": 0,
        "scan_cap": 400,
        "truncated": false,
        "method": "token-overlap over :Point name/content/label",
        "inputs": ["points[0]"]
      }
    },
    "batch": {"checked": true, "wired": [], "unwired": ["pA"], "reason": "…"}
  },
  "nudges": [],
  "warnings": [],
  "relation_declarations": [],
  "results": [
    {
      "section": "points",
      "index": 0,
      "ref": "pA",
      "item": {"tags": ["x"]},
      "result": {"id": "01J8…", "pointKind": "statement", "status": "draft", "content": "A implies B"},
      "deduped": false
    }
  ]
}
```

Per-connection shapes inside `results[].result`:

| Connection route | `results[].result` |
|---|---|
| Operator route (Point-bearing pair, `mitigation`, or `reify: true`) | `{"operator_id": "<id>", "deduped": bool}` |
| Direct-edge route (operator-less non-Point pair) | `{"direct_edge": "IMPL", "from": "<id>", "to": "<id>", "deduped": bool}` |
| Structural relation route | `{"relation": "<pred>", "from": "<id>", "to": "<id>", "deduped": bool}` |

Connection result entries may also include optional `relation_declaration` (when a pack relation-pair notice applies) and `warnings` (when any per-connection advisory was emitted).

### 2.4 Promotion policies

`promotion_policy` works identically in both `bulk` and `granular` modes:

| Policy | Points | Connections |
|---|---|---|
| `"gated"` (default) | Created as `draft`; passing any non-draft status on a point item is rejected | Never auto-promotes endpoints; operator nodes are created `draft` |
| `"auto"` (opt-in) | Unspecified-status points can be written `live`; an explicit prior `draft` is never silently promoted | First operator creation promotes unspecified-status sources to `live` and writes the operator `live`; deduped connections never retro-promote |

## 3. Response field reference

### 3.1 Top-level fields

| Field | Type | Meaning |
|---|---|---|
| `granularity` | `"bulk" \| "granular"` | Echo of the requested granularity mode |
| `batch_id` | string | Deterministic, content-derived ID for the logical bundle (server-managed; identical across retries) |
| `created` | `{points, entities, sources, connections}` | Counts of newly created items per section |
| `deduped` | `{points, entities, sources, connections}` | Counts of items that matched and reused existing nodes or edges |
| `ids` | `{points[], entities[], sources[], connections[], refs{}}` | Produced or matched IDs/URLs plus the `ref → id` map |
| `connections` | `{stored, batch}` | Always-present advisory rollup comparing the bundle against existing graph claims (`stored`) and reporting which bundle items were wired (`batch`) |
| `nudges` | `[]` | Advisory follow-up suggestions (never enforced) |
| `warnings` | `["<key>:<ids>:<detail>", …]` | Non-fatal notices using the closed 13-key vocabulary below |
| `relation_declarations` | `[{...}, …]` | Always-present list of pack relation-pair notices (empty when all written relations match pack declarations) |
| `results` | array | Per-item details (present in `granular` mode only) |

`ids["connections"]` entry formats:

| Route | Entry format |
|---|---|
| Operator | Bare operator ID string (`"01J8…"`) |
| Direct edge (non-Point pair) | `{"direct_edge": op_type, "from": id, "to": id}` |
| Structural relation | `{"relation": predicate, "from": id, "to": id, "deduped": bool}` |

### 3.2 Warnings (13 closed-set keys)

Every string in `warnings` begins with one of these 13 keys:

| # | Key | Meaning | Recommended action |
|---|---|---|---|
| 1 | `append_only_items` | Event and document entity items are append-only occurrences and mint new IDs on resubmission | Expected for append-only items; compare `created.entities` and `ids.entities` when retrying |
| 2 | `modified_item_residue` | A retry differed from an earlier partial write; stale residue remains alongside the new write | Inspect the named ID and supersede or delete if unwanted |
| 3 | `mitigation_orphan_residue` | An orphaned modifier Point from an interrupted write was found or re-linked | Inspect and supersede if orphaned |
| 4 | `mitigation_drift_duplicate` | A modifier drifted across re-keying and was written separately | Supersede the stale duplicate |
| 5 | `nfc_straddle_duplicate` | Unicode normalization differences (NFC vs NFD) produced two points for the same text | Normalize input text and supersede the duplicate |
| 6 | `mitigation_strength_change` | Resubmission changed a modifier's reason or strength and updated it in place (or minted a new live modifier beside a withdrawn one) | Confirm the updated relevance strength |
| 7 | `partial_operator_residue` | An interrupted write left an incomplete operator that could not be absorbed | Leave inert or supersede its inputs |
| 8 | `operator_absorb_completed` | A partial operator from an interrupted write was completed on retry | None (informational) |
| 9 | `label_dropped_resubmit` | Resubmission omitted a `label` present on the original operator, creating a second operator | Re-add the label to dedup, or supersede the extra operator |
| 10 | `direction_dropped_resubmit` | Resubmission omitted a `direction` present on the original operator, creating a second operator | Re-add the direction, or accept the default |
| 11 | `direction_changed_resubmit` | Resubmission changed `direction` on the same pair, creating a distinct operator | Confirm intent or supersede the unwanted variant |
| 12 | `point_mediated_route` | A plain `IMPL`/`NAND` connection with a `:Point` endpoint was automatically reified into an operator | Pass `reify: true` if you want to suppress this notice; note `ids["connections"]` holds the operator ID string |
| 13 | `duplicate_target_deduped` | A `to` list repeated the same target more than once; duplicates were collapsed to distinct targets | None; use separate connections if you intend distinct assertions |

### 3.3 `relation_declarations` — pack relation-pair notices

Expansion packs declare expected `(fromKind, toKind)` pairs for each relation predicate. Ingest follows a warn-not-block policy: connections are written as requested, and any undeclared or reversed kind pair is reported in `relation_declarations`:

```json
{
  "outcome": "undeclared_pair",
  "predicate": "assignedTo",
  "from": "dev:api",
  "to": "dev:database",
  "target": "01J8…",
  "connection": "c1",
  "fromId": "01J8…",
  "toId": "01J8…",
  "rule": "relation-pair-not-declared",
  "declaredFor": [
    {"fromKind": "pm:card", "toKind": "Subject"},
    {"fromKind": "venture:actionItem", "toKind": "Subject"}
  ],
  "declaredBetweenTheseKinds": ["dependsOn"],
  "override": null,
  "undo": "none — the write was stored exactly as asked",
  "message": "relation 'assignedTo' is not declared between dev:api and dev:database …"
}
```

- `rule` is `relation-pair-not-declared` (undeclared pair) or `relation-pair-reversed` (pair matches the reverse direction of a declared relation). Per-connection `warnings[].code` carries `undeclared_relation_pair` or `reversed_relation_pair`.
- Matching pairs emit no entry (so an empty `relation_declarations` list is the normal case).
- `fromId` and `toId` reflect the evaluated orientation; `direction: "<-"` is included only when a write is reversed relative to argument order.
- On retry, operator-route exact dedups do not re-run the connection door and emit no fresh entry, while direct-edge dedups re-evaluate and emit the same notice.

## 4. Verify your ingest

After ingesting a bundle, verify what landed with the SDK or live MCP tools:

```python
# Walk outward from a seed node (include_content=True returns each neighbour's full text)
neighbours = sdk.explore_connections("01J8…", hops=2, include_content=True)

# Query points by point kind or status
live_claims = sdk.list_knowledge(kind="claim", point_kind="statement")
draft_claims = sdk.list_knowledge(kind="claim", status="draft")
```

Equivalent MCP calls:

- Recall subgraph: `tortoise_get(id_or_url="01J8…", include_evidence=True)` or `tortoise_explore("01J8…", hops=2)`
- Full-text / kind search (paginated via `limit` and `offset`): `tortoise_search(mode="full_text", kind="statement")`
- List claims: `tortoise_search(query=None, kind="claim", limit=20)`
- Ingest a document or note directly over MCP: `tortoise_ingest(text="Architecture note...", title="Design Spec")`
- Inspect team usage: `tortoise team info` (or `GET /v1/team`)

## 5. Validation errors (`ERR_BUNDLE_INVALID`)

Phase-1 validation is deterministic and zero-mutation: if any item is invalid, nothing is written and the response returns `{error, code: "ERR_BUNDLE_INVALID", violations: [{section, index, message}, …]}` listing **all** violations at once. Python SDK callers receive `BundleValidationError` with `.violations` and `.as_dict()`.

| Violation class | Typical message | Fix |
|---|---|---|
| Item shape | `points[0] must be a dict` / `points[1] requires 'kind'` / `sources[2] requires 'sourceKind'` | Supply all required fields for each section item |
| Point kind vocabulary | `pointKind 'event' is not a write kind` | Use `kind: "statement"` for claims; model occurrences as `entities` with `type: "event"` |
| Bundle refs | `duplicate bundle ref 'pA'` | Keep `ref` values unique and bundle-local |
| Connection shape | `connections[1] must carry exactly one of 'relation' or 'operator'` / `multi-item 'to' on a plain IMPL/NAND connection` | Provide either `relation` or `operator`, include `from` and `to`, and add `reify: true` for multi-target non-Point connections |
| Unknown types or route attributes | `confidence is not allowed on the operator route` / `unknown relation '...'` | Use valid operators (`IMPL`, `NAND`, `coherence`) and structural predicates; send `confidence`/`weight` only on non-Point direct edges |
| Endpoint typing | `external endpoint '...' does not exist` / `connection endpoint must be a Point/Subject/Object/Event` | Point operator connections at existing or in-bundle `Point`, `Subject`, `Object`, or `Event` node IDs (not `:Source` or operator nodes) |
| Terminal endpoints / keys | `endpoint '...' is superseded/retracted` | Point direct edges at live/draft nodes; do not reuse a `key` or exact content belonging to a terminal point |
| Conflicting duplicates | `same-pair IMPL connections with differing direction/confidence are ambiguous` | Unify conflicting attributes or use distinct labels on operator-routed pairs |
| Non-draft status under `gated` | `status:'live' is not allowed under promotion_policy 'gated'` | Leave status as `draft` and promote afterward, or pass `promotion_policy="auto"` |
| Server-managed fields | `batch_id is server-managed` / `c_cal is calibrated-pipeline-write-only` / `quote exceeds 200 characters` | Omit `batch_id` and `c_cal`, and keep `quote` to ≤200 characters |

## 6. Correcting or removing ingested knowledge

Tortoise is append-only by default so provenance stays intact:

| Need | MCP tool | Behavior |
|---|---|---|
| Replace a wrong claim with a corrected one | `tortoise_admin_tool(name="supersede_entity", arguments={"old_id": "01J8…", "new_id": "01J9…"})` | Marks the old Point superseded, links `(new)-[:CORRECTS]->(old)`, and transfers edges according to disposition rules |
| Permanently delete an item | `tortoise_admin_tool(name="delete_entity", arguments={"id": "01J8…", "dry_run": True})` | Previews affected edges and returns a confirmation token; pass `confirmation="<token>"` to confirm permanent deletion |
| Retract (invalidate), update metadata, or promote a draft claim | `tortoise_admin_tool(name="update_entity", arguments={"id": "01J8…", "props": {"validTo": "2026-12-17"}})` or `props={"status": "live"}` | Retracts/invalidates a claim temporally without deleting history, updates mutable properties, or promotes a draft claim to `live` |

To correct a wrongly ingested operator, create the corrected claims and operator, then supersede the incorrect claims so the old operator becomes inert.

## 7. Retries, timeouts, and kill recovery

If an ingest request times out or disconnects mid-flight, **resubmit the exact same bundle unmodified**:

- **Idempotent sections:** `points` (content hash + kind / key), `sources` (URL), `subject`/`object` entities (name), and connections between them deduplicate cleanly under the same content-derived `batch_id`.
- **Append-only items:** Unkeyed `entities` with `type: "event"` or `type: "document"` mint a new occurrence ID on every call. If you only need to confirm or finish the idempotent portion of a bundle after a timeout, check `created.entities` and `ids.entities` or retry only the point/connection items.
- Do not modify a bundle before retrying after a timeout—changing items produces a different `batch_id`.

## 8. Error codes & retry actions

| Error shape | Meaning | Action |
|---|---|---|
| `ERR_BUNDLE_INVALID` `{error, code, violations[]}` | Phase-1 validation failed; zero writes | Fix all listed violations before resending |
| `ERR_INVALID` `{error, code}` | Invalid top-level parameter (such as `granularity` or `promotion_policy`) | Fix the parameter; do not resend unchanged |
| `ERR_QUOTA` `{error, code}` | Cumulative graph node cap (`max_points`) reached | Stop retrying; prune data or raise your plan limit, then retry once |
| `ERR_QUOTA_SERVER` `{error, code}` | Transient quota-service check failure | Retry with exponential backoff |
| `ERR_UNAUTHORIZED` `{error, code}` | `401` — missing or invalid Bearer API key | Fix credentials; do not retry |
| `ERR_REGISTRY` `{error, code}` | `503` — team registry temporarily unavailable (or static auth misconfigured) | Retry with backoff on transient `503`; fix server config if static auth is misconfigured |
| `429` (`ingest_rate_limited`) | Rolling 60-second ingest byte throttle (`10 MiB/min` per team across session capture/commit) | Honor the `Retry-After` header and retry with backoff |
| Phase-2 `{error}` (no code) | Mid-commit failure after partial writes | Resubmit the identical bundle to converge (accounting for append-only events/documents) |
| Transport drop / timeout (no response) | Request may have partially or fully committed | Resubmit the identical bundle (or inspect via `batch_id` / `ids` first for append-only items) |

## 9. Quotas & rate limits

- **Cumulative node cap (`max_points`):** Counts all non-episodic Points in your graph. Episodic capture turns (`is_episodic: true`) and `:Session` containers are exempt from `max_points`.
- **Rolling ingest byte throttle:** Session capture and commit routes (`POST /v1/sessions`, `POST /v1/sessions/commit`) share a rolling 60-second `10 MiB` per-team ingest budget (returns `429` with `Retry-After`).
- **Check usage:** Run `tortoise team info` or `GET /v1/team`.

## 10. Transport & authentication modes

| Mode | Auth posture | Quota |
|---|---|---|
| Local stdio (no `TORTOISE_API_KEY`) | Local evaluation only | Not enforced |
| Local stdio (`TORTOISE_API_KEY` set) | Fail-closed (stdio cannot carry auth headers) | — |
| Self-hosted HTTP (`--auth static` or `none`) | Single-tenant daemon | Not enforced |
| Self-hosted HTTP (`--auth tenant`) | Per-team `tt_` keys (`org_{id}` namespaces) | Enforced per team |
| Hosted (`https://api.premiselabs.co`) | OAuth 2.1 or `Bearer tt_<key>` / `tk_<key>` | Enforced per plan |

Ingest continues to work if embeddings are unavailable; retrieval falls back to lexical/FTS search while graph structure and EP propagation stay intact.

## 11. Promotion & Expectation Propagation (EP)

- Under `promotion_policy="gated"`, ingested Points and operators start as `draft` and remain excluded from EP belief propagation until promoted.
- Promote draft claims with `tortoise_admin_tool(name="update_entity", arguments={"id": "01J8…", "props": {"status": "live"}})` or `sdk.update_knowledge(id="01J8…", props={"status": "live"})`.
- Direct entity writes such as `tortoise_admin_tool(name="create_entity", arguments={"type": "point", "name": "Service uses TLS 1.3", "props": {"pointKind": "statement", "status": "live"}})` and automated session captures (`POST /v1/sessions`) promote claims immediately when requested.
- **Derived liveness:** An operator participates in EP only when at least two of its connected claims are `live` and the operator itself is `live`.
- **Authoring guidance:** Use `kind: "statement"` for all new extracted claims, record decisions as `eventKind: "decision"` Events, keep provenance `quote` strings to ≤200 characters, and omit server-managed fields (`batch_id`, `c_cal`). When omitting `direction` on ingest connections, `NAND` defaults to unidirectional (`->`) and `IMPL` defaults to mutual (`<->`).

## 12. `batch_id` & auditing

- `batch_id` is a deterministic, content-derived identifier stamped on every Point (claims, operators, relevance modifiers) and direct edge created or adopted by a bundle.
- Entities and Sources are outside `batch_id` stamp scope (`Subject`/`Object` entities are name-keyed, `Source` nodes are URL-keyed, and `Event`/`Document` items are append-only).
- `batch_id` stamps are preserved across edge transfers when a claim is superseded.
- An in-place rebuild of the same store (`tortoise rebuild`) restores `batch_id` on Points from the pre-wipe graph snapshot; a fresh-store rebuild from the journal alone does not restore `batch_id` today.
