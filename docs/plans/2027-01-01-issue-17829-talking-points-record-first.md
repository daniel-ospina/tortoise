<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17829#issuecomment-8294433462 -->

# Hosted `GET /v1/talking-points` Record-First Read Path (#17829)

> **For Pi:** Use `executing-plans` to implement this plan task-by-task.

**Goal:** Serve hosted `GET /v1/talking-points` directly from PostgreSQL `record_serve` when `TORTOISE_RECORD_SERVE` is armed (`record` or `prefer`), without eagerly calling `_data_sdk_offloaded(org, attach_projection=True)`, while preserving `#2114` active-graph ownership checks, `#17317` effective policy enforcement, `#18025` scope/`403` sanitization, `#16596` visibility variance redaction, and single-attempt `MODE_PREFER` cache-only fallback.

**Team:** epistemic-team
**Complexity:** standard (Architecture: standard, Config: low)
**Issue:** [#17829](https://github.com/daniel-ospina/tortoise/issues/17829)
**Architecture:** Extract pure filter-validation and row-shaping helpers inside `tortoise/talking_points.py` (`_validate_talking_point_filters`, `_shape_talking_points_rows`, `poll_talking_points_from_record_rows`) and add a backward-compatible keyword-only `use_record_serve: bool = True` flag to `read_talking_points` / `poll_talking_points` so `MODE_PREFER` fallback runs cache-only. Strictly at or below line `77369` of `tortoise/hosted_api.py` (leaving lines `1..77368` byte-identical to `origin/main`), add `_check_hosted_talking_point_record_scope` and `_assert_hosted_talking_point_graph_owned_off_loop` and branch `list_talking_points` on `record_serve.serve_mode()` ahead of `_data_sdk_offloaded(org, attach_projection=True)`.

## Integration Surface Map

| Surface | Boundary | Test Layer | Notes |
| --- | --- | --- | --- |
| Hosted `GET /v1/talking-points` (`MODE_RECORD`) | Query params (`since`, `status`, `tag`, `graph_id`), `_require_scope`, `_check_hosted_talking_point_record_scope`, `#2114` `_assert_graph_owned` (`_cp_offload` in Supabase mode; `_graph_offload` in registry mode), `_bind_http_ep_visibility_async`, `_resolve_record_tenant`, `_read_offload` -> `record_serve.read_points_listing`, `400`/`403`/`404`/`500`/`503` | FastAPI `TestClient` + direct-call + unit tests (`tests/test_17449_marketing_talking_point.py`) | Never calls `_data_sdk_offloaded`; fails closed `500` on missing tenant or `RecordServeError`/`CacheProjectionError`/`RecordProjectionError`; returns structured `503` (`_record_read_unavailable`, `error_code="record_unavailable"`) on `RecordUnavailable`, `RecordReadBoundMiss`, refused read lane, or `CacheAnswerRequired`; denies stale/inactive/foreign/missing-namespace/drifted bound keys before record reads. |
| Hosted `GET /v1/talking-points` (`MODE_PREFER`) | Record-first attempt + cache-only fallback (`_data_sdk_offloaded(..., attach_projection=True)` + `poll_talking_points(..., use_record_serve=False)`) + single `record_serve.note_fallback(reason)` after cache success | FastAPI `TestClient` (`tests/test_17449_marketing_talking_point.py`) | Falls back only on `tenant is None`, `CacheAnswerRequired`, `RecordUnavailable`, or `RecordReadBoundMiss` (never on `400`/`403`/`404` or `RecordServeError`/`CacheProjectionError`/`RecordProjectionError`); proves 1 record attempt, 1 cache-only answer, 1 `note_fallback` on success, and 0 `note_fallback` when cache fails. |
| Hosted `GET /v1/talking-points` (`MODE_OFF`) | Existing `_data_sdk_offloaded(..., attach_projection=True)` -> `_check_hosted_talking_point_graph_scope` -> `_read_offload(poll_talking_points(...))` | Existing + explicit `MODE_OFF`-pinned tests (`tests/test_17449_marketing_talking_point.py`) | Unchanged behavior; `sdk.close()` runs in `finally:`. |
| Core reader + Postgres listing projection | `record_serve.read_points_listing` -> `cache_projection.node_from_row` -> `talking_points._validate_talking_point_filters` / `_shape_talking_points_rows` / `poll_talking_points_from_record_rows` / `talking_point_from_node` | Unit + real SQL/projection fixture tests (`tests/test_17449_marketing_talking_point.py`) | Canonical (`point_kind='marketing:talkingPoint'`) and legacy (`props->>'kind'='marketing:talkingPoint'`) rows survive; concept-only rows lacking a talking-point kind string are intentionally excluded by `_match_kind` (parity with cache path). |
| Protected prefix & hygiene gates | `hosted_api.py:1..77368` SHA-256 check, `tools/hosted_api_cite_census.py` (`pivot=42649`), `.github/scripts/docs-markdownlint.sh` (`markdownlint-cli2@0.23.3`), `tools/public_repo_hygiene.py` | CLI verification in PROVE | Direct byte-equality check on `hosted_api.py:1..77368` vs `origin/main`; markdownlint pinned to `0.23.3`; hygiene run on changed files pre-commit and `--diff origin/main` post-commit. |

## Wiring

| Component | Path | Action | Callers / Consumers |
| --- | --- | --- | --- |
| Shared filter validator, row shaper, record envelope builder, cache-only flag | `tortoise/talking_points.py` | Modify (`_validate_talking_point_filters`, `_shape_talking_points_rows`, `poll_talking_points_from_record_rows`; add `use_record_serve: bool = True` to `read_talking_points` and `poll_talking_points`) | `tortoise/talking_points.py` (`read_talking_points`, `poll_talking_points`, `read_portfolio`, `KnowledgeProvider`), `tortoise/hosted_api.py` (`list_talking_points`), `tortoise/selfhost_api.py` (`list_talking_points`), `tortoise/talking_points_seed.py` |
| Record-mode scope/policy verifier and `#2114` ownership wrapper | `tortoise/hosted_api.py` (`>=77369`) | Add `_check_hosted_talking_point_record_scope`, `_assert_hosted_talking_point_graph_owned_off_loop` | `tortoise/hosted_api.py` (`list_talking_points`), direct unit tests |
| Hosted route handler | `tortoise/hosted_api.py` (`>=77421`) | Modify `list_talking_points` | HTTP `GET /v1/talking-points`, direct-call tests in `tests/test_17449_marketing_talking_point.py` |
| Regression tests | `tests/test_17449_marketing_talking_point.py` | Modify (call `_exempt_from_uri_redirect` before SDK construction for literal namespace tests) | `pytest`, CI shards |

### Discovery Coverage Inventory (`#5100`)

- **Authoritative source:** Every tracked Python source file under `tortoise/` (`git ls-files 'tortoise/*.py' 'tortoise/**/*.py'`). Missing or empty input list fails the check loudly (exit non-zero).
- **Discovery predicate:** Match every non-comment/non-docstring reference to `list_talking_points`, `poll_talking_points`, `read_talking_points`, `read_portfolio`, `poll_talking_points_from_record_rows`, or `KnowledgeProvider` `.poll(` / `.portfolio(`.
- **Reviewed exclusions:** Definitions (`def ...`), `__all__` export strings, and `import` statements inside `tortoise/talking_points.py`; `tests/` (test callers verified separately by pytest).
- **Buckets and expected policy:**
  1. `hosted-rest-record-first` (`tortoise/hosted_api.py`: `list_talking_points` `MODE_RECORD` / `MODE_PREFER`) — record-first via `poll_talking_points_from_record_rows`, `#2114` `_assert_hosted_talking_point_graph_owned_off_loop`, cache-only fallback (`use_record_serve=False`) in `MODE_PREFER` only, zero SDK open in `MODE_RECORD`.
  2. `hosted-rest-off` (`tortoise/hosted_api.py`: `list_talking_points` `MODE_OFF`) — existing `_data_sdk_offloaded(..., attach_projection=True)` + `poll_talking_points(..., use_record_serve=True)` + `sdk.close()`.
  3. `selfhost-rest` (`tortoise/selfhost_api.py`: `list_talking_points`) — unchanged `poll_talking_points(sdk, ...)` with sanitized `403`.
  4. `core-library` (`tortoise/talking_points.py`: `poll_talking_points`, `read_portfolio`, `KnowledgeProvider.{read_talking_points,poll_talking_points,poll,portfolio}`) — backward-compatible default `use_record_serve=True`.
  5. `seed-cli` (`tortoise/talking_points_seed.py`: `read_talking_points`) — backward-compatible default `use_record_serve=True`.
- **Negative controls (executed in PROVE):** Script MUST fail non-zero on (a) missing authoritative input directory/file list, (b) any bucket with 0 discovered members (skipped bucket), and (c) an injected synthetic caller outside the 5 classified buckets (unclassified caller).

## Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 Record-first path opens FalkorDB eagerly in `MODE_RECORD`/`MODE_PREFER`, moves unbounded shaping/filtering/redaction/sorting back onto the HTTP event loop, leaves DB handles open during shaping, or fails SQL filtering, `node_from_row` projection, or `talking_point_from_node` wire conversion → caught by `test_hosted_talking_points_armed_mode_serves_record_off_loop_without_sdk_open` (parametrized over `record` and `prefer`, proving 1 `_read_offload` submission and `poll_talking_points_from_record_rows` runs off the HTTP event-loop thread right after `cur.close()` and `conn.close()`), and `test_talking_points_record_listing_real_sql_projection_and_wire_conversion` (covering canonical `point_kind`, legacy `props->>'kind'`, and excluded concept-only rows through real `record_serve.read_points_listing` + `node_from_row` + `poll_talking_points_from_record_rows` built from real `table_columns()["point"]` without mutating `@lru_cache`), plus `tests/test_17570_update_knowledge_projection_sync.py::test_record_served_reads_see_updated_knowledge_immediately`. Post-deploy verification derives expected IDs and cursor independently from an authoritative Postgres `public.point` query (treating live `GET /v1/points?kind=talkingPoint` strictly as a partial cross-check for non-terminal rows within `limit`, since `GET /v1/points` excludes terminal rows at `hosted_api.py:24552`, carries no cursor at `:24555`/`:24845`, and truncates at `limit`, whereas `talking_points.py:600` uses `include_retracted=True`).
- R2 `#2114` active-graph ownership/namespace-drift bypass, `#17317` effective policy bypass, or `#18025` scope/`403` leakage on record path → caught by: (a) direct unit tests on `_check_hosted_talking_point_record_scope` (effective policy denial, bound `"default"` / blank / non-str `graph_id`, default `"default"` sentinel, `tenant[1] != candidate_public_id`, foreign `query_graph_id`), (b) direct unit test on `_assert_hosted_talking_point_graph_owned_off_loop` covering the registry `_graph_offload` arm, (c) end-to-end project-narrowing tests exercising `_require_scope` + handler, (d) Supabase-mode (`is_supabase_enabled() == True`) `test_hosted_talking_points_record_graph_ownership_fail_closed` verifying stale/deleted (`404`), inactive (`404`), foreign-owner (`404`), missing-namespace (`403`), and namespace-drift (`403`) bound keys in BOTH `MODE_RECORD` and `MODE_PREFER` via `_cp_offload` with zero record reads and zero cache fallback, and (e) reachable registry-mode route tests (`is_supabase_enabled() == False`, where `hosted_api.py:18308` and `record_writer.py:1034-1035` never resolve a record tenant): `MODE_RECORD` returns `500` with zero `_data_sdk_offloaded` calls and zero record reads, and `MODE_PREFER` falls back to `_data_sdk_offloaded` where existing `_data_sdk` runs registry `_assert_graph_owned` (never manufacturing a registry record tenant).
- R3 Visibility leak or unredacted `ep_variance` on record-served scoped reads (`#16596`) → caught by `test_hosted_talking_points_record_visibility_and_variance_redaction` (empty `visible_ids` short-circuits with zero DB/SDK open; non-empty `visible_ids` with a source row carrying non-null `ep_variance=0.04` and an extra hidden row returned by the listing stub drops the hidden row and forces `ep_variance=None`).
- R4 `MODE_RECORD` falls back to cache, loses typed projection errors, or fails to emit structured `503 record_unavailable` → caught by `test_hosted_talking_points_record_mode_fails_closed_without_fallback` verifying `tenant is None` (`500`), `RecordUnavailable` (`503`, `detail["error_code"] == "record_unavailable"`), `RecordReadBoundMiss` (`503`, `record_unavailable`), refused read offload (`503`, `record_unavailable`), injected `CacheAnswerRequired` (`503`, `record_unavailable`), and `RecordServeError`/`CacheProjectionError`/`RecordProjectionError` (`500`), all with zero `_data_sdk_offloaded` calls.
- R5 `MODE_PREFER` fallback re-enters PostgreSQL, double-counts or skips `note_fallback`, or swallows `400`/`403`/`404`/`500` into cache fallback → caught by `test_hosted_talking_points_prefer_mode_fallback_and_no_fallback_on_4xx` asserting `(offload_submissions, db_open_calls, cache_only_calls, note_fallback_calls)`: `tenant is None` = `(0, 0, 1, 1)`, refused read offload (`refused=True`) = `(1, 0, 1, 1)`, executed record error (`RecordUnavailable` / `RecordReadBoundMiss` / `CacheAnswerRequired`) = `(1, 1, 1, 1)`, Phase 2 cache failure = `note_fallback_calls=0`, and `400`/`403`/`404`/`500` = `cache_only_calls=0, note_fallback_calls=0`, with `use_record_serve=False` on every fallback.
- R6 Invalid filters (`since`, `status`, whitespace `tag="   "` vs empty `tag=""`, repeated/blank `?graph_id=`), empty-envelope cursor, sort order, or `MODE_OFF` backward compatibility regress → caught by `MODE_OFF`-pinned compatibility tests plus `test_hosted_talking_points_record_filters_cursor_sort_and_tag_semantics` (and corresponding mutations).
- R7 Unclassified talking-point caller, protected prefix drift (`hosted_api.py:1..77368`), markdownlint error, or public-repo hygiene leak → caught by the executable `#5100` discovery script + 3 negative controls, byte-equality check of `hosted_api.py:1..77368` against `origin/main` + `tools/hosted_api_cite_census.py --json` (`pivot=42649`), `.github/scripts/docs-markdownlint.sh --cli2 markdownlint-cli2@0.23.3`, and `tools/public_repo_hygiene.py` on changed paths pre-commit and `--diff origin/main` post-commit.

**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff (`/v1/sessions` saturation in `#18011`, selfhost repeated `?graph_id=` in `#18043`) · style/prose preference with no behaviour change · architectures the plan did not propose · incidental test/fixture shape.

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

## Implementation Tasks

### Task 1: Shared validation/shaping helpers and cache-only flag in `tortoise/talking_points.py`

**Intent:** Share one filter validation, row-shaping, visibility-redaction, sorting, and cursor implementation between SDK and hosted record-first reads, and let `MODE_PREFER` fallback request a cache-only second phase.
**Acceptance:** `read_talking_points(..., use_record_serve=True)` and `poll_talking_points(..., use_record_serve=True)` preserve existing behavior; `use_record_serve=False` skips `_record_serve_skos_read` and reads the graph handle directly; `poll_talking_points_from_record_rows` shapes record rows with `served=True` (`ep_variance=None` when `visible_ids is not None`) and validates non-empty `allowed_scope_ids`.
**Files:**

- Modify: `tortoise/talking_points.py`
- Test: `tests/test_17449_marketing_talking_point.py`

Steps:

1. Extract `_validate_talking_point_filters(since, status, tags) -> tuple[datetime | None, list[str] | None, list[str] | None]` from lines `556-571` (preserving `InvalidCursorError` on bad `since`, `TalkingPointContractError` on bad `status`, empty/whitespace element in `tags`, or non-string/sequence `tags`; returning `None` for `tags=""` or `tags=None`).
2. Extract `_shape_talking_points_rows(raw_rows, *, since_dt, status_filter, tag_filter, allowed_scope_ids, visible_ids, served, graph=None) -> list[dict[str, Any]]` from lines `625-680` (keeping kind-match, visibility filtering, foreign-node rejection, malformed-row warning skip, `since`/`status`/`tags` filtering, `ep_variance=None` redaction when `visible_ids is not None` and `served=True`, and `(item_dt, talking_point_id)` sort).
3. Add `poll_talking_points_from_record_rows(raw_rows, *, since=None, status=None, tags=None, allowed_scope_ids, visible_ids=None) -> dict[str, Any]` validating filters and non-empty `allowed_scope_ids` (raising `TalkingPointScopeError` if empty/invalid), shaping rows with `served=True`, and returning `{"schema_version": TALKING_POINTS_SCHEMA_VERSION, "items": items, "count": len(items), "since": since, "cursor": items[-1]["updated_at"] if items else since}`.
4. Add keyword-only `use_record_serve: bool = True` to `read_talking_points` and `poll_talking_points`; guard the `record_reader = getattr(sdk, "_record_serve_skos_read", None)` block with `if use_record_serve:`.

### Task 2: Record-first hosted `GET /v1/talking-points` with `#2114` ownership verification

**Intent:** Serve `GET /v1/talking-points` from PostgreSQL `record_serve` when armed (`record` or `prefer`) without calling `_data_sdk_offloaded(..., attach_projection=True)`, while preserving `#2114` ownership checks, `#17317` effective policy, `#18025` scope/`403` sanitization, `#16596` visibility redaction, and single-attempt `MODE_PREFER` fallback.
**Acceptance:** Lines `1..77368` of `tortoise/hosted_api.py` are byte-identical to `origin/main`; `MODE_RECORD` never opens `_data_sdk_offloaded`; graph-bound keys run `_assert_graph_owned` off-loop (`_cp_offload` in Supabase mode, `_graph_offload` in registry mode) before record reads; `MODE_RECORD` fails closed with structured `503 record_unavailable` (including on `CacheAnswerRequired`) or `500` (missing tenant / `RecordServeError` / projection errors); `MODE_PREFER` falls back cache-only (`use_record_serve=False`) and notes fallback once after cache success.
**Files:**

- Modify: `tortoise/hosted_api.py` (strictly at/below line `77369`)
- Test: `tests/test_17449_marketing_talking_point.py`

Steps:

1. Add `_check_hosted_talking_point_record_scope(org: dict, tenant: tuple[str, str], query_graph_id: str | None) -> frozenset[str]` strictly below line `77368`:
   - Enforce `_effective_policy_for_org(org)` (`can_read_graph`/`can_write_graph`/`can_delete_graph` check mirroring `_data_sdk:18618-18641`, raising `HTTPException(403, {"error_code": "GRAPH_SCOPE_DENIED", ...})` on denial; note `_require_scope` runs first on the route via `:77446` -> `:19127` -> `:19198`, and keeping this check in the helper defends direct callers and is unit-tested independently).
   - Reject malformed bound `org["graph_id"]` (when `"graph_id"` is present and not `None`: non-string, blank/whitespace, or literal `"default"`) with `TalkingPointScopeError`.
   - Resolve `expected_ns = _data_graph_name(org)` (trimmed non-empty str if present) and `raw_public = _policy_data_target_id(org)`; normalize `candidate_public_id = raw_public.strip() if isinstance(raw_public, str) and raw_public.strip() and raw_public.strip() != "default" else None`.
   - If `candidate_public_id is not None and tenant[1] != candidate_public_id`, raise `TalkingPointScopeError`.
   - Build `allowed_scopes = frozenset(v for v in (expected_ns, candidate_public_id) if v is not None)`. If empty, raise `TalkingPointScopeError`.
   - If `query_graph_id is not None and query_graph_id.strip() not in allowed_scopes`, raise `TalkingPointScopeError`.
   - Return `allowed_scopes`.
2. Add `_assert_hosted_talking_point_graph_owned_off_loop(org: dict) -> None` strictly below line `77368`:
   - If `org.get("graph_id")` is set: resolve `gid = org["graph_id"]` and `ns = _data_graph_name(org)`; if not `ns`, raise `HTTPException(403, detail={"error_code": "GRAPH_NOT_FOUND", "message": "graph not found for key"})`.
   - In Supabase mode (`is_supabase_enabled()`): `await _cp_offload(lambda: _assert_graph_owned(org, gid, ns), op="list_talking_points.graph_owned")` (zero FalkorDB).
   - In registry mode: `await _graph_offload(lambda: _assert_graph_owned(org, gid, ns), op="list_talking_points.graph_owned")` (defense-in-depth for direct wrapper callers; reachable registry routes return `tenant is None` per `hosted_api.py:18308` and `record_writer.py:1034-1035`).
3. Update `list_talking_points` (`hosted_api.py:77421+`):
   - Keep `_require_scope(org, "graphs:read", "list_talking_points")` and repeated/blank `graph_id` `400` validation unchanged.
   - Read `mode = record_serve.serve_mode()` and initialize `fallback_reason: str | None = None`.
   - When `mode != record_serve.MODE_OFF`:
     - Validate `since`, `status`, and `tags=[tag] if tag else None` via `_validate_talking_point_filters` (mapping `InvalidISO8601Error` / `TalkingPointContractError` -> `400` before any I/O; preserving `tag=""` as unfiltered and `tag="   "` as `400`).
     - Call `_bind_actor_context(org)` and `await _bind_http_ep_visibility_async(org, request)`.
     - Resolve `tenant = _resolve_record_tenant(org)`. If `tenant is None`: in `MODE_RECORD`, raise `HTTPException(500, detail="this credential resolves no record tenant, so the read cannot be served from the record — absence is NOT established")`; in `MODE_PREFER`, set `fallback_reason = record_serve.FALLBACK_RECORD_TENANT_UNRESOLVED`.
     - If `tenant is not None`:
       - Call `allowed_scopes = _check_hosted_talking_point_record_scope(org, tenant, query_graph_id)` (mapping `TalkingPointScopeError` -> static `403` `"Graph scope does not match the authorized graph."`; letting `HTTPException` from policy denial propagate without fallback).
       - Call `await _assert_hosted_talking_point_graph_owned_off_loop(org)` outside any fallback catch (propagates `403`/`404` / unavailable directly with zero record reads and zero cache fallback).
       - Resolve `_vis = resolve_visible_ids()`. If `_vis is not None and len(_vis) == 0`, return `{"schema_version": TALKING_POINTS_SCHEMA_VERSION, "items": [], "count": 0, "since": since, "cursor": since}` immediately.
       - Define `_record_refusal(exc=None)`: in `MODE_PREFER`, return `record_serve.CacheAnswerRequired(FALLBACK_RECORD_LANE_REFUSED if getattr(exc, "refused", False) is True else FALLBACK_RECORD_BOUND_MISS)`; in `MODE_RECORD`, return `_record_read_unavailable()`.
       - Define `_fetch_and_poll_record()` opening `record_serve.open_record()`, scoping with `scope_connection(conn, org_id)`, calling `record_serve.read_points_listing(conn, org_id=org_id, graph_id=rec_graph_id, expanded_kinds=[MARKETING_TALKING_POINT_KIND], include_retracted=True, include_operators=False, include_legacy_kind=True, offset=0, limit=None, cur=cur, visible_ids=_vis)[0]`, closing `cur` and `conn` in `finally` (re-raising `(record_serve.AnchorDidNotBind, record_serve.CacheAnswerRequired, CacheProjectionError, RecordProjectionError, record_serve.RecordServeError)` and mapping other unexpected DB exceptions to `record_serve.RecordUnavailable`), and then calling `poll_talking_points_from_record_rows(record_rows, since=since, status=status, tags=[tag] if tag else None, allowed_scope_ids=allowed_scopes, visible_ids=_vis)` **inside `_fetch_and_poll_record()` right after `conn.close()`** so filtering, projection, redaction, and sorting remain off the HTTP event loop within the single `_read_offload` submission (matching `hosted_api.py:77476-77477`) while DB handles are already released.
       - Execute `return await _read_offload(_fetch_and_poll_record, op="list_talking_points.record", unavailable=_record_refusal, timeout=record_read_timeout_s())`.
       - Exception handling on the record attempt:
         - `except record_serve.CacheAnswerRequired as needed:`: if `mode == record_serve.MODE_RECORD`, raise `_record_read_unavailable()`; else `fallback_reason = needed.reason`.
         - `except (record_serve.RecordUnavailable, record_serve.RecordReadBoundMiss) as exc:`: if `mode == record_serve.MODE_RECORD`, raise `_record_read_unavailable()`; else `fallback_reason = record_serve.FALLBACK_RECORD_BOUND_MISS if isinstance(exc, record_serve.RecordReadBoundMiss) else record_serve.FALLBACK_RECORD_UNAVAILABLE`.
         - `except (record_serve.RecordServeError, CacheProjectionError, RecordProjectionError) as exc:`: raise `HTTPException(status_code=500, detail=str(exc)) from exc`.
   - SDK / fallback path (reached only when `mode == record_serve.MODE_OFF` or `mode == record_serve.MODE_PREFER` with `fallback_reason is not None`):
     - Open `sdk = await _data_sdk_offloaded(org, attach_projection=True)` (handling `_ProjectionOpenError` -> `_graph_unavailable`).
     - In `try/finally: sdk.close()`: run `_check_hosted_talking_point_graph_scope`, then `result = await _read_offload(lambda: poll_talking_points(sdk, since=since, status=status, tags=[tag] if tag else None, graph_id=canonical_graph_id, allowed_scope_ids=allowed_scopes, use_record_serve=(fallback_reason is None)), op="list_talking_points")`.
     - If `fallback_reason is not None`, call `record_serve.note_fallback(fallback_reason)` after `result` succeeds, then return `result`.

### Task 3: Add TDD regression tests, SQL/projection fixtures, and executed proofs

**Intent:** Prove every `R1`–`R7` invariant with failing-first tests, real `read_points_listing` + `node_from_row` fixtures, executed mutations, `#5100` discovery + negative controls, markdownlint, prefix hash, and public-repo hygiene.
**Acceptance:** All new and existing tests pass (including pinned `MODE_OFF` compatibility and `_exempt_from_uri_redirect` for literal namespaces), every mutation reddens its target test and restores cleanly, and every gate passes cleanly.
**Files:**

- Modify: `tests/test_17449_marketing_talking_point.py`

Steps:

1. Pin `monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)` in `test_hosted_rest_talking_points_route_uses_contract` and `test_hosted_and_selfhost_talking_points_public_graph_id_and_sanitized_403` so `MODE_OFF` compatibility is explicitly verified.
2. Add TDD tests covering:
   - `test_talking_points_record_listing_real_sql_projection_and_wire_conversion`: drives real `record_serve.read_points_listing` + `cache_projection.node_from_row` + `poll_talking_points_from_record_rows` with canonical (`point_kind='marketing:talkingPoint'`), legacy (`props={"kind": "marketing:talkingPoint"}`), and concept-only (`point_kind=None`, `kind_concept_id="cpt_tp"`) `public.point` rows; asserts SQL contains `p.point_kind = ANY(%s)` and `p.props ->> 'kind' = ANY(%s)`, canonical and legacy rows survive with exact wire fields and cursor, and concept-only rows are excluded consistently with `_match_kind`.
   - `test_hosted_talking_points_armed_mode_serves_record_off_loop_without_sdk_open` (parametrized `record` / `prefer`): assert zero `_data_sdk_offloaded` calls, `timeout == record_read_timeout_s()`, `op == "list_talking_points.record"`, single `_read_offload` submission, `poll_talking_points_from_record_rows` runs off the HTTP event-loop thread AFTER `cur.close()` and `conn.close()`, bare + public `graph_id` + canonical namespace parity.
   - `test_hosted_talking_points_record_scope_and_policy_fail_closed`: direct unit tests on `_check_hosted_talking_point_record_scope` (policy denial, bound `"default"`/blank/non-str `graph_id`, default `"default"` sentinel, `tenant[1] != candidate_public_id`, foreign `query_graph_id`, empty allowed scopes) plus end-to-end project-narrowing tests and foreign-row exclusion with zero internal `org_` leakage in `403`.
   - `test_hosted_talking_points_record_graph_ownership_fail_closed`: runs in Supabase mode (`is_supabase_enabled() == True`) verifying stale/deleted (`404`), inactive (`404`), foreign-owner (`404`), missing-namespace (`403`), and namespace-drift (`403`) bound keys in both `MODE_RECORD` and `MODE_PREFER` via `_cp_offload`, asserting zero record reads and zero cache fallback; paired with a direct unit test on `_assert_hosted_talking_point_graph_owned_off_loop` for the registry `_graph_offload` arm and reachable registry-mode route tests (`is_supabase_enabled() == False`, where `hosted_api.py:18308` and `record_writer.py:1034-1035` never resolve a record tenant) asserting `MODE_RECORD` returns `500` with zero SDK open / zero record reads and `MODE_PREFER` falls back to `_data_sdk_offloaded` where `_data_sdk` runs registry `_assert_graph_owned`.
   - `test_hosted_talking_points_record_visibility_and_variance_redaction`: empty `visible_ids` short-circuits with zero DB/SDK open; non-empty `visible_ids` with source non-null `ep_variance=0.04` and an extra hidden row returned by the listing stub drops the hidden row and redacts `ep_variance` to `None`.
   - `test_hosted_talking_points_record_mode_fails_closed_without_fallback`: missing tenant (`500`), `RecordUnavailable` (`503 record_unavailable`), `RecordReadBoundMiss` (`503 record_unavailable`), refused read offload (`503 record_unavailable`), injected `CacheAnswerRequired` (`503 record_unavailable`), and `RecordServeError`/`CacheProjectionError`/`RecordProjectionError` (`500`), all with zero `_data_sdk_offloaded` calls.
   - `test_hosted_talking_points_prefer_mode_fallback_and_no_fallback_on_4xx`: asserts exact `(offload_submissions, db_open_calls, cache_only_calls, note_fallback_calls)` counts across every fallback case: `tenant is None` = `(0, 0, 1, 1)`, refused read offload (`refused=True`) = `(1, 0, 1, 1)`, executed record error (`RecordUnavailable`, `RecordReadBoundMiss`, `CacheAnswerRequired`) = `(1, 1, 1, 1)`, Phase 2 cache failure = `note_fallback_calls=0`, and `400`/`403`/`404`/`500` = `cache_only_calls=0, note_fallback_calls=0`; verifies every fallback passes `use_record_serve=False` and never invokes `_record_serve_skos_read`.
   - `test_hosted_talking_points_record_filters_cursor_sort_and_tag_semantics`: tests `since`, `status`, `tag`, `tag=""` (unfiltered), `tag="   "` (`400` before DB/SDK open), invalid `since`/`status` (`400` before DB/SDK open), repeated/blank `?graph_id=` (`400`), empty-envelope cursor (`cursor == since`), and `(updated_at, talking_point_id)` sort parity.
3. Run PROVE checks:
   - Execute mutations across R1–R6 (record-first branch removal, moving `poll_talking_points_from_record_rows` back onto the HTTP event loop, ownership check removal, helper policy/sentinel/tenant-match removal, `ep_variance=None` / hidden-row removal, `MODE_RECORD` `CacheAnswerRequired` fallback leak, `use_record_serve=False` removal, `note_fallback` removal, `tag="   "` / cursor sort mutation), confirm every mutant reddens its target test, and restore byte-for-byte.
   - Run `#5100` discovery script + all 3 negative controls (missing input, skipped bucket, unclassified caller).
   - Verify SHA-256 of `hosted_api.py:1..77368` matches `origin/main` + `tools/hosted_api_cite_census.py --json` (`pivot=42649`).
   - Run `npx --yes markdownlint-cli2@0.23.3 docs/plans/2027-01-01-issue-17829-talking-points-record-first.md`.
   - Run `ruff check`, `.ci-checks/check-test-isolation.sh`, `tools/public_repo_hygiene.py <changed-files>` pre-commit, and `tools/public_repo_hygiene.py --diff origin/main` post-commit.

<!-- plan-review: cycles=3, status=capped, version=2.3.0 -->

> **Post-cap resolution (`RESEARCH_SOTA`):** `orchestrator:owner_question(action="triage")` receipt `oq-20270102T004727Z-fcf18bdb` returned `route=RESEARCH_SOTA`, `human_gate=false` (`submit_brief` refused `route_does_not_reach_daniel`). Cycle 3's single remaining `[P2] R1` finding (moving `poll_talking_points_from_record_rows` inside `_fetch_and_poll_record()` after `conn.close()` within the single `_read_offload` call) is folded above with an off-loop shaping regression test and mutation, and verified by fresh post-code review.
