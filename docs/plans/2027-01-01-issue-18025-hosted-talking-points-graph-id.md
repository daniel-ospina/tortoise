<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/18025#issuecomment-8282247664 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# Hosted `/v1/talking-points*` Public `graph_id` Scope Matching & 403 Sanitization Plan (#18025)

**Goal:** Accept a credential's verified public `graph_id` (`g_<hex>`) on hosted `GET /v1/talking-points` and `POST /v1/talking-points/outcomes` while keeping `canonical_graph_id` (`proj.graph_name`) unchanged, rejecting repeated `?graph_id=` params on hosted `GET /v1/talking-points`, and returning sanitized static `HTTP 403` bodies without leaking internal FalkorDB namespaces on both hosted and self-hosted `GET /v1/talking-points` routes.

**Team:** epistemic-team
**Complexity:** standard (Architecture: standard, Config: low)
**Issue:** [#18025](https://github.com/daniel-ospina/tortoise/issues/18025)
**Architecture:** Add one shared hosted helper `_check_hosted_talking_point_graph_scope(org, sdk, query_graph_id)` at the end of `tortoise/hosted_api.py` (below line `77235`, preserving the end-of-module line-number census boundary noted at `tortoise/hosted_api.py:77237`), reused by both `GET /v1/talking-points` and `POST /v1/talking-points/outcomes`, paired with an optional `allowed_scope_ids: Collection[str] | None = None` parameter on `tortoise/talking_points.py` (`_node_is_foreign`, `read_talking_points`, `poll_talking_points`). This preserves `#17571`'s `canonical_graph_id` (`proj.graph_name`) contract while enforcing fail-closed selector-vs-authority binding and sanitized `HTTP 403` responses.

## Integration Surface Map

| Surface | Boundary | Test Layer | Notes |
|---|---|---|---|
| Hosted `GET /v1/talking-points` | REST query param (`graph_id`), `request: Request = None`, OpenAPI schema, auth scope (`graphs:read`), SDK open/close, 400/403 envelope | FastAPI `TestClient` + direct-call tests (`tests/test_17449_marketing_talking_point.py`, `tests/test_17570_update_knowledge_projection_sync.py`) | Accept verified `public_graph_id` or `canonical_graph_id`; reject repeated/blank `?graph_id=` with 400; sanitize 403 body; preserve `graph_id` in `/openapi.json` and direct-call compatibility; close `sdk` in `finally:`. |
| Hosted `POST /v1/talking-points/outcomes` | REST query param (`graph_id`), auth scope (`graphs:write`), Option B-tx identity derivation | FastAPI `TestClient` unit/integration (`tests/test_17571_talking_point_outcomes.py`) | Reuse `_check_hosted_talking_point_graph_scope`; keep `canonical_graph_id` (`proj.graph_name`) for `derive_outcome_identity` and wire `body["graph_id"]`; keep structured `outcome_sink_scope_refused` 403 body. |
| Self-hosted `GET /v1/talking-points` | REST query param (`graph_id`), API key auth, 403 error body (`router = APIRouter(prefix="/v1")` at `tortoise/selfhost_api.py:32`, `@router.get("/talking-points")` at `:897`) | FastAPI `TestClient` (`tests/test_17449_marketing_talking_point.py`) | Sanitize 403 `detail` so internal graph names are never echoed. |
| Core reader `tortoise/talking_points.py` | `_checked_graph_scope`, `_node_is_foreign`, `read_talking_points`, `poll_talking_points` | Unit (`tests/test_17449_marketing_talking_point.py`) | Backward-compatible default `allowed_scope_ids=None`; library callers (`talking_points_seed.py`) keep strict single-scope behavior. |

### Wiring

- **Authoritative source:** all `.py` files under `tortoise/`.
- **Discovery predicate:** `grep -rnE "talking-points|TalkingPointScopeError|_checked_graph_scope|resolve_graph_scope|read_talking_points|poll_talking_points|read_portfolio" tortoise/`
- **Bucket rules:**
  1. Hosted REST routes (`tortoise/hosted_api.py:77239,77365`) → call `_check_hosted_talking_point_graph_scope`, reject repeated/blank `?graph_id=` with `400`, sanitize `403`, close `sdk` in `finally:`.
  2. Self-hosted REST route (`tortoise/selfhost_api.py:897`, live path `/v1/talking-points` via `APIRouter(prefix="/v1")` at `:32`) → sanitize `403` `TalkingPointScopeError` body.
  3. Core talking-points module (`tortoise/talking_points.py`) → defines `TalkingPointScopeError`, `_checked_graph_scope`, `_node_is_foreign`, `read_talking_points`, `poll_talking_points`, `read_portfolio`, `KnowledgeProviderProtocol`, `KnowledgeProvider`, and `TortoiseKnowledgeProvider` (`tortoise/talking_points.py:679,701,739`); optional `allowed_scope_ids: Collection[str] | None = None` with strict single-scope default.
  4. Internal library callers (`tortoise/talking_points_seed.py:132`, `tortoise/outcome_sink.py:702`) → operate directly on SDK canonical scope (`proj.graph_name`), not HTTP `graph_id` query params; keep strict canonical behavior.
  5. Excluded docstring-only references (`tortoise/sdk.py:101915,102018`) → prose docstrings only, excluded from runtime buckets.
- **PROVE discovery check + negative control:** run a verification script against the predicate asserting every non-docstring match resolves to buckets 1–4 with zero unknown members, AND run a negative control (injecting a synthetic unmapped match / omitting a bucket) proving the check exits non-zero.

| Caller / Consumer | File & Symbol | Action | Status |
|---|---|---|---|
| Hosted portfolio read route | `tortoise/hosted_api.py:77239-77294` (`list_talking_points`) | Keep `graph_id: str \| None = None` and append `request: Request = None` (preserves OpenAPI parameter and direct calls); inspect `request.query_params.getlist("graph_id")` when `request is not None` (reject `>1` or blank with 400); inside `try: ... finally: sdk.close()` call `_check_hosted_talking_point_graph_scope`, pass `graph_id=canonical_graph_id, allowed_scope_ids=allowed_scopes` to `poll_talking_points`; return static 403 `"Graph scope does not match the authorized graph."`. | Planned |
| Hosted outcome-sink write route | `tortoise/hosted_api.py:77365,77653-77660` (`post_talking_point_outcome`) | Replace direct `_checked_graph_scope(sdk, graph_id=query_graph_id)` (`:77653`) with `_check_hosted_talking_point_graph_scope(org, sdk, query_graph_id)[0]`; keep existing `outcome_sink_scope_refused` 403 envelope and `expected_tenant` check. | Planned |
| Self-hosted portfolio read route | `tortoise/selfhost_api.py:32,897,926-927` (`list_talking_points`, path `/v1/talking-points`) | Replace `detail=str(exc)` on `TalkingPointScopeError` (`:927`) with static `"Graph scope does not match the authorized graph."`. | Planned |
| Talking-point portfolio reader | `tortoise/talking_points.py:466,511,656` (`_node_is_foreign`, `read_talking_points`, `poll_talking_points`) | Accept optional `allowed_scope_ids: Collection[str] \| None = None`; default stays `{scope_id}`. | Planned |
| Seeder library caller | `tortoise/talking_points_seed.py:132` (`seed_talking_points`) | Unchanged (non-route library caller; keeps strict `_checked_graph_scope(sdk, graph_id)`). | Verified no change |
| Outcome-sink identity helper | `tortoise/outcome_sink.py:702` (`resolve_graph_scope(sdk)`) | Unchanged (canonical `proj.graph_name` reader, not HTTP `graph_id` validation). | Verified no change |
| Docstring-only references | `tortoise/sdk.py:101915,102018` | Excluded (prose comments referencing `GET /v1/talking-points` cursor semantics). | Excluded |
| Direct-call regression suites | `tests/test_17449_marketing_talking_point.py:671,678,684,687,690,702`, `tests/test_17570_update_knowledge_projection_sync.py:606` | Keep all 7 direct coroutine calls working unmodified via `request: Request = None`; run both test files. | Planned |
| Outcome-sink regression suite | `tests/test_17571_talking_point_outcomes.py` | Add allow/deny, stale-SDK, `sdk._record_tenant is None` with non-`None` `expected_tenant`, and `canonical_graph_id` preservation tests. | Planned |

### Shared Helper Contract

Defined at the end of `tortoise/hosted_api.py` below line `77235` (preserving the line-number census boundary noted at `tortoise/hosted_api.py:77237`):

```python
def _check_hosted_talking_point_graph_scope(
    org: dict,
    sdk: object,
    query_graph_id: str | None = None,
) -> tuple[str, frozenset[str]]:
```

1. Use a function-local import (`from tortoise.talking_points import TalkingPointScopeError, _checked_graph_scope`) — NOT a top-level module import — so call-time monkeypatching (`tests/test_17571_talking_point_outcomes.py:1698`) continues to work, then call `canonical_graph_id = _checked_graph_scope(sdk)` (validates `sdk` has a verifiable scope and consistent `sdk.graph_id`, failing closed with `TalkingPointScopeError` if not; `tortoise/talking_points.py:422-450`).
2. Resolve `expected_ns = _data_graph_name(org)` (`tortoise/hosted_api.py:2911`) and `public_graph_id = _policy_data_target_id(org)` (`tortoise/hosted_api.py:18866-18881`, returning `org.get("graph_id")` or non-`"default"` `org.get("default_graph_id")`).
3. Verify the opened SDK's binding before admitting `public_graph_id` as an alias for `canonical_graph_id`:
   - `ns_matches = isinstance(expected_ns, str) and bool(expected_ns) and expected_ns == canonical_graph_id`
   - `candidate_public_id = public_graph_id.strip() if isinstance(public_graph_id, str) and public_graph_id.strip() else None`
   - `expected_tenant = _resolve_record_tenant(org)` (`tortoise/hosted_api.py:18223-18244` → `tortoise/record_writer.py:972,1043,1054`)
   - `carried_tenant = getattr(sdk, "_record_tenant", None)` (`tortoise/sdk.py:19008` defaults `self._record_tenant: tuple[str, str] | None = None`)
   - `tenant_ok = carried_tenant == expected_tenant and (expected_tenant is None or expected_tenant[1] == candidate_public_id)`
   - Because `_bind_record_tenant` is deliberately fail-soft (`tortoise/hosted_api.py:18359-18365`), `carried_tenant is None` when `expected_tenant` is non-`None` means the tenant check could not run and MUST fail closed (never admit `candidate_public_id`).
   - Only when `ns_matches and tenant_ok and candidate_public_id is not None` is `verified_public_id = candidate_public_id` admitted; otherwise `verified_public_id = None`.
4. Build `allowed_scopes = frozenset({canonical_graph_id, verified_public_id})` when `verified_public_id` is not `None`, else `frozenset({canonical_graph_id})`.
5. If `query_graph_id is not None`:
   - Require `isinstance(query_graph_id, str) and query_graph_id.strip() in allowed_scopes`; otherwise raise `TalkingPointScopeError("Graph scope does not match the authorized graph.")`.
6. Return `(canonical_graph_id, allowed_scopes)`.

*Why this preserves `#17571` and fails closed:* `canonical_graph_id` remains `proj.graph_name` for `derive_outcome_identity` and wire `body["graph_id"]`, a stale/cross-graph SDK cannot borrow `org`'s `public_graph_id`, an unbound SDK (`_record_tenant is None`) when `expected_tenant` is non-`None` fails closed instead of bypassing the tenant check, and org-wide credentials targeting another graph still fail closed with `403`.

*Note on `GRAPH_ID_PROPERTIES`:* `tortoise/talking_points.py:49` checks `("graphId", "graph_id", "workspaceId", "workspace_id")` in `_node_is_foreign` (`:466-473`). No production writer in this tree currently stamps those properties with a public `g_<hex>` ID (`talking_points_seed.py:181` only returns `"graph_id": scope`); `allowed_scope_ids` ensures read-side compatibility if any node carries the verified public `graph_id` in those properties while keeping foreign-stamped nodes excluded and preserving strict single-scope default behavior for library callers.

### Tasks

#### Task 1: Support `allowed_scope_ids` in `tortoise/talking_points.py`

**Intent:** Let hosted callers recognize nodes stamped with the verified public `graph_id` alongside the canonical namespace without weakening default SDK callers.
**Acceptance:** `_node_is_foreign` keeps nodes whose `GRAPH_ID_PROPERTIES` match any entry in `allowed_scope_ids` and drops all foreign-stamped nodes; omitting `allowed_scope_ids` preserves existing single-scope behavior identically.
**Files:**

- Modify: `tortoise/talking_points.py:466-473,511-545,656-675`
- Test: `tests/test_17449_marketing_talking_point.py`

Steps:

1. Write failing unit tests in `tests/test_17449_marketing_talking_point.py` asserting that `read_talking_points(sdk, allowed_scope_ids={scope, "g_public_01"})` keeps nodes stamped with `graph_id="g_public_01"` and `graph_id=scope`, drops nodes stamped with `graph_id="g_foreign"`, rejects invalid non-string/blank entries in `allowed_scope_ids` with `TalkingPointScopeError`, and that `read_talking_points(sdk)` (default) still drops `graph_id="g_public_01"`.
2. Run targeted pytest to confirm RED.
3. Add optional `allowed_scope_ids: Collection[str] | None = None` to `_node_is_foreign`, `read_talking_points`, and `poll_talking_points` (normalizing to non-empty stripped strings and always including `scope_id`; fail closed on any non-str/blank entry by raising `TalkingPointScopeError`).
4. Run targeted pytest to confirm GREEN.

#### Task 2: Add `_check_hosted_talking_point_graph_scope` and wire hosted + selfhost routes

**Intent:** Allow verified public `graph_id` queries on both hosted `/v1/talking-points*` routes, block repeated `?graph_id=` params on hosted `GET /v1/talking-points` without breaking OpenAPI or direct calls, ensure `sdk.close()` runs on scope refusal, and eliminate internal namespace leaks in `HTTP 403` bodies on both hosted and self-hosted `GET /v1/talking-points`.
**Acceptance:** Both hosted routes accept verified `public_graph_id` and `canonical_graph_id`, reject mismatched/stale-SDK/unbound-tenant/tenant-conflicting IDs with `403`, reject repeated `?graph_id=` with `400` on hosted `GET /v1/talking-points`, preserve `graph_id` in `/openapi.json` and all 7 direct coroutine calls, close `sdk` on `403`, and return zero `org_...` namespace strings on `403` in both `hosted_api.py` and `selfhost_api.py`.
**Files:**

- Modify: `tortoise/hosted_api.py:77239-77294,77652-77660` (plus helper definition below line `77235`)
- Modify: `tortoise/selfhost_api.py:926-927`
- Test: `tests/test_17449_marketing_talking_point.py`
- Test: `tests/test_17571_talking_point_outcomes.py`
- Verify (read-only regression): `tests/test_17570_update_knowledge_projection_sync.py`

Steps:

1. Write failing route tests covering:
   - Hosted `GET /v1/talking-points?graph_id=g_0123456789abcdef` returns `200` for graph-bound and org-wide (`default_graph_id`) credentials whose opened SDK matches `_data_graph_name(org)` and `sdk._record_tenant == expected_tenant`, returns identical `items`/`count`/`cursor` to the canonical-ID response, and passes `graph_id=canonical_graph_id` and `allowed_scope_ids=frozenset({canonical_graph_id, "g_0123456789abcdef"})` to `poll_talking_points` (note: `GET` response envelope has no `graph_id` key; `tortoise/talking_points.py:669-675`).
   - Hosted `GET /v1/talking-points?graph_id=org_o1_g_0123456789abcdef` (canonical ID) also succeeds (`200`).
   - Hosted `GET /v1/talking-points?graph_id=g_0123456789abcdef` returns `403` without `org_` substring and calls `sdk.close()` when: (a) caller passes a foreign `g_other` (with matching SDK graph name and tenant), (b) opened SDK's `graph_name` disagrees with `_data_graph_name(org)` (isolating `ns_matches=False`: matching `sdk._record_tenant == expected_tenant` and `expected_tenant[1] == candidate_public_id`), (c) `sdk._record_tenant` is `None` while `expected_tenant` is non-`None` (Supabase enabled; isolating tenant check: matching `expected_ns == canonical_graph_id`), or (d) `sdk._record_tenant` disagrees with `_resolve_record_tenant(org)` or `expected_tenant[1] != candidate_public_id` (isolating tenant check: matching `expected_ns == canonical_graph_id`).
   - Hosted `GET /v1/talking-points` returns `403` with sanitized `"Graph scope does not match the authorized graph."` (no `org_`) and calls `sdk.close()` when `_checked_graph_scope` raises a namespace-carrying `TalkingPointScopeError` (e.g., `proj.graph_name = "org_o1_g_0123456789abcdef"` containing `org_`, with `sdk.graph_id = "g_declared_mismatch"`, hitting `tortoise/talking_points.py:439-441`).
   - Hosted `GET /v1/talking-points?graph_id=a&graph_id=b` returns `400`.
   - OpenAPI assertion: `"graph_id"` is present in `hosted_api.app.openapi()["paths"]["/v1/talking-points"]["get"]["parameters"]`.
   - Self-hosted `GET /v1/talking-points?graph_id=foreign` returns `403` with sanitized `"Graph scope does not match the authorized graph."` (does not contain the SDK's graph name).
   - Hosted `POST /v1/talking-points/outcomes?graph_id=g_0123456789abcdef` accepts the verified public `graph_id` (`201`, replay `200`, keeping `body["graph_id"] == canonical_graph_id` and `derive_outcome_identity` using `canonical_graph_id`) and refuses foreign, stale-SDK, `sdk._record_tenant is None` (when `expected_tenant` is non-`None`), or tenant-conflicting `graph_id` with `403` `outcome_sink_scope_refused`.
2. Run targeted pytest to confirm RED.
3. Implement `_check_hosted_talking_point_graph_scope` below line `77235` in `tortoise/hosted_api.py`, using a function-local import (`from tortoise.talking_points import TalkingPointScopeError, _checked_graph_scope`) — NOT a top-level import — so call-time monkeypatching (`tests/test_17571_talking_point_outcomes.py:1698`) continues to work. Update hosted `list_talking_points` (`:77240`) to keep `graph_id: str | None = None` and append `request: Request = None` (verified compatible with `from __future__ import annotations`: injects `Request` over HTTP, keeps `graph_id` in OpenAPI, defaults `request=None` on direct calls — unlike `request: Request | None = None`, which raises `FastAPIError`). When `request is not None`, inspect `request.query_params.getlist("graph_id")` (reject `>1` or blank with `400`); when `request is None`, validate `graph_id`. Run `_check_hosted_talking_point_graph_scope` inside `try: ... finally: sdk.close()` (`:77271-77294`) and return static `403` `"Graph scope does not match the authorized graph."`. Update `post_talking_point_outcome` (`:77653`) to call `_check_hosted_talking_point_graph_scope(org, sdk, query_graph_id)[0]`. Update self-hosted `list_talking_points` (`tortoise/selfhost_api.py:927`) to return static `"Graph scope does not match the authorized graph."`.
4. Run `tests/test_17449_marketing_talking_point.py`, `tests/test_17571_talking_point_outcomes.py`, `tests/test_17570_update_knowledge_projection_sync.py`, and `ruff check` on all touched files to confirm GREEN.

#### Task 3: Mutation proofs, discovery-coverage check & pre-PR compliance checks

**Intent:** Prove every fail-closed refusal branch and caller-discovery predicate is falsifiable and passes repo guards.
**Acceptance:** All 7 targeted mutations turn their guarding test RED (then restore exact bytes and re-pass GREEN); discovery check passes on `tortoise/` and fails on a negative control; `ruff` and `check-test-isolation.sh` pass; and `tools/hosted_api_cite_census.py --json` before/after comparison confirms edits stay below `hosted_api.py:77235` with deltas solely from new citations added by this PR (no pre-existing stale census note files edited or `--refresh`ed).
**Files:**

- Temporary mutations reverted before commit

Steps:

1. Run 7 targeted mutations, confirming each turns its guarding test RED before restoring exact bytes:
   - `(a)` skip `ns_matches` check in `_check_hosted_talking_point_graph_scope`
   - `(b1)` skip `tenant_ok` check in `_check_hosted_talking_point_graph_scope`
   - `(b2)` weaken `tenant_ok` back to `(carried_tenant is None) or (...)`
   - `(c)` skip repeated `?graph_id=` check on hosted `GET /v1/talking-points`
   - `(d)` restore `detail=str(exc)` on hosted `GET /v1/talking-points` `403` (caught by the `sdk.graph_id != proj.graph_name` test hitting `tortoise/talking_points.py:439-441`)
   - `(e)` restore `detail=str(exc)` on selfhost `GET /v1/talking-points` `403`
   - `(f)` skip foreign-node filtering in `_node_is_foreign`
2. Run the caller-discovery check against `grep -rnE "talking-points|TalkingPointScopeError|_checked_graph_scope|resolve_graph_scope|read_talking_points|poll_talking_points|read_portfolio" tortoise/` asserting every non-docstring match maps to buckets 1–4, plus a negative control proving an unmapped synthetic entry fails closed.
3. Run `tests/test_17449_marketing_talking_point.py`, `tests/test_17571_talking_point_outcomes.py`, `tests/test_17570_update_knowledge_projection_sync.py`, `ruff check`, `check-test-isolation.sh`, and `tools/hosted_api_cite_census.py --json` before and after staging/committing this PR's diff, verifying: (i) edits to `tortoise/hosted_api.py` touch only lines below `77235` (zero existing line numbers shifted above the census boundary at `tortoise/hosted_api.py:77237`), (ii) the only measured changes in `citing_files` / `distinct_targets` / `above_pivot` come exclusively from newly added `hosted_api.py:<n>` citations in this PR's own committed files (this plan doc and any new test comments), and (iii) no pre-existing stale census note files (`tortoise/activation_scorecard.py`, `docs/evidence/13094-graphevent/README.md`, or existing census comments in `tortoise/hosted_api.py`) are edited or `--refresh`ed (out of scope; see `#15836`).

### Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 Hosted `GET /v1/talking-points?graph_id=<public_graph_id>` and `POST /v1/talking-points/outcomes?graph_id=<public_graph_id>` accept the credential's verified public `graph_id` (`org["graph_id"]` or non-`"default"` `org["default_graph_id"]` when proven bound to `sdk`'s opened graph) and preserve `canonical_graph_id` (`proj.graph_name`) for `#17571` identity derivation → caught by `tests/test_17449_marketing_talking_point.py` asserting HTTP `200`, identical `items`/`count`/`cursor` to canonical-ID response, and `poll_talking_points` receiving `graph_id=canonical_graph_id` + `allowed_scope_ids=frozenset({canonical_graph_id, public_graph_id})`, plus `tests/test_17571_talking_point_outcomes.py` asserting `201`/`200` and `body["graph_id"] == canonical_graph_id`.
- R2 Cross-graph, forged, stale-SDK, unbound-tenant (`sdk._record_tenant is None` when `expected_tenant` is non-`None`), or tenant-conflicting `graph_id` values fail closed with `HTTP 403` on both routes — never admitting `public_graph_id` unless `ns_matches` and `carried_tenant == expected_tenant` (and `expected_tenant[1] == candidate_public_id` when non-`None`) → caught by deny matrix tests + mutations `(a)`, `(b1)`, and `(b2)`.
- R3 Repeated `?graph_id=a&graph_id=b` on hosted `GET /v1/talking-points` fails closed with `HTTP 400` (matching `POST /v1/talking-points/outcomes`) → caught by repeated-param test + mutation `(c)`.
- R4 `HTTP 403` responses from `GET /v1/talking-points` (hosted and selfhost) return sanitized static `"Graph scope does not match the authorized graph."` containing zero internal FalkorDB namespace strings (`org_<org_id>...`), including when `_checked_graph_scope` raises a namespace-carrying `TalkingPointScopeError` (`tortoise/talking_points.py:439-441`), while `POST /v1/talking-points/outcomes` preserves its structured `outcome_sink_scope_refused` 403 envelope → caught by 403 body assertions + mutations `(d)` and `(e)`.
- R5 `_node_is_foreign` accepts talking-point nodes carrying either `canonical_scope` or the verified `public_graph_id` when `allowed_scope_ids` is passed from hosted `GET /v1/talking-points`, while still excluding nodes stamped with any foreign graph ID, rejecting non-str/blank entries in `allowed_scope_ids`, and preserving default `allowed_scope_ids=None` behavior for SDK callers → caught by `_node_is_foreign` / `read_talking_points` tests + mutation `(f)`.
- R6 Adding `request: Request = None` to hosted `list_talking_points` preserves the declared `graph_id` parameter in `/openapi.json`, keeps all 7 direct coroutine calls working (`tests/test_17449_marketing_talking_point.py:671,678,684,687,690,702`, `tests/test_17570_update_knowledge_projection_sync.py:606`), and guarantees `sdk.close()` runs on `403` scope refusal → caught by the OpenAPI schema assertion, direct-call regression suites, and `sdk.close()` assertion on `403`.
**Threat classes:** (not adversarial)
**Out of scope — must NOT be raised** (note, file, do not chase):
- pre-existing defects outside the diff (including `#17829` 1-vCPU load saturation and pre-existing `hosted_api_cite_census.py` drift on unrelated files) · style/prose preference with no behaviour change
- switching graphs via `?graph_id=` on org-wide credentials (multi-graph routing is separate from scope verification) · architectures the plan did not propose · incidental test/fixture shape
**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.
