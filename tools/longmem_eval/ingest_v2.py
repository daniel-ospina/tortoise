"""v2 ingest mode for the LongMemEval runner (issue #1369).

Each haystack session goes through the PRODUCTION v2 extractor
(``extractor_v2.extract_session_v2`` — the default BYOK path since #1385,
with supersession extraction since #1394), and the resulting Layer-1 payload
is written to the eval graph: entities, points, events, operators. The
deterministic leg's Session nodes + raw-transcript points are RETAINED
(#1369 indicator 3 — verbatim recall mitigation) so v2 mode is comparable to
the deterministic baseline on the same retrieval.

Evidence marking (the extractor's recall contribution, M6 #1526): the
miscalibrated ``>=0.4`` content-overlap predicate is REPLACED by three
independent marks from the shared ``evidence.py`` module — (a) source-session
attribution (the point's ``session_id`` is an evidence session), (b) verbatim
anchor (the point's ``quote`` contains/overlaps an answer turn; quotes are
populated deterministically at ingest via D3 anchoring since the extractor
emits an empty quote), (c) raw-chunk containment (the session raw transcript
contains an answer turn verbatim). Marks are OR-combined into the eval
``has_answer`` property so the runner's evidence-recall@k measures 'did an
evidence-marked point surface in top-k'.

Combined with the raw-transcript leg (which always matches), this gives the
extractor-vs-retrieval attribution: an evidence-bearing extracted point in
the context but a wrong answer = reader failure; evidence content in the
graph but not retrieved = retrieval failure; evidence content NOT extracted
at all = extractor failure.

MITIGATES operators are recorded in the stats but not written as edges (the
eval measures retrieval/reader, not EP propagation; IMPL/NAND edges carry
the structural signal).
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/longmem_eval/ingest_v2.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]})"
    )

import logging
from collections.abc import Callable
from functools import partial
from typing import Any

# #9572: the classifier's family fallback (`core:other`) is a REPAIR, not a kind a
# caller named — writing it here re-typed a stored Object on re-ingest (the same
# clobber the SDK doors had; this lane is the eval twin of `_payload_entity_kind`).
# `writable_kind` is the ONE predicate shared with the product doors.
from tortoise.kind_fallbacks import writable_kind
from tortoise.sdk import TortoiseSDK

logger = logging.getLogger(__name__)

from . import spend_guard  # noqa: E402
from .errors import (  # noqa: E402
    INGEST_WRITE_RETRIES,
    NON_FATAL_EXTRACTOR_CENSUS,
    call_with_predicate,
    retryable_transient,
)
from .evidence import (  # noqa: E402
    EVIDENCE_QUOTE_CAP,
    _overlap,  # noqa: F401 — back-compat re-export
    anchor_quote,
    evidence_sessions,
    mark_for,
)
from .ingest import (  # noqa: E402
    EXTRACTION_POINT_KIND,
    SESSION_TRANSCRIPT_KIND,
    UNDATED_SENTINEL,
    _existing_point_ids,
    _session_chunks,
    _turn_text,
)
from .stall_guard import (  # noqa: E402
    Heartbeat,
    resolve_stall_timeout_s,
)

# #2873: how many DISTINCT extractor warnings the per-question stats keep as a
# sample. The count stays exact; only the sample is bounded, so a session that
# emits a long/repetitive warning list cannot bloat the stats or the
# checkpoint replay payload.
WARNING_SAMPLE_CAP = 20


def _event_about_names(ev: dict) -> list[str]:
    """#2165 (R8): the event's plural ``about_entities`` as clean name
    strings. A bare-string (or non-list) ``about_entities`` is truthy and
    would otherwise be iterated as CHARACTERS — each single char then
    becomes an UNWIND name that silently matches nothing. Guarded to list
    only; non-str entries skipped (mirrors the point loop's E7 filter)."""
    raw = ev.get("about_entities")
    if not isinstance(raw, list):
        return []
    return [str(n) for n in raw if isinstance(n, str) and n.strip()]


def _wire_event_about(proj, qid: str, si: int, eid: str,
                      names: list[str]) -> None:
    """#2165 (R8): batched (Event)-[:aboutObject]->(Object) MERGE keyed on
    the event dedup triple (lme_event_id + question + session). Idempotent
    (MERGE), best-effort row semantics (an unmatched name drops silently —
    no edge, no phantom Object, no raise). Callable on BOTH the fresh and
    the dup/resume path."""
    if not names:
        return
    proj.g.query(
        "UNWIND $names AS name "
        "MATCH (e:Event {lme_event_id:$eid, "
        "lme_question_id:$qid, lme_session_index:$si}), "
        "(o:Object {name:name}) "
        "MERGE (e)-[:aboutObject]->(o)",
        params={"eid": eid, "qid": qid, "si": si, "names": names})


def _point_status(proj, pid: str) -> str:
    """The point's persisted status — '' when the point does not exist.
    (E7 D6: supersession endpoint statuses now ride the batch probe — this
    per-id helper is retained for direct callers only.)"""
    rows = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.status",
        params={"id": pid}).result_set
    return str(rows[0][0] or "") if rows else ""


def _write_payload(sdk: TortoiseSDK, payload: dict, *, sid: str, qid: str,
                   si: int, evidence_turns: list[str],
                   session_date: str | None = None,
                   turns: list[dict], ev_sessions: set[str],
                   gold_answer: str = "", n_turns: int = 0) -> dict:
    """Write a v2 Layer-1 payload into the eval graph. Idempotent per point
    (explicit deterministic ids + _point_exists guard). Returns stats.

    M6 evidence marking: each extracted point gets the OR of the three marks
    (source-session attribution / verbatim quote anchor / raw-chunk
    containment) and a D3-deterministically-anchored quote (the extractor
    emits an empty quote; gate 2: consume a non-empty payload quote
    instead). #1763: the answer-string mark (d) is computed from
    ``gold_answer`` (the dataset question's gold answer — known to the eval
    harness, never the extractor) and recorded SEPARATELY: it is
    census-counted and written as the durable ``answer_string_mark`` point
    property, but NOT OR'd into ``has_answer`` (the legacy denominator must
    not move — D5 #1540 comparability). The per-mark breakdown is counted in
    ``stats["evidence_marks"]`` so the report can say WHY evidence exists."""
    stats = {"entities": 0, "points": 0, "events": 0, "operators": 0,
             "evidence_points": 0, "minted_kinds": 0,
             "supersessions_written": 0,
             # #2164: entity-level ObjectSuperseded folds applied (the pt_
             # ``supersessions_written`` counter stays pt_-only).
             "objects_superseded": 0,
             "evidence_marks": {"source_session": 0, "verbatim": 0,
                                "raw_chunk": 0, "answer_string": 0}}
    proj = sdk._get_proj()
    # deferred — extractor_v2 is tortoise-internal (no cycle risk); the module
    # already defers _classify_error/extract_session_v2 imports the same way.
    from tortoise.extractor_v2 import _content_id
    # R5 (#1544): points in a dated session carry the session date as their
    # creation time; undated sessions get the explicit sentinel (never the
    # server default createdAt=now — deterministic-oldest → recency 0.0).
    point_created_at = session_date or UNDATED_SENTINEL

    # E7 (#1539 D6): ONE batch existence probe per payload — the payload's
    # point ids + operator src/dst ids — so the per-point/per-op
    # ``_point_exists`` N+1 collapses to O(1) queries per session at 500-Q
    # run scale. Point-node semantics preserved exactly: event-endpoint
    # operator ids are simply absent from the set (today's behavior —
    # operators over events stay skipped). Supersession endpoints are NOT
    # here: the new point is created by the points loop BELOW, so its
    # existence is probed by the supersession section (apply_supersessions)
    # itself.
    batch_ids: list[str] = [
        str(p.get("id") or "") for p in (payload.get("points") or [])
        if p.get("id")]
    for op in (payload.get("operators") or []):
        batch_ids += [str(op.get("src") or ""), str(op.get("dst") or "")]
    for cr in (payload.get("conflicts") or []):
        if isinstance(cr, dict):
            batch_ids += [str(cr.get("src") or ""), str(cr.get("dst") or "")]
    existing = _existing_point_ids(proj, batch_ids)

    # ── entities (objects) ──
    for e in payload.get("entities", []) or []:
        name = str(e.get("name", "")).strip()
        if not name:
            continue
        try:
            # #9572: forward the kind only when the payload NAMES a writable one.
            # An entity naming none (or carrying the repaired sentinel) must not
            # ship a kind at all — the fold supplies `other` ON CREATE and
            # leaves a stored discriminator alone ON MATCH.
            _ekind = writable_kind(e.get("kind"))
            _kind_kwargs = {"objectKind": _ekind} if _ekind is not None else {}
            sdk.create_entity("object", name, **_kind_kwargs,
                              lme_question_id=qid, lme_session_index=si,
                              is_episodic=True)
            stats["entities"] += 1
        except Exception as ex:  # noqa: BLE001, RUF100
            # #1786 (R1): a transport transient must reach the stage-level
            # retry loop (swallow-and-continue would silently drop the
            # entity — the plan's own Goal violation); log-and-continue is
            # preserved ONLY for predicate-FALSE (deterministic per-item)
            # errors.
            if retryable_transient(ex):
                raise
            logger.warning("v2 ingest entity %r failed: %s", name, ex)

    # ── points (the search surface) ──
    # ``created_point_ids`` (E7 D6): the ids the points loop actually
    # creates this run — the operator loop runs AFTER the points loop, so
    # same-payload endpoints are in THIS set (the pre-loop batch ``existing``
    # only covers points that already existed, e.g. re-ingest).
    created_point_ids: set[str] = set()
    for p in payload.get("points", []) or []:
        content = str(p.get("content", "")).strip()
        pid = str(p.get("id", "")).strip()
        if not content or not pid:
            continue
        # D3: deterministic quote population — consume a non-empty payload
        # quote (E3's future wiring, gate 2) capped at EVIDENCE_QUOTE_CAP,
        # else anchor one from the session turns (extractor emits "").
        quote = str(p.get("quote") or "")[:EVIDENCE_QUOTE_CAP]
        if not quote:
            quote = anchor_quote(content, turns)
        mark = mark_for({**p, "content": content, "quote": quote},
                        session_id=sid, evidence_sessions=ev_sessions,
                        answer_turn_contents=evidence_turns,
                        gold_answer=gold_answer)
        if pid in existing:
            # #1369 review P2: content-addressed collision across sessions —
            # OR-in this session's evidence marking (M6: never overwrite a
            # True with False on collision; first-writer props keep the
            # session id; the raw-transcript leg mitigates attribution).
            # #1763: the answer-string mark ORs in the same never-False way.
            if mark["has_answer"]:
                proj.g.query(
                    "MATCH (p:Point {id:$id}) SET p.has_answer = true",
                    params={"id": pid})
            if mark["marks"]["answer_string"]:
                proj.g.query(
                    "MATCH (p:Point {id:$id}) SET p.answer_string_mark = true",
                    params={"id": pid})
            continue
        try:
            # E3 (D6): resolve the payload's 0-based source_turn_id index to
            # the turn node id (the eval read path derives speaker from it).
            # Bounded to the SESSION's actual turn count (never guess — an
            # index beyond the turns writes no dangling link).
            turn_idx = p.get("source_turn_id")
            turn_ref = (f"lme:{qid}:s{si}:t{turn_idx}"
                        if type(turn_idx) is int and 0 <= turn_idx < n_turns
                        else None)
            point_props: dict = {}
            # E1 (#1533): the payload `when` slot rides onto the node only
            # when non-empty — undated sessions write no `when` prop.
            # E6 (#1538) D3: validFrom = the fact's valid-time start (the
            # `when` slot) — written at creation, undated ⇒ open window.
            if p.get("when"):
                point_props["when"] = str(p.get("when"))
                point_props["validFrom"] = str(p.get("when"))
            # #2684 (Slice B): the value-bearing verbatim SPAN pointer rides
            # the payload onto the node, so ``point_props_for_hits`` can
            # surface it WITH the point and ``package_evidence_pool`` can hand
            # a consumer an address instead of a paraphrase. All-or-nothing —
            # the contract's own rule — and validated HERE so a malformed
            # half-span drops the POINTER, never the point (the eval lane's
            # node is reached through ``create_point``'s own validation, which
            # raises, and a raise here would silently lose the whole claim).
            _ss, _se = p.get("span_start"), p.get("span_end")
            if (type(_ss) is int and type(_se) is int
                    and _ss >= 0 and _se > _ss):
                point_props["span_start"] = _ss
                point_props["span_end"] = _se
            sdk._create_point(
                EXTRACTION_POINT_KIND, content, id=pid, session_id=sid,
                lme_question_id=qid, lme_session_index=si,
                is_episodic=True, has_answer=mark["has_answer"],
                # #1763: the durable answer-string mark (d) — written as its
                # own property (NOT folded into has_answer) for forensic /
                # denominator queries on EXTRACTED points. The re-baselined
                # recall numerator must use evidence.answer_string_recall_at_k
                # (content-based — raw chunks never carry this property).
                answer_string_mark=mark["marks"]["answer_string"],
                quote=quote, status="draft",
                search_keys=p.get("search_keys") or None,
                source_turn_id=turn_ref,
                reason=str(p.get("reason") or "NEW"),   # E5: REVISES visible on the node
                createdAt=point_created_at,  # R5: session date (sentinel)
                **point_props,
            )
            # E7 (D7): aboutObject parity — the canonical predicate the
            # classifier's entity gate (D2) keys off in the eval graph
            # (mirrors the hosted §4.2 MERGE; one batched query per point).
            names = [str(n) for n in (p.get("about_entities") or [])
                     if isinstance(n, str) and n.strip()]
            if names:
                proj.g.query(
                    "UNWIND $names AS name "
                    "MATCH (p:Point {id:$pid}), (o:Object {name:name}) "
                    "MERGE (p)-[:aboutObject]->(o)",
                    params={"pid": pid, "names": names})
            stats["points"] += 1
            created_point_ids.add(pid)
            if mark["has_answer"]:
                stats["evidence_points"] += 1
            # the per-mark census counts EVERY mark class independently (not
            # gated on the legacy has_answer OR) — #1763: mark (d) answer-
            # string fires on points the legacy marks miss (a foreign-session
            # point carrying the gold answer), and it must still be counted.
            for mk, fired in mark["marks"].items():
                if fired:
                    stats["evidence_marks"][mk] += 1
        except Exception as ex:  # noqa: BLE001, RUF100
            # #1786 (R1): see the entity catch — re-raise-when-retryable so
            # the stage-level loop retries the whole attempt (probe + writes)
            # instead of completing with a silently-missing point.
            if retryable_transient(ex):
                raise
            logger.warning("v2 ingest point %r failed: %s", pid, ex)

    # ── events (decision/occurrence — the timeline) ──
    for ev in payload.get("events", []) or []:
        content = str(ev.get("content", "")).strip()
        if not content:
            continue
        try:
            event_props: dict = {}
            # E1 (#1533): startedAt lands on the node only when non-empty
            # (payload started_at → model startedAt → session date fallback).
            started = (ev.get("started_at") or ev.get("startedAt")
                       or session_date)
            if started:
                event_props["startedAt"] = str(started)
            event_name = content[:80]
            event_kind = str(ev.get("eventKind", "core:occurrence")).rsplit(":", 1)[-1]
            # #1786 (code-review F5 cycle 2, cycle 3): event idempotency —
            # ``create_event`` mints a FRESH ``self.ulid()`` per call with NO
            # existence guard (unlike points [E7 probe] / entities
            # [deterministic MERGE] / operators [dup-edge probe] /
            # supersessions [terminal-status probe]), so a mid-payload retry
            # left N+1 Event nodes for an N-event payload (the TR retrieval
            # pool is the point+event union — duplicate events inflate recall
            # denominators). The probe keys on the DETERMINISTIC content id
            # (``_content_id("ev", content)``) — NEVER the payload ``id``:
            # extractor_v2's S3 prior-graph search REUSES a prior event's
            # ``eventId`` (a fresh ulid) when content matches, so the payload
            # ``id`` is NOT a stable idempotency key (it would miss on a
            # --retry-failed resume / in-run R2 re-ingest and mint a
            # duplicate). The key is the (content-hash, question, session)
            # triple: the content hash alone collides across sessions of the
            # SAME question with identical event content (the extractor dedups
            # per-session only) — ``lme_session_index`` disambiguates so both
            # sessions' events persist while a same-session retry (same si)
            # still dedups exactly. Never the lossy content[:80] prefix (two
            # distinct events sharing the first 80 chars + kind + session
            # would otherwise collapse into one node).
            eid = _content_id("ev", content)
            event_props["lme_event_id"] = eid
            dup = proj.g.query(
                "MATCH (e:Event {lme_event_id:$eid, "
                "lme_question_id:$qid, lme_session_index:$si}) "
                "RETURN count(*) LIMIT 1",
                params={"eid": eid, "qid": qid, "si": si},
            ).result_set
            # #2165 (R8): resolve the event's plural ``about_entities`` to
            # (Event)-[:aboutObject]->(Object) edges. ``create_event`` wires
            # only SINGULAR aboutSubject/aboutObject/aboutPoint/aboutDocument
            # props; a PLURAL list would land as an inert node property and
            # create NO edges — so resolve each name to an edge here, keyed
            # on the dedup triple (lme_event_id + question + session — the
            # same idempotency key the probe above uses), mirroring the
            # point loop's E7 batched MERGE. Runs on BOTH the fresh path and
            # the dup/resume path below (the MERGE is idempotent; a retried
            # payload whose event was created in a prior attempt that then
            # failed between create_event and the MERGE must not permanently
            # orphan an edge-less Event — the exact gap R8 closes).
            ev_names = _event_about_names(ev)
            if dup and dup[0][0]:
                # idempotent self-heal: the node already exists (pre-R8
                # graphs, or a mid-payload retry) — wire any missing edges,
                # never re-create or double-count
                _wire_event_about(proj, qid, si, eid, ev_names)
                logger.info("v2 ingest event %r already present — "
                            "edges self-healed", eid)
                continue
            sdk._create_event(
                event_name, event_kind,
                sessionId=sid, lme_question_id=qid, lme_session_index=si,
                is_episodic=True, **event_props,
            )
            _wire_event_about(proj, qid, si, eid, ev_names)
            stats["events"] += 1
        except Exception as ex:  # noqa: BLE001, RUF100
            # #1786 (R1): see the entity catch — re-raise-when-retryable.
            if retryable_transient(ex):
                raise
            logger.warning("v2 ingest event failed: %s", ex)

    # ── operators (IMPL/NAND edges; MITIGATES recorded, not written) ──
    for op in payload.get("operators", []) or []:
        op_type = str(op.get("op_type", "")).upper()
        src, dst = str(op.get("src", "")), str(op.get("dst", ""))
        if op_type not in ("IMPL", "NAND") or not src or not dst:
            continue
        if (src not in existing and src not in created_point_ids) \
                or (dst not in existing and dst not in created_point_ids):
            continue
        # #1369 review P2: operator idempotency — create_operator mints a
        # fresh node each call; guard on the (op_type, src, dst) triple
        # (op_type is validated IMPL/NAND — safe to inline as the rel type).
        # NOTE: the batch ``existing`` set must NOT be rebound here — later
        # operators need it for their endpoint membership checks.
        dup_edge = proj.g.query(
            f"MATCH (o:Point {{is_operator:true, op_type:$t}})-[:{op_type} {{idx:0}}]->(s) "
            f"WHERE s.id = $src "
            f"MATCH (o)-[:{op_type} {{idx:1}}]->(d) WHERE d.id = $dst "
            "RETURN count(*) LIMIT 1",
            params={"t": op_type,
                    "src": src, "dst": dst}).result_set
        if dup_edge and dup_edge[0][0]:
            continue
        try:
            sdk._create_operator(op_type, src, [dst],
                                direction="unidirectional",
                                promote_source=False)
            stats["operators"] += 1
        except Exception as ex:  # noqa: BLE001, RUF100
            # #1786 (R1): see the entity catch — re-raise-when-retryable.
            if retryable_transient(ex):
                raise
            logger.warning("v2 ingest operator %s->%s failed: %s",
                           src, dst, ex)

    # ── conflicts (#14198 / Decision A): cross-capture competing-evidence
    # NANDs live in payload["conflicts"] so Layer-1 operators[] stays
    # endpoint-closed; apply them through the shared commit_ops helper. ──
    conflict_records = [
        cr for cr in (payload.get("conflicts") or [])
        if isinstance(cr, dict)
        and str(cr.get("src", "")) in (existing | created_point_ids)
        and str(cr.get("dst", "")) in (existing | created_point_ids)
    ]
    if conflict_records:
        from tortoise.commit_ops import apply_payload_conflicts
        try:
            created_conflicts = apply_payload_conflicts(
                proj, sdk, conflict_records)
            stats["operators"] += len(created_conflicts)
        except Exception as ex:  # noqa: BLE001, RUF100
            if retryable_transient(ex):
                raise
            logger.warning("v2 ingest conflicts apply failed: %s", ex)

    # ── supersessions (E5 #1537 → #2164 Task 5): ONE consumer-side
    # discipline via the SHARED commit_ops.apply_supersessions helper
    # (capture/eval parity — the pre-#2164 inline loop here was pt_-only
    # and SILENTLY continue-dropped entity-level supersession records, so
    # eval graphs never folded Object supersessions). pt_ records →
    # supersede() CORRECTS (terminal-probed silent skip — the inline
    # loop's exact semantics); entity records → ObjectSuperseded
    # (id-style, journaled) + _fold_object_superseded (count-verified).
    # Runs AFTER the points/entities loops so endpoints exist (ordering
    # contract, mirrored from the hosted §6b loop + the helper's
    # successor-visibility rule). The helper is called PER KIND (its
    # return is one combined int — capture tests pin that shape) so the
    # applied count lands in the right stats key: pt_ applications →
    # supersessions_written (byte-identical to the pre-#2164 counter),
    # entity applications → objects_superseded (additive — never the pt_
    # record-count key). Records bucket by the helper's OWN dispatch key
    # (the stripped ``superseded`` ref prefix) so the two calls cannot
    # drift from the helper's branch.
    # #1786 (R1) retry note: the helper never raises out of its write
    # loop (per-record containment — capture's §6b rule). The stage-level
    # retry still fires for transport transients raised by the helper's
    # PROBE queries (they sit outside its per-record try/except); a
    # transient mid-``supersede``/emit/fold is absorbed as a warned skip
    # — the pre-#2164 re-raise covered only the supersede() call, and the
    # record is deterministically re-derived + idempotently re-applied
    # (terminal probe + keep-first conflict rules) on any --retry-failed
    # resume, so the stage retry no longer re-burns a whole payload write
    # for an advisory fold. The warn is BOUNDED by the helper (#5654): the
    # first _MAX_SUPERSESSION_WARNS (20) per-record skips are logged
    # individually and any beyond that are counted into ONE summary warn
    # (batch size + true warning total + withheld count), so an over-budget
    # skip is sized but not individually logged. The budget is PER CALL,
    # and the loop below makes one call per kind bucket — so a batch that
    # raises on both lanes gets the budget twice. ──
    ss_records = [sr for sr in (payload.get("supersessions") or [])
                  if isinstance(sr, dict)]
    if ss_records:
        from tortoise.commit_ops import apply_supersessions
        pt_recs = [sr for sr in ss_records
                   if str(sr.get("superseded") or "").strip()
                   .startswith("pt_")]
        entity_recs = [sr for sr in ss_records
                       if not str(sr.get("superseded") or "").strip()
                       .startswith("pt_")]
        if pt_recs:
            stats["supersessions_written"] += apply_supersessions(
                proj, sdk, pt_recs, session_id=sid, warn=logger.warning)
        if entity_recs:
            stats["objects_superseded"] += apply_supersessions(
                proj, sdk, entity_recs, session_id=sid, warn=logger.warning)

    stats["minted_kinds"] = len(payload.get("minted_kinds", []) or [])
    return stats


def _apply_noops(sdk: TortoiseSDK, noops: list[dict], *, s_node: str,
                 has_evidence: bool) -> int:
    """D4 write path: apply result-level NOOP records to the eval graph.

    For each record — the folded session's ref is stamped onto the CANONICAL
    point (additive ``duplicates`` list property, set-merge — idempotent:
    a re-run appends nothing new), the Session gets the link-only CONTAINS
    edge (existing edge types only — NO new edge type, NO IMPL), and when
    the folded session carried an answer turn ``has_answer`` is OR'd onto
    the canonical point (evidence-marking OR-in, mirrors the #1369 P2
    collision OR-in). Physically ONE point → retrieval dedup by
    construction (E2E-11 no-double-count). Best-effort: any failure is
    warned and skipped. Returns the count applied."""
    proj = sdk._get_proj()
    applied = 0
    for rec in noops or []:
        pid = str(rec.get("point_id") or "").strip()
        ref = str(rec.get("session_ref") or s_node or "").strip()
        if not pid:
            continue
        try:
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) "
                "SET p.duplicates = coalesce(p.duplicates, []) + "
                "    CASE WHEN $ref IN coalesce(p.duplicates, []) "
                "         THEN [] ELSE [$ref] END "
                "RETURN p.id",
                params={"id": pid, "ref": ref}).result_set
            if not rows:
                logger.warning("v2 noop target %s missing — skipped", pid)
                continue
            if has_evidence:
                proj.g.query(
                    "MATCH (p:Point {id:$id}) SET p.has_answer = true",
                    params={"id": pid})
            proj.g.query(
                "MATCH (s:Session {id:$sid}), (p:Point {id:$pid}) "
                "MERGE (s)-[:CONTAINS]->(p)",
                params={"sid": s_node, "pid": pid})
            applied += 1
        except Exception as ex:  # noqa: BLE001, RUF100 — best-effort in the eval
            # #1786 (R1): re-raise-when-retryable — a timeout mid-consolidation
            # must reach the stage-level retry loop (swallow-and-continue
            # would silently drop the fold); deterministic per-item errors
            # keep the log-and-continue posture.
            if retryable_transient(ex):
                raise
            logger.warning("v2 noop stamp on %s failed: %s", pid, ex)
    return applied


def _apply_deletions(sdk: TortoiseSDK, deletions: list[dict]) -> int:
    """D5 write path: apply result-level DELETE-soft records via the
    EXISTING canonical ``retract_point`` — status='retracted' tombstone
    (point stays in the graph; no resurrect on recall by construction —
    default retrieval excludes terminal statuses, #1391). Best-effort:
    a missing/already-terminal point raises ValueError → warned, the eval
    never dies on a delete. Returns the count applied."""
    applied = 0
    for rec in deletions or []:
        pid = str(rec.get("point_id") or "").strip()
        if not pid:
            continue
        try:
            sdk._retract_point(pid)
            applied += 1
        except ValueError as e:
            logger.warning("v2 deletion %s skipped (fail-open): %s", pid, e)
    return applied


def _write_v2_phase_a(sdk: TortoiseSDK, *, qid: str, si: int, sid: str,
                      s_node: str, session: list[dict], session_date: str,
                      point_created_at: str, chunk_turns: int,
                      sdk_retries: dict[str, int] | None = None) -> dict:
    """#1786 (R1): one Phase-A write attempt — session node + turn/chunk raw
    leg (the E7 batch existence probe FIRST, then the writes). Module-level
    (no loop-variable closure — B023-clean) so the live ingest loop can wrap
    the WHOLE attempt (probe + writes) in the write-stage retry loop: a probe
    failure fails THAT attempt and is retried like any write failure (P2-12),
    never a blind re-CREATE. Returns per-attempt deltas so a retried attempt
    cannot double-count the caller's stats."""
    a = {"sessions": 0, "chunks": 0}
    # #7405 P1-1: capture the SDK inner-retry baseline BEFORE this attempt's
    # writes (the orchestration must not read the SDK at all — see the helper).
    _observe_sdk_write_retries(sdk, sdk_retries)
    # ── Session node (mirrors the deterministic leg) ──
    # #4106: the session's RECORDED time is the dataset's session date, and a
    # session the dataset does NOT date records NO time. `_now_iso()` here
    # would assert a capture time this ingestion never had, and the ask-path
    # date annotation (which reads `s.created_at`) would then render the RUN
    # DATE as the session's date for the reader to compute elapsed time from.
    # No `coalesce`: the value is deterministic per (question, session index),
    # so a re-ingest is idempotent — and a store previously written with the
    # old run-clock fallback CONVERGES to "no time" instead of keeping the
    # fabricated date forever. This mirrors the rule the point write already
    # follows (R5: `createdAt` is `session_date or UNDATED_SENTINEL`, never
    # the server default now).
    sdk._get_proj().g.query(
        "MERGE (s:Session {id:$id}) "
        "SET s.created_at=$ts, "
        "    s.turn_count=$tc, s.is_episodic=true, s.lme_question_id=$qid, "
        "    s.lme_session_index=$si, s.lme_source_session_id=$sid",
        params={"id": s_node, "ts": session_date or None, "tc": len(session),
                "qid": qid, "si": si, "sid": sid},
    )
    a["sessions"] = 1
    proj = sdk._get_proj()

    # E7 (#1539 D6): ONE batch existence probe per session (turn ids
    # + raw chunk ids) — the per-turn/per-chunk ``_point_exists``
    # N+1 collapses to O(1) queries per session at 500-Q run scale.
    turn_ids = [f"lme:{qid}:s{si}:t{ti}" for ti in range(len(session))]
    session_chunks = list(_session_chunks(session, chunk_turns))
    chunk_ids = [f"lme:{qid}:s{si}:c{ci}" for ci, _, _ in session_chunks]
    existing = _existing_point_ids(proj, turn_ids + chunk_ids)

    # ── E3 (D8): turn points — the speaker-derivation substrate.
    # Same deterministic ids + speaker property as the v1 leg;
    # has_answer is NOT set (v2 turn/evidence recall measures
    # extracted points). ──
    for ti, turn in enumerate(session):
        role = str(turn.get("role") or "unknown")
        turn_id = f"lme:{qid}:s{si}:t{ti}"
        if turn_id not in existing:
            sdk._create_point(
                "event", _turn_text(role, str(turn.get('content') or '')),
                id=turn_id, session_id=sid, lme_question_id=qid,
                lme_session_index=si, speaker=role,
                is_episodic=True, status="draft",
                createdAt=point_created_at,  # R5: session date (sentinel)
            )
        proj.g.query(
            "MATCH (s:Session {id:$sid}), (t:Point {id:$tid}) "
            "MERGE (s)-[:CONTAINS]->(t)",
            params={"sid": s_node, "tid": turn_id})

    # ── Raw verbatim turn-granular chunks (R1 #1540) + containment
    # marks (M6, mark c). Written BEFORE extraction so verbatim
    # retention + marks survive an extractor failure on this session
    # (fail-closed — the raw evidence leg is never silently lost). ──
    # v2 chunks ARE marked (D5): a chunk is an evidence chunk iff any
    # contained turn is an evidence turn (the union of a session's
    # chunks is the session, so no evidence turn is orphaned).
    for ci, text, turn_idxs in session_chunks:
        chunk_id = f"lme:{qid}:s{si}:c{ci}"
        contains_evidence = any(
            bool(turn.get("has_answer"))
            for ti, turn in enumerate(session) if ti in turn_idxs)
        if chunk_id not in existing:
            sdk._create_point(
                SESSION_TRANSCRIPT_KIND, text, id=chunk_id,
                session_id=sid, lme_question_id=qid,
                lme_session_index=si, lme_chunk_index=ci,
                lme_chunk_turns=len(turn_idxs), is_episodic=True,
                has_answer=contains_evidence, status="draft",
                createdAt=point_created_at,  # R5: session date (sentinel)
            )
            a["chunks"] += 1  # written (post-guard) — stats == graph
        elif contains_evidence:
            # Idempotent OR-in: never overwrite a True with False.
            proj.g.query(
                "MATCH (p:Point {id:$id}) SET p.has_answer = true",
                params={"id": chunk_id})
        proj.g.query(
            "MATCH (s:Session {id:$sid}), (t:Point {id:$tid}) "
            "MERGE (s)-[:CONTAINS]->(t)",
            params={"sid": s_node, "tid": chunk_id},
        )
    _observe_sdk_write_retries(sdk, sdk_retries)
    return a


def _write_v2_phase_c(sdk: TortoiseSDK, *, qid: str, si: int, sid: str,
                      s_node: str, session_date: str | None,
                      all_evidence_turns: list[str], turns: list[dict],
                      payload: dict, out: dict, ev_sessions: set[str],
                      evidence_turns: list[str], gold_answer: str,
                      sdk_retries: dict[str, int] | None = None) -> tuple[dict, int, int]:
    """#1786 (R1): one Phase-C write attempt — the Layer-1 payload write +
    the E7 consolidation records (NOOP folds, DELETE-soft retractions) + the
    extracted-point CONTAINS edges. Module-level (B023-clean) so the live
    ingest loop wraps the whole attempt: a timeout mid-consolidation (noop /
    deletion / supersession write) is absorbed here instead of falling
    straight to the ~25-min R2 re-burn. Returns (written-stats, noops_applied,
    deletions_applied)."""
    # #7405 P1-1: capture the SDK inner-retry baseline BEFORE this attempt's
    # writes (the orchestration must not read the SDK at all — see the helper).
    _observe_sdk_write_retries(sdk, sdk_retries)
    written = _write_payload(sdk, payload, sid=sid, qid=qid, si=si,
                             evidence_turns=all_evidence_turns,
                             turns=turns, ev_sessions=ev_sessions,
                             session_date=session_date,
                             gold_answer=gold_answer,
                             n_turns=len(turns))
    # E7 (D4/D5): apply the result-level consolidation records —
    # NOOP folds (duplicates stamp + CONTAINS link + has_answer
    # OR-in) and DELETE-soft retractions (retract_point tombstone).
    # Both stay OUT of the Layer-1 payload (D8) — they ride the
    # extractor result.
    noops = _apply_noops(sdk, out.get("noops") or [], s_node=s_node,
                         has_evidence=bool(evidence_turns))
    deletions = _apply_deletions(sdk, out.get("deletions") or [])
    # ── Session CONTAINS the extracted points ──
    for p in payload.get("points", []) or []:
        pid = str(p.get("id", "")).strip()
        if not pid:
            continue
        sdk._get_proj().g.query(
            "MATCH (s:Session {id:$sid}), (t:Point {id:$tid}) "
            "MERGE (s)-[:CONTAINS]->(t)",
            params={"sid": s_node, "tid": pid},
        )
    _observe_sdk_write_retries(sdk, sdk_retries)
    return written, noops, deletions


def _bump_retry(counter: dict[str, int], _exc: BaseException) -> None:
    """#1786 (Task 1 Step 5): the ``ingest_retries`` per-question counter —
    module-level (B023-clean) hook passed to ``call_with_predicate``."""
    counter["n"] += 1


def _new_sdk_retry_observer() -> dict[str, int]:
    """#7405 P1-1: accumulator for the SDK's private inner-write-retry
    counter — ``base`` is the counter on the FIRST attempt (``-1`` = unset),
    ``delta`` the count observed at the latest attempt's return."""
    return {"base": -1, "delta": 0}


def _observe_sdk_write_retries(sdk: TortoiseSDK,
                               acc: dict[str, int] | None) -> None:
    """Fold the SDK's inner write-retry count into ``acc`` (#7405 P1-1).

    Called from INSIDE a phase writer — the layer that legitimately touches
    the SDK — and NEVER from ``ingest_haystack_v2``'s orchestration: an
    aborted ingest must not touch the SDK at all (the stall guard in
    ``tests/longmem_eval/test_ingest_stall_guard.py`` explodes on ANY SDK
    attribute access), and a diagnostic read must never be able to abort the
    operation it observes. ``base`` is set on the FIRST attempt and never
    reset, so the monotonic counter still reports the inner retries a FAILED
    attempt consumed before the outer loop retried the phase."""
    if acc is None:
        return
    now = getattr(sdk, "_graph_write_retry_count", 0)
    if acc["base"] < 0:
        acc["base"] = now
    acc["delta"] = now - acc["base"]


def _attach_ingest_usage(worker_model: Any, qid: str) -> None:
    """#1744 (review P2): keep parallel-ingest cost telemetry attached.

    ``run.py`` attaches the run-level usage collector to the SHARED
    ``extractor_model`` only; the parallel workers call their own
    ``model_factory()`` models, whose ``usage_sink`` starts ``None`` — so
    without this the parallel path's token/cost reporting silently reads
    zero. Attach the run-level collector (module singleton) to the worker
    model and RE-BIND the question-key ContextVar: contextvars do NOT cross
    ``ThreadPoolExecutor`` threads (CPython 3.12), so without the re-bind
    the sink rows would land under the keyless overhead sentinel instead of
    this question. Best-effort — metering must never flip an ingest outcome
    — but a failure is logged loudly (never silent)."""
    from . import usage as lme_usage
    lme_usage.set_question_key(qid)
    try:
        lme_usage.get_collector().attach(worker_model, stage="ingest",
                                         provider=None)
    except Exception:
        logger.warning(
            "parallel-ingest usage attach failed for %r — token/cost "
            "telemetry for this worker is lost",
            type(worker_model).__name__, exc_info=True)


def ingest_haystack_v2(sdk: TortoiseSDK, question: dict,
                       model: Any, *, chunk_turns: int = 2,
                       session_workers: int = 1,
                       model_factory: Callable | None = None,
                       # #1786 (R1): write-stage retry config — the SAME
                       # value run.py fingerprints (INGEST_WRITE_RETRIES);
                       # ``write_marker_armed`` is DISARMED during
                       # ``--retry-failed`` resume re-attempts so no
                       # resume-internal whole-question retry (R2) budget
                       # is granted (P1-1).
                       ingest_write_retries: int = INGEST_WRITE_RETRIES,
                       write_marker_armed: bool = True,
                       # #2969: liveness/stall guard. ``heartbeat`` is an
                       # injection SEAM — tests supply a clock-driven one, and
                       # a caller may supply a shared one; None → a fresh
                       # per-question heartbeat is created. No production
                       # caller passes it today (`run_evaluation` has no such
                       # parameter), so the seam is exercised by tests only.
                       # ``stall_timeout_s`` overrides the env/default
                       # no-progress budget (None → resolve from env).
                       heartbeat: Heartbeat | None = None,
                       stall_timeout_s: float | None = None) -> dict:
    """v2 ingest: each haystack session through extract_session_v2 → the
    payload written to the eval graph (Session + turn-granular raw chunks
    retained — the verbatim recall mitigation). Returns stats for
    provenance (mirrors ingest_haystack's shape). ``chunk_turns`` (R1
    #1540) is the turns-per-window granularity of the raw chunks (>= 1).

    ``session_workers`` (pilot #1549 — session-parallelism): when > 1, the
    LLM extraction (the wall-clock dominant phase) runs across the sessions
    of THIS question in parallel (the DeepSeek API sustains ~11 calls/s at
    16 concurrent — measured). Graph writes stay sequential (thread-safe by
    construction): phase A writes the session nodes + turn/chunk raw leg for
    ALL sessions, phase B extracts in parallel (each worker uses its own
    ``model_factory()`` model so the RoutingModel's mutable route/truncation
    state is never shared across threads), phase C writes each payload +
    consolidation records. ``model_factory`` (callable → fresh model) is
    REQUIRED for session_workers > 1 — a ``session_workers > 1`` call with
    ``model_factory=None`` raises ``ValueError`` (fail closed: a shared
    RoutingModel's mutable route/truncation state must never back the
    worker pool). The sequential path uses the SHARED ``model`` exactly as
    the pre-#1744 live behaviour did (a factory, if passed, is ignored).

    #1744: the parallel path is BATCHED (A-all → B-parallel → C-all), so a
    worker's S3 prior-graph search cannot see the payload points of the
    EARLIER sessions of the same question (only their Phase-A raw leg).
    Cross-session NOOP/DELETE/supersession derivation (E7/E2E-11) needs that
    visibility, so the default sequential path stays INTERLEAVED (A→B→C per
    session, byte-identical to the pre-#1744 live behaviour); the batched
    order — and its cross-session consolidation trade-off — is entered only
    when the caller explicitly opts into session parallelism. Because the
    mode changes graph content, ``session_workers`` rides the run fingerprint
    AND the per-question ingest-cache digest (run.py).
    """
    if session_workers > 1 and model_factory is None:
        raise ValueError(
            "ingest_haystack_v2: session_workers > 1 requires a "
            "model_factory (callable → fresh model); without one every "
            "worker would share a single RoutingModel's mutable "
            "route/truncation state (data race). Pass "
            "model_factory=<callable> or use session_workers <= 1.")
    from tortoise.extractor_v2 import _classify_error, extract_session_v2

    qid = question["question_id"]
    sessions: list[list[dict]] = question.get("haystack_sessions") or []
    dates: list[str] = question.get("haystack_dates") or []
    ids: list[str] = question.get("haystack_session_ids") or []
    stats = {"sessions": 0, "turns": 0, "chunks": 0, "points": 0,
             "events": 0, "entities": 0, "operators": 0, "evidence_points": 0,
             "evidence_turns": 0, "minted_kinds": 0, "supersessions": 0,
             "supersessions_written": 0,
             "objects_superseded": 0,   # #2164 — rolled up per session below
             "noops_applied": 0, "deletions_applied": 0,
             "evidence_marks": {"source_session": 0, "verbatim": 0,
                                "raw_chunk": 0, "answer_string": 0}, "errors": [],
             # M4 (#1524, D4): the per-question error census — rolled up from
             # each session's extractor ``error_census`` + the session-level
             # exception class; feeds outcome ``valid``/``error_classes``.
             "error_census": {},
             # #11653: the extractor's HEALTHY-signature classes
             # (``NON_FATAL_EXTRACTOR_CENSUS`` — e.g. ``entity_identity_held``)
             # are rolled up HERE instead. They carry no ``errors`` entry and
             # name a state the pipeline is designed to reach, so they must not
             # reach ``error_census``, where both consumers read them as an
             # extraction failure (the integrity gate's error fold turns green
             # without running a tier; ``run.py`` skips its cache marker).
             "benign_census": {},
             # #1746 (D7): the per-question LLM telemetry + recovery counters
             # rolled from each session's extractor result — feeds the
             # report's warning-only truncation readout (criterion 3: no
             # UNRECORDED truncation with valid=true).
             "llm": {"calls": 0, "retries": 0, "truncated": 0},
             "recovery": {},
             # #2408 Task 2: the per-question S4 merge composition (summed
             # from each session's s4_merge dict — unchanged/correction/
             # gap split for the re-emit-tax census).
             "s4_merge": {},
             # #1786 (R1, Task 1 Step 5): the per-question write-stage retry
             # count (distinct from the R2 whole-question counter — the E2E
             # asserts R2 via ``whole_question_retries``, never this).}
             "ingest_retries": 0,
             # #2873: the extractor's warning channel — the product lane
             # forwards it (sdk.py:4503 → ``meta["warnings"]`` at :4933);
             # this lane used to drop it, so a warning-emitting run was
             # byte-indistinguishable from a clean one. ``count`` is every
             # occurrence; ``distinct`` the unique count; ``sample`` the
             # first ``WARNING_SAMPLE_CAP`` distinct strings (in first-seen
             # order). Always present — a clean run reports zeros, never a
             # missing key.
             "warnings": {"count": 0, "distinct": 0, "sample": []}}
    # M6: the evidence-session id set (haystack sessions containing >=1
    # has_answer turn) + ALL answer-turn contents (question-wide — marks
    # (b)/(c) match against every answer turn, wherever it lives).
    ev_sessions = evidence_sessions(question)
    all_evidence_turns = [
        str(t.get("content") or "")
        for session in sessions for t in session if t.get("has_answer")]
    # #1763: the GOLD ANSWER STRING (mark (d)) — a benchmark truth the eval
    # harness holds via the question dict (the extractor LLM never sees it),
    # so answer-string marks are computed at eval-ingest time, never at
    # extraction.
    gold_answer = str(question.get("answer") or "")
    # #2873: the distinct-warning set backing ``stats["warnings"]["sample"]``
    # (accounts for duplicates across sessions/questions without keeping an
    # unbounded list).
    _warn_seen: set[str] = set()

    # ── #2969: liveness/stall guard ──────────────────────────────────────
    # The heartbeat is the "is this run stalled or just slow?" signal the
    # silent 4h/question grind lacked: a line at each stage BOUNDARY once the
    # emit interval has elapsed, plus a no-progress budget enforced at every
    # boundary. Blowing the
    # budget raises IngestStallTimeout — a TimeoutError with ETIMEDOUT, so
    # the EXISTING machinery grades the failure entry
    # ``ingest:retries_exhausted`` (retryable) and ``--retry-failed``
    # re-attempts it. No new error channel.
    # ``hb.stage(name)`` = "bound the stage that just finished, then mark
    # this one as started" — so a slow stage is measured, not forgiven (see
    # Heartbeat.stage). The first call only starts the clock.
    hb = heartbeat if heartbeat is not None else Heartbeat(
        label=qid, stall_timeout_s=resolve_stall_timeout_s(stall_timeout_s))
    hb.stage("ingest:start")

    # ── Phase A (sequential, fast): session node + turn/chunk raw leg.
    # #1744 — this live copy had lost the parallel extraction the older copy
    # carried. The phases are A (raw leg) → B (LLM extraction) → C (payload
    # writes + consolidation records). Their ORDER depends on the mode:
    #   * session_workers <= 1 (the default): A→B→C INTERLEAVED per session —
    #     exactly the pre-#1744 live behaviour. Session k's extractor S3
    #     prior-graph search must see the payload points sessions < k have
    #     already written: cross-session NOOP / DELETE / supersession
    #     derivation (E7 / E2E-11) depends on it, so batching the phases in
    #     this mode silently drops those records (7 consolidation tests).
    #   * session_workers > 1: A-all → B-parallel → C-all (the pilot #1549
    #     shape). Every session is extracted before any payload write, so
    #     cross-session consolidation is not visible to the workers — the
    #     documented trade-off of the parallel fast path.
    def _phase_a_ctx(si: int, session: list[dict]) -> dict:
        # #2969: bounds the previous stage — notices a SINGLE gap that drifted
        # past the STALL BUDGET before starting new work. (Not the socket bound:
        # that is a separate, usually smaller, per-operation bound.)
        # NOTE: this bounds ONE inter-boundary gap. Total question time is
        # reported but never enforced, so a question whose every stage stays
        # under the budget is not detected by this check.
        hb.stage(f"s{si}:phase-a")
        sid = ids[si] if si < len(ids) else f"{qid}-s{si}"
        session_date = dates[si] if si < len(dates) else ""
        s_node = f"lme:{qid}:s{si}"
        evidence_turns = [str(t.get("content") or "") for t in session
                          if t.get("has_answer")]
        stats["evidence_turns"] += len(evidence_turns)
        # R5 (#1544): points in a dated session carry the session date as
        # their creation time; undated sessions get the explicit sentinel.
        point_created_at = session_date or UNDATED_SENTINEL

        # ── Phase-A writes (session node + turn/chunk raw leg) wrapped in
        # the bounded write-stage retry loop (R1 #1786): a transport
        # transient anywhere in the probe-or-write section re-runs the
        # WHOLE attempt (E7 probe + writes — never a blind re-CREATE; a
        # probe failure fails that attempt and is retried like any write
        # failure). The helper returns the FINAL successful attempt's
        # deltas (a retried partial write is approximate — see below). ──
        _retries_a: dict[str, int] = {"n": 0}
        # #1786 (R1): the write-stage stats reflect the FINAL successful
        # attempt's deltas — on a retried partial write the provenance
        # counters are approximate (attempt-1 items now in the graph but
        # skipped by the re-probe are NOT re-counted). Recall@k is computed
        # from live graph queries, so outcomes are UNAFFECTED.
        # ══ PRODUCT-PARITY NOTE (updated #7405) ═════════════════════════
        # The write-stage retry machinery is no longer eval-only: the product
        # SDK's direct graph-write path retries via `_graph_write_with_retry`
        # (#7405). This outer loop therefore remains the retry layer for the
        # PHASE (E7 probe + the UNWRAPPED direct writes + a whole-question
        # re-attempt), while the SDK owns the write refusals it wraps. The two
        # layers are disjoint ONLY for the replaced-graph / write-lock family
        # (`retryable_transient` deliberately no longer matches either, so only
        # the SDK's inner loop retries them). MISCONF is deliberately in BOTH
        # predicates — it predates #7405 and the eval's UNWRAPPED direct writes
        # rely on the outer loop — so a MISCONF can nest, bounded by the SDK
        # exhausting before the outer retries.
        # ═════════════════════════════════════════════════════════════════
        # ══════════════════════════════════════════════════════════════
        # #7405 P1-1: the SDK now retries its OWN direct graph writes
        # internally (replaced-graph / write-lock / MISCONF), one layer
        # BELOW this loop — so a transient absorbed there would leave
        # `ingest_retries` (a Layer-1 outcome field) reading 0. The phase
        # writer observes the SDK's private, monotonic inner-retry counter
        # (``_sdk_a``) and the delta is folded in below: the metric must see
        # a write retry wherever it happened. The observation lives in the
        # WRITER, never here — an aborted ingest must not touch the SDK at
        # all (the stall guard explodes on ANY SDK attribute access), and a
        # diagnostic read must never be able to abort the ingest it observes.
        # The delta is exact because Phase A writes are sequential (the
        # session-parallel pool below runs Phase B extraction only) and the
        # writer's baseline survives a failed attempt that the outer loop
        # retries.
        # ══════════════════════════════════════════════════════════════
        _sdk_a = _new_sdk_retry_observer()
        _phase_a = call_with_predicate(
            partial(_write_v2_phase_a, sdk, qid=qid, si=si, sid=sid,
                    s_node=s_node, session=session,
                    session_date=session_date,
                    point_created_at=point_created_at,
                    chunk_turns=chunk_turns, sdk_retries=_sdk_a),
            predicate=retryable_transient,
            retries=ingest_write_retries,
            what=f"session raw-leg write for {qid} s{si}",
            marker_armed=write_marker_armed,
            on_retry=partial(_bump_retry, _retries_a))
        # The fold stays on the SUCCESS path (never a `finally`): `stats`
        # (function-local) does not escape when a phase raises, so folding on
        # the error path observes nothing — and touching the SDK there would
        # abort the very ingest the stall guard exists to abort cleanly.
        stats["ingest_retries"] += _retries_a["n"] + _sdk_a["delta"]
        stats["sessions"] += _phase_a["sessions"]
        stats["chunks"] += _phase_a["chunks"]
        hb.stage(f"s{si}:extract")

        return {
            "si": si, "sid": sid, "session_date": session_date,
            "s_node": s_node, "session": session,
            "evidence_turns": evidence_turns,
            "point_created_at": point_created_at,
            "turns": [{"role": str(t.get("role") or "unknown"),
                       "content": str(t.get("content") or "")}
                      for t in session],
        }

    # ── Phase B (parallel): the LLM extraction — the wall-clock dominant
    # phase (pilot #1549 measured ~15-90s/session vs ~1s of graph writes).
    # Each worker uses its OWN model (``model_factory``) so the
    # RoutingModel's mutable route/last_finish_reason state is never shared
    # across threads. The sdk is shared for S3 reads — Phase A has already
    # written the full raw graph (cross-session linking, E7). ──
    def _extract_ctx(ctx: dict) -> dict:
        # #1744 (review P2): the SEQUENTIAL branch must stay byte-identical
        # to the pre-#1744 live behaviour — it uses the SHARED, fingerprinted
        # run-level model. The factory exists purely to give each PARALLEL
        # worker its own RoutingModel; consulting it when session_workers<=1
        # (e.g. run.py's --per-session-census lane passes session_workers=1
        # alongside a factory built for the OUTER value) would silently swap
        # the extracting model away from the fingerprinted one. Only the
        # parallel branch builds + attaches a worker model.
        if session_workers > 1 and model_factory is not None:
            worker_model = model_factory()
            _attach_ingest_usage(worker_model, qid)
        else:
            worker_model = model
        # #8486 F1: the extractor is the v2 run's largest paid lane — the
        # ceiling is checked BEFORE each session's extraction call. Deliberately
        # OUTSIDE the try below: that handler converts a non-transient failure
        # into a per-question `{"exc": ex}` result, and a hard stop must abort
        # the RUN, not invalidate one question and keep spending.
        spend_guard.check(f"ingest session s{ctx['si']} (qid {qid})")
        try:
            return {"si": ctx["si"],
                    "out": extract_session_v2(
                        worker_model, ctx["turns"], sdk=sdk,
                        session_id=ctx["s_node"],
                        session_date=ctx["session_date"] or None)}
        except Exception as ex:  # noqa: BLE001, RUF100
            # #1786 (P2-2): a provider transient must RE-RAISE out of the
            # worker so it reaches the run.py handler (retryable=True /
            # attempts=1 → --retry-failed eligible; the counter was 0 before
            # #8486 changed it to count the initial attempt) — ``_ex.map``
            # re-raises
            # the first future's exception during iteration. Deterministic
            # extractor bugs ride the result and Phase C does the EXACT
            # sequential bookkeeping (error list + census + llm call).
            if retryable_transient(ex):
                raise
            return {"si": ctx["si"], "exc": ex}

    # ── Phase C (sequential): payload writes + consolidation records + the
    # extracted-point CONTAINS edges. All graph writes stay sequential. ──
    def _write_ctx(ctx: dict, res: dict) -> None:
        si, s_node, session = ctx["si"], ctx["s_node"], ctx["session"]
        sid, session_date = ctx["sid"], ctx["session_date"]
        evidence_turns = ctx["evidence_turns"]
        turns = ctx["turns"]
        if "exc" in res:
            ex = res["exc"]
            # #1786 (P2-2): as in Phase B — deterministic extractor bugs
            # (retryable=False) stay swallowed → valid=False, rate-limited
            # (the #1776 posture); a transient never reaches here.
            stats["errors"].append(f"s{si}: {type(ex).__name__}: {ex}")  # kill the run
            # M4 (D4): the session-level exception is CLASSIFIED into the same
            # granular census vocabulary (S1/S2/S4 failures already ride in
            # out["error_census"]).
            _class = _classify_error(ex)
            stats["error_census"][_class] = stats["error_census"].get(_class, 0) + 1
            # #1746 (D7): the session-level exception path contributes one
            # call / zero truncations to the llm roll-up.
            stats["llm"]["calls"] += 1
            hb.stage(f"s{si}:next")
            return
        out = res["out"]
        payload = out.get("payload") or {}
        hb.stage(f"s{si}:phase-c")
        stats["turns"] += len(session)
        stats["minted_kinds"] += len(out.get("minted_kinds", []) or [])
        stats["supersessions"] += len(out.get("supersessions", []) or [])
        stats["errors"].extend(out.get("errors", []) or [])
        # #2873: fold the extractor's warning channel into the per-question
        # stats — the eval lane used to contain ZERO occurrences of the
        # string ``warnings``, so extraction-stage problems the extractor
        # REPORTED were invisible to the benchmark report. Count every
        # occurrence; dedupe for the bounded first-N sample. The producer
        # contract is ``list[str]``; a malformed non-list value is treated
        # as empty rather than iterated char/key-wise (which would inflate
        # the counts) — fail closed.
        _warn_acc = stats["warnings"]
        _raw_warnings = out.get("warnings")
        if not isinstance(_raw_warnings, list):
            _raw_warnings = []
        for _w in _raw_warnings:
            _ws = str(_w)
            _warn_acc["count"] += 1
            if _ws not in _warn_seen:
                _warn_seen.add(_ws)
                _warn_acc["distinct"] += 1
                if len(_warn_acc["sample"]) < WARNING_SAMPLE_CAP:
                    _warn_acc["sample"].append(_ws)
        for _class, count in (out.get("error_census") or {}).items():
            # #11653: a held identity is the FIX working, not a failure — it
            # goes to its own bucket (see ``NON_FATAL_EXTRACTOR_CENSUS``).
            _bucket = ("benign_census" if _class in NON_FATAL_EXTRACTOR_CENSUS
                       else "error_census")
            stats[_bucket][_class] = stats[_bucket].get(_class, 0) + count
        # #1746 (D7): thread the extractor's llm telemetry + recovery counters
        # through the ingest stats — the report's warning-only truncation
        # readout + recovery observability.
        _llm = (out.get("stats") or {}).get("llm") or {}
        for _k in ("calls", "retries", "truncated"):
            stats["llm"][_k] += _llm.get(_k, 0)
        # #2134 Task 0 (P1-41/P2-32 + R3-6): the truncation-token keys are
        # MAX-PRESERVING, not sums — the per-session recovery values are
        # already a DOUBLE roll-up (the extractor sums stages per session,
        # so a per-question `+=` here would be ~N× any single list and the
        # "measured max list" read would be unsatisfiable). The per-question
        # outcome therefore carries the per-session MAX (the measured lower
        # bound Task 1 reads) under a `_max` suffix; the unconditional `+=`
        # stays for ALL other recovery keys (whose ladder counters must be
        # sums). Combined keys (truncation_*_tokens) AND per-seam keys
        # (truncation_*_tokens_{s1,s2,s4}) are both max-preserved.
        for _k, _v in ((out.get("stats") or {}).get("recovery") or {}).items():
            # #2134 Task 5: the ESCALATION delta keys (escalation_*_tokens /
            # escalation_base_*_tokens) are ALSO max-preserving — they are
            # the marginal-cost numerator of ONE escalated call, so a sum
            # across sessions would be meaningless (the report reads the
            # per-session MAX under `_max`).
            if (_k.startswith("truncation_prompt_tokens")
                    or _k.startswith("truncation_completion_tokens")
                    or _k.startswith("escalation_prompt_tokens")
                    or _k.startswith("escalation_output_tokens")
                    or _k.startswith("escalation_base_prompt_tokens")
                    or _k.startswith("escalation_base_output_tokens")):
                _maxk = _k + "_max"
                stats["recovery"][_maxk] = max(
                    stats["recovery"].get(_maxk, 0), _v)
            else:
                stats["recovery"][_k] = stats["recovery"].get(_k, 0) + _v

        # #2408 Task 2: surface the S4 merge composition dict (s4_merge —
        # currently DROPPED at this boundary) as a scalar-sum copy. Each
        # field is a count over DISTINCT per-session items, so `+=` is
        # correct even on many-session haystack questions (divergence from
        # #1789 Task-1 Step 3's last-session-wins recorded on #1789). The
        # new s2_out_tokens/s4_out_tokens recovery keys hit the `else` SUM
        # branch above (they don't prefix-match the max-preserve set).
        _sm = (out.get("stats") or {}).get("s4_merge") or {}
        if _sm:
            _sm_acc = stats.setdefault("s4_merge", {})
            for _smk, _smv in _sm.items():
                if isinstance(_smv, int):
                    _sm_acc[_smk] = _sm_acc.get(_smk, 0) + _smv

        # the ACTUAL writes (the _write_payload stats are authoritative —
        # they skip duplicates, so payload-len double-counts) + the E7
        # consolidation records (NOOP folds, DELETE-soft retractions) +
        # the extracted-point CONTAINS edges — all wrapped in the SAME
        # bounded write-stage retry loop (R1 #1786): a timeout
        # mid-consolidation (noop/deletion/supersession write) is absorbed
        # here instead of falling straight to the ~25-min R2 re-burn.
        _retries_c: dict[str, int] = {"n": 0}
        # #7405 P1-1: same fold-in as Phase A — the SDK's inner write retry is
        # invisible to this outer loop when it absorbs the transient, so the
        # phase writer observes the counter (``_sdk_c``) and its delta is
        # folded below. The read lives in the writer, not here: an aborted
        # ingest must not touch the SDK (the stall guard enforces it) and
        # `stats` does not escape on the error path anyway.
        _sdk_c = _new_sdk_retry_observer()
        # #1786 (R1): same FINAL-attempt delta semantics as phase A — the
        # counters reflect the last successful attempt (a retried partial
        # write is approximate; recall@k is live-graph-derived, unaffected).
        _written, _noops, _deletions = call_with_predicate(
            partial(_write_v2_phase_c, sdk, qid=qid, si=si, sid=sid,
                    s_node=s_node, session_date=session_date or None,
                    all_evidence_turns=all_evidence_turns, turns=turns,
                    payload=payload, out=out, ev_sessions=ev_sessions,
                    evidence_turns=evidence_turns,
                    gold_answer=gold_answer, sdk_retries=_sdk_c),
            predicate=retryable_transient,
            retries=ingest_write_retries,
            what=f"payload write for {qid} s{si}",
            marker_armed=write_marker_armed,
            on_retry=partial(_bump_retry, _retries_c))
        stats["ingest_retries"] += _retries_c["n"] + _sdk_c["delta"]
        for k in ("points", "events", "entities", "operators",
                  "evidence_points"):
            stats[k] += _written.get(k, 0)
        stats["supersessions_written"] += _written.get("supersessions_written", 0)
        stats["objects_superseded"] += _written.get("objects_superseded", 0)
        for mk in ("source_session", "verbatim", "raw_chunk",
                   "answer_string"):
            stats["evidence_marks"][mk] = (
                stats["evidence_marks"].get(mk, 0)
                + _written.get("evidence_marks", {}).get(mk, 0))
        stats["noops_applied"] += _noops
        stats["deletions_applied"] += _deletions

    # ── Driver: batched-parallel extraction (opt-in) vs the interleaved
    # sequential path (default — see the Phase A note for why the order
    # matters). ``_ex.map`` re-raises the first worker exception during
    # iteration, so a retryable transient reaches run.py (#1786 P2-2); the
    # ``with`` exit waits for in-flight workers first. ──
    if session_workers > 1 and len(sessions) > 1:
        import concurrent.futures
        ctxs = [_phase_a_ctx(si, s) for si, s in enumerate(sessions)]
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=session_workers) as _ex:
            results = list(_ex.map(_extract_ctx, ctxs))
        for ctx, res in zip(ctxs, results):  # noqa: B905
            _write_ctx(ctx, res)
    else:
        for si, session in enumerate(sessions):
            _ctx = _phase_a_ctx(si, session)
            _write_ctx(_ctx, _extract_ctx(_ctx))

    hb.stage("ingest:done")
    return stats
