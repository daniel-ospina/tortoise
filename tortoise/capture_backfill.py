"""Operator-only recovery of one stored session on its owning hosted worker."""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import closing

from tortoise import record_read
from tortoise.quota import MAX_SESSION_TURNS
from tortoise.sdk import (
    _CAPTURE_ROLE_PREFIX,
    _capture_record_landed,
    _capture_turn_id,
)


def _stored_turn_parts(stored: str) -> tuple[str, str]:
    """Lossless inverse of the stored writer frame for recovery.

    Unlike the serving inverse (`_capture_turn_role_text`), recovery re-extracts
    the stored body verbatim, so strip only the single framing space the writer
    emits after ``]`` and preserve the body's own leading whitespace.
    """
    match = _CAPTURE_ROLE_PREFIX.match(stored)
    if match is None:
        return "unknown", stored
    role_end = match.end(1)
    body_start = (role_end + 2 if stored[role_end:role_end + 2] == "] "
                  else match.end())
    return match.group(1), stored[body_start:]


_logger = logging.getLogger(__name__)


def _record_conflict(conn, tenant, sid):
    # session_turns installed transaction-local org scope. A missing projection
    # outcome is not evidence of failure (#17738). Positive evidence vetoes retry.
    with closing(conn.cursor()) as cur:
        cur.execute("""
            SELECT EXISTS (
                SELECT 1 FROM public.session
                WHERE org_id=%s AND graph_id=%s AND node_key=%s
                  AND (capture_ok IS TRUE OR capture_extractor <> 'v2')
                UNION ALL
                SELECT 1 FROM public.relation r
                JOIN public.point p ON (p.org_id,p.graph_id,p.node_key) =
                                       (r.org_id,r.graph_id,r.tgt_key)
                WHERE r.org_id=%s AND r.graph_id=%s AND r.src_label='Session'
                  AND r.src_key=%s AND r.rel_type='CONTAINS' AND r.tgt_label='Point'
                  AND p.point_kind IS DISTINCT FROM 'event'
                UNION ALL
                SELECT 1 FROM public.relation r
                JOIN public.source s ON (s.org_id,s.graph_id,s.node_key) =
                                        (r.org_id,r.graph_id,r.tgt_key)
                WHERE r.org_id=%s AND r.graph_id=%s AND r.tgt_label='Source'
                  AND s.url='session:' || %s AND r.rel_type='extractedFrom'
                  AND r.src_label='Point'
                UNION ALL
                SELECT 1 FROM public.event
                WHERE org_id=%s AND graph_id=%s AND session_id=%s
                  AND event_kind IS DISTINCT FROM 'sessionCaptured'
            )
        """, (*tenant, sid) * 4)
        return cur.fetchone()[0]


def _turn_index(turn_id: str) -> int | None:
    match = re.search(r"_t([0-9]+)$", turn_id)
    return int(match.group(1)) if match else None


def _provenance_ok(api, proj, sid):
    """The minted sessionCaptured Event, its Source link, and the Points' provenance."""
    rows = proj.g.query(
        "MATCH (e:Event {eventId:$eid}) "
        "WHERE e.sessionId = $sid AND e.eventKind = 'sessionCaptured' "
        # `WITH e` carries the predicate into the next clause: without it the
        # canonical instance drops the filter and the Source match is unscoped.
        "WITH e "
        "MATCH (src:Source {url:'session:' + $sid})-[:references]->(e) "
        "RETURN count(DISTINCT e), count(DISTINCT src)",
        params={"eid": api._session_capture_event_id(sid), "sid": sid}).result_set
    if rows != [[1, 1]]:
        return False
    # The extracted Points this session CONTAINS must carry provenance. The
    # guard is a NULL check, never an equality check: a deduplicated Point
    # resolved to a canonical that keeps its ORIGINAL session's eventId, and
    # re-stamping it would clobber that provenance.
    stamp = proj.g.query(
        "MATCH (:Session {id:$sid})-[:CONTAINS]->(p:Point) "
        "WHERE coalesce(p.is_episodic, false) <> true "
        "  AND (p.eventId IS NULL OR p.source_session IS NULL) "
        "RETURN count(p)",
        params={"sid": sid}).result_set
    return stamp == [[0]]


def _candidate(org, proj, sid, confirmed):
    from tortoise import hosted_api as api
    from tortoise.capture_intake import IntakeState

    def rows(query):
        return proj.g.query(query, params={"sid": sid}).result_set

    sessions = rows(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extractor, "
        "s.capture_extraction_phase, s.turn_count, s.turn_max_index, s.harness")
    if len(sessions) != 1:
        return "missing"
    ok, lane, phase, count, end, harness = sessions[0]
    if ok is True:
        # Return the harness and the recorded outcome so a repeated recovery can
        # reconcile a terminal record a prior attempt's journal refused, and
        # still clear a matching owned error left by that attempt.
        return {"status": "succeeded", "harness": harness,
                "capture_ok": ok, "capture_extractor": lane}
    # `session_item` returns the live row first, else a parked terminal row; a
    # parked item is not in-flight work and must not read as busy forever.
    intake_item = api._capture_intake_store_for_proj(proj).session_item(sid)
    if phase or (intake_item is not None
                 and intake_item.state != IntakeState.FAILED.value):
        return "busy"
    if not ((ok is False and lane == "v2") or
            (ok is None and lane in (None, "v2"))):
        return "ineligible"
    if ok is None and not confirmed:
        return "unconfirmed"
    # Extraction can stop between the source link and the session link.
    if rows("MATCH (:Point)-[:extractedFrom]->(src:Source) "
            "WHERE src.url = 'session:' + $sid RETURN src.url LIMIT 1"):
        return "derived"
    if rows("MATCH (:Session {id:$sid})-[:CONTAINS]->(p:Point) "
            "WHERE p.pointKind IS NULL OR p.pointKind <> 'event' RETURN p.id LIMIT 1") or rows(
            "MATCH (e:Event {sessionId:$sid}) WHERE e.eventKind IS NULL OR "
            "e.eventKind <> 'sessionCaptured' RETURN e.id LIMIT 1"):
        return "derived"
    if not isinstance(count, int) or not 0 < count <= MAX_SESSION_TURNS or end != count - 1:
        return "incomplete"

    turns = dict(rows("MATCH (:Session {id:$sid})-[:CONTAINS]->(p:Point {pointKind:'event'}) "
                      "RETURN p.id, p.content"))
    tenant = api._record_tenant_for_read(org)
    if tenant:
        # `_record_tenant_for_read` resolves the control-plane pair first, then
        # the declared single-tenant env pair the writer files under. Requiring
        # equality with `_resolve_record_tenant` (None off the control plane)
        # would refuse every env-pair deployment; the isolation check is org id.
        resolved = api._resolve_record_tenant(org)
        if tenant[0] != org["org_id"] or (resolved is not None and tenant != resolved):
            return "unscoped"
        try:
            with closing(api._open_record()) as conn:
                answer = record_read.session_turns(
                    conn, org_id=tenant[0], graph_id=tenant[1], session_id=sid,
                    turn_max_index=end)
                if _record_conflict(conn, tenant, sid):
                    return "derived"
        except Exception:
            _logger.exception("recovery record read failed (session %s)", sid)
            return "incomplete"
        turns.update((t.turn_id, t.content) for t in answer.turns
                     if t.index <= end)

    ids = [_capture_turn_id(sid, i) for i in range(count)]
    # A turn above the session's live id-space end is residue from a shorter
    # re-capture whose sweep was refused; the serving doors drop it too.
    turns = {tid: content for tid, content in turns.items()
             if (_turn_index(tid) is None or _turn_index(tid) <= end)}
    if set(turns) != set(ids) or not all(isinstance(t, str) and t for t in turns.values()):
        return "incomplete"
    conversation = []
    for tid in ids:
        role, content = _stored_turn_parts(turns[tid])
        conversation.append({"role": role, "content": content})
    return api.SessionRequest(session_id=sid, harness=harness, conversation=conversation)


def _reconcile_succeeded(api, sdk, proj, sid, candidate, execute) -> bool:
    """A repeated recovery must prove the terminal outcome is rebuild-durable.

    A prior attempt wrote the graph's `capture_ok` and then failed its terminal
    journal emit, so the graph leads the journal and a rebuild reads NULL. The
    re-assert is an idempotent `SessionRecorded` carrier for the outcome the
    graph already holds — no second extraction, no second charge. A journal that
    still refuses it, or a missing provenance chain, keeps the retry `failed` so
    the owned error is never cleared without durable evidence.
    """
    if not _provenance_ok(api, proj, sid):
        return False
    if not execute:
        return True
    sink: list = []
    emitted = sdk._emit_event(
        "SessionRecorded", record_sink=sink, id=sid,
        capture_ok=candidate.get("capture_ok"),
        capture_extractor=candidate.get("capture_extractor"), recovery_terminal=True)
    # An ARMED record owns the live store, so the append arm's `True` (the
    # journal line landed) is not durability evidence on its own: require the
    # record's own verdict, the same criterion `_record_capture_outcome` uses.
    if sdk._pg_record_scope() is not None:
        return bool(sink) and _capture_record_landed(sink[0])
    return emitted is not False


async def recover_session(org: dict, session_id: str, *, execute: bool = False,
                          confirmed_server_fault: bool = False,
                          legacy_error_ref: str | None = None) -> str:
    """Use the worker's authenticated org context. Never accept a request payload."""
    from tortoise import hosted_api as api
    from tortoise.ep_visibility import is_raw_source_allowed, resolve_visible_ids

    if type(execute) is not bool or type(confirmed_server_fault) is not bool:
        raise TypeError("recovery flags must be booleans")
    if not org.get("org_id") or not session_id.strip() or not api._data_graph_name(org):
        return "unscoped"
    if legacy_error_ref is not None and not re.fullmatch(r"err_[0-9a-f]{12}", legacy_error_ref):
        return "invalid_reference"
    api._require_scope(org, "graphs:read", "get_session_detail")
    api._require_scope(org, "graphs:write", "capture_session")
    if not is_raw_source_allowed() or resolve_visible_ids() is not None:
        return "unscoped"
    try:
        slot = api._reserve_capture_slot(api._capture_session_key(org, session_id))
    except api.HTTPException as exc:
        if exc.status_code == 409 and api._is_capture_in_flight_refusal(exc.detail):
            return "busy"
        raise
    try:
        allowed, _, onboarding = await api._session_recording_allowed_off_loop(org)
        if (not allowed or not api._capture_extract_enabled(org, onboarding)
                or not api._llm_provider_available() or api._capture_lane() != "v2"):
            return "disabled"
        sdk = await api._data_sdk_offloaded(org)
        reconciled = False
        try:
            proj = await asyncio.to_thread(sdk._get_proj)
            candidate = await asyncio.to_thread(
                _candidate, org, proj, session_id, confirmed_server_fault)
            if (isinstance(candidate, dict)
                    and candidate.get("status") == "succeeded"):
                try:
                    reconciled = await asyncio.to_thread(
                        _reconcile_succeeded, api, sdk, proj, session_id,
                        candidate, execute)
                except Exception:
                    _logger.exception(
                        "recovery retry readback failed (session %s)",
                        session_id)
                    reconciled = False
        finally:
            await asyncio.to_thread(sdk.close)
        if isinstance(candidate, dict):
            status = str(candidate.get("status"))
            if status == "succeeded" and not reconciled:
                return "failed"
            if status == "succeeded" and execute and candidate.get("harness"):
                try:
                    await api._record_capture_error_outcome(
                        org, session_id, candidate["harness"], None,
                        recovery=True, legacy_error_ref=legacy_error_ref)
                except Exception:
                    _logger.exception(
                        "recovery last-error clear failed (session %s)", session_id)
            return status
        if isinstance(candidate, str):
            return candidate
        if not execute:
            return "eligible"
        if not confirmed_server_fault:
            return "unconfirmed"
        state = {}
        try:
            receipt = await api._capture_session_impl(
                candidate, None, org, slot, state=state, deferred_resume=True,
                ingest_charged=True, recovery=True)
        except api._RecoveryIneligible:
            return "ineligible"
        if api._capture_incomplete_receipt(receipt) or not state.get("finalized"):
            return "failed"
        try:
            terminal = await asyncio.to_thread(
                lambda: state["proj"].g.query(
                    "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, s.capture_extraction_phase",
                    params={"sid": session_id}).result_set)
            provenance = await asyncio.to_thread(
                lambda: _provenance_ok(api, state["proj"], session_id))
        except Exception:
            _logger.exception("recovery terminal readback failed (session %s)", session_id)
            return "failed"
        if (state.get("journal_failures") or terminal != [[True, None]]
                or not provenance):
            return "failed"
        try:
            await api._record_capture_error_outcome(
                org, session_id, candidate.harness, None, recovery=True,
                legacy_error_ref=legacy_error_ref)
        except Exception:
            # Extraction and journal are confirmed; the error-clear is best-effort.
            _logger.exception(
                "recovery last-error clear failed (session %s)", session_id)
        return "recovered"
    finally:
        slot.release()


async def run_job(*, org_id: str, graph_id: str, session_id: str,
                  execute: bool = False, confirmed_server_fault: bool = False,
                  legacy_error_ref: str | None = None) -> str:
    """Trusted job entry point. Require stable IDs, never a mutable default alias."""
    from tortoise import hosted_api as api

    if not org_id or not graph_id or graph_id == "default":
        return "unscoped"
    namespace, real_id = await api._resolve_graph_data_target(org_id, graph_id)
    if not namespace or real_id != graph_id:
        return "unscoped"
    limits = await api._resolve_org_limits_off_loop(org_id)
    org = {**limits, "org_id": org_id, "graph_id": graph_id, "graph_namespace": namespace}
    if api._data_graph_name(org) != namespace:
        return "unscoped"
    return await recover_session(
        org, session_id, execute=execute, confirmed_server_fault=confirmed_server_fault,
        legacy_error_ref=legacy_error_ref)
