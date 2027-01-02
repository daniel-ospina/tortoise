"""Self-host REST surface (#525).

Single-tenant REST API for the self-host daemon. Routes are DECLARED BY HAND in
this module — it imports neither `TOOL_REGISTRY` nor `RestSpec`, so the registry
is NOT the source of truth here. The hosted twin of each route lives in
`tortoise/hosted_api.py` (also hand-written); that module is where a route's
contract is recorded. Auth follows selfhost auth_mode: `static` (Bearer
TORTOISE_API_KEY, hmac compare) or `none` (loopback-bound eval — the startup
guard in selfhost.py refuses non-loopback none-mode).

Operations mirror the MCP tools (namespace="selfhost"): create/query points,
hybrid search, EP dreaming.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import threading
from collections.abc import Mapping
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from tortoise.domain_loader import known_kinds
from tortoise.env_truthy import env_flag

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")


class CreatePointRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=10000)
    kind: str = Field(default="statement")
    tags: list[str] = Field(default_factory=list)
    dedup: bool = Field(default=True)
    # #4032: parity with hosted_api.CreatePointRequest — the SAME hosted client
    # (agent-infra scripts/tortoise-memory.mjs, TORTOISE_BASE_URL pointing
    # here for a self-hosted daemon) sends `confidence` / `authoredBy`, and
    # pydantic's default `extra='ignore'` DROPPED them at this boundary too —
    # the write reported ok while neither was stored. `sdk.create_point`
    # persists both as props, so declare + forward them.
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    authoredBy: str | None = Field(default=None, min_length=1, max_length=200)
    # #1088: the same parity gap as the two fields above, closed at the SAME
    # time as hosted_api.CreatePointRequest — the REST write surface can
    # AUTHOR a calibration baseline, the capability the MCP
    # ``tortoise_create_point`` tool has had all along. Without it a self-host
    # client writes a LIVE point that ``/v1/dream`` then refuses (the
    # fail-closed #344/#1157 gate) and can never make it EP-able. Resolved
    # into the ep_alpha/ep_beta baseline, NOT stored as a Point prop (unlike
    # confidence/authoredBy above). A dedup hit is the DEFAULT path here
    # (``dedup`` defaults True, unlike the hosted mirror), so #7980 matters
    # more on this surface: ``create_point`` now applies the authored prior to
    # the existing point when it carries no baseline yet, and preserves the
    # one it already has (with a logged warning) otherwise — never a silent
    # drop.
    credibility: str | int | float | None = None
    # #13173 Step 2 (owner-approved 2026-12-16): optional idempotency key,
    # also accepted via the X-Idempotency-Key header.
    idempotency_key: str | None = Field(default=None, max_length=255)

    @field_validator("kind")
    @classmethod
    def valid_kind(cls, v: str) -> str:
        if v not in known_kinds():
            raise ValueError(f"kind must be one of {sorted(known_kinds())}")
        return v

    @field_validator("tags")
    @classmethod
    def valid_tags(cls, v: list[str]) -> list[str]:
        for t in v:
            if not t or len(t) > 200:
                raise ValueError("each tag must be 1-200 characters")
            if any(ch in t for ch in "\n\r\t"):
                raise ValueError("tags cannot contain newlines or tabs")
        return v

    @field_validator("credibility")
    @classmethod
    def valid_credibility(cls, v):
        # #1088: resolve the ladder word/scale up front (the SDK's own
        # resolver) so a typo is the 422 the sibling author fields promise,
        # never the route's catch-all 500.
        if v is None:
            return v
        from tortoise.source_credibility import credibility_prior
        if credibility_prior(v) is None:
            raise ValueError(
                f"Unknown credibility {v!r}. Ladder words: gold / high / "
                "medium / low / unverified (or the T0-T4 / numeric forms).")
        return v


class PointResponse(BaseModel):
    id: str
    content: str
    kind: str
    created_at: str | None = None


def _require_key(authorization: str | None = Header(default=None)) -> None:
    """Static-key auth when auth_mode=static; allow in none mode (loopback).

    Contract (code-review P2, #525): when no key is configured the daemon is
    in auth_mode=none — the startup guard in selfhost.py refuses none-mode on
    non-loopback binds, so allow here is loopback-scoped only. This router is
    daemon-scoped; do not mount it in other apps without an explicit key.
    Reads the key per request (env may be set by config/CLI before serving).
    """
    api_key = os.environ.get("TORTOISE_API_KEY")
    if not api_key:
        return  # auth_mode=none — loopback-guarded at startup
    if (
        not authorization
        or not authorization.startswith("Bearer ")
        or not hmac.compare_digest(authorization[7:].encode(), api_key.encode())
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


# #1475: per-request SDKs are closed-on-GC, which would shut down the
# embedded redislite server between requests (create → list → dead socket).
# Pin ONE SDK per embedded DB path as the server's liveness anchor (mirrors
# hosted_api._FALLBACK_KEEPALIVE); fresh per-request SDKs share the pinned
# server via the same path. Keyed by the resolved DB path (which must be
# threaded into the request SDK too — see _sdk) because selfhost tests
# reload the module per-test with a fresh path; a single "selfhost" key
# would pin the FIRST test's server and orphan every later one.
_SELFHOST_KEEPALIVE: dict[str, TortoiseSDK] = {}  # noqa: F821


def _resolve_embedded_db_path() -> str:
    """Resolve the embedded DB path, mirroring hosted_api._resolve_embedded_db_path (the policy moved out of hosted _make_sdk in #2251):
    TORTOISE_DB_PATH (returned verbatim when its dirname is non-empty and
    creatable), else /data/tortoise.db, with a tempdir fallback whenever
    makedirs(dirname) raises OSError — /data unwritable (test env / bare
    daemon run), dirname-is-a-file, or an empty dirname from an empty-string
    env or bare filename. The anchor AND the per-request SDK must agree on
    this path or the anchor pins a stray server while requests close-on-GC
    the real one (the #1475 regression silently persists)."""
    db_path = os.environ.get("TORTOISE_DB_PATH", "/data/tortoise.db")
    try:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
    except OSError:
        import tempfile
        db_path = os.path.join(tempfile.gettempdir(), "tortoise.db")
    return db_path


# #2179: concurrent first _sdk() calls raced the keepalive check-then-create
# (mirror of hosted_api #2172) — two threads could both see an empty
# _SELFHOST_KEEPALIVE entry, both open the same embedded db_path, and the
# setdefault loser was dropped UNCLOSED (its redislite daemon could die
# mid-request → ConnectionError / silent empty-graph reads). _SELFHOST_LOCK
# serializes the miss/stale path (re-check + evict + create + insert) so
# exactly ONE anchor per path is ever created; a healthy-anchor hit stays
# lock-free (the designed steady state — concurrent per-request fresh SDKs
# attach to the anchored daemon). The selfhost lane is all-async today, but
# TestClient/portal threads and any to_thread pool make it a REAL thread
# race exactly as the hosted lane became (#2172). No re-entrancy/deadlock:
# the SDK/projection stack never imports selfhost_api, and the lock is never
# held across the per-request fresh-SDK construction below.
_SELFHOST_LOCK = threading.Lock()


def _anchor_usable(anchor: TortoiseSDK, db_path: str) -> bool:  # noqa: F821
    """True if the anchored SDK still holds the CURRENT embedded DB.

    Mirrors tortoise/hosted_api.py:_anchor_usable (keep in sync — #2179):
    path drift (anchor bound to a PREVIOUS db_path whose daemon may still
    answer queries — a ping alone cannot detect it) or a dead daemon with
    the same path (crash / volume wipe — probe catches). The path comparison
    is O(1) and runs before the graph probe so a drifted anchor is evicted
    without a query."""
    proj = getattr(anchor, "_proj", None)
    if proj is None:
        return False
    proj_path = getattr(proj, "_path", None)
    if proj_path is not None:
        try:
            same = (str(proj_path) == str(db_path)) or (
                str(proj_path) != ":memory:"
                and os.path.abspath(proj_path) == os.path.abspath(db_path)
            )
        except (TypeError, ValueError):
            same = False
        if not same:
            return False
    return proj._probe_ok()


def _init_selfhost_onboarding(sdk, target: str) -> None:
    """#2007 (W12): the selfhost SDK/API init seam.

    Rides the SDK factory BOTH surfaces already go through (this module's
    REST routes; ``mcp_auth._get_org_sdk`` for the selfhost MCP transport), so
    the selfhost OnboardingState node exists from the first agent interaction.
    Memoized per target and best-effort — a graph failure must never fail an
    unrelated request, and the node self-heals on the next init."""
    from tortoise.onboarding import selfhost as _sh
    _sh.ensure_selfhost_onboarding_once(sdk, target=target)


def selfhost_journal_path() -> str | None:
    """The per-graph JSONL rebuild journal for the self-host deployment (#8497).

    The REST door (`/v1/*`) built every SDK with NO ``event_log_path``, so it
    was journal-less EVEN WHEN ``TORTOISE_EVENT_LOG_BASE_DIR`` was set — arming
    the env var alone armed the MCP door and left this one writing an
    unrecorded graph (a partial journal looks like a record and is not one).
    Arm the deployment default first (``config.ensure_selfhost_event_log``),
    then derive through ``config._resolve_event_log_path`` — the ONE derivation
    of (namespace, graph_name) → journal, so this cannot key the journal to a
    graph the SDK does not open (the #4240 review's divergence class).

    The namespace is ``mcp_auth.SELFHOST_ORG_ID``, not a literal: the MCP door
    keys its journal off that constant, and a literal here would silently split
    the two doors' journals the day the constant changes — the very divergence
    the single derivation exists to prevent.
    """
    from tortoise.config import _resolve_event_log_path, ensure_selfhost_event_log
    from tortoise.mcp_auth import SELFHOST_ORG_ID

    ensure_selfhost_event_log()
    return _resolve_event_log_path(namespace=SELFHOST_ORG_ID, graph_name=None)


def _sdk():
    from tortoise.sdk import TortoiseSDK

    # #8497: resolve ONCE and thread the SAME path into the anchor and every
    # per-request SDK (a path mismatch would defeat the keepalive and, worse,
    # leave one of them unarmed on the §17.1 guard).
    event_log_path = selfhost_journal_path()
    if not os.environ.get("TORTOISE_DB_URI"):
        # Embedded mode: hold the server alive across requests (see above).
        db_path = _resolve_embedded_db_path()
        # Fast path (lock-free steady state): reuse a healthy anchor as-is.
        anchor = _SELFHOST_KEEPALIVE.get(db_path)
        if anchor is None or not _anchor_usable(anchor, db_path):
            # Miss or stale — serialize the evict+create+insert (#2179, the
            # hosted_api #2172 shape): the in-lock re-check re-arbitrates
            # against the anchor the winner stored, so a waiter never
            # evicts/duplicates the winner's fresh anchor.
            with _SELFHOST_LOCK:
                anchor = _SELFHOST_KEEPALIVE.get(db_path)
                if anchor is not None and not _anchor_usable(anchor, db_path):
                    # Stale/dead anchor (path drift or a daemon crash, or a
                    # stored-unconnected _proj=None from a transient failure —
                    # the old self-heal branch evicts instead): close + drop
                    # so the recreate below binds the CURRENT path.
                    try:  # noqa: SIM105
                        anchor.close()
                    except Exception:
                        pass
                    _SELFHOST_KEEPALIVE.pop(db_path, None)
                    anchor = None
                if anchor is None:
                    anchor = TortoiseSDK(db_path=db_path, namespace="selfhost",
                                         event_log_path=event_log_path)
                    try:  # noqa: SIM105
                        anchor._get_proj()  # eager: hold the connection so the server survives
                    except Exception:
                        # Keepalive is best-effort — a transient connect failure must not
                        # fail this request; the request SDK connects lazily anyway and the
                        # anchor may connect on a later call.
                        pass
                    _SELFHOST_KEEPALIVE.setdefault(db_path, anchor)
        # Thread the SAME resolved path into the request SDK so anchor and
        # request share one server (path mismatch would defeat keepalive).
        sdk = TortoiseSDK(db_path=db_path, namespace="selfhost",
                          event_log_path=event_log_path)
        _init_selfhost_onboarding(sdk, db_path)
        return sdk
    sdk = TortoiseSDK(namespace="selfhost", event_log_path=event_log_path)
    _init_selfhost_onboarding(sdk, os.environ.get("TORTOISE_DB_URI", ""))
    return sdk


def _normalize_labels(raw) -> tuple[str, ...]:
    """Strict label-set normalizer for the ``#3998`` disclosure grading.

    Anything that is not a non-empty iterable of non-empty strings grades as
    ``()`` (not publishable) so malformed rows fail closed.
    """
    if (
        isinstance(raw, (list, tuple, set, frozenset))
        and raw
        and all(isinstance(lbl, str) and lbl for lbl in raw)
    ):
        return tuple(raw)
    return ()


def _hit_dict(r) -> dict:
    """Normalize an FTS hit (dict or SearchResult-like) to a plain dict."""
    if isinstance(r, Mapping):
        return dict(r)
    if hasattr(r, "to_dict"):
        return dict(r.to_dict())
    return dict(r)


def _point_out(result: dict) -> dict:
    # Handles raw-property dicts (pointKind/createdAt), registry REST models
    # (kind/created_at), and FTS SearchResult.to_dict() (point_kind — code-review
    # P2-1, #525).
    return {
        "id": result.get("id", ""),
        "content": result.get("content", ""),
        "kind": result.get("pointKind", result.get("kind", result.get("point_kind", ""))),
        "created_at": result.get("createdAt", result.get("created_at")),
    }


@router.post("/points", response_model=PointResponse, dependencies=[Depends(_require_key)])
async def create_point(
    body: CreatePointRequest,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
):
    """Create a Point in the self-host graph (registry: POST /v1/points)."""
    from tortoise.write_idempotency import (
        IdempotencyAmbiguous,
        IdempotencyInFlight,
        IdempotencyStoreUnavailable,
        fingerprint_for_write,
        graph_identity_for_sdk,
        normalize_idempotency_key,
    )
    from tortoise.write_idempotency import (
        open_store as _open_write_idem_store,
    )
    sdk = _sdk()
    try:
        _idem_key = normalize_idempotency_key(body.idempotency_key)
        if not _idem_key:
            _idem_key = normalize_idempotency_key(x_idempotency_key)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    def _create_point_local() -> dict:
        # #4032/#1088: forward caller confidence/authoredBy/credibility as
        # props — only when supplied (a None would stamp a null property).
        _author_props: dict = {}
        if body.confidence is not None:
            _author_props["confidence"] = body.confidence
        if body.authoredBy is not None:
            _author_props["authoredBy"] = body.authoredBy
        if body.credibility is not None:
            _author_props["credibility"] = body.credibility
        return sdk._create_point(
            content=body.content,
            kind=body.kind,
            tags=body.tags,
            dedup=body.dedup,
            **_author_props,
        )

    if not _idem_key:
        # Unkeyed calls keep the exact pre-existing inline path (no thread hop).
        try:
            result = _create_point_local()
        except Exception:  # noqa: BLE001, RUF100
            _logger.exception("selfhost create_point failed")
            raise HTTPException(status_code=500, detail="Internal error")  # noqa: B904
        return _point_out(result)

    _idem_fp = fingerprint_for_write(
        org_id="selfhost",
        graph_id=graph_identity_for_sdk(sdk),
        operation="rest.selfhost.create_point",
        idempotency_key=_idem_key)
    try:
        _idem_store = await asyncio.to_thread(_open_write_idem_store)
        _replayed, _stored = await asyncio.to_thread(
            _idem_store.lookup_resolved, _idem_fp)
    except IdempotencyStoreUnavailable:
        raise HTTPException(
            status_code=503,
            detail={"error": "idempotency_store_unavailable",
                    "message": "idempotency ledger unavailable — retry shortly"},
        ) from None
    if _replayed:
        return _point_out(_stored)

    def _write_keyed() -> dict:
        # Acquire + write + confirm/release run in ONE worker thread so a
        # cancelled request cannot strand the claim while the write commits.
        state, payload = _idem_store.acquire(_idem_fp)
        if state == "resolved":
            return payload
        if state == "acquired_pending":
            # This door never creates a pending secondary write; refuse its own
            # claim cleanly instead of stringifying the tuple into an owner.
            owner, _partial_result, _pending = payload
            _idem_store.release(_idem_fp, str(owner))
            raise RuntimeError(
                "selfhost create_point has no pending completion step")
        owner = str(payload)
        try:
            out = _create_point_local()
        except BaseException:
            _idem_store.release(_idem_fp, owner)
            raise
        stored = {
            "id": out["id"],
            "content": out.get("content", ""),
            "pointKind": out.get("pointKind", out.get("kind", "")),
            "createdAt": out.get("createdAt", out.get("created_at", "")),
        }
        _idem_store.confirm(_idem_fp, stored, owner=owner)
        return stored

    try:
        result = await asyncio.to_thread(_write_keyed)
    except IdempotencyAmbiguous as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "idempotency_key_ambiguous",
                    "message": str(exc)},
        ) from None
    except IdempotencyInFlight:
        raise HTTPException(
            status_code=409,
            detail="another request with this idempotency_key is still in flight",
        ) from None
    except IdempotencyStoreUnavailable:
        raise HTTPException(
            status_code=503,
            detail={"error": "idempotency_store_unavailable",
                    "message": "idempotency ledger unavailable — retry shortly"},
        ) from None
    except Exception:  # noqa: BLE001, RUF100
        _logger.exception("selfhost create_point failed")
        raise HTTPException(status_code=500, detail="Internal error")  # noqa: B904
    return _point_out(result)


@router.get("/points", response_model=list[PointResponse], dependencies=[Depends(_require_key)])
async def list_points(
    kind: str | None = None,
    tag: str | None = None,
    limit: int = Query(50, ge=1, le=1000),
):
    """Query Points in the self-host graph (optional kind/tag filters)."""
    if kind and kind not in known_kinds():
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(known_kinds())}")
    sdk = _sdk()
    proj = sdk._get_proj()
    conditions = ["n.is_operator = false"]
    params: dict = {"limit": limit}
    if kind:
        _expanded = sdk._read_filter_kinds(kind)
        _kcids = sdk._resolve_filter_kind_concept_ids(proj, kind, entity_type="point")
        if len(_expanded) == 1:
            if _kcids:
                conditions.append("(n.pointKind = $kind OR n.kindConceptId IN $kcids)")
                params["kcids"] = _kcids
            else:
                conditions.append("n.pointKind = $kind")
            params["kind"] = _expanded[0]
        else:
            if _kcids:
                conditions.append("(n.pointKind IN $kinds OR n.kindConceptId IN $kcids)")
                params["kcids"] = _kcids
            else:
                conditions.append("n.pointKind IN $kinds")
            params["kinds"] = _expanded
    tag_clause = ""
    if tag:
        _cids = sdk._resolve_filter_concept_ids(proj, tag)
        _norm_tag = str(tag).strip().lower()
        params["norm_tag"] = _norm_tag
        if _cids:
            tag_clause = "-[:TAGGED]->(tgt)"
            conditions.append(
                "(('Concept' IN labels(tgt) AND tgt.id IN $cids) "
                "OR ('Tag' IN labels(tgt) AND toLower(toString(tgt.name)) = $norm_tag))"
            )
            params["cids"] = _cids
        else:
            tag_clause = "-[:TAGGED]->(t:Tag)"
            conditions.append("toLower(toString(t.name)) = $norm_tag")
    query = (
        f"MATCH (n:Point){tag_clause} WHERE "
        + " AND ".join(conditions)
        + " RETURN DISTINCT properties(n), labels(n) "
        "ORDER BY n.createdAt DESC LIMIT $limit"
    )
    try:
        rows = proj.g.query(query, params=params).result_set
    except Exception as e:  # noqa: BLE001, F841, RUF100
        _logger.exception("selfhost list_points failed")
        raise HTTPException(status_code=500, detail="Internal error")  # noqa: B904
    from tortoise.projection.entities import publishable_payload

    results = []
    for r in rows:
        raw_labels = _normalize_labels(r[1] if len(r) > 1 else None)
        d = publishable_payload(dict(r[0]), raw_labels)
        if "pointKind" in d:
            d["kind"] = d.pop("pointKind")
        # A withheld payload has no content/kind (and legacy URL-keyed :Source rows may lack id) —
        # the response model's required fields fall back to the same empties `_point_out` uses.
        d.setdefault("id", "")
        d.setdefault("content", "")
        d.setdefault("kind", "")
        results.append(d)
    return results


@router.get("/points/{point_id}", response_model=PointResponse, dependencies=[Depends(_require_key)])
async def get_point(point_id: str):
    """Get a single Point by id."""
    from tortoise.cache_projection import CacheProjectionError
    from tortoise.record_projection import RecordProjectionError
    from tortoise.record_serve import RecordServeError, RecordUnavailable
    from tortoise.residency import RESIDENCY_FIELD

    sdk = _sdk()
    served_out: dict = {}
    try:
        result = sdk._get_point(point_id, served_out=served_out)
    except RecordUnavailable as exc:
        _logger.exception("selfhost get_point record unavailable")
        raise HTTPException(status_code=503, detail="Record unavailable") from exc
    except (RecordServeError, CacheProjectionError, RecordProjectionError) as exc:
        _logger.exception("selfhost get_point failed")
        raise HTTPException(status_code=500, detail="Internal error") from exc
    # get_point returns {} for a missing id (code-review P2), and a cache miss
    # carrying only the residency marker is an absence too — never an empty 200.
    if not result or not any(k != RESIDENCY_FIELD for k in result):
        raise HTTPException(status_code=404, detail="Point not found")
    return _point_out(result)


@router.get("/search", response_model=list[PointResponse], dependencies=[Depends(_require_key)])
async def search(q: str, limit: int = Query(10, ge=1, le=100)):
    """Hybrid search (registry: GET /v1/search)."""
    sdk = _sdk()
    try:
        # Registry-aligned hybrid search (tortoise_search → tortoise_fts_query):
        # FTS/vector/RRF with an in-memory TF-IDF degradation path — works on
        # remote FalkorDB AND embedded eval (code-review P1, #525).
        results = sdk._tortoise_fts_query(query=q, limit=limit)
        hits = [_hit_dict(r) for r in results]
        if not hits:
            return []
        from tortoise.projection.entities import label_set_publishable

        ids = [hit["id"] for hit in hits if isinstance(hit.get("id"), str)]
        if not ids:
            return []
        proj = sdk._get_proj()
        rows = proj.g.ro_query(
            "MATCH (n:Point) WHERE n.id IN $ids RETURN n.id, labels(n)",
            params={"ids": ids},
        ).result_set
        labels_by_id: dict[str, list[tuple[str, ...]]] = {}
        for row in rows:
            if row and isinstance(row[0], str):
                labels_by_id.setdefault(row[0], []).append(
                    _normalize_labels(row[1] if len(row) > 1 else None))
        out = []
        for hit in hits:
            hit_id = hit.get("id")
            if not isinstance(hit_id, str):
                continue
            row_label_sets = labels_by_id.get(hit_id)
            if row_label_sets and all(
                label_set_publishable(labels) for labels in row_label_sets
            ):
                out.append(_point_out(hit))
        return out
    except Exception as e:  # noqa: BLE001, F841, RUF100
        _logger.exception("selfhost search failed")
        # Defensive CONTAINS fallback (FTS genuinely unavailable).
        try:
            from tortoise.projection.entities import (
                PUBLISHABLE_PAYLOAD_LABELS,
                publishable_payload,
            )

            proj = sdk._get_proj()
            query = (
                "MATCH (n:Point) WHERE n.is_operator = false "
                "AND ALL(lbl IN labels(n) WHERE lbl IN $publishable_labels) "
                "AND toLower(n.content) CONTAINS toLower($q) "
                "RETURN properties(n), labels(n) "
                "ORDER BY n.createdAt DESC LIMIT $limit"
            )
            rows = proj.g.query(query, params={
                "q": q,
                "limit": limit,
                "publishable_labels": sorted(PUBLISHABLE_PAYLOAD_LABELS),
            }).result_set
            return [
                _point_out(publishable_payload(
                    dict(r[0]),
                    _normalize_labels(r[1] if len(r) > 1 else None),
                ))
                for r in rows
            ]
        except Exception as e2:  # noqa: BLE001, RUF100
            _logger.exception("selfhost search fallback failed")
            raise HTTPException(status_code=500, detail="Internal error") from e2


@router.get("/topics/{topic}/summary", dependencies=[Depends(_require_key)])
async def topic_summary(
    topic: str,
    max_seeds: int = Query(50, ge=1, le=200),
    max_hops: int = Query(1, ge=0, le=3),
    include_relationships: bool = Query(True),
):
    """Epistemic topic summarization — settled vs contested structure (#592).

    GET /v1/topics/{topic}/summary

    Returns the epistemic structure for a topic: significant/settled claims,
    contested claims, disputed NAND pairs, and argument topology.

    Classification uses EP posterior variance (persisted posterior (posterior_alpha/beta, falling back to ep_alpha/beta priors)):
    - significant: confidence_mean >= 0.7 AND variance < 0.01
    - contested: variance > 0.04 (destabilized posterior)
    - disputed pairs: NAND-connected where both have variance > 0.02
    """
    sdk = _sdk()
    try:
        result = sdk._topic_summarize(
            topic,
            max_seeds=max_seeds,
            max_hops=max_hops,
            include_relationships=include_relationships,
        )
        return result
    except Exception as e:  # noqa: BLE001, RUF100
        _logger.exception("selfhost topic summary failed")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/dream", dependencies=[Depends(_require_key)])
async def dream(full: bool = False, mode: str | None = None,
                budget: int | None = None):
    """Trigger EP stabilization (registry: POST /v1/dream).

    Epic 903-C8 (#1246): forwards mode/budget transparently (selfhost has
    no #329 bucket — the per-pass operator budget bounds stale-first
    passes).

    Incremental (default) or full=True whole-graph. Mirrors hosted_api.
    """
    sdk = _sdk()
    try:
        if mode is not None:
            result = sdk._dream(mode=mode, budget=budget)
        elif full:
            result = sdk._dream(full=True)
        else:
            result = sdk._dream(dirty_only=True)
        return {"status": "ok", "result": result}
    except Exception as e:  # noqa: BLE001, F841, RUF100
        _logger.exception("selfhost dream failed")
        raise HTTPException(status_code=500, detail="Internal error")  # noqa: B904


# ── POST /v1/context — phase-1 volunteering-memory delivery (#2103, D1) ─
# SELF-HOST parity: the SAME canonical pipeline the SDK method and the hosted
# endpoint call (TortoiseSDK.volunteer_context → tortoise/volunteer.py) served
# by the self-host container's own REST router. Single-tenant: the selfhost
# namespace graph, static/none auth_mode via the shared _require_key
# dependency. Request/response shape §3.2 — byte-contract-identical to hosted.


class _VolunteerTurn(BaseModel):
    role: str = Field(...)
    content: str = Field(..., max_length=20000)

    @field_validator("role")
    @classmethod
    def _valid_role(cls, v: str) -> str:
        if v not in ("user", "assistant", "system"):
            raise ValueError("role must be user|assistant|system")
        return v


class VolunteerContextRequest(BaseModel):
    window: list[_VolunteerTurn] = Field(...)
    session_id: str | None = Field(None, max_length=256)
    prior_context: str | None = Field(None, max_length=20000)
    min_confidence: float = Field(0.7, ge=0.0, le=1.0)
    max_pointers: int = Field(3, ge=1, le=5)
    why: bool = True
    intent: Literal["auto", "manual"] = "auto"
    delivered_ids: list[str] | None = Field(None, max_length=500)
    turn_index: int | None = Field(None, ge=1, le=10000)
    session_start_injected: bool = False
    turn_policy: Literal["balanced", "guardrail_only"] = "balanced"


def _selfhost_auto_inject_enabled() -> bool:
    """Self-host deployment ceiling for automatic memory injection (#15816)."""
    return env_flag("TORTOISE_AUTO_INJECT", True)


@router.get("/context", dependencies=[Depends(_require_key)])
async def session_context(
    intent: Literal["auto", "manual"] = Query("auto"),
):
    """Memory digest for session-start hooks (self-host parity with hosted GET /v1/context)."""
    import asyncio as _asyncio

    if intent == "auto" and not _selfhost_auto_inject_enabled():
        from tortoise.recall_neighborhood import empty_session_context
        return empty_session_context(policy_disabled=True, policy_scope="selfhost")
    sdk = _sdk()
    try:
        return await _asyncio.to_thread(sdk._session_context)
    except Exception:
        _logger.exception("selfhost session_context failed")
        raise HTTPException(status_code=500, detail="Context unavailable") from None
    finally:
        sdk.close()


@router.post("/context", dependencies=[Depends(_require_key)])
async def volunteer_context(body: VolunteerContextRequest):
    """Volunteer memory context for a turn window (self-host leg of #2103).

    One code path with SDK ``volunteer_context()`` (shared canonical
    pipeline) — the container serves the same contract as hosted. 422 on
    out-of-contract windows; fail-open content: retrieval/assembly errors
    degrade to the empty block + degraded_reason (never 503 on the read
    path — zero-LLM). The pipeline is CPU/DB-blocking, so it runs off the
    event loop (#1676) under a HARD ceiling (8 × SLO) — a pathological read
    degrades to ``timeout`` instead of stalling every other request on the
    daemon (SLO/parity with the hosted wrapper). NOT the session-start
    digest of any GET.
    """
    import asyncio as _asyncio
    import time as _time

    from tortoise.volunteer import (
        SLO_MS,
        VolunteerValidationError,
        degraded_response,
        empty_response,
        pipeline_deadline_scope,
        validate_request,
    )

    t0 = _time.monotonic()
    window = [t.model_dump() for t in body.window]
    try:
        validate_request(
            window, session_id=body.session_id,
            prior_context=body.prior_context,
            min_confidence=body.min_confidence,
            max_pointers=body.max_pointers, why=body.why,
            delivered_ids=body.delivered_ids,
            turn_index=body.turn_index,
            session_start_injected=body.session_start_injected,
            turn_policy=body.turn_policy,
        )
    except VolunteerValidationError as e:
        raise HTTPException(
            status_code=422,
            detail={"error_code": e.code, "message": e.message},
        ) from e
    if body.intent == "auto" and not _selfhost_auto_inject_enabled():
        return {
            **empty_response(),
            "policy_disabled": True,
            "policy_scope": "selfhost",
        }
    sdk = _sdk()
    completed = False
    _ceiling_s = SLO_MS * 8 / 1000.0

    def _run_volunteer():
        # Same deadline propagation as hosted /v1/context: leave a margin under
        # the route ceiling so the sync pipeline stops between stages and
        # releases this worker thread (wait_for cannot cancel it).
        _remaining_s = max(
            0.0, _ceiling_s - 0.2 - (_time.monotonic() - t0))
        with pipeline_deadline_scope(_remaining_s):
            return sdk._volunteer_context(
                window, body.session_id, body.prior_context,
                body.min_confidence, body.max_pointers, body.why,
                body.delivered_ids, body.turn_index,
                body.session_start_injected, body.turn_policy,
            )

    try:
        result = await _asyncio.wait_for(
            _asyncio.to_thread(_run_volunteer),
            timeout=_ceiling_s,
        )
        completed = True
    except TimeoutError:
        # Hard ceiling breached → fail-open degraded timeout (never 503, and
        # never a hung caller). The worker thread may still be running
        # (wait_for cancels the await, not the thread) — leave the SDK open
        # for it (read-only work), never close under it.
        _logger.warning("selfhost volunteer_context ceiling breached → timeout")
        return degraded_response("timeout")
    except VolunteerValidationError as e:
        # SDK-side validation parity (same rules — should not fire after the
        # handler check; kept for the SDK-first contract).
        sdk.close()
        raise HTTPException(
            status_code=422,
            detail={"error_code": e.code, "message": e.message},
        ) from e
    except Exception:
        # Fail-open content: never 503 on the zero-LLM read path.
        _logger.exception("selfhost volunteer_context degraded")
        sdk.close()
        return degraded_response("assembly_error")
    finally:
        if completed:
            sdk.close()
    return result


# ── Onboarding (self-hosted leg of #2001 W5 / #1999 W3 — #2007 W12) ──────
# Hand-declared routes, matching the hosted `hosted_api.py` contract, so an agent
# pointed at a self-hosted daemon needs no new client contract: `GET
# /v1/onboarding/state` + `POST /v1/onboarding/seed`. These two are the ONLY
# onboarding legs a deployment serves — the hosted surface also has
# `POST /v1/demo` and the two `github_*` routes, which #4282 Phase 3.2 left
# hosted-only. No Supabase, no hosted
# control plane — the FLOW state is the graph node and the anchors are the
# two Subjects from the two prompts (see tortoise/onboarding/selfhost.py).


class SelfhostSeedRequest(BaseModel):
    """The self-hosted user's two answers. Both REQUIRED — self-hosted has no
    JWT / ``teams.name`` / email to derive from, so a missing answer is a
    422, never an invented identity (DM-3). ``extra="forbid"``: an unknown
    field is a 422, never a silent ignore (the hosted seed request's
    contract)."""
    org_name: str = Field(..., min_length=1, max_length=200)
    person_name: str = Field(..., min_length=1, max_length=200)
    model_config = {"extra": "forbid"}


@router.get("/onboarding/state", dependencies=[Depends(_require_key)])
async def selfhost_onboarding_state():
    """Self-hosted onboarding FLOW projection (GET /v1/onboarding/state).

    Declared by hand here; the registry does not carry this route (#4282
    Phase 3.2).

    Graph-DOWN → 200 with the ``'unavailable'`` markers (never fabricated
    defaults, never a false "N of M complete") — the same contract the
    hosted projection serves."""
    from tortoise.onboarding import selfhost as _sh
    sdk = _sdk()
    try:
        return _sh.read_selfhost_state(sdk)
    finally:
        sdk.close()


@router.post("/onboarding/seed", dependencies=[Depends(_require_key)])
async def selfhost_onboarding_seed(body: SelfhostSeedRequest):
    """File the two onboarding anchor Subjects (Organization/organization +
    User/naturalPerson linked memberOf) from the self-hosted user's two
    answers (POST /v1/onboarding/seed).

    Declared by hand here; the registry does not carry this route (#4282
    Phase 3.2).

    Idempotent (replay reuses the anchors); a same-name Subject that is not
    this deployment's anchor returns ``status='collision'`` with ZERO writes
    (disambiguate, never a silent merge). Graph-down / unexpected failure →
    500 with the sibling routes' contract — retry-safe (the seed is
    all-or-nothing, and the step writes are first-write-wins)."""
    from tortoise.onboarding import selfhost as _sh
    sdk = _sdk()
    try:
        return _sh.seed_selfhost_anchors(
            sdk, org_name=body.org_name, person_name=body.person_name)
    except Exception as e:  # noqa: BLE001, RUF100
        _logger.exception("selfhost onboarding seed failed")
        raise HTTPException(status_code=500, detail="Internal error") from e
    finally:
        sdk.close()


@router.get("/talking-points", dependencies=[Depends(_require_key)])
async def list_talking_points(
    since: str | None = None,
    status: str | None = None,
    tag: str | None = None,
    graph_id: str | None = None,
    request: Request = None,
):
    """Read the marketing:talkingPoint strategy portfolio (`tortoise.talking_points.v1`).

    Optional ``since`` is a strict ISO-8601 invalidation cursor; ``status`` and
    ``tag`` filter the portfolio. ``graph_id`` (when supplied) must match the
    graph the SDK actually opened. Invalid cursors/filters return 400 and a
    mismatched ``graph_id`` returns 403.
    """
    from tortoise.talking_points import (
        InvalidISO8601Error,
        TalkingPointContractError,
        TalkingPointScopeError,
        poll_talking_points,
    )

    if request is not None and len(request.query_params.getlist("graph_id")) > 1:
        raise HTTPException(
            status_code=400,
            detail="Repeated graph_id query parameter is refused.",
        )
    if graph_id is not None and not graph_id.strip():
        raise HTTPException(status_code=400, detail="graph_id must be a non-empty string")
    sdk = _sdk()
    try:
        return poll_talking_points(
            sdk, since=since, status=status, tags=[tag] if tag else None,
            graph_id=graph_id,
        )
    except TalkingPointScopeError:
        raise HTTPException(
            status_code=403,
            detail="Graph scope does not match the authorized graph.",
        ) from None
    except (InvalidISO8601Error, TalkingPointContractError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        sdk.close()
