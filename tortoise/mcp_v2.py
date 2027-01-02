"""Tortoise MCP v2 — hybrid two-layer surface (AD-6 / AD-6b / AD-6e / AD-6g / AD-6h).

Layer 1: eight always-on core tools (<= 2,000 tokens upfront).
Layer 2: deferred atomic domain toolsets, reachable through
``tortoise_discover_tools`` and the three risk-tier dispatchers
(``tortoise_read_tool`` / ``tortoise_write_tool`` / ``tortoise_admin_tool``).

This module owns the metadata and handler bodies. Registration, middleware and
the wire-level transforms live in ``tortoise/mcp_server.py``.
"""
from __future__ import annotations

import contextlib
import contextvars
import inspect
import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import Context

from tortoise.query_refusal import QueryOmitted

CORE_TOOLS: tuple[str, ...] = (
    "tortoise_search",
    "tortoise_get",
    "tortoise_explore",
    "tortoise_ingest",
    "tortoise_discover_tools",
    "tortoise_read_tool",
    "tortoise_write_tool",
    "tortoise_admin_tool",
)

TOOLSETS: tuple[str, ...] = (
    "author", "decide", "history", "workspace", "reconcile", "attention",
)


def _err(message: str, code: str | None = None, **extra: Any) -> dict:
    out: dict[str, Any] = {"error": message}
    if code is not None:
        out["code"] = code
    out.update(extra)
    try:
        from tortoise.mcp_server import _SafeError
        return _SafeError(out)
    except Exception:
        return out


def _is_safe_error(value: Any) -> bool:
    return isinstance(value, dict) and type(value).__name__ == "_SafeError"


def _transport_gate():
    """Fail-closed transport/auth gate via mcp_server._safe (no I/O)."""
    try:
        res = _server()._safe(lambda: True)
    except Exception:
        return None
    if _is_safe_error(res) and isinstance(res.get("error"), str):
        return res
    return None


def _safe_msg(exc: Any) -> str:
    msg = str(exc.get("error", exc)) if isinstance(exc, dict) else str(exc)
    with contextlib.suppress(Exception):
        msg = _server()._scrub_error(msg)
    return msg


def _exc_err(exc: Exception, code: str | None = None, **extra: Any) -> dict:
    """Error envelope whose message is scrubbed by the server's scrubber."""
    from tortoise.hosted_coordination import CoordinationUnavailable

    if isinstance(exc, CoordinationUnavailable):
        return _err(
            "Sign-in is temporarily unavailable — try again in a moment.",
            "control_plane_unavailable")
    return _err(_safe_msg(exc), code, **extra)


def _server():
    from tortoise import mcp_server
    return mcp_server


def _sdk():
    return _server()._get_org_sdk()


def _call(fn, *args, **kwargs):
    return _server()._safe(fn, *args, **kwargs)


# ── Response hygiene ─────────────────────────────────────────────────────────
_STRIP_KEYS = frozenset({
    "embedding", "embeddingVector", "embedding_float", "embedding_verbatim",
    "embedding_preserved", "embeddingText", "embedding_text",
    "does_not_invalidate_on", "invalidates_on",
    "nudges", "advisories", "suggestions",
    "alpha", "beta", "variance", "effective_n", "effectiveN",
    "ep_alpha", "ep_beta", "posterior_alpha", "posterior_beta",
})


def _strip_payload(value: Any, *, drop_ep: bool = True) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in _STRIP_KEYS:
                continue
            if drop_ep and k in ("ep", "EP"):
                continue
            out[k] = _strip_payload(v, drop_ep=drop_ep)
        if _is_safe_error(value):
            try:
                from tortoise.mcp_server import _SafeError
                return _SafeError(out)
            except Exception:
                pass
        return out
    if isinstance(value, list):
        return [_strip_payload(v, drop_ep=drop_ep) for v in value]
    if isinstance(value, tuple):
        return [_strip_payload(v, drop_ep=drop_ep) for v in value]
    return value


def _contentiousness(ep: dict | None, pct: int | None) -> str:
    ep = ep if isinstance(ep, dict) else {}
    ev = ep.get("evidence") if isinstance(ep.get("evidence"), dict) else {}
    if ep.get("contested") is True or (ev.get("nand_count") or 0) > 0:
        return "contested"
    if ep.get("ep_state") == "contested":
        return "contested"
    if pct is not None and 25 <= pct <= 75:
        return "debated"
    return "uncontested"


def _plain_confidence(row: Any) -> Any:
    """Replace raw EP jargon with plain-English confidence % + contentiousness."""
    if isinstance(row, list):
        return [_plain_confidence(r) for r in row]
    if not isinstance(row, dict):
        return row
    out = dict(row)
    ep = out.get("ep") if isinstance(out.get("ep"), dict) else {}
    raw_mean = None
    for cand in (
        ep.get("confidence_mean"), ep.get("mean"),
        out.get("confidence_mean"), out.get("confidence"),
    ):
        if isinstance(cand, (int, float)) and not isinstance(cand, bool):
            raw_mean = float(cand)
            break
    if raw_mean is not None:
        pct = round(max(0.0, min(1.0, raw_mean)) * 100)
        out["confidence_percent"] = pct
        out["confidence_pct"] = pct
        out["confidence_label"] = f"{pct}%"
        out["contentiousness"] = _contentiousness(ep, pct)
    else:
        out.setdefault("confidence_percent", None)
        out.setdefault("confidence_pct", None)
        out.setdefault("confidence_label", None)
        out.setdefault("contentiousness", _contentiousness(ep, None))
    measured = raw_mean is not None or ep.get("ep_state") == "measured"
    pending = any(data.get(flag) for data in (out, ep) for flag in ("ep_dirty", "stale_unresolved"))
    out["confidence_freshness"] = "fresh" if measured and not pending else "pending"
    out.pop("ep", None)
    out.pop("EP", None)
    return _strip_payload(out)


def _rows_of(result: Any) -> tuple[list[dict], dict | None]:
    """Normalise a search/list reply into (rows, envelope)."""
    if isinstance(result, dict):
        if isinstance(result.get("results"), list):
            return result["results"], result
        if isinstance(result.get("result"), list):
            return result["result"], result
        return [], result
    if isinstance(result, list):
        return result, None
    return [], None


def _is_terminal_row(row: dict) -> bool:
    from tortoise.live import is_terminal_status
    return bool(is_terminal_status(
        row.get("status"),
        bool(row.get("outdated")),
        is_closed=row.get("isClosed"),
        stage_slot=row.get("pipelineSlot"),
    ))


# ── Core Layer 1 handlers ────────────────────────────────────────────────────

def _filter_clean_rows(rows: list, *, contested_only: bool = False,
                       min_confidence: float = 0.0) -> list:
    cleaned = [_plain_confidence(r) for r in rows]
    if contested_only:
        cleaned = [r for r in cleaned
                   if isinstance(r, dict) and r.get("contentiousness") != "uncontested"]
    if min_confidence and min_confidence > 0:
        floor = min_confidence * 100
        cleaned = [r for r in cleaned
                   if isinstance(r, dict)
                   and r.get("confidence_percent") is not None
                   and float(r["confidence_percent"]) >= floor]
    return cleaned


def _clean_search_rows(result: Any, *, contested_only: bool = False,
                       min_confidence: float = 0.0) -> Any:
    if _is_safe_error(result):
        return result
    rows, envelope = _rows_of(result)
    cleaned = _filter_clean_rows(rows, contested_only=contested_only,
                                 min_confidence=min_confidence)
    if envelope is not None:
        out = _strip_payload(envelope)
        if "results" in out:
            out["results"] = cleaned
        if "result" in out:
            out["result"] = cleaned
        if "results" not in out and "result" not in out:
            out["results"] = cleaned
        return out
    return {"results": cleaned}


def tortoise_search(query: str | None = None,
                    entity_type: str = "point",
                    kind: str | None = None,
                    scope: str | None = None,
                    contested_only: bool = False,
                    min_confidence: float = 0.0,
                    sort: str = "relevance",
                    limit: int = 10,
                    offset: int = 0,
                    graph: str | None = None,
                    # hidden legacy args (never advertised)
                    threshold: float = 0.0,
                    order_by: str | None = None,
                    relationship_filter: str | None = None,
                    traversal_path: str | None = None,
                    include_retracted: bool = False,
                    mode: str = "hybrid",
                    tag: str | None = None,
                    agent: str | None = None,
                    topics: list[str] | None = None,
                    after: str | None = None,
                    before: str | None = None,
                    title: str | None = None,
                    body: str | None = None,
                    repo: str | None = None,
                    entity_id: str | None = None,
                    ) -> Any:
    """Find things by text, or browse filtered claims when query is omitted.

    Returns plain-English confidence % and contentiousness instead of raw EP
    internals. `scope` is current | history | all; a query with
    scope='history' is supported (ended records matching the query).
    """
    gate = _transport_gate()
    if gate is not None:
        return gate
    if limit < 1:
        return _err("tortoise_search: limit must be positive", "invalid_arguments")
    if offset < 0:
        return _err("tortoise_search: offset must be nonnegative", "invalid_arguments")
    sdk = _sdk()
    sort_val = order_by or sort or "relevance"
    if sort_val not in ("relevance", "confidence", "graph"):
        sort_val = "relevance"
    has_query = query is not None and str(query).strip() != ""
    need_filter = bool(contested_only or (min_confidence and min_confidence > 0))

    def _mode_call(q):
        return _call(
            sdk.search_knowledge, q, mode=mode, kind=kind, tag=tag,
            entity_type=entity_type, limit=limit, offset=offset,
            include_retracted=include_retracted, scope=scope,
            min_confidence=min_confidence, order_by=sort_val,
            threshold=threshold, relationship_filter=relationship_filter,
            traversal_path=traversal_path, agent=agent, topics=topics,
            after=after, before=before, title=title, body=body, repo=repo,
        )

    def _paged_reply(rows_in, envelope, *, clean_now=True):
        cleaned = (_filter_clean_rows(rows_in, contested_only=contested_only,
                                      min_confidence=min_confidence)
                   if clean_now else rows_in)
        if sort_val == "confidence":
            cleaned = sorted(
                cleaned,
                key=lambda r: (isinstance(r, dict)
                               and r.get("confidence_percent") is not None,
                               r.get("confidence_percent") if isinstance(r, dict)
                               and isinstance(r.get("confidence_percent"), (int, float))
                               else -1),
                reverse=True)
        page = cleaned[offset: offset + limit]
        out = _strip_payload(envelope) if isinstance(envelope, dict) else {}
        if "results" in out or "result" not in out:
            out["results"] = page
        if "result" in out:
            out["result"] = page
        _server_total = out.get("total") if isinstance(out.get("total"), int) else None
        _window_cap = min(2000, max(offset + limit, limit * 4, 200))
        _saturated = len(rows_in) >= _window_cap
        _total = len(cleaned) if need_filter else max(len(cleaned), _server_total or 0)
        if _saturated and _server_total is None:
            _total = max(_total, offset + limit + 1)
        out["total"] = _total
        out["hasMore"] = (
            offset + limit < len(cleaned)
            or (_saturated and (_server_total is None or offset + limit < _server_total))
        )
        if "count" in out:
            out["count"] = len(page)
        return out

    def _scan_query(population: str):
        # Hybrid search takes no offset; fetch one wide window and page locally.
        scan_limit = min(2000, max(offset + limit, limit * 4, 200))
        if population == "history":
            res = _call(
                sdk.search_knowledge, query, mode=mode, kind=kind, tag=tag,
                entity_type=entity_type, limit=scan_limit,
                include_retracted=True, scope="all",
                min_confidence=min_confidence, order_by=sort_val,
                threshold=threshold,
                relationship_filter=relationship_filter,
                traversal_path=traversal_path, agent=agent, topics=topics,
                after=after, before=before, title=title, body=body, repo=repo,
            )
        else:
            res = _call(
                sdk.search_knowledge, query, mode=mode, kind=kind, tag=tag,
                entity_type=entity_type, limit=scan_limit,
                include_retracted=include_retracted, scope=scope,
                min_confidence=min_confidence, order_by=sort_val,
                threshold=threshold, relationship_filter=relationship_filter,
                traversal_path=traversal_path, agent=agent, topics=topics,
                after=after, before=before, title=title, body=body, repo=repo,
            )
        rows, env = _rows_of(res)
        if population == "history":
            rows = [r for r in rows if isinstance(r, dict) and _is_terminal_row(r)]
        return rows, env

    def _annotate_points(rows):
        if rows and entity_type == "point":
            from dataclasses import asdict

            from tortoise.ep_visibility import resolve_visible_ids
            from tortoise.search_engine import annotate_ep_batch

            # Stored properties omit the evidence used by text search.
            ids = [row["id"] for row in rows if row.get("id")]
            beliefs = annotate_ep_batch(
                sdk._get_proj().g, ids, visible_ids=resolve_visible_ids())
            rows = [
                {**row, "ep": asdict(beliefs[row["id"]])}
                if row.get("id") in beliefs else row
                for row in rows
            ]
        return rows

    def _browse_claims():
        # The SDK offset counts stored points. The MCP offset counts matches.
        # Retain at most the requested prefix between batches, even for a
        # confidence sort. Bound the walk by the first page's population.
        local = need_filter or sort_val == "confidence"
        start = 0 if local else offset
        stop = None
        matches = 0
        prefix = []
        while True:
            res = _call(
                sdk._list_knowledge, "claim", point_kind=kind,
                limit=200 if local else limit, offset=start,
                include_retracted=(include_retracted or scope == "all"),
            )
            if _is_safe_error(res):
                return res
            rows, env = _rows_of(res)
            rows = _annotate_points(rows)
            if not local:
                return _clean_search_rows({**(env or {}), "results": rows})
            if stop is None:
                stop = (env or {}).get("total", len(rows))
            cleaned = _filter_clean_rows(rows, contested_only=contested_only,
                                         min_confidence=min_confidence)
            matches += len(cleaned)
            prefix.extend(cleaned)
            if sort_val == "confidence":
                prefix.sort(key=lambda r: (r.get("confidence_percent") is not None,
                                           r.get("confidence_percent") or 0), reverse=True)
            del prefix[offset + limit:]
            start += len(rows)
            if start >= stop or not rows or (env or {}).get("hasMore") is False:
                return {"results": prefix[offset:], "total": matches,
                        "hasMore": offset + limit < matches}

    try:
        if not has_query and mode not in (None, "hybrid"):
            res = _mode_call(None)
            if mode == "issue_insight" and isinstance(res, dict):
                return _strip_payload(res)
            return _clean_search_rows(res, contested_only=contested_only,
                                      min_confidence=min_confidence)

        # Only graph search applies relationship filters, even without query text.
        if not has_query and not (relationship_filter or traversal_path):
            # Deterministic browse (replaces list_knowledge overlap).
            if scope != "history" and (
                entity_type == "source"
                or kind in ("source", "batch", "namespace", "topic", "diary")
            ):
                _kind = kind if kind in ("source", "batch", "namespace", "topic", "diary") else "source"
                if _kind == "source":
                    res = _call(sdk._list_knowledge, "source")
                elif _kind == "topic":
                    if not entity_id:
                        return _err(
                            "tortoise_search: kind='topic' requires entity_id (find one via tortoise_search or tortoise_explore)")
                    res = _call(sdk._list_knowledge, "topic", entity_id=entity_id)
                elif _kind == "diary":
                    if not agent:
                        return _err(
                            "tortoise_search: kind='diary' requires agent=<agent name>")
                    res = _call(sdk._list_knowledge, "diary", agent=agent,
                                limit=max(limit + offset, limit))
                else:
                    res = _call(sdk._list_knowledge, _kind,
                                limit=max(limit + offset, limit))
                rows, env = _rows_of(res)
                return _paged_reply(rows, env)
            if scope == "history":
                # Ended enumeration accepts a limit but no offset. Grow its
                # prefix before filtering so sparse matches stay reachable.
                size = min(10000, max(200, offset + limit + 1))
                while True:
                    res = _call(
                        sdk.search_knowledge, None, scope="history", kind=kind,
                        entity_type=entity_type, limit=size)
                    if _is_safe_error(res):
                        return res
                    rows, env = _rows_of(res)
                    if len(rows) < size:
                        break
                    if size == 10000:
                        return _err("History reached the SDK limit of 10000 rows. Narrow the search by kind.")
                    size = min(10000, size * 2)
                page = _paged_reply(_annotate_points(rows), {**(env or {}), "total": len(rows)})
                page["hasMore"] = offset + limit < page["total"]
                return page
            if entity_type == "point" and scope in (None, "current", "all"):
                return _browse_claims()
            else:
                if need_filter or offset:
                    res = _call(
                        sdk.search_knowledge, None, mode="hybrid",
                        entity_type=entity_type, kind=kind, scope=scope,
                        limit=min(2000, max(offset + limit, limit * 4, 200)),
                        min_confidence=min_confidence, order_by=sort_val,
                    )
                    rows, env = _rows_of(res)
                    return _paged_reply(rows, env)
                res = _call(
                    sdk.search_knowledge, None, mode="hybrid",
                    entity_type=entity_type, kind=kind, scope=scope,
                    limit=limit, min_confidence=min_confidence,
                    order_by=sort_val,
                )
            return _clean_search_rows(res, contested_only=contested_only,
                                      min_confidence=min_confidence)
        if need_filter or offset or scope == "history":
            rows, env = _scan_query("history" if scope == "history" else "current")
            return _paged_reply(rows, env)
        res = _call(
            sdk.search_knowledge, query, mode=mode, kind=kind, tag=tag,
            entity_type=entity_type, limit=limit,
            include_retracted=include_retracted, scope=scope,
            min_confidence=min_confidence, order_by=sort_val,
            threshold=threshold, relationship_filter=relationship_filter,
            traversal_path=traversal_path, agent=agent, topics=topics,
            after=after, before=before, title=title, body=body, repo=repo,
        )
        if mode == "issue_insight" and isinstance(res, dict):
            return _strip_payload(res)
        return _clean_search_rows(res, contested_only=contested_only,
                                  min_confidence=min_confidence)
    except QueryOmitted:
        # The transport already sent its final refusal. Consume the omitted
        # embedding here so the abandoned dispatch ends without a tool error.
        return {}
    except Exception as exc:
        return _exc_err(exc)


def _source_context(sdk, entity_id: str, entity: dict, context_chars: int) -> dict:
    ctx: dict[str, Any] = {"available": False}
    source_id = None
    raw_ref = None
    try:
        if hasattr(sdk, "_raw_entry_for_point"):
            raw_ref = sdk._raw_entry_for_point(entity_id)
        if isinstance(raw_ref, dict):
            # A reference can be reachable without an inline passage.
            ctx.update({k: raw_ref.get(k) for k in
                        ("source_id", "raw_state", "label", "message")})
            if raw_ref.get("available") is False:
                return ctx
            source_id = raw_ref.get("source_id")
    except Exception:
        pass
    source_props: dict = {}
    if source_id:
        try:
            src = sdk.get_entity(source_id)
            if isinstance(src, dict):
                source_props = src
        except Exception:
            source_props = {}
    text = ""
    for k in ("content", "text", "rawText", "raw_text", "rawContent",
              "body", "documentText", "verbatim"):
        val = source_props.get(k) if isinstance(source_props, dict) else None
        if isinstance(val, str) and val.strip():
            text = val
            break
    if text:
        quote = entity.get("quote") if isinstance(entity, dict) else None
        if isinstance(quote, str) and quote and quote in text:
            idx = text.index(quote)
            pad = max(0, (context_chars - len(quote)) // 2)
            start = max(0, idx - pad)
            passage = text[start:start + context_chars]
        else:
            passage = text[:context_chars]
        ctx.update({
            "available": True,
            "passage": passage,
            "truncated": len(text) > len(passage),
            "context_chars": context_chars,
        })
    elif source_id:
        ctx.setdefault("reason", "source content is not stored inline")
    return ctx


def tortoise_get(id_or_url: str = "", include_evidence: bool = False,
                 include_source_context: bool = False,
                 context_chars: int = 500, fresh: bool = False,
                 graph: str | None = None,
                 # hidden legacy args
                 id: str | None = None, type: str | None = None,
                 limit: int = 20) -> Any:
    """Fetch one entity/claim by id or URL, with optional evidence.

    Returns plain-English confidence % and contentiousness, confidence
    freshness, a compact clarify nudge / drift summary when present, and strips
    384-float embedding vectors. include_evidence composes why-blocks +
    provenance under the caller's visibility scope. fresh=True is a strictly
    read-only scenario overlay (zero writes).
    """
    gate = _transport_gate()
    if gate is not None:
        return gate
    target = id_or_url or id or ""
    if not isinstance(target, str) or not target.strip():
        return _err("get: id_or_url is required")
    target = target.strip()
    sdk = _sdk()
    try:
        from tortoise.ep_visibility import resolve_visible_ids
        _vis = resolve_visible_ids()
        m = _server()
        legacy = getattr(m, "_legacy_tortoise_get", None)
        if legacy is not None:
            # The legacy typed/auto read owns the one visibility-aware,
            # source-props-filtered read path; never fall back to raw `_get_point`
            # (that bypassed operator-endpoint and hybrid :Point:Source filters).
            entity = legacy(target, type=type, limit=limit) if type else legacy(target)
        else:
            entity = _call(sdk.get_entity, target)
        if isinstance(entity, dict) and isinstance(entity.get("error"), str) and len(entity) <= 3:
            return _strip_payload(entity)
        if not isinstance(entity, (dict, list)):
            return _strip_payload(entity)
        if _vis is not None:
            if isinstance(entity, dict) and entity:
                if not m._is_entity_payload_visible(sdk, target, entity, _vis):
                    return {}
            elif isinstance(entity, list):
                entity = [
                    row for row in entity
                    if not isinstance(row, dict)
                    or m._is_entity_payload_visible(sdk, target, row, _vis)
                ]
        if not entity:
            # Nothing visible or no such node — fail closed with an empty answer.
            return {} if isinstance(entity, dict) else _strip_payload(entity)
        if isinstance(entity, list):
            return _plain_confidence(_strip_payload(entity))
        out = _plain_confidence(dict(entity))
        out.pop("embedding", None)
        resolved_id = (out.get("id") or out.get("eventId")
                       or out.get("url") or target)
        # Compact clarify nudge + drift summary (best effort; read-only)
        try:
            from tortoise.ep_visibility import resolve_visible_ids
            from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_graph_id, _current_org_id
            from tortoise.memory_consolidation import top_clarify_nudge_for_entity
            org_id = _current_org_id.get()
            graph_id = _current_graph_id.get()
            hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
            nudge = top_clarify_nudge_for_entity(
                sdk, resolved_id, visibility=resolve_visible_ids(),
                graph_id=graph_id, hosted=hosted)
            if nudge:
                out["clarify_nudge"] = {
                    "id": nudge.get("id"), "kind": nudge.get("kind"),
                    "summary": nudge.get("summary"),
                    "workspace_url": nudge.get("workspace_url"),
                }
        except Exception:
            pass
        try:
            from tortoise.canonical_drift import read_visible_drift_state
            from tortoise.ep_visibility import resolve_visible_ids
            state = read_visible_drift_state(
                sdk._get_proj(), entity, visible_ids=resolve_visible_ids())
            if state:
                m = _server()
                ds = m._drift_ui_summary(state) if hasattr(m, "_drift_ui_summary") else state
                out["drift_summary"] = ds
        except Exception:
            pass
        if include_evidence:
            try:
                from tortoise.ep_visibility import resolve_visible_ids
                from tortoise.why import assemble_why_blocks
                vis = resolve_visible_ids()
                why = assemble_why_blocks(
                    sdk._get_proj(), [resolved_id], visible_ids=vis)
                prov = _call(sdk._provenance, resolved_id)
                evidence = {
                    "why": _strip_payload(why.get(resolved_id, {}) if isinstance(why, dict) else {}),
                    "provenance": _strip_payload(prov) if isinstance(prov, dict) else prov,
                }
                try:
                    rel = _call(sdk.explore_connections, resolved_id, hops=1)
                    sc = getattr(rel, "structured_content", None)
                    if isinstance(sc, dict):
                        rel = sc
                    evidence["entity_relations"] = _strip_payload(rel)
                except Exception:
                    pass
            except Exception as exc:
                evidence = {"error": _safe_msg(exc)}
            out["evidence"] = evidence
        if include_source_context:
            try:
                chars = max(1, min(4000, int(context_chars or 500)))
            except Exception:
                chars = 500
            out["source_context"] = _source_context(sdk, resolved_id, out, chars)
        if fresh:
            overlay = {"available": False}
            out["confidence_freshness"] = "pending"
            try:
                ep = sdk._get_ep()
                # scenario() takes its interior verbatim. Include the seed's
                # factors, but never expand recursively across the workspace.
                scope = ep._affected_claims([resolved_id], max_hops=0, include_draft=True)
                scope.add(resolved_id)
                if _vis is not None:
                    scope.intersection_update(_vis)
                scenario = ep.scenario(sorted(scope), _visible_ids=_vis)
                node = scenario["nodes"].get(resolved_id)
                if (node and scenario["converged"] and not scenario["truncated"]
                        and scenario["basis"]["ep_version_stable"]
                        and not scenario["skipped_factors"]):
                    mean = node["confidence"]
                    overlay = _plain_confidence(node)
                    for key in ("confidence", "confidence_percent", "confidence_pct",
                                "confidence_label"):
                        out[key] = overlay[key]
                    if "confidence_mean" in out:
                        out["confidence_mean"] = mean
                    out["contentiousness"] = _contentiousness(
                        entity.get("ep"), out["confidence_percent"])
                    out["confidence_freshness"] = "fresh"
            except Exception:
                # Preserve the cached answer without claiming it was refreshed.
                pass
            out["fresh"] = {"read_only": True, "mode": "scenario-overlay",
                            "overlay": overlay}
        return _strip_payload(out)
    except Exception as exc:
        return _exc_err(exc)


def tortoise_explore(node_id_or_query: str, hops: int = 2,
                     include_content: bool = False,
                     min_confidence: float = 0.0,
                     graph: str | None = None) -> Any:
    """Walk outward from a node (or from the best match for a query)."""
    gate = _transport_gate()
    if gate is not None:
        return gate
    sdk = _sdk()
    arg = (node_id_or_query or "").strip()
    if not arg:
        return _err("explore: node_id_or_query is required")
    try:
        is_id = False
        try:
            is_id = bool(sdk._get_proj()._resolve_entity(
                arg, by_id=True, by_eventId=True, by_url=True))
        except Exception:
            is_id = ("://" in arg or arg.startswith(("pt_", "1a", "ev_", "obj_", "sub_")))
        if is_id:
            res = _call(sdk.explore_connections, arg, hops=hops,
                        include_content=include_content,
                        confidence_min=min_confidence or None)
        else:
            res = _call(sdk.explore_connections, None, query=arg, hops=hops,
                        include_content=include_content,
                        confidence_min=min_confidence or None)
        if _is_safe_error(res):
            return res
        out = _plain_confidence(_strip_payload(res))
        if isinstance(out, list):
            out = {"results": out}
        return out
    except Exception as exc:
        return _exc_err(exc)


_INGEST_JOBS: dict[str, dict] = {}
_INGEST_LOCK = threading.Lock()
_INGEST_ASYNC_AFTER_S = 10.0
_INGEST_SAFETY_MARGIN_S = 2.0
_INGEST_JOB_TTL_S = 3600.0
_INGEST_JOB_MAX = 200


def _job_owner():
    """Caller identity for an async ingest job (tenant, key, actor, visibility)."""
    try:
        from tortoise.ep_visibility import resolve_visible_ids
        from tortoise.mcp_auth import (
            _current_graph_id,
            _current_key_id,
            _current_org_id,
        )
        from tortoise.sdk import _current_actor_user_id
        vis = resolve_visible_ids()
        return (
            _current_org_id.get(), _current_graph_id.get(),
            _current_key_id.get(), _current_actor_user_id.get(),
            vis,
        )
    except Exception:
        return (None, None, None, None, None)


def _job_view(job: dict) -> dict:
    return _strip_payload({k: v for k, v in job.items() if k != "_owner"})


def _prune_ingest_jobs_locked() -> None:
    now = time.time()
    expired = [
        k for k, v in _INGEST_JOBS.items()
        if v.get("finished_at") and now - float(v["finished_at"]) > _INGEST_JOB_TTL_S
    ]
    for k in expired:
        _INGEST_JOBS.pop(k, None)
    if len(_INGEST_JOBS) > _INGEST_JOB_MAX:
        removable = sorted(
            (k for k, v in _INGEST_JOBS.items() if v.get("finished_at")),
            key=lambda k: float(_INGEST_JOBS[k].get("finished_at") or 0),
        )
        for k in removable[: len(_INGEST_JOBS) - _INGEST_JOB_MAX]:
            _INGEST_JOBS.pop(k, None)


def _ingest_job(job_id: str, sdk, kwargs: dict) -> None:
    m = _server()
    try:
        result = m.tortoise_ingest_knowledge(**kwargs)
        with _INGEST_LOCK:
            job = _INGEST_JOBS.get(job_id)
            if job is not None:
                job.update(
                    status="completed", result=_strip_payload(result),
                    finished_at=time.time())
    except Exception as exc:
        with _INGEST_LOCK:
            job = _INGEST_JOBS.get(job_id)
            if job is not None:
                job.update(
                    status="failed", error=_safe_msg(exc), finished_at=time.time())


def tortoise_ingest(text: str | None = None, url: str | None = None,
                    file_base64: str | None = None,
                    filename: str | None = None,
                    title: str | None = None,
                    source_url: str | None = None,
                    source_kind: str | None = None,
                    date: str | None = None,
                    domain: str | None = None,
                    graph: str | None = None) -> Any:
    """Ingest text, a URL, or a base64 file into the graph (extractor-first core door).

    Returns the ingest result, or {job_id} async handle when the work runs past
    a few seconds (poll via the workspace check_ingest_status tool), leaving
    enough headroom under the transport wait bound to return the handle.
    """
    gate = _transport_gate()
    if gate is not None:
        return gate
    provided = [n for n, v in (("text", text), ("url", url),
                               ("file_base64", file_base64)) if v is not None]
    if len(provided) != 1:
        return _err("ingest: pass exactly one of text=, url=, or file_base64= (+ filename=)")
    if file_base64 is not None and not filename:
        return _err("ingest: file_base64 requires filename")
    kwargs = {
        "text": text, "url": url, "content_base64": file_base64,
        "filename": filename, "title": title, "source_url": source_url,
        "source_kind": source_kind, "date": date, "domain": domain,
    }
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    m = _server()
    ctx = contextvars.copy_context()
    result: dict[str, Any] = {}

    def _run():
        try:
            result["value"] = m.tortoise_ingest_knowledge(**kwargs)
        except Exception as exc:
            result["error"] = exc

    def _join_timeout() -> float:
        timeout = _INGEST_ASYNC_AFTER_S
        with contextlib.suppress(Exception):
            arrival = _server()._wait_bound_arrival()
            if arrival is not None:
                from tortoise.mcp_auth import _TRANSPORT_WAIT_BOUND_S
                remaining = max(0.5, _TRANSPORT_WAIT_BOUND_S - (time.monotonic() - arrival))
                timeout = min(timeout, max(1.0, remaining - _INGEST_SAFETY_MARGIN_S))
        return timeout

    th = threading.Thread(target=lambda: ctx.run(_run), name="tortoise-ingest",
                          daemon=True)
    th.start()
    th.join(timeout=_join_timeout())
    if th.is_alive():
        job_id = f"ing_{uuid.uuid4().hex[:16]}"
        owner = _job_owner()
        with _INGEST_LOCK:
            _prune_ingest_jobs_locked()
            _INGEST_JOBS[job_id] = {
                "job_id": job_id, "status": "running",
                "started_at": time.time(), "args": sorted(kwargs),
                "_owner": owner,
            }
        # The thread continues; attach completion in a small watcher.
        def _watch():
            th.join()
            with _INGEST_LOCK:
                job = _INGEST_JOBS.get(job_id)
                if job is None:
                    return
                val = result.get("value")
                if ("error" not in result
                        and not (isinstance(val, dict) and isinstance(val.get("error"), str))):
                    job.update(status="completed", result=_strip_payload(val),
                               finished_at=time.time())
                else:
                    job.update(status="failed",
                               error=_safe_msg(result.get("error", val)),
                               finished_at=time.time())
        threading.Thread(target=_watch, name=f"tortoise-ingest-watch-{job_id}",
                         daemon=True).start()
        return {"job_id": job_id, "status": "running"}
    if "error" in result:
        return _exc_err(result["error"])
    val = result.get("value")
    if isinstance(val, dict) and isinstance(val.get("error"), str):
        return _exc_err(val)
    return _strip_payload(val)


# ── Deferred Layer 2 handlers (author) ───────────────────────────────────────

def _props(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return {}
    return dict(value) if isinstance(value, dict) else {}


_SUBGRAPH_LIMIT = 100
_SUBGRAPH_SECTIONS = ("sources", "points", "entities", "connections", "choice_sets")


def commit_subgraph(bundle: dict, graph: str | None = None,
                    promotion_policy: str = "gated") -> Any:
    """Validate and commit a bounded graph through the SDK's batch writer."""
    if not isinstance(bundle, dict) or set(bundle).difference(_SUBGRAPH_SECTIONS):
        return _err("commit_subgraph: invalid bundle sections", "invalid_arguments")
    size = 0
    for section, items in bundle.items():
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            return _err(f"commit_subgraph: {section} must be an array of objects",
                        "invalid_arguments")
        if section == "choice_sets" and any(
                item.get("operation", "add") != "add" or "retire" in item for item in items):
            return _err("commit_subgraph: choice sets only support add", "invalid_arguments")
        size += len(items)
        # A single connection may fan out into many edges.
        if section in ("connections", "choice_sets"):
            key = "to" if section == "connections" else "members"
            size += sum(max(0, len(item[key]) - 1) for item in items
                        if isinstance(item.get(key), list))
    if not 0 < size <= _SUBGRAPH_LIMIT:
        return _err(f"commit_subgraph: expected 1 to {_SUBGRAPH_LIMIT} items",
                    "invalid_arguments")
    m = _server()
    write = m._quota_gated(_sdk().write_knowledge_batch, "points",
                           abuse_weight=len(bundle.get("points", [])))
    result = m._safe(write, bundle, promotion_policy=promotion_policy)
    if _is_safe_error(result) or "error" in result:
        return result
    return {"batch_id": result["batch_id"], "refs": result["ids"]["refs"],
            "created": result["created"], "deduped": result["deduped"],
            "warnings": result["warnings"]}


def create_entity(type: str, name: str, props: Any = None,
                  goalState: str | None = None,
                  graph: str | None = None) -> Any:
    """Create a point, subject, object, event, or document entity."""
    t = (type or "").strip().lower()
    if t in ("diary", "goalstate"):
        return _err("create_entity: diary and goalState are not part of this door")
    m = _server()
    p = _props(props)
    try:
        return _strip_payload(m.tortoise_create_entity(
            t, name, props=p, goalState=goalState))
    except Exception as exc:
        return _exc_err(exc)


def link_entities(relation: str, from_id: str, to_id: str = "",
                  target_ids: Any = None, operator: Any = None,
                  direction: str | None = None,
                  semantics: str | None = None, confidence: float | None = None,
                  weight: float | None = None, label: str | None = None,
                  batch_id: str | None = None, idempotency_key: str | None = None,
                  graph: str | None = None) -> Any:
    """Create a structural edge or carrying operator between nodes."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_link_entities(
            relation, from_id, to_id or None, target_ids=target_ids,
            operator=operator, direction=direction,
            semantics=semantics, confidence=confidence, weight=weight,
            label=label, batch_id=batch_id, idempotency_key=idempotency_key))
    except Exception as exc:
        return _exc_err(exc)


def link_evidence(relation: str, from_id: str, to_id: str = "",
                  target_ids: Any = None, direction: str | None = None,
                  label: str | None = None,
                  graph: str | None = None) -> Any:
    """Connect evidence with supports/refutes/mutuallySupportive/mutuallyExclusive (one or many targets)."""
    allowed = ("supports", "refutes", "mutuallySupportive", "mutuallyExclusive")
    if relation not in allowed:
        return _err(f"link_evidence: relation must be one of {', '.join(allowed)}")
    if target_ids is not None:
        targets = target_ids if isinstance(target_ids, list) else [target_ids]
    elif isinstance(to_id, list):
        targets = to_id
    else:
        targets = [to_id] if to_id else []
    if not targets:
        return _err("link_evidence: provide to_id or target_ids")
    m = _server()
    try:
        parsed = targets if len(targets) > 1 else targets[0]
        return _strip_payload(m.tortoise_link_entities(
            relation, from_id, parsed, target_ids=(targets if len(targets) > 1 else None),
            direction=direction, label=label))
    except Exception as exc:
        return _exc_err(exc)


def link_provenance(relation: str = "references", from_id: str = "",
                    to_id: str = "", source_url: str | None = None,
                    entity_id: str | None = None,
                    entity_label: str | None = None,
                    source_kind: str | None = None,
                    graph: str | None = None,
                    point_id: str | None = None,
                    source_id: str | None = None,
                    target_id: str | None = None,
                    src_id: str | None = None,
                    dst_id: str | None = None) -> Any:
    """Link provenance: extractedFrom, references (sourceVersion-anchored), or wasDerivedFrom."""
    sdk = _sdk()
    rel = (relation or "references").strip()
    if rel == "references":
        src = source_url or source_id or from_id or src_id
        tgt = entity_id or to_id or target_id or dst_id
    elif rel == "extractedFrom":
        src = point_id or from_id or src_id
        tgt = source_url or source_id or to_id or target_id or dst_id
    else:
        src = source_url or source_id or from_id or src_id
        tgt = entity_id or to_id or target_id or dst_id
    if not src or not tgt:
        return _err("link_provenance: provide from_id/source_url and to_id/entity_id")
    m = _server()
    try:
        if rel == "references":
            label = entity_label or "Source"
            if label not in ("Source", "Event", "Object", "Subject", "Document"):
                return _err(
                    "link_provenance: entity_label must be Source | Event | Object | Subject | Document")
            res = m._safe(m._quota_gated(
                sdk._link_source_to_entity, "points", truth_carried=False),
                src, tgt, label, source_kind or "document")
            if isinstance(res, dict) and res.get("error"):
                return _strip_payload(res)
            journal_label = "Source" if label == "Document" else label
            version = None
            with contextlib.suppress(Exception):
                rows = sdk._get_proj().g.ro_query(
                    "MATCH (s:Source {url:$u})-[r:references]->(n {id:$id}) "
                    "RETURN r.sourceVersion LIMIT 1",
                    params={"u": src, "id": tgt}).result_set
                if rows:
                    version = rows[0][0]
            emitted = sdk._emit_event(
                "DirectEdgeCreated",
                id=f"{src}->{tgt}:references",
                src=src, tgt=tgt, edge_type="references",
                source_label="Source", target_label=journal_label,
                **({"sourceVersion": version} if version else {}))
            if emitted is False:
                return _err("link_provenance: journal append failed after graph write")
            return {"linked": True, "relation": "references",
                    "source_url": src, "entity_id": tgt,
                    "entity_label": label, "anchored": label in ("Event", "Document")}
        if rel == "extractedFrom":
            # point -> Source edge, journaled through the fold path
            point = src
            source = tgt
            present = []
            try:
                rows = sdk._get_proj().g.ro_query(
                    "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
                    "RETURN DISTINCT s.url ORDER BY s.url",
                    params={"id": point}).result_set
                present = [r[0] for r in rows if r and r[0]]
            except Exception:
                present = []
            if hasattr(sdk, "_fold_source_evidence") and source not in present:
                res = m._safe(m._quota_gated(
                    sdk._fold_source_evidence, "points", truth_carried=True),
                    point, present, [source])
            else:
                res = m._safe(m._quota_gated(
                    lambda: sdk._get_proj()._link_source(point, source, source_kind),
                    "points", truth_carried=False))
            if isinstance(res, dict) and res.get("error"):
                return _strip_payload(res)
            return {"linked": True, "relation": "extractedFrom",
                    "point_id": point, "source_url": source}
        if rel == "wasDerivedFrom":
            return _strip_payload(m.tortoise_link_entities("wasDerivedFrom", src, tgt))
        return _err("link_provenance: relation must be extractedFrom | references | wasDerivedFrom")
    except Exception as exc:
        return _exc_err(exc)


def annotate_evidence(id: str, bias: float | None = None,
                      precision: float | None = None,
                      consistency: float | None = None,
                      directness: float | None = None,
                      graph: str | None = None) -> Any:
    """Update one or more of the four evidence-grade axes (bias/precision/consistency/directness)."""
    if all(v is None for v in (bias, precision, consistency, directness)):
        return _err("annotate_evidence: provide at least one of bias, precision, consistency, directness")
    sdk = _sdk()
    m = _server()
    try:
        res = m._safe(m._quota_gated(
            sdk._adjust_relationship, "points", truth_carried=True),
            id, bias=bias, precision=precision,
            consistency=consistency, directness=directness)
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def update_entity(id: str, props: Any = None, graph: str | None = None) -> Any:
    """Update an entity's properties (props only; no lifecycle fields)."""
    m = _server()
    p = _props(props)
    if not p:
        return _err("update_entity: props object is required")
    try:
        return _strip_payload(m.tortoise_update_entity(id, p))
    except Exception as exc:
        return _exc_err(exc)


def retract_entity(id: str, valid_until: str | None = None,
                   valid_to_precision: str | None = None,
                   graph: str | None = None) -> Any:
    """Tombstone-retract a node (Point) or archive an Object/Subject."""
    sdk = _sdk()
    m = _server()
    try:
        label = None
        try:
            label = sdk._supersession_label(id)
        except Exception:
            label = None
        if label in ("Object", "Subject"):
            res = m._safe(m._quota_gated(
                sdk.update_knowledge, "points", truth_carried=True),
                id, status="archived")
            return _strip_payload(res)
        if valid_to_precision is not None and valid_until is not None:
            return _err("retract_entity: pass either valid_until or valid_to_precision='unknown', not both")
        if valid_to_precision == "unknown":
            # Persist the unknown-end marker BEFORE tombstones remove the live window.
            upd = m._safe(m._quota_gated(
                sdk.update_knowledge, "points", truth_carried=True),
                id, validTo=None, validToPrecision="unknown")
            if isinstance(upd, dict) and upd.get("error"):
                return _strip_payload(upd)
        res = m._safe(m._quota_gated(
            sdk._retract_point, "points", truth_carried=True),
            id, valid_to=valid_until)
        if isinstance(res, dict) and valid_to_precision and not res.get("error"):
            res = {**res, "valid_to_precision": valid_to_precision}
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def supersede_entity(old_id: str, new_id: str,
                     transfer_edges: bool | None = None,
                     valid_until: str | None = None,
                     valid_to_precision: str | None = None,
                     valid_from: str | None = None,
                     graph: str | None = None) -> Any:
    """Replace a node with a successor (transfer_edges=None lets the SDK pick by label)."""
    sdk = _sdk()
    try:
        if valid_until is not None and valid_from is not None and valid_until != valid_from:
            return _err("supersede_entity: valid_until and valid_from must name the same instant when both are given")
        kwargs = {}
        # The predecessor's window END is the successor's resolved window START;
        # valid_until is accepted as that boundary and enforced by the SDK's own
        # agreement/inversion guards (never merely echoed in the response).
        start = valid_from if valid_from is not None else valid_until
        if start is not None:
            kwargs["valid_from"] = start
        if valid_to_precision is not None:
            kwargs["valid_to_precision"] = valid_to_precision
        m = _server()
        res = m._safe(m._quota_gated(
            sdk.supersede_knowledge, "points", truth_carried=True),
            old_id, new_id, transfer_edges=transfer_edges, **kwargs)
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def delete_entity(id: str, dry_run: bool = False,
                  confirmation: str | None = None,
                  graph: str | None = None) -> Any:
    """Delete one entity permanently (admin; 2-step preview -> confirmation token)."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_delete_knowledge(
            id, dry_run=dry_run, confirmation=confirmation))
    except Exception as exc:
        return _exc_err(exc)


# ── decide toolset ───────────────────────────────────────────────────────────

def manage_choices(operation: str = "add", word: str | None = None,
                   source: str | None = None, members: Any = None,
                   retire: Any = None, set: str | None = None,
                   graph: str | None = None) -> Any:
    """Record and edit a set of alternatives, collaborators, or members."""
    sdk = _sdk()
    m = _server()
    try:
        mem = members if isinstance(members, list) else ([members] if members else None)
        ret = retire if isinstance(retire, list) else ([retire] if retire else None)
        res = m._safe(m._quota_gated(
            sdk._choice_set_write, "points", truth_carried=True),
            operation=operation, word=word, source=source,
            members=mem, retire=ret, set=set)
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def adjust_relevance(id: str, reason: str, magnitude: str = "moderate",
                     charge: str = "decrease",
                     credibility: Any = None,
                     graph: str | None = None) -> Any:
    """Adjust how much an existing evidence link bears on the matter."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_mitigate_operator(
            id, reason, magnitude=magnitude, charge=charge,
            credibility=credibility))
    except Exception as exc:
        return _exc_err(exc)


def rank_options(decision: str, graph: str | None = None) -> Any:
    """Rank a decision's options against each other (read-only what-if)."""
    sdk = _sdk()
    try:
        res = _call(sdk._rank_options, decision)
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def find_knowledge_gaps(query: str | None = None, kind: str | None = None,
                        limit: int = 20, min_load: int = 1,
                        max_support: int = 2,
                        include_superseded: bool = False,
                        graph: str | None = None) -> Any:
    """Find load-bearing, under-supported claims (knowledge gaps)."""
    sdk = _sdk()
    try:
        res = _call(sdk._recall_gaps, query, kind=kind, limit=limit,
                    min_load=min_load, max_support=max_support,
                    include_superseded=include_superseded)
        if _is_safe_error(res):
            return res
        out = _plain_confidence(_strip_payload(res))
        if isinstance(out, list):
            out = {"results": out}
        return out
    except Exception as exc:
        return _exc_err(exc)


def conclude_decision(decision_id: str = "", option_id: str | None = None,
                      option_ids: Any = None, ended_at: str | None = None,
                      graph: str | None = None, decision: str | None = None,
                      option: str | None = None) -> Any:
    """Conclude a decision: record selectedIn edge(s) and endedAt atomically."""
    sdk = _sdk()
    decision_id = decision_id or decision or ""
    option_ids = option_ids if option_ids is not None else option
    opts = option_ids if isinstance(option_ids, list) else (
        [option_id or option] if (option_id or option) else [])
    if not opts:
        return _err("conclude_decision: provide option_id or option_ids")
    m = _server()
    try:
        existing = _call(sdk.get_entity, decision_id)
        if _is_safe_error(existing):
            return existing
        if not isinstance(existing, dict) or not existing:
            return _err(f"conclude_decision: unknown decision {decision_id!r}")
        event_kind = str(existing.get("eventKind") or "").strip().lower()
        if not (event_kind == "decision" or event_kind.endswith(":decision")):
            return _err(
                f"conclude_decision: target {decision_id!r} is not a decision Event "
                f"(eventKind={existing.get('eventKind')!r})")
        if ended_at:
            from datetime import datetime
            try:
                requested_end = datetime.fromisoformat(str(ended_at).replace("Z", "+00:00"))
            except Exception:
                return _err("conclude_decision: ended_at must be an ISO-8601 instant")
        # A record-backed miss can be a nonempty residency envelope.
        canonical = {}
        for opt in opts:
            got_opt = _call(sdk.get_entity, opt)
            if _is_safe_error(got_opt):
                return got_opt
            if (not isinstance(got_opt, dict) or not got_opt
                    or got_opt.get("residency") == "not-hot"):
                return _err(f"conclude_decision: unknown option {opt!r}")
            canonical[opt] = got_opt.get("id") or opt
        prior_ended = existing.get("endedAt")
        # MERGE reports created=True even on replay. Preserve both the selection
        # and its automatically supplied menu entry across a failed retry.
        did = existing.get("id") or decision_id
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[r:selectedIn|consideredIn]->(e:Event) "
            "WHERE e.id = $did OR e.eventId = $did "
            "RETURN coalesce(s.id, s.eventId, s.url), type(r)",
            params={"did": did}).result_set
        prior = {(src, rel) for src, rel in rows}
        record = sdk._truth_store_participation(decision_id) or {}
        prior.update((src, "selectedIn") for src in record.get("selected", ()))
        prior.update((src, "consideredIn") for src in record.get("members", ()))
        # Readings are append-only. Replaying a selection must not move the
        # conclusion away from the instant those readings record.
        replay = bool(prior_ended and any(rel == "selectedIn" for _, rel in prior))
        if (ended_at and replay
                and datetime.fromisoformat(str(prior_ended).replace("Z", "+00:00")) != requested_end):
            return _err("conclude_decision: ended_at conflicts with the recorded conclusion",
                        "invalid_arguments", ended_at=prior_ended)
        from tortoise.sdk import _deferred_decision_close

        token = _deferred_decision_close.set((id(sdk), decision_id))
        selected: list[str] = []
        try:
            last = None
            for opt in canonical:
                # The SDK can persist selectedIn and endedAt before the
                # consideredIn repair fails. Include that option in rollback.
                selected.append(opt)
                last = m._safe(m._quota_gated(
                    sdk.link_entities, "points", truth_carried=True),
                    "selectedIn", opt, decision_id)
                if _is_safe_error(last):
                    raise RuntimeError(str(last.get("error")))
                if not isinstance(last, dict) or last.get("created") is not True:
                    raise RuntimeError(f"conclude_decision: unknown option {opt!r}")
            if ended_at and not replay:
                upd = m._safe(m._quota_gated(
                    sdk.update_knowledge, "points", truth_carried=True),
                    decision_id, endedAt=ended_at)
                if _is_safe_error(upd):
                    raise RuntimeError(str(upd.get("error")))
            got = _call(sdk.get_entity, decision_id) or {}
            persisted_ended = got.get("endedAt") if isinstance(got, dict) else None
            if _is_safe_error(got):
                raise RuntimeError(str(got.get("error")))
            if not persisted_ended or (ended_at and
                    datetime.fromisoformat(str(persisted_ended).replace("Z", "+00:00")) != requested_end):
                raise RuntimeError("endedAt did not persist")
        except Exception:
            # Roll back only edges this call created, through the journaled writer.
            for opt in selected:
                for relation in ("selectedIn", "consideredIn"):
                    if (canonical[opt], relation) in prior or (opt, relation) in prior:
                        continue
                    with contextlib.suppress(Exception):
                        m._safe(m._quota_gated(
                            sdk._delete_structural_edge, "points", truth_carried=True),
                            opt, decision_id, relation)
            if selected:
                with contextlib.suppress(Exception):
                    m._safe(m._quota_gated(
                        sdk.update_knowledge, "points", truth_carried=True),
                        decision_id, endedAt=prior_ended)
            raise
        finally:
            _deferred_decision_close.reset(token)
        # A skipped cache fold or nonresident decision already has a reason.
        if last is not None and "close_readings" not in last:
            last["close_readings"] = sdk._write_close_readings(decision_id)
        return {"decision_id": decision_id, "selected": selected,
                "ended_at": persisted_ended,
                "last_write": _strip_payload(last) if isinstance(last, dict) else None}
    except Exception as exc:
        return _exc_err(exc)


# ── history toolset ──────────────────────────────────────────────────────────

def get_at_date(point_id: str, at_date: str, graph: str | None = None) -> Any:
    """Read what a claim said on a given date (walks the correction chain)."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_get_historical_knowledge(point_id, at_date))
    except Exception as exc:
        return _exc_err(exc)


def belief_timeline(topic: str, limit: int = 50,
                    graph: str | None = None) -> Any:
    """Dated, ordered chain of concluded decisions about a topic."""
    sdk = _sdk()
    try:
        rows = _call(sdk._belief_timeline, topic, limit=limit)
        if _is_safe_error(rows):
            return rows
        return _strip_payload({"result": rows})
    except Exception as exc:
        return _exc_err(exc)


# ── workspace toolset ────────────────────────────────────────────────────────

_GRAPH_OVERVIEW_SECTIONS = (
    "summary", "graphs", "graph_metadata", "taxonomy", "choices", "structure_check",
)


def graph_overview(section: str = "summary", entity_id: str | None = None,
                   read: str | None = None, source: str | None = None,
                   set: str | None = None, decision: str | None = None,
                   graph: str | None = None) -> Any:
    """Orient in the workspace or discover reachable graphs."""
    sec = (section or "summary").strip().lower()
    if sec not in _GRAPH_OVERVIEW_SECTIONS:
        return _err(f"graph_overview: section must be one of {', '.join(_GRAPH_OVERVIEW_SECTIONS)}")
    m = _server()
    try:
        if sec == "summary":
            return _strip_payload(m.tortoise_overview())
        if sec == "choices":
            res = m.tortoise_graph_overview(
                section="choices", read=read or "browse", source=source,
                set=set, decision=decision)
        else:
            res = m.tortoise_graph_overview(section=sec, entity_id=entity_id)
        sc = getattr(res, "structured_content", None)
        if isinstance(sc, dict):
            res = sc
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def show_goal_map(graph: str | None = None) -> Any:
    """Show the workspace goal map as compact text plus a workspace URL."""
    sdk = _sdk()
    try:
        from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_graph_id, _current_org_id
        from tortoise.sense_making import build_workspace_url, list_sense_making_goals
        org_id = _current_org_id.get()
        graph_id = _current_graph_id.get()
        hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
        from tortoise.ep_visibility import resolve_visible_ids
        vis = resolve_visible_ids()
        visibility = None
        if vis is not None:
            class _ScopeVisibility:
                allowed_ids = vis
                def allows_node(self, entity_id: str) -> bool:
                    return entity_id in vis
            visibility = _ScopeVisibility()
        data = _call(list_sense_making_goals, sdk, visibility=visibility)
        if _is_safe_error(data):
            return data
        goals = data.get("goals") if isinstance(data, dict) else []
        if vis is not None:
            goals = [
                g for g in (goals or [])
                if isinstance(g, dict) and (g.get("id") in vis or g.get("eid") in vis)
            ]
        lines = []
        for g in (goals or [])[:50]:
            if not isinstance(g, dict):
                continue
            title = g.get("title") or g.get("name") or g.get("id")
            status = g.get("status") or g.get("lifecycle") or ""
            lines.append(f"- {title}" + (f" ({status})" if status else ""))
        text = "\n".join(lines) if lines else "No goals yet."
        url = build_workspace_url("goals", graph_id=graph_id, hosted=hosted)
        return {"text": text, "workspace_url": url,
                "goal_count": len(goals or [])}
    except Exception as exc:
        return _exc_err(exc)


def list_workspace_sources(graph: str | None = None) -> Any:
    """List the workspace's configured memory sources and their states."""
    m = _server()
    try:
        gate = _transport_gate()
        if gate is not None:
            return gate
        m._reject_graph_bound_mcp_org_surface("workspace sources")
        res = _call(m._sources_view)
        return _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def check_connection(key_id: str | None = None,
                     graph: str | None = None) -> Any:
    """Check what this credential reaches (or inspect a specific key id)."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_check_connection(key_id))
    except Exception as exc:
        return _exc_err(exc)


def check_ingest_status(job_id: str | None = None,
                        graph: str | None = None) -> Any:
    """Check the status of an asynchronous ingest job (or recent jobs)."""
    gate = _transport_gate()
    if gate is not None:
        return gate
    owner = _job_owner()
    with _INGEST_LOCK:
        _prune_ingest_jobs_locked()
        if job_id:
            job = _INGEST_JOBS.get(job_id)
            if job is None or job.get("_owner") != owner:
                return _err(f"check_ingest_status: unknown job_id {job_id!r}")
            return _job_view(job)
        return {"jobs": [
            _job_view(j) for j in _INGEST_JOBS.values()
            if j.get("_owner") == owner
        ]}


def register_source(url: str, sourceKind: str, tier: str | None = None,
                    sourceDate: str | None = None, props: Any = None,
                    graph: str | None = None) -> Any:
    """Declare a source exists (the URL is its identity)."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_register_source(
            url, sourceKind, tier=tier, sourceDate=sourceDate, props=props))
    except Exception as exc:
        return _exc_err(exc)


def capture_session(conversation: Any, harness: str | None = None,
                    session_id: str | None = None,
                    machine_id: str | None = None,
                    model: str | None = None,
                    graph: str | None = None) -> Any:
    """Capture an agent session transcript into the graph (hosted)."""
    m = _server()
    gate = _transport_gate()
    if gate is not None:
        return gate
    try:
        return _strip_payload(m.tortoise_session_capture(
            conversation, harness=harness, session_id=session_id,
            machine_id=machine_id, model=model))
    except Exception as exc:
        return _exc_err(exc)


async def _emit_url_mode_elicitation(ctx: Any, message: str, url: str) -> str:
    """Ask the client to show a URL-mode elicitation, falling back to a clickable URL."""
    if ctx is None or not url:
        return "clickable-url"
    try:
        res = await ctx.elicit(f"{message}\n{url}", response_type=bool)
        return f"url-mode:{type(res).__name__}"
    except Exception as exc:
        return f"clickable-url (elicitation unavailable: {exc})"


def _emit_url_mode_elicitation_sync(ctx: Any, message: str, url: str) -> str:
    """Elicit from a sync dispatcher running in FastMCP's worker thread."""
    if ctx is None or not url:
        return "clickable-url"
    try:
        import anyio

        async def _ask():
            return await ctx.elicit(f"{message}\n{url}", response_type=bool)

        res = anyio.from_thread.run(_ask)
        return f"url-mode:{type(res).__name__}"
    except Exception:
        # Direct/unit caller on a thread with no AnyIO portal: run the coroutine
        # here only when no loop is already running (never nest asyncio.run on
        # FastMCP's loop).
        try:
            import asyncio
            asyncio.get_running_loop()
            return "clickable-url (elicitation requires FastMCP worker thread)"
        except RuntimeError:
            pass
        except Exception:
            return "clickable-url (elicitation unavailable)"
        try:
            res = asyncio.run(_ask())
            return f"url-mode:{type(res).__name__}"
        except Exception as exc:
            return f"clickable-url (elicitation unavailable: {exc})"


def configure_workspace_source(source: str = "github",
                               action: str = "list",
                               enable: bool | None = None,
                               recording: bool | None = None,
                               graph_id: str | None = None,
                               ctx: Context = None,
                               graph: str | None = None) -> Any:
    """Configure a workspace source (enable/disable/connect) or its recording override.

    Credentials never pass through the model: connect flows return a clickable
    authorization URL (with URL-mode elicitation when the client supports it).
    """
    m = _server()
    gate = _transport_gate()
    if gate is not None:
        return gate
    src = (source or "").strip().lower()
    act = (action or "list").strip().lower()
    if act not in ("connect", "configure", "list", "status", "enable", "disable", "set_recording"):
        return _err(f"configure_workspace_source: unknown action {action!r}; use connect|list|enable|disable|set_recording")
    if src in ("recording", "graph_set_recording") or act == "set_recording" or recording is not None:
        return _strip_payload(m.tortoise_graph_set_recording(recording, graph_id=graph_id))
    if act in ("list", "status") or (src in ("github", "github_issues", "github_documents", "agent_sessions") and act in ("enable", "disable")):
        m._reject_graph_bound_mcp_org_surface("workspace sources")
    if src in ("github", "github_issues", "github_documents", "agent_sessions"):
        mapped = {"github": "github_issues"}.get(src, src)
        if act in ("enable", "disable"):
            return _strip_payload(m.tortoise_manage_sources(act, mapped))
        if act in ("list", "status"):
            return _strip_payload(m._sources_view())
        if src == "agent_sessions":
            # agent_sessions is the local session source (no GitHub OAuth handshake).
            if act in ("connect", "configure"):
                return _strip_payload(m.tortoise_manage_sources("enable", mapped))
            return _err("configure_workspace_source: agent_sessions supports action=list|enable|disable")
        if act in ("connect", "configure", "enable"):
            r = m.tortoise_onboarding_github_connect()
            if not (isinstance(r, dict) and r.get("auth_url")):
                return _strip_payload(r) if isinstance(r, dict) else _err(str(r))
            url = r["auth_url"]
            msg = ("Open this URL in your browser to connect GitHub — "
                   "credentials never pass through the model.")
            out = {"source": mapped, "action": "connect", "requires_user": True,
                   "message": msg, "auth_url": url,
                   "elicitation": "clickable-url"}
            if ctx is not None and url:
                out["elicitation_result"] = _emit_url_mode_elicitation_sync(ctx, msg, url)
                if out["elicitation_result"].startswith("url-mode"):
                    out["elicitation"] = "url-mode"
            return out
        return _strip_payload(m.tortoise_manage_sources("enable" if enable else "disable", mapped))
    # Scalable connector catalogue (Slack / Linear / Drive / Notion): connect returns URL.
    if src in ("slack", "linear", "drive", "google_drive", "gdrive", "notion"):
        if src == "notion":
            # Notion v1 is token-first (#18082 scope): the hosted auth route
            # answers 501 for it and the dashboard tile is still coming-soon,
            # so a ?connect=notion link would advertise an action that cannot
            # connect. Name the working path instead of a dead destination.
            return {
                "source": src, "action": act, "requires_user": True,
                "message": ("Notion v1 connects with an Internal Integration token: "
                            "set NOTION_API_KEY (or the connector's api_key) and "
                            "enable the notion entry in config/connector_manifest.yaml."),
                "auth_url": None, "elicitation": "none",
            }
        url = None
        try:
            from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_graph_id, _current_org_id
            from tortoise.sense_making import build_workspace_url
            hosted = bool(_current_org_id.get() and _current_org_id.get() != SELFHOST_ORG_ID)
            base = build_workspace_url("data-model", graph_id=_current_graph_id.get(), hosted=hosted)
            if base:
                # build_workspace_url already carries a query string when it
                # encoded a graph id — a second '?' would truncate the second
                # parameter.
                separator = "&" if "?" in base else "?"
                url = base.rstrip("/") + f"{separator}connect={src}"
        except Exception:
            url = None
        msg = f"Connect {src} in the workspace UI — credentials never pass through the model."
        out = {"source": src, "action": act, "requires_user": True,
               "message": msg, "auth_url": url,
               "elicitation": "clickable-url"}
        if ctx is not None and url:
            out["elicitation_result"] = _emit_url_mode_elicitation_sync(ctx, msg, url)
            if out["elicitation_result"].startswith("url-mode"):
                out["elicitation"] = "url-mode"
        return out
    return _err("configure_workspace_source: source must be github | slack | linear | drive | notion | agent_sessions")


async def _configure_workspace_source_async(
        source: str = "github", action: str = "list",
        enable: bool | None = None, recording: bool | None = None,
        graph_id: str | None = None, ctx: Context = None,
        graph: str | None = None) -> Any:
    """Async tool entry for URL-mode elicitation; sync fallback stays clickable."""
    m = _server()
    gate = _transport_gate()
    if gate is not None:
        return gate
    src = (source or "").strip().lower()
    act = (action or "list").strip().lower()
    if src in ("recording", "graph_set_recording") or act == "set_recording" or recording is not None:
        import asyncio
        return _strip_payload(await asyncio.to_thread(
            m.tortoise_graph_set_recording, recording, graph_id=graph_id))
    import asyncio as _asyncio

    try:
        out = await _asyncio.to_thread(
            configure_workspace_source,
            source=source, action=action, enable=enable, recording=recording,
            graph_id=graph_id, ctx=None, graph=graph)
    except Exception as exc:
        from tortoise.hosted_coordination import CoordinationUnavailable

        if isinstance(exc, CoordinationUnavailable):
            return _exc_err(exc)
        raise
    if (isinstance(out, dict) and out.get("requires_user")
            and out.get("auth_url") and ctx is not None):
        out = dict(out)
        out["elicitation"] = "url-mode"
        url = out["auth_url"]
        msg = f"{out.get('message', 'Open this URL in your browser')}\n{url}"
        try:
            res = await ctx.elicit(msg, response_type=bool)
            out["elicitation_result"] = type(res).__name__
        except Exception as exc:
            out["elicitation"] = "clickable-url"
            out["elicitation_result"] = f"unavailable: {exc}"
    return out


def set_source_trust(url: str, tier: str | None = None,
                     assessor: str | None = None,
                     score: float | None = None,
                     rationale: str | None = None,
                     graph: str | None = None) -> Any:
    """Set how far a source is trusted (tier= or score+/assessor+/rationale=)."""
    m = _server()
    try:
        return _strip_payload(m.tortoise_manage_source_trust(
            url, tier=tier, assessor=assessor, score=score, rationale=rationale))
    except Exception as exc:
        return _exc_err(exc)


# ── reconcile toolset (#17545, AD-6i / AD-5) ────────────────────────────────

def _workspace_location() -> tuple[str | None, bool]:
    try:
        from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_graph_id, _current_org_id
        org_id = _current_org_id.get()
        return _current_graph_id.get(), bool(org_id and org_id != SELFHOST_ORG_ID)
    except Exception:
        return None, False


def list_merge_candidates(candidate_type: str = "entity", limit: int = 50,
                          graph: str | None = None) -> Any:
    """Entity and content dedup queue (read-only)."""
    sdk = _sdk()
    try:
        res = _call(sdk.list_merge_candidates,
                    candidate_type=candidate_type, limit=limit)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def list_link_suggestions(kind: str = "all", mode: str = "both",
                          scope: str | None = None, limit: int = 20,
                          threshold: float | None = None,
                          graph: str | None = None) -> Any:
    """Missing/stale link suggestions and cross-source vector pairs (read-only)."""
    sdk = _sdk()
    try:
        res = _call(sdk.list_link_suggestions, kind=kind, mode=mode,
                    scope=scope, limit=limit, threshold=threshold)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def list_drift(limit: int = 50, graph: str | None = None) -> Any:
    """Caller-visible canonical drift queue with symmetric evidence counts."""
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = _call(sdk.list_drift, limit=limit, graph_id=graph_id,
                    hosted=hosted)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def review_reconciliation(limit: int = 10, graph: str | None = None) -> Any:
    """Unified summary of merge candidates plus active canonical drift."""
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = _call(sdk.review_reconciliation, limit=limit,
                    graph_id=graph_id, hosted=hosted)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def add_drift_evidence(entity_id: str, stance: str, text: str,
                       source_url: str | None = None,
                       source_kind: str = "document",
                       tier: str | None = None,
                       observed_at: str | None = None,
                       graph: str | None = None) -> Any:
    """Attach confirming or contradicting probabilistic evidence to a canonical record."""
    m = _server()
    sdk = _sdk()
    try:
        res = m._safe(
            # Fail-closed (#13829): mixes Source registration, evidence Point
            # creation and two edge writes across multiple SDK paths, not a
            # single proven record-first chokepoint.
            m._quota_gated(
                sdk.add_drift_evidence, "points", abuse_weight=1,
                truth_carried=False,
            ),
            entity_id, stance=stance, text=text, source_url=source_url,
            source_kind=source_kind, tier=tier, observed_at=observed_at,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def corroborate_supersession(old_id: str, new_id: str,
                             sources: Any = None, verifications: int = 0,
                             challenge_is_decision: bool = False,
                             graph: str | None = None) -> Any:
    """Attach corroborating/contesting evidence to a supersession candidate."""
    m = _server()
    sdk = _sdk()
    try:
        res = m._safe(
            sdk.corroborate_supersession, old_id, new_id,
            sources=list(sources or []), verifications=verifications,
            challenge_is_decision=challenge_is_decision,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def triage_drift(entity_id: str, action: str, reason: str | None = None,
                 graph: str | None = None) -> Any:
    """Reversible drift triage: snooze, dismiss or restore."""
    m = _server()
    sdk = _sdk()
    try:
        res = m._safe(sdk.triage_drift, entity_id, action=action,
                      reason=reason)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def merge_entities(candidate_id: str, action: str = "merge",
                   target_id: str | None = None,
                   graph: str | None = None) -> Any:
    """Approve or reject a merge candidate with MergeReceipt provenance (admin)."""
    m = _server()
    sdk = _sdk()
    try:
        res = m._safe(
            # Fail-closed (#13829): multi-node merge + provenance/repointing
            # maintenance, not a single record-first door.
            m._quota_gated(
                sdk.merge_entities, "points", truth_carried=False,
            ),
            candidate_id, action=action, target_id=target_id,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def unmerge_entity(merged_id: str | None = None,
                   merge_id: str | None = None,
                   dry_run: bool = False,
                   confirmation: str | None = None,
                   graph: str | None = None) -> Any:
    """2-step preview-confirm reversible unmerge (admin; AD-5)."""
    m = _server()
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = m._safe(
            sdk.unmerge_entity, merged_id, merge_id=merge_id,
            dry_run=dry_run, confirmation=confirmation,
            graph_id=graph_id, hosted=hosted,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def writeback_drift(entity_id: str, reason: str | None = None,
                    dry_run: bool = False,
                    confirmation: str | None = None,
                    graph: str | None = None) -> Any:
    """2-step preview-confirm external drift writeback (admin)."""
    m = _server()
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = m._safe(
            sdk.writeback_drift, entity_id, reason=reason, dry_run=dry_run,
            confirmation=confirmation, graph_id=graph_id, hosted=hosted,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


# ── attention toolset (#17545, AD-5) ────────────────────────────────────────

def list_attention_items(limit: int = 5, include_snoozed: bool = False,
                         graph: str | None = None) -> Any:
    """Daily capped, VOI-ranked optional human-confirmation Attention items."""
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = _call(sdk.list_attention_items, limit=limit,
                    include_snoozed=include_snoozed, graph_id=graph_id,
                    hosted=hosted)
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


def confirm_or_snooze_attention(item_id: str, action: str = "confirm",
                                days: int = 14,
                                target_id: str | None = None,
                                graph: str | None = None) -> Any:
    """Confirm or snooze one Attention item, closing the feedback loop."""
    m = _server()
    sdk = _sdk()
    try:
        graph_id, hosted = _workspace_location()
        res = m._safe(
            # Fail-closed (#13829): Clarify queue + optional provider callback,
            # not a single record-first journal door.
            m._quota_gated(
                sdk.confirm_or_snooze_attention, "points", truth_carried=False,
            ),
            item_id, action=action, days=days, target_id=target_id,
            graph_id=graph_id, hosted=hosted,
        )
        return res if _is_safe_error(res) else _strip_payload(res)
    except Exception as exc:
        return _exc_err(exc)


# ── Schemas (flattened, union-free, with real enums) ─────────────────────────

def _s(desc: str, **extra: Any) -> dict:
    return {"type": "string", "description": desc, **extra}


def _n(desc: str, **extra: Any) -> dict:
    return {"type": "number", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict:
    return {"type": "boolean", "description": desc, **extra}


def _arr(desc: str, items: str = "string", **extra: Any) -> dict:
    return {"type": "array", "items": {"type": items}, "description": desc, **extra}


def _obj(desc: str, **extra: Any) -> dict:
    return {"type": "object", "description": desc, **extra}


def _enum(desc: str, values: tuple[str, ...] | list[str], **extra: Any) -> dict:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    out: dict[str, Any] = {
        "type": "object",
        "properties": props,
        "additionalProperties": False,
    }
    if required:
        out["required"] = required
    return out


GRAPH_PROP = _s("Optional `graph`: omit for default or credential-bound graph; pass id/namespace/unique name for another hosted graph. Never drop a non-default graph if a host refuses.")


CORE_PARAMETERS: dict[str, dict] = {
    "tortoise_search": _schema({
        "query": _s("Search text; omit to browse."),
        "entity_type": _enum("Entity family to search.", ("point", "event", "subject", "object", "document", "operator", "source"), default="point"),
        "kind": _s("Filter by kind."),
        "scope": _enum("Population: current|history|all.", ("current", "history", "all")),
        "contested_only": _b("Only debated/contested.", default=False),
        "min_confidence": _n("Minimum confidence 0..1.", default=0.0),
        "sort": _enum("Result ordering.", ("relevance", "confidence", "graph"), default="relevance"),
        "limit": _i("Maximum rows to return.", default=10),
        "offset": _i("Rows to skip.", default=0),
        "agent": _s("Agent for diary/sessions."),
        "entity_id": _s("Entity id for topic."),
        "tag": _s("Tag name for mode=tag."),
        "mode": _enum("Search arm.", ("hybrid", "full_text", "tag", "sessions", "entry_points", "issue_insight"), default="hybrid"),
        "topics": _arr("Session topics."),
        "after": _s("Sessions after."),
        "before": _s("Sessions before."),
        "title": _s("Issue title."),
        "body": _s("Issue body."),
        "repo": _s("Repository."),
        "graph": GRAPH_PROP,
    }),
    "tortoise_get": _schema({
        "id_or_url": _s("Entity id, eventId, or URL."),
        "include_evidence": _b("Include evidence.", default=False),
        "include_source_context": _b("Include source passage.", default=False),
        "context_chars": _i("Passage chars.", default=500),
        "fresh": _b("Read-only overlay.", default=False),
        "graph": GRAPH_PROP,
    }, ["id_or_url"]),
    "tortoise_explore": _schema({
        "node_id_or_query": _s("Node id or query."),
        "hops": _i("Traversal depth.", default=2),
        "include_content": _b("Include texts.", default=False),
        "min_confidence": _n("Min confidence 0..1.", default=0.0),
        "graph": GRAPH_PROP,
    }, ["node_id_or_query"]),
    "tortoise_ingest": _schema({
        "text": _s("Text/Markdown to ingest."),
        "url": _s("Public http(s) URL."),
        "file_base64": _s("Base64 file payload."),
        "filename": _s("File name."),
        "title": _s("Optional document title."),
        "source_url": _s("Optional source URL."),
        "source_kind": _s("Optional source kind."),
        "date": _s("Optional ISO date."),
        "domain": _s("Optional domain scope."),
        "graph": GRAPH_PROP,
    }),
    "tortoise_discover_tools": _schema({
        "query": _s("Search deferred tools."),
        "domain": _enum("Domain toolset.", ("author", "decide", "history", "workspace", "reconcile", "attention")),
    }),
    "tortoise_read_tool": _schema({
        "name": _s("Deferred read tool name."),
        "arguments": _obj("Target arguments."),
        "graph": GRAPH_PROP,
    }, ["name"]),
    "tortoise_write_tool": _schema({
        "name": _s("Deferred write tool name."),
        "arguments": _obj("Target arguments."),
        "graph": GRAPH_PROP,
    }, ["name"]),
    "tortoise_admin_tool": _schema({
        "name": _s("Deferred admin tool name."),
        "arguments": _obj("Target arguments."),
        "graph": GRAPH_PROP,
    }, ["name"]),
}


@dataclass(frozen=True)
class DeferredTool:
    name: str
    toolset: str
    risk: str
    description: str
    parameters: dict
    handler: Callable[..., Any]
    idempotent: bool | None = None


_DEFERRED: tuple[DeferredTool, ...] = (
    # author
    DeferredTool("commit_subgraph", "author", "write",
                 "Commit up to 100 items together. Use ref labels as endpoints and read refs in the receipt.",
                 _schema({"bundle": _schema({
                     "sources": _arr("Sources with url and sourceKind.", "object"),
                     "points": _arr("Claims with kind and content.", "object"),
                     "entities": _arr("Entities with type and name.", "object"),
                     "connections": _arr("Links with from, to and relation or operator.", "object"),
                     "choice_sets": _arr("Choice sets with word, source and members.", "object"),
                 }), "promotion_policy": {
                     "type": "string", "enum": ["gated", "auto"], "default": "gated",
                     "description": "Keep claims and operators in draft or promote them automatically.",
                 }, "graph": GRAPH_PROP}, ["bundle"]), commit_subgraph),
    DeferredTool("create_entity", "author", "destructive",
                 "Create a point, subject, object, event, or document entity.",
                 _schema({"type": _enum("Entity type.", ("point", "subject", "object", "event", "document")),
                          "name": _s("Entity name or claim content."),
                          "props": _obj("Optional property bag."),
                          "goalState": _enum("Optional goal achievement state.", ("met", "active", "blocked", "unmet", "superseded", "abandoned")),
                          "graph": GRAPH_PROP}, ["type", "name"]), create_entity),
    DeferredTool("link_entities", "author", "write",
                 "Create a pure structural edge between two nodes.",
                 _schema({"relation": _s("Structural relation or epistemic meaning name."),
                          "from_id": _s("Source node id."),
                          "to_id": _s("Target node id (omit when using target_ids)."),
                          "target_ids": _arr("Multiple target ids (operator fan-out)."),
                          "operator": _b("Force a carrying operator edge (IMPL/NAND/coherence)."),
                          "direction": _s("Optional edge direction."),
                          "semantics": _s("Optional Layer-2 meaning."),
                          "confidence": _n("Optional confidence 0..1."),
                          "weight": _n("Optional weight."),
                          "label": _s("Optional predicate label."),
                          "batch_id": _s("Optional batch id."),
                          "idempotency_key": _s("Optional idempotency key."),
                          "graph": GRAPH_PROP}, ["relation", "from_id"]), link_entities),
    DeferredTool("link_evidence", "author", "write",
                 "Connect evidence with supports/refutes/mutuallySupportive/mutuallyExclusive; one operator can fan out to many targets.",
                 _schema({"relation": _enum("Evidence relation.", ("supports", "refutes", "mutuallySupportive", "mutuallyExclusive")),
                          "from_id": _s("Source claim id."),
                          "to_id": _s("Single target id (or use target_ids)."),
                          "target_ids": _arr("Multiple target ids."),
                          "direction": _s("Optional propagation direction."),
                          "label": _s("Optional label."),
                          "graph": GRAPH_PROP}, ["relation", "from_id"]), link_evidence),
    DeferredTool("link_provenance", "author", "write",
                 "Link provenance: extractedFrom, sourceVersion-anchored references, or wasDerivedFrom.",
                 _schema({"relation": _enum("Provenance relation.", ("extractedFrom", "references", "wasDerivedFrom"), default="references"),
                          "from_id": _s("Source node id (for references: source URL)."),
                          "to_id": _s("Target node id."),
                          "source_url": _s("Source URL for references (alias of from_id)."),
                          "entity_id": _s("Target entity id (alias of to_id)."),
                          "entity_label": _enum("Target entity label.", ("Source", "Event", "Object", "Subject", "Document")),
                          "source_kind": _s("Source kind for a newly minted source."),
                          "graph": GRAPH_PROP}), link_provenance),
    DeferredTool("annotate_evidence", "author", "destructive",
                 "Update one or more of the four evidence-grade axes (bias/precision/consistency/directness), preserving omitted axes.",
                 _schema({"id": _s("Evidence/operator id."),
                          "bias": _n("0..1 (higher = more one-sided)."),
                          "precision": _n("0..1."),
                          "consistency": _n("0..1."),
                          "directness": _n("0..1."),
                          "graph": GRAPH_PROP}, ["id"]), annotate_evidence),
    DeferredTool("update_entity", "author", "destructive",
                 "Update an entity's properties (props only).",
                 _schema({"id": _s("Entity id."),
                          "props": _obj("Property bag to apply."),
                          "graph": GRAPH_PROP}, ["id", "props"]), update_entity),
    DeferredTool("retract_entity", "author", "destructive",
                 "Tombstone-retract a claim (no successor) or archive an Object/Subject.",
                 _schema({"id": _s("Entity/claim id."),
                          "valid_until": _s("Optional instant the claim stopped holding (ISO-8601)."),
                          "valid_to_precision": _enum("Window-end precision.", ("unknown",),),
                          "graph": GRAPH_PROP}, ["id"]), retract_entity),
    DeferredTool("supersede_entity", "author", "destructive",
                 "Replace a node with a successor, keeping history (transfer_edges=None picks by label).",
                 _schema({"old_id": _s("Predecessor id."),
                          "new_id": _s("Successor id."),
                          "transfer_edges": _b("Move edges from old to new (Point only)."),
                          "valid_until": _s("Optional window end."),
                          "valid_to_precision": _s("Optional window-end precision."),
                          "valid_from": _s("Optional window start."),
                          "graph": GRAPH_PROP}, ["old_id", "new_id"]), supersede_entity),
    DeferredTool("delete_entity", "author", "admin",
                 "Delete one entity permanently (admin; first call previews and returns a short-lived confirmation token).",
                 _schema({"id": _s("Entity id to delete."),
                          "dry_run": _b("Preview only.", default=False),
                          "confirmation": _s("Confirmation token from the preview call."),
                          "graph": GRAPH_PROP}, ["id"]), delete_entity),
    # decide
    DeferredTool("manage_choices", "decide", "destructive",
                 "Record and edit a set of alternatives, collaborators, or members (add/retire/merge).",
                 _schema({"operation": _enum("Set operation.", ("add", "retire", "merge"), default="add"),
                          "word": _enum("Set meaning.", ("mutuallyExclusive", "hasPart", "hasMember", "competesWith", "participants", "options"),),
                          "source": _s("The thing the set is about."),
                          "members": _arr("Member ids/names to add."),
                          "retire": _arr("Member ids/names to retire."),
                          "set": _s("Set id (retire only)."),
                          "graph": GRAPH_PROP}), manage_choices),
    DeferredTool("adjust_relevance", "decide", "destructive",
                 "Change how much an evidence link contributes (relevance modifier).",
                 _schema({"id": _s("Evidence/operator id."),
                          "reason": _s("Why the relevance changes."),
                          "magnitude": _enum("Strength.", ("slight", "moderate", "strong", "decisive"), default="moderate"),
                          "charge": _enum("Direction.", ("decrease", "increase"), default="decrease"),
                          "credibility": _s("Optional credibility rating."),
                          "graph": GRAPH_PROP}, ["id", "reason"]), adjust_relevance),
    DeferredTool("rank_options", "decide", "read",
                 "Rank a decision's options against each other (read-only what-if, writes nothing).",
                 _schema({"decision": _s("Decision Event id or eventId."),
                          "graph": GRAPH_PROP}, ["decision"]), rank_options),
    DeferredTool("find_knowledge_gaps", "decide", "read",
                 "Find load-bearing but under-supported claims (knowledge gaps).",
                 _schema({"query": _s("Optional topic query."),
                          "kind": _s("Optional kind filter."),
                          "limit": _i("Max results.", default=20),
                          "min_load": _i("Minimum outgoing support load.", default=1),
                          "max_support": _i("Maximum incoming support.", default=2),
                          "include_superseded": _b("Include superseded claims.", default=False),
                          "graph": GRAPH_PROP}), find_knowledge_gaps),
    DeferredTool("conclude_decision", "decide", "write",
                 "Conclude a decision: record selectedIn edge(s) and endedAt in one call.",
                 _schema({"decision_id": _s("Decision Event id."),
                          "option_id": _s("Chosen option id."),
                          "option_ids": _arr("Chosen option ids (multi-select)."),
                          "ended_at": _s("Optional explicit conclusion time (ISO)."),
                          "graph": GRAPH_PROP}, ["decision_id"]), conclude_decision),
    # history
    DeferredTool("get_at_date", "history", "read",
                 "What did a claim say on a given date?",
                 _schema({"point_id": _s("Point id (current or superseded)."),
                          "at_date": _s("Date to query (ISO-8601)."),
                          "graph": GRAPH_PROP}, ["point_id", "at_date"]), get_at_date),
    DeferredTool("belief_timeline", "history", "read",
                 "Dated, ordered chain of concluded decisions about a topic.",
                 _schema({"topic": _s("Topic entity or name."),
                          "limit": _i("Max decisions.", default=50),
                          "graph": GRAPH_PROP}, ["topic"]), belief_timeline),
    # workspace
    DeferredTool("graph_overview", "workspace", "read",
                 "Workspace orientation. graphs returns namespaces. graph_metadata returns hosted graphs with "
                 "display names, IDs, and namespaces (null ID for legacy graphs without a stable ID).",
                 _schema({"section": _enum("View to return.", _GRAPH_OVERVIEW_SECTIONS, default="summary"),
                          "entity_id": _s("Optional entity id (choices/topics)."),
                          "read": _s("Choices read: browse|competitors|participants|decision."),
                          "source": _s("Choices source selector."),
                          "set": _s("Choices set id."),
                          "decision": _s("Choices decision id."),
                          "graph": GRAPH_PROP}), graph_overview),
    DeferredTool("show_goal_map", "workspace", "read",
                 "Show the workspace goal map as compact text plus a workspace URL.",
                 _schema({"graph": GRAPH_PROP}), show_goal_map),
    DeferredTool("list_workspace_sources", "workspace", "read",
                 "List the workspace's configured memory sources and their states.",
                 _schema({}), list_workspace_sources),
    DeferredTool("check_connection", "workspace", "read",
                 "Check what this credential reaches, or inspect one credential by key_id.",
                 _schema({"key_id": _s("Optional credential key id to inspect."),
                          "graph": GRAPH_PROP}), check_connection),
    DeferredTool("check_ingest_status", "workspace", "read",
                 "Check an asynchronous ingest job's status.",
                 _schema({"job_id": _s("Job id returned by tortoise_ingest."),
                          "graph": GRAPH_PROP}), check_ingest_status),
    DeferredTool("register_source", "workspace", "write",
                 "Declare a source exists (URL is its identity; tier defaults from kind).",
                 _schema({"url": _s("Source URL."),
                          "sourceKind": _s("Source kind."),
                          "tier": _enum("Credibility tier.", ("T0", "T1", "T2", "T3", "T4")),
                          "sourceDate": _s("Evidence-age date (ISO)."),
                          "props": _obj("Optional properties."),
                          "graph": GRAPH_PROP}, ["url", "sourceKind"]), register_source, idempotent=True),
    DeferredTool("capture_session", "workspace", "write",
                 "Capture an agent session conversation into memory (hosted).",
                 _schema({"conversation": _arr("Conversation turns.", "object"),
                          "harness": _s("Harness name."),
                          "session_id": _s("Session id."),
                          "machine_id": _s("Optional machine id."),
                          "model": _s("Optional model name."),
                          "graph": GRAPH_PROP}, ["conversation"]), capture_session),
    DeferredTool("configure_workspace_source", "workspace", "admin",
                 "Configure a workspace source or recording override (credentials never pass through the model).",
                 _schema({"source": _enum("Source/connector.", ("github", "github_issues", "github_documents", "agent_sessions", "slack", "linear", "drive", "notion", "recording")),
                          "action": _enum("Action.", ("connect", "list", "enable", "disable", "set_recording"), default="list"),
                          "enable": _b("Enable flag (legacy convenience)."),
                          "recording": _b("Set recording true/false (null clears).", nullable=True),
                          "graph_id": _s("Graph id for recording override.")}), configure_workspace_source),
    DeferredTool("set_source_trust", "workspace", "admin",
                 "Set how far a source is trusted (tier or assessment score).",
                 _schema({"url": _s("Source URL."),
                          "tier": _enum("Credibility tier.", ("T0", "T1", "T2", "T3", "T4")),
                          "assessor": _s("Assessor id/name."),
                          "score": _n("Assessment score 0..1."),
                          "rationale": _s("Why this assessment."),
                          "graph": GRAPH_PROP}, ["url"]), set_source_trust),
    # reconcile (#17545, AD-6i / AD-5)
    DeferredTool("list_merge_candidates", "reconcile", "read",
                 "Entity and content dedup review queue (read-only; never writes).",
                 _schema({"candidate_type": _enum("Candidate queue.", ("entity", "content", "both"), default="entity"),
                          "limit": _i("Maximum rows.", default=50),
                          "graph": GRAPH_PROP}), list_merge_candidates),
    DeferredTool("list_link_suggestions", "reconcile", "read",
                 "Missing/stale link suggestions plus cross-source vector pairs (read-only).",
                 _schema({"kind": _enum("Suggestion arm.", ("all", "connections", "cross_lens"), default="all"),
                          "mode": _enum("Connections mode.", ("add", "prune", "both"), default="both"),
                          "scope": _s("Optional focus topic or point id."),
                          "limit": _i("Maximum rows per arm.", default=20),
                          "threshold": _n("Optional similarity threshold 0..1."),
                          "graph": GRAPH_PROP}), list_link_suggestions),
    DeferredTool("list_drift", "reconcile", "read",
                 "Caller-visible canonical drift queue with confirming and contradicting evidence counts.",
                 _schema({"limit": _i("Maximum rows.", default=50),
                          "graph": GRAPH_PROP}), list_drift),
    DeferredTool("review_reconciliation", "reconcile", "read",
                 "Unified summary of merge candidates and active canonical drift for review.",
                 _schema({"limit": _i("Maximum rows per section.", default=10),
                          "graph": GRAPH_PROP}), review_reconciliation),
    DeferredTool("add_drift_evidence", "reconcile", "write",
                 "Attach confirming or contradicting weak evidence with provenance to a canonical record.",
                 _schema({"entity_id": _s("Canonical entity id."),
                          "stance": _enum("Evidence direction.", ("confirms", "contradicts")),
                          "text": _s("Evidence statement."),
                          "source_url": _s("Optional provenance URL."),
                          "source_kind": _s("Source kind (default document)."),
                          "tier": _enum("Credibility tier.", ("T0", "T1", "T2", "T3", "T4")),
                          "observed_at": _s("Optional ISO-8601 observation time."),
                          "graph": GRAPH_PROP}, ["entity_id", "stance", "text"]), add_drift_evidence),
    DeferredTool("corroborate_supersession", "reconcile", "write",
                 "Attach corroborating or contesting evidence to a probabilistic supersession candidate.",
                 _schema({"old_id": _s("Current/predecessor node id."),
                          "new_id": _s("Proposed successor node id."),
                          "sources": _arr("Source URLs or ids corroborating the challenge."),
                          "verifications": _i("Independent verification count.", default=0),
                          "challenge_is_decision": _b("Challenge is an explicit decision.", default=False),
                          "graph": GRAPH_PROP}, ["old_id", "new_id"]), corroborate_supersession),
    DeferredTool("triage_drift", "reconcile", "write",
                 "Reversible drift triage: snooze, dismiss or restore.",
                 _schema({"entity_id": _s("Canonical entity id."),
                          "action": _enum("Triage action.", ("snooze", "dismiss", "restore")),
                          "reason": _s("Optional audit reason."),
                          "graph": GRAPH_PROP}, ["entity_id", "action"]), triage_drift),
    DeferredTool("merge_entities", "reconcile", "admin",
                 "Approve or reject a merge candidate, preserving MergeReceipt provenance (admin).",
                 _schema({"candidate_id": _s("Candidate entity id."),
                          "action": _enum("Merge verdict.", ("merge", "reject"), default="merge"),
                          "target_id": _s("Optional explicit survivor id."),
                          "graph": GRAPH_PROP}, ["candidate_id"]), merge_entities),
    DeferredTool("unmerge_entity", "reconcile", "admin",
                 "2-step preview-confirm reversible unmerge with never_merge guard (admin; AD-5).",
                 _schema({"merged_id": _s("Merged entity id (or pass merge_id)."),
                          "merge_id": _s("Recorded merge id (optional selector)."),
                          "dry_run": _b("Preview only.", default=False),
                          "confirmation": _s("Confirmation token from the preview call."),
                          "graph": GRAPH_PROP}), unmerge_entity),
    DeferredTool("writeback_drift", "reconcile", "admin",
                 "2-step preview-confirm external writeback for a canonical drift item (admin).",
                 _schema({"entity_id": _s("Canonical entity id."),
                          "reason": _s("Optional audit reason."),
                          "dry_run": _b("Preview only.", default=False),
                          "confirmation": _s("Confirmation token from the preview call."),
                          "graph": GRAPH_PROP}, ["entity_id"]), writeback_drift),
    # attention (#17545, AD-5)
    DeferredTool("list_attention_items", "attention", "read",
                 "High-VOI optional human-confirmation Attention items, capped at 5 per day.",
                 _schema({"limit": _i("Maximum cards (capped at 5).", default=5),
                          "include_snoozed": _b("Include snoozed items.", default=False),
                          "graph": GRAPH_PROP}), list_attention_items),
    DeferredTool("confirm_or_snooze_attention", "attention", "write",
                 "Confirm or snooze one Attention item, closing the feedback loop.",
                 _schema({"item_id": _s("Attention item id."),
                          "action": _enum("Attention action.", ("confirm", "snooze"), default="confirm"),
                          "days": _i("Snooze days when action='snooze'.", default=14),
                          "target_id": _s("Optional candidate target for an entity hold."),
                          "graph": GRAPH_PROP}, ["item_id"]), confirm_or_snooze_attention),
)

DEFERRED_TOOLS: dict[str, DeferredTool] = {t.name: t for t in _DEFERRED}


def deferred_risk_map() -> dict[str, str]:
    """Deferred tool name -> risk (for transport-scope and write-set derivation)."""
    return {t.name: t.risk for t in _DEFERRED}


# ── Discover + tier dispatchers ──────────────────────────────────────────────

async def tortoise_discover_tools(query: str | None = None,
                                  domain: str | None = None,
                                  ctx: Context = None) -> Any:
    """Browse or search deferred atomic toolsets on demand (0 upfront tokens)."""
    gate = _transport_gate()
    if gate is not None:
        return gate
    q = (query or "").strip().lower()
    dom = (domain or "").strip().lower() or None
    if dom and dom not in TOOLSETS:
        return _err(f"discover_tools: domain must be one of {', '.join(TOOLSETS)}")
    matched = []
    for t in _DEFERRED:
        if dom and t.toolset != dom:
            continue
        if q and q not in t.name.lower() and q not in t.description.lower() and q not in t.toolset.lower():
            continue
        matched.append(t)
    # Opportunistic list_changed when the client supports session enabling.
    if ctx is not None and matched:
        with contextlib.suppress(Exception):
            await ctx.enable_components(names={t.name for t in matched})
    return {
        "toolsets": list(TOOLSETS),
        "count": len(matched),
        "tools": [
            {"name": t.name, "toolset": t.toolset, "risk": t.risk,
             "description": t.description, "parameters": t.parameters}
            for t in matched
        ],
    }


_CORE_RISK = {
    "tortoise_search": "read", "tortoise_get": "read",
    "tortoise_explore": "read", "tortoise_ingest": "write",
    "tortoise_discover_tools": "read",
    "tortoise_read_tool": "read", "tortoise_write_tool": "write",
    "tortoise_admin_tool": "admin",
}


def _validate_deferred_args(name: str, args: dict) -> tuple[dict | None, str | None]:
    """Validate/coerce args against the deferred tool's authored schema."""
    spec = DEFERRED_TOOLS.get(name)
    if spec is None:
        return None, None
    if name == "conclude_decision":
        args = dict(args)
        if "decision_id" not in args and "decision" in args:
            args["decision_id"] = args.pop("decision")
        if "option_id" not in args and "option" in args:
            args["option_id"] = args.pop("option")
    elif name == "link_provenance":
        args = dict(args)
        if "from_id" not in args:
            for alias in ("point_id", "source_id", "src_id"):
                if alias in args:
                    args["from_id"] = args.pop(alias)
                    break
            else:
                if "source_url" in args:
                    args["from_id"] = args.pop("source_url")
        if "to_id" not in args:
            for alias in ("entity_id", "target_id", "dst_id"):
                if alias in args:
                    args["to_id"] = args.pop(alias)
                    break
    params = spec.parameters or {}
    props = params.get("properties") or {}
    for req in params.get("required") or []:
        if req not in args:
            return None, f"missing required argument {req!r}"
    unknown = sorted(set(args) - set(props))
    if unknown:
        if name == "link_entities" and args.get("relation") == "references" and "entity_label" in unknown:
            return None, "unknown argument(s): entity_label. Use link_provenance for references with entity_label."
        return None, f"unknown argument(s): {', '.join(unknown)}"
    out: dict[str, Any] = {}
    required_set = set(params.get("required") or [])
    for key, schema in props.items():
        if key in args:
            val = args[key]
        elif "default" in schema:
            val = schema["default"]
        else:
            continue
        if val is None:
            if schema.get("nullable") or key == "recording":
                out[key] = None
                continue
            if key in required_set or schema.get("type") is not None:
                return None, f"{key} must not be null"
            continue
        enum = schema.get("enum")
        if enum is not None and val not in enum:
            return None, f"{key}={val!r} is not one of {enum}"
        typ = schema.get("type")
        if typ == "string" and not isinstance(val, str):
            return None, f"{key} must be a string"
        if typ == "boolean" and not isinstance(val, bool):
            return None, f"{key} must be a boolean"
        if typ == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            return None, f"{key} must be an integer"
        if typ == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            return None, f"{key} must be a number"
        if typ == "array":
            if not isinstance(val, list):
                return None, f"{key} must be an array"
            items = schema.get("items") or {}
            it = items.get("type") if isinstance(items, dict) else None
            for item in val:
                if it == "string" and not isinstance(item, str):
                    return None, f"{key} items must be strings"
                if it == "object" and not isinstance(item, dict):
                    return None, f"{key} items must be objects"
        if typ == "object" and not isinstance(val, dict):
            return None, f"{key} must be an object"
        out[key] = val
    return out, None


def _lookup_target(name: str) -> tuple[str, str, Callable[..., Any]] | None:
    raw = (name or "").strip()
    if raw in REMOVED_TOOL_MESSAGES:
        return None
    if raw in DEFERRED_TOOLS:
        t = DEFERRED_TOOLS[raw]
        return t.name, t.risk, t.handler
    return None


def _dispatch_tier(tier: str, name: str, arguments: Any = None,
                   graph: str | None = None, ctx: Context = None) -> Any:
    gate = _transport_gate()
    if gate is not None:
        return gate
    if isinstance(name, str) and name.strip() in REMOVED_TOOL_MESSAGES:
        return _err(REMOVED_TOOL_MESSAGES[name.strip()], "tool_removed")
    resolved = _lookup_target(name)
    if resolved is None:
        return _err(
            f"{tier}: unknown tool {name!r}. Use tortoise_discover_tools to "
            f"find Layer 2 tools, then call the matching tier dispatcher.",
            "unknown_tool")
    tname, risk, handler = resolved
    if risk is None:
        return _err(f"{tier}: target {name!r} is a dispatcher, not a callable target")
    if tier == "read" and risk not in ("read", "maintenance"):
        return _err(
            f"tortoise_read_tool refuses {tname!r}: its risk is {risk!r}. "
            f"Use tortoise_{'write' if risk == 'write' else 'admin'}_tool instead.",
            "tier_mismatch")
    if tier == "write" and risk != "write":
        return _err(
            f"tortoise_write_tool refuses {tname!r}: its risk is {risk!r} "
            f"(write_tool accepts additive write targets only). Use "
            f"tortoise_{'admin' if risk in ('admin', 'destructive') else 'read'}_tool.",
            "tier_mismatch")
    if tier == "admin" and risk not in ("admin", "destructive"):
        return _err(
            f"tortoise_admin_tool refuses {tname!r}: its risk is {risk!r}. "
            f"Use tortoise_{'write' if risk == 'write' else 'read'}_tool.",
            "tier_mismatch")
    args = _props(arguments) if arguments is not None else {}
    nested_graph = args.pop("graph", None)
    if nested_graph is not None and not isinstance(nested_graph, str):
        return _err(f"{tier}: graph argument must be a string", "invalid_arguments")
    if graph is not None and nested_graph is not None and graph != nested_graph:
        return _err(
            f"{tier}: conflicting graph arguments ({graph!r} and {nested_graph!r})",
            "invalid_graph")
    validated, v_err = _validate_deferred_args(tname, args)
    if v_err is not None:
        return _err(
            f"{tier}: invalid arguments for {tname!r}: {v_err}",
            "invalid_arguments")
    args = validated if validated is not None else args
    graph_ref = nested_graph if nested_graph is not None else graph
    old_target = None
    if graph_ref is not None:
        # Resolve + authorise the graph through the SAME seam as every MCP tool;
        # a refusal returns an error instead of silently using the default graph.
        from tortoise import mcp_auth
        old_target = (
            mcp_auth._current_graph_id.get(),
            mcp_auth._current_graph_namespace.get(),
            mcp_auth._current_graph_is_default.get(),
        )
        try:
            plan = mcp_auth.apply_graph_target(
                graph_ref,
                writes=(tier != "read" and risk not in ("read", "maintenance")))
        except Exception as exc:
            return _exc_err(exc, getattr(exc, "code", "invalid_graph"))
    try:
        sig = inspect.signature(handler)
        if ctx is not None and "ctx" in sig.parameters:
            args["ctx"] = ctx
    except Exception:
        pass
    try:
        with contextlib.ExitStack() as stack:
            if graph_ref is not None:
                from tortoise import mcp_auth
                tenant = mcp_auth.record_tenant_for_graph(plan)
                if tenant is not None:
                    from tortoise.record_writer import use_record_tenant
                    stack.enter_context(use_record_tenant(*tenant))
            return handler(**args)
    except TypeError as exc:
        return _err(f"{tier}: invalid arguments for {tname!r}: {_safe_msg(exc)}", "invalid_arguments")
    except Exception as exc:
        return _exc_err(exc)
    finally:
        if old_target is not None:
            from tortoise import mcp_auth
            mcp_auth._current_graph_id.set(old_target[0])
            mcp_auth._current_graph_namespace.set(old_target[1])
            mcp_auth._current_graph_is_default.set(old_target[2])


def _current_ctx() -> Any:
    """Best-effort current FastMCP context for nested ctx-aware handlers."""
    try:
        from fastmcp.server.dependencies import get_context
        return get_context()
    except Exception:
        return None


def tortoise_read_tool(name: str, arguments: Any = None,
                       graph: str | None = None) -> Any:
    """Call a read-tier deferred tool (read/maintenance risk only)."""
    return _dispatch_tier("read", name, arguments, graph, _current_ctx())


def tortoise_write_tool(name: str, arguments: Any = None,
                        graph: str | None = None) -> Any:
    """Call an additive write-tier deferred tool (destructive/admin refused)."""
    return _dispatch_tier("write", name, arguments, graph, _current_ctx())


def tortoise_admin_tool(name: str, arguments: Any = None,
                        graph: str | None = None) -> Any:
    """Call an admin/destructive deferred tool (2-step confirmation on deletes)."""
    return _dispatch_tier("admin", name, arguments, graph, _current_ctx())


CORE_HANDLERS: dict[str, Callable[..., Any]] = {
    "tortoise_search": tortoise_search,
    "tortoise_get": tortoise_get,
    "tortoise_explore": tortoise_explore,
    "tortoise_ingest": tortoise_ingest,
    "tortoise_discover_tools": tortoise_discover_tools,
    "tortoise_read_tool": tortoise_read_tool,
    "tortoise_write_tool": tortoise_write_tool,
    "tortoise_admin_tool": tortoise_admin_tool,
}

CORE_DESCRIPTIONS: dict[str, str] = {
    "tortoise_search": "Find knowledge by text, or browse when query is omitted.",
    "tortoise_get": "Fetch one entity/claim by id or URL, with optional evidence and source context.",
    "tortoise_explore": "Walk outward from a node through its links.",
    "tortoise_ingest": "Ingest text, a URL, or a base64 file.",
    "tortoise_discover_tools": "Browse/search deferred toolsets.",
    "tortoise_read_tool": "Call a deferred read tool.",
    "tortoise_write_tool": "Call an additive write tool.",
    "tortoise_admin_tool": "Call an admin/destructive tool.",
}


# ── Clean-break error catalogue for every removed tool name ──────────────────
# 113 names from the pre-v2 surface (29 live + 83 retired shims, plus historical names). Calls to any
# of these names return a crisp, actionable error naming the replacement and
# asking the client to refresh its MCP tool list.
REMOVED_TOOL_MESSAGES: dict[str, str] = {}


def _removed(name: str, replacement: str) -> None:
    REMOVED_TOOL_MESSAGES[name] = (
        f"TOOL REMOVED: `{name}` is no longer part of the Tortoise MCP surface "
        f"(MCP v2). Use {replacement}. Refresh your MCP tool list "
        f"(tools/list_changed) to load the new 8-tool core and deferred toolsets."
    )


_REMOVED_MAP: dict[str, str] = {
    "tortoise_search_knowledge": "tortoise_search (or tortoise_discover_tools)",
    "tortoise_list_knowledge": "tortoise_search without query",
    "tortoise_check_confidence": "tortoise_get(include_evidence=True), tortoise_search, tortoise_read_tool(name='find_knowledge_gaps', ...), or tortoise_read_tool(name='belief_timeline', ...)",
    "tortoise_get_entity": "tortoise_get(id_or_url)",
    "tortoise_get_point": "tortoise_get(id_or_url)",
    "tortoise_get_operator": "tortoise_get(id_or_url)",
    "tortoise_get_events": "tortoise_get(id_or_url)",
    "tortoise_get_governance": "tortoise_get(id_or_url)",
    "tortoise_get_confidence": "tortoise_get(include_evidence=True)",
    "tortoise_compute_confidence": "tortoise_admin_tool(name='...') or the SDK",
    "tortoise_recall": "tortoise_search or tortoise_read_tool(name='find_knowledge_gaps', ...)",
    "tortoise_create_entity": "tortoise_admin_tool(name='create_entity', ...)",
    "tortoise_create_point": "tortoise_admin_tool(name='create_entity', arguments={'type':'point', ...})",
    "tortoise_create_operator": "tortoise_write_tool(name='link_evidence', ...)",
    "tortoise_create_edge": "tortoise_write_tool(name='link_entities', ...)",
    "tortoise_create_source": "tortoise_write_tool(name='register_source', ...)",
    "tortoise_delete_knowledge": "tortoise_admin_tool(name='delete_entity', arguments={'id': ...})",
    "tortoise_delete": "tortoise_admin_tool(name='delete_entity', arguments={'id': ...})",
    "tortoise_delete_point": "tortoise_admin_tool(name='delete_entity', ...)",
    "tortoise_delete_entity": "tortoise_admin_tool(name='delete_entity', ...)",
    "tortoise_link_entities": "tortoise_write_tool(name='link_entities', ...)",
    "tortoise_graph_overview": "tortoise_read_tool(name='graph_overview', ...)",
    "tortoise_overview": "tortoise_read_tool(name='graph_overview', ...)",
    "tortoise_explore_connections": "tortoise_explore(node_id_or_query, ...)",
    "tortoise_review_link_candidates": "tortoise_explore(node_id_or_query=..., include_content=True)",
    "tortoise_update_knowledge": "tortoise_admin_tool(name='update_entity', ...)",
    "tortoise_update": "tortoise_admin_tool(name='update_entity', ...)",
    "tortoise_update_point": "tortoise_admin_tool(name='update_entity', ...)",
    "tortoise_update_entity": "tortoise_admin_tool(name='update_entity', ...)",
    "tortoise_supersede_knowledge": "tortoise_admin_tool(name='supersede_entity', ...)",
    "tortoise_supersede": "tortoise_admin_tool(name='supersede_entity', ...)",
    "tortoise_retract_point": "tortoise_admin_tool(name='retract_entity', ...)",
    "tortoise_invalidate": "tortoise_admin_tool(name='supersede_entity', ...)",
    "tortoise_adjust_relationship": "tortoise_admin_tool(name='adjust_relevance', ...) or tortoise_admin_tool(name='annotate_evidence', ...)",
    "tortoise_adjust_relevance": "tortoise_admin_tool(name='adjust_relevance', ...)",
    "tortoise_annotate_operator": "tortoise_admin_tool(name='annotate_evidence', ...)",
    "tortoise_mitigate_operator": "tortoise_admin_tool(name='adjust_relevance', ...)",
    "tortoise_operator_action": "tortoise_admin_tool(name='adjust_relevance', ...) or tortoise_admin_tool(name='annotate_evidence', ...)",
    "tortoise_refresh_confidence": "the CLI/monitoring tooling (no v2 MCP tool)",
    "tortoise_dream": "the CLI (dream is not on the v2 MCP surface)",
    "tortoise_dream_health": "tortoise_read_tool(name='graph_overview', arguments={'section': 'structure_check'})",
    "tortoise_rank_options": "tortoise_read_tool(name='rank_options', ...)",
    "tortoise_choices": "tortoise_admin_tool(name='manage_choices', ...)",
    "tortoise_manage_sources": "tortoise_admin_tool(name='configure_workspace_source', ...) or tortoise_read_tool(name='list_workspace_sources', ...)",
    "tortoise_register_source": "tortoise_write_tool(name='register_source', ...)",
    "tortoise_manage_source_trust": "tortoise_admin_tool(name='set_source_trust', ...)",
    "tortoise_index_sources_from_directory": "the tortoise CLI (index is CLI-only)",
    "tortoise_mine_knowledge_from_directory": "the tortoise CLI (mine is CLI-only)",
    "tortoise_ingest_knowledge": "tortoise_ingest(...) or tortoise_write_tool(name='capture_session', ...)",
    "tortoise_session_capture": "tortoise_write_tool(name='capture_session', ...)",
    "tortoise_write_question": "tortoise_admin_tool(name='create_entity', arguments={'type': 'event', 'props': {'eventKind': 'decision'}, ...})",
    "tortoise_record_decision": "tortoise_admin_tool(name='create_entity', arguments={'type': 'event', 'props': {'eventKind': 'decision'}, ...})",
    "tortoise_file_decision": "tortoise_admin_tool(name='create_entity', arguments={'type': 'event', 'props': {'eventKind': 'decision'}, ...})",
    "tortoise_file_human_approval": "tortoise_admin_tool(name='create_entity', arguments={'type': 'event', 'props': {'eventKind': 'decision'}, ...})",
    "tortoise_belief_timeline": "tortoise_read_tool(name='belief_timeline', ...)",
    "tortoise_get_historical_knowledge": "tortoise_read_tool(name='get_at_date', ...)",
    "tortoise_poll_events": "the SDK (poll_events) or REST",
    "tortoise_graph_set_recording": "tortoise_admin_tool(name='configure_workspace_source', arguments={'action':'set_recording', ...})",
    "tortoise_check_connection": "tortoise_read_tool(name='check_connection', ...)",
    "tortoise_approve_merge": "tortoise_search or the SDK",
    "tortoise_validate_domain": "tortoise_read_tool(name='graph_overview', arguments={'section': 'summary'})",
    "tortoise_audit": "tortoise_read_tool(name='graph_overview', arguments={'section': 'structure_check'})",
    "tortoise_summarize_structure": "tortoise_read_tool(name='graph_overview', arguments={'section': 'summary'})",
    "tortoise_check_structure": "tortoise_read_tool(name='graph_overview', arguments={'section':'structure_check'})",
    "tortoise_assess_source": "tortoise_admin_tool(name='set_source_trust', ...)",
    "tortoise_calibrate_summary": "tortoise_search or tortoise_read_tool(name='graph_overview', ...)",
    "tortoise_checkpoint": "the SDK _checkpoint (no v2 MCP tool)",
    "tortoise_create_document": "tortoise_admin_tool(name='create_entity', arguments={'type':'document', ...})",
    "tortoise_create_event": "tortoise_admin_tool(name='create_entity', arguments={'type':'event', ...})",
    "tortoise_create_object": "tortoise_admin_tool(name='create_entity', arguments={'type':'object', ...})",
    "tortoise_create_subject": "tortoise_admin_tool(name='create_entity', arguments={'type':'subject', ...})",
    "tortoise_diary_read": "tortoise_search(query=None, kind='diary', agent=...)",
    "tortoise_diary_write": "the SDK (diary write)",
    "tortoise_entity_profile": "tortoise_get(id_or_url, include_evidence=True)",
    "tortoise_events_poll": "the SDK (poll_events) or REST",
    "tortoise_expand_relationships": "tortoise_explore(node_id_or_query, ...)",
    "tortoise_find_cross_lens_candidates": "tortoise_explore or tortoise_search",
    "tortoise_get_session": "the SDK (session read) or REST",
    "tortoise_get_source_reliability": "tortoise_get(id_or_url, include_evidence=True)",
    "tortoise_health": "tortoise_read_tool(name='graph_overview', arguments={'section':'summary'}) and read health",
    "tortoise_index_files": "the tortoise CLI (index is CLI-only)",
    "tortoise_index_sessions": "the tortoise CLI (index is CLI-only)",
    "tortoise_ingest_corpus": "tortoise_ingest(...) per document",
    "tortoise_issue_insight": "tortoise_search(...) or the SDK",
    "tortoise_list_batch": "tortoise_search(query=None, entity_type='source', kind='batch')",
    "tortoise_list_batches": "tortoise_search(query=None, entity_type='source', kind='batch')",
    "tortoise_list_dedup_candidates": "the SDK (dedup review)",
    "tortoise_list_graphs": "tortoise_read_tool(name='graph_overview', arguments={'section':'graphs'})",
    "tortoise_list_namespaces": "tortoise_search(query=None, kind='namespace')",
    "tortoise_list_pointkinds": "the SDK graph_overview(section='pointkinds')",
    "tortoise_list_sources": "tortoise_search(query=None, kind='source')",
    "tortoise_list_tags": "the SDK graph_overview(section='tags')",
    "tortoise_list_topics": "tortoise_read_tool(name='graph_overview', ...) or tortoise_search",
    "tortoise_mine_conversations": "the tortoise CLI (mine is CLI-only)",
    "tortoise_mine_knowledge_from_session": "the tortoise CLI (mine is CLI-only)",
    "tortoise_onboarding_github_index": "tortoise_admin_tool(name='configure_workspace_source', ...)",
    "tortoise_onboarding_session_recording": "tortoise_admin_tool(name='configure_workspace_source', arguments={'action':'set_recording', ...})",
    "tortoise_org_create": "the SDK (tenancy) or REST",
    "tortoise_paginated_query": "tortoise_search(...)",
    "tortoise_promote_point": "tortoise_admin_tool(name='update_entity', ...)",
    "tortoise_provenance": "tortoise_get(id_or_url, include_evidence=True)",
    "tortoise_query": "tortoise_search(...) or tortoise_read_tool(name='get_at_date', ...)",
    "tortoise_query_points_by_tag": "tortoise_search(...)",
    "tortoise_review_connections": "tortoise_explore(node_id_or_query=..., include_content=True)",
    "tortoise_search_sessions": "tortoise_search(...)",
    "tortoise_session_context": "the SDK (session context)",
    "tortoise_set_point_baseline": "the SDK update_knowledge (no v2 MCP field)",
    "tortoise_set_source_tier": "tortoise_admin_tool(name='set_source_trust', ...)",
    "tortoise_stale": "tortoise_search or the SDK",
    "tortoise_status": "tortoise_read_tool(name='graph_overview', arguments={'section':'structure_check'})",
    "tortoise_suggest_entry_points": "tortoise_search or tortoise_read_tool(name='find_knowledge_gaps', ...)",
    "tortoise_taxonomy": "tortoise_read_tool(name='graph_overview', arguments={'section':'taxonomy'})",
    "tortoise_traverse": "tortoise_explore(node_id_or_query, ...)",
}

for _old in _REMOVED_MAP:
    _removed(_old, _REMOVED_MAP[_old])
