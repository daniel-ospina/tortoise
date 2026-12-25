"""Conversation mining pipeline — transcript → Events + Points (+ Objects).

GAP-15 / #7003: Wire extractor.py Tier1/Tier2 → transcript → EventRecorded events.
Gate: ≥3 events/session (meeting + decision + friction/milestone).

Phase-2 (#782 / epic #264 plan W-1): an EntityStage pass reifies extracted
entities as Object nodes (deterministic obj_sha256 canonical id via
ObjectRegistered), wires aboutObject Point+Event side, aboutEvent provenance
anchors, and the extractedFrom → Source → references → Event chain. No
Subject stubs (legacy auto-detect bypassed). Dedup is a later stage — the
dedup_hits reflects the two-tier W-2 content dedup (#784).

Architecture (from plan WF4):
  Conversation transcript → extractor (Points + Operators) →
  Event derivation (meeting, decision, friction) → JSONL append → projection.apply()
  → EntityStage (Objects + aboutObject/aboutEvent wiring)
"""
from __future__ import annotations  # noqa: I001

import json
import logging
import re
import threading
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone

from typing import Any

# #13447/#13456: `derived_embedding` is the one derive-and-encode seam this door
# shares with `api` — main's addition, kept. ⛔ `record_writer` is NOT imported
# here: this door reaches the record only through `live_write.write` (the
# chokepoint), so the direct seam name would be unused and would re-open the
# write path `test_7951_write_doors.py` classifies.
from . import derived_embedding
from .api import EventAPI
from .extractor import (
    MockExtractor,
    LLMExtractor,
    extract_conversation_entities,
    _canonical_name,
)
from .ids import ulid, now_iso, content_hash  # noqa: F401
from .entity_resolver import normalize_entity_name as _matching_key


# #12047 review F6: `canonical_name` is the ONE addressable matching key for an
# entity (``entity_identity._NAME_PROPERTIES``), and it must hold ONE fold. This
# module used to write ``extractor._canonical_name`` — which KEEPS a leading
# article and STRIPS punctuation rather than spacing it ("theowner"/"daniel-ospina/
# agent-infra") — into the same slot the resolver queries, so a mining-written
# Object and an SDK-written one could never be recognised as the same entity.
# ``_object_id`` deliberately keeps the old derivation: mining's ids must not
# churn, and identity is the opaque id anyway (#3590).


logger = logging.getLogger(__name__)
_MINED_EVENT_LOCK = threading.Lock()


def _event_recorded_ids(log) -> set[str]:
    """Collect EventRecorded event IDs from an event log (nested or flat)."""
    ids: set[str] = set()
    if log is None or not hasattr(log, "read_all"):
        return ids
    for rec in log.read_all():
        if rec.get("type") == "EventRecorded":
            ev_obj = rec.get("event") if isinstance(rec.get("event"), dict) else {}
            for key in ("eventId", "id"):
                val = ev_obj.get(key) or rec.get(key)
                if isinstance(val, str) and val:
                    ids.add(val)
    return ids


# ── Phase-4 EP-safe batch commit (#785, epic 2026-08-09-insight-mining-p2p4) ──
# W-3 state machine: a batch is ACTIVE while being written, QUARANTINED when
# W-3 verification fails (EP drift / batch failure), COMMITTED when W-3 passes
# (drafts enter the review queue; quarantine recovery = re-run pass → committed).
# Quarantine is BATCH-level (plan §3 state machine) — NOT a Point status:
# a quarantined batch's Points stay `draft` until re-review. State lives in a
# `:Batch` marker node (operational metadata, like :GraphEvent — not ONTOLOGY
# content; no new Point statuses, POINT_STATUS_VALUES unchanged).
#
# NOTE (review #944): :Batch state is NOT JSONL-rebuilt — rebuild_all wipes
# marker nodes (they are not :Point nodes and no batch-state events exist),
# so after a rebuild quarantined batches become unregistered and their Points
# are promotable again. Tracked with the W-3 pipeline wiring follow-up; until
# then, quarantine is an in-session safety lock, not a durable one.
BATCH_STATUS_ACTIVE = "active"
BATCH_STATUS_QUARANTINED = "quarantined"
BATCH_STATUS_COMMITTED = "committed"
BATCH_STATUS_VALUES = frozenset({
    BATCH_STATUS_ACTIVE, BATCH_STATUS_QUARANTINED, BATCH_STATUS_COMMITTED,
})


# Grounding drift ceiling (W-3 / Gate B): snapshot mean grounding of live
# non-operator Points pre/post batch must not move more than 2% mean absolute.
def _default_grounding_fn():
    """Resolve the Gate B `mean_grounding()` helper (plan §7 DE2E-4).

    TODO(#779): mean_grounding() lands with the Gate B tooling issue. Until
    then the grounding gate is RECORDED as unavailable/skipped (never crashes
    the commit), while the structural W-3 checks (draft-only + no auto-wire)
    stay hard gates. The interface is pinned: ``mean_grounding() -> float``
    (mean over `confidence` of live non-operator Points, full live Point set).
    """
    try:
        from tortoise.analyze import mean_grounding  # type: ignore[attr-defined]
        return mean_grounding
    except Exception:  # noqa: BLE001, RUF100
        return None


def _batch_node(proj, batch_id: str) -> dict | None:
    """Raw :Batch node properties, or None when the batch has no state node."""
    rows = proj.g.query(
        "MATCH (b:Batch {id:$id}) RETURN properties(b)",
        params={"id": batch_id},
    ).result_set
    return rows[0][0] if rows else None


def batch_status(proj, batch_id: str) -> dict | None:
    """Read a batch's lifecycle state: {batch_id, status, reason, ...} | None.

    None = no :Batch node (batch not registered — nothing quarantined). Used by
    promote_point (sdk.py) for the quarantine lock.
    """
    node = _batch_node(proj, batch_id)
    if node is None:
        return None
    return {
        "batch_id": batch_id,
        "status": node.get("status", BATCH_STATUS_ACTIVE),
        "reason": node.get("reason"),
        "quarantinedAt": node.get("quarantinedAt"),
        "committedAt": node.get("committedAt"),
        "pointCount": node.get("pointCount"),
    }


def _upsert_batch(proj, batch_id: str, *, status: str,
                  reason: str | None = None,
                  point_count: int | None = None) -> dict:
    """Create-or-update the :Batch state node (idempotent)."""
    if not batch_id or not isinstance(batch_id, str):
        raise ValueError(f"batch_id must be a non-empty string, got {batch_id!r}")
    if status not in BATCH_STATUS_VALUES:
        raise ValueError(
            f"Invalid batch status {status!r}. Must be one of: "
            f", ".join(sorted(BATCH_STATUS_VALUES)))
    now = _now()
    sets = ["b.status=$status", "b.updatedAt=$now"]
    params = {"id": batch_id, "status": status, "now": now}
    if reason is not None:
        sets.append("b.reason=$reason")
        params["reason"] = reason
    if status == BATCH_STATUS_QUARANTINED:
        # preserve the original quarantine timestamp on re-quarantine
        sets.append("b.quarantinedAt=coalesce(b.quarantinedAt, $now)")
    if status == BATCH_STATUS_COMMITTED:
        sets.append("b.committedAt=$now")  # review #944: declared field was never written
        if reason is None:
            sets.append("b.reason=null")  # cleared on recovery
            # quarantinedAt is EPISODE state — clear it when the batch
            # recovers so a later re-quarantine records the NEW episode
            # (#944 review).
            sets.append("b.quarantinedAt=null")
    if point_count is not None:
        sets.append("b.pointCount=$pointCount")
        params["pointCount"] = point_count
    proj.g.query(
        "MERGE (b:Batch {id:$id}) SET " + ", ".join(sets),
        params=params,
    )
    return batch_status(proj, batch_id)


def quarantine_batch(proj, batch_id: str, *, reason: str) -> dict:
    """Mark a batch quarantined — blocks promote_point on its Points (W-3).

    Test/ops primitive (plan §6.1): quarantine is the drift-fail path of
    EpSafeCommit; callers that force it directly (tests, ops) must pass the
    documented W-3 failure reason. Idempotent — re-quarantine updates the
    reason and keeps the original quarantine timestamp.
    """
    if not reason or not isinstance(reason, str):
        raise ValueError("quarantine_batch requires a non-empty reason")
    _upsert_batch(proj, batch_id, status=BATCH_STATUS_QUARANTINED, reason=reason)
    return {
        "batch_id": batch_id,
        "blocked": True,
        "reason": reason,
        "status": BATCH_STATUS_QUARANTINED,
    }


def list_quarantined(proj) -> list[dict]:
    """List all quarantined batches: [{batch_id, reason, quarantinedAt, ...}] (newest first)."""
    rows = proj.g.query(
        "MATCH (b:Batch {status:$st}) RETURN properties(b) "
        "ORDER BY b.updatedAt DESC",
        params={"st": BATCH_STATUS_QUARANTINED},
    ).result_set
    out = []
    for (props,) in rows:
        bid = props.get("id")
        if bid is None:
            continue
        out.append({
            "batch_id": bid,
            "status": BATCH_STATUS_QUARANTINED,
            "reason": props.get("reason"),
            "quarantinedAt": props.get("quarantinedAt"),
            "pointCount": props.get("pointCount"),
        })
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


# Cue-word patterns for eventKind derivation
_DECISION_WORDS = (
    "decided", "decide", "decision", "choose", "chosen", "chose",
    "adopt", "adopted", "resolve", "resolved", "agree", "agreed",
    "commit", "committed", "confirm", "finalize", "settle",
)
_FRICTION_WORDS = (
    "disagree", "disagrees", "contradict", "contradiction",
    "conflict", "dispute", "object", "objection", "push back",
    "not agree", "wrong", "incorrect", "doesn't work",
)
_MILESTONE_WORDS = (
    "discover", "discovered", "finding", "breakthrough",
    "realize", "realized", "insight", "key learning",
    "important", "significant", "critical finding",
)


class _GuardedExtraction:
    """Keep each proposal's scope through EventAPI emission and partial folds."""

    def __init__(self, api: EventAPI, applied: dict[str, int], *, hook_active: bool = True):
        self._api = api
        self._applied = applied
        self._hook_active = hook_active
        self._committed: dict[str, tuple[str, str | None]] = {}
        self._committed_seqs: set[int] = set()
        self._unsequenced_events: dict[str, int] = {}
        self._committed_indices: set[int] = set()
        self._declined_indices: set[int] = set()
        self._scratch = not getattr(api.log, "durable", True) and api.projection is not None
        self._journal_start = len(api.log.read_all()) if self._scratch else 0

    def __getattr__(self, name):
        return getattr(self._api, name)

    def add_point(self, content, provenance, **fields):
        from . import ep_visibility as ep

        provenance = dict(provenance)
        parts = [str(content)] if content else []
        for quote in (fields.get("quote"), provenance.get("quote")):
            if isinstance(quote, str) and quote.strip() and quote not in parts:
                parts.append(quote)
        text = "\n".join(parts)
        scope = ep.check_ep_write(text) if self._hook_active else None
        # EventAPI applies fields to its PointAdded record before emitting it.
        # Reserve the id here so a failure after append/upsert cannot orphan it.
        explicit_id = "id" in fields
        pid = fields.setdefault("id", ulid())
        before = self.point_state(pid) if self._scratch and explicit_id else {}
        before_folds = self._applied.get(pid, 0)
        # In scratch mode (in-memory log), bound each call's journal slice so
        # declined/failed retries are tracked per attempt. In durable mode,
        # observe live_write's exact journal append for this call so neither
        # happy-path nor recovery reads the full JSONL, and interleaved writers
        # sharing the same EventLog cannot be attributed to this proposal.
        call_start = len(self._api.log.read_all()) if self._scratch else 0
        appended_this_call = False
        appended_records: list[tuple[int | None, dict]] = []
        append_token = None
        if not self._scratch:
            from . import live_write as _live_write

            def _observe_append(seq: int | None, ev) -> None:
                nonlocal appended_this_call
                if isinstance(ev, dict) and ev.get("type") == "PointAdded":
                    pt = ev.get("point") if isinstance(ev.get("point"), dict) else {}
                    if (pt.get("id") or ev.get("id")) == pid:
                        appended_this_call = True
                        appended_records.append((seq, ev))

            append_token = _live_write._JOURNAL_APPEND_OBSERVER.set(_observe_append)

        # Keep the attempt local. A failed or declined retry must not replace
        # the scope of an earlier commit, even when both writes use the same id.
        committed = False
        try:
            result = self._api.add_point(content, provenance, **fields)
            committed = not self._scratch or self._applied.get(pid, 0) > before_folds
            return result
        except Exception:
            if self._scratch:
                if self._applied.get(pid, 0) > before_folds:
                    committed = True
                else:
                    # Fallback for custom projections that do not call
                    # FalkorProjection._upsert: check whether the node changed.
                    after = self.point_state(pid)
                    if after and after.get("content") == content and before is not None and after != before:
                        self._applied[pid] = before_folds + 1
                        committed = True
            else:
                committed = appended_this_call
            raise
        finally:
            if append_token is not None:
                from . import live_write as _live_write

                _live_write._JOURNAL_APPEND_OBSERVER.reset(append_token)
            if self._scratch:
                call_indices = [
                    idx
                    for idx, ev in enumerate(self._api.log.read_all()[call_start:], start=call_start)
                    if ev.get("type") == "PointAdded" and ev.get("point", {}).get("id") == pid
                ]
                if committed:
                    self._committed[pid] = (text, scope)
                    self._committed_indices.update(call_indices)
                else:
                    self._declined_indices.update(call_indices)
            elif committed:
                self._committed[pid] = (text, scope)
                for seq, ev in appended_records:
                    if isinstance(seq, int):
                        self._committed_seqs.add(seq)
                    else:
                        key = self._event_fingerprint(ev)
                        self._unsequenced_events[key] = self._unsequenced_events.get(key, 0) + 1

    @staticmethod
    def _event_fingerprint(ev: dict) -> str:
        return json.dumps([ev.get("type"), ev.get("ts"), ev.get("point")], sort_keys=True, default=str)

    def unsequenced_snapshot(self) -> dict[str, int]:
        return dict(self._unsequenced_events)

    def point_state(self, pid: str) -> dict | None:
        """Detached node snapshot, {} for absent, None for an unreadable state."""
        proj = self._api.projection
        if proj is None:
            return None
        try:
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) RETURN properties(p) LIMIT 1", params={"id": pid},
            ).result_set
            return deepcopy(rows[0][0]) if rows else {}
        except Exception:
            logger.exception("Cannot read point state for extraction recovery")
            return None

    def survives(self, pid: str) -> bool:
        return bool(self.point_state(pid))

    def owns_point(
        self,
        index: int,
        ev: dict,
        *,
        remaining_unsequenced: dict[str, int] | None = None,
    ) -> bool:
        pt = ev.get("point") if isinstance(ev.get("point"), dict) else {}
        pid = pt.get("id") or ev.get("id")
        if not isinstance(pid, str) or pid not in self._committed:
            return False
        if self._scratch:
            return index >= self._journal_start and index in self._committed_indices
        if (index + 1) in self._committed_seqs:
            return True
        if remaining_unsequenced:
            key = self._event_fingerprint(ev)
            count = remaining_unsequenced.get(key, 0)
            if count > 0:
                remaining_unsequenced[key] = count - 1
                return True
        return False

    def declined_point(self, index: int) -> bool:
        return index in self._declined_indices

    def committed_point(self, index: int) -> bool:
        return index in self._committed_indices

    def report(self, pid: str) -> bool:
        from . import ep_visibility as ep

        proposal = self._committed.pop(pid, None)
        if proposal is None or not self._hook_active:
            return False
        text, scope = proposal
        ep.notify_ep_write("item_written", item_id=pid, content=text, target_scope_id=scope)
        return True

    def report_survivors(self):
        if not self._hook_active:
            return
        # A later wiring failure can strand other applied ids, but a completed
        # duplicate fold may already have deleted one of them.
        for pid in self._applied:
            if pid in self._committed and self.survives(pid):
                self.report(pid)


class ConversationMiner:
    """Mine conversation transcripts → Points + Operators + EventRecorded events.

    Produces ≥3 EventRecorded events per session:
      1. One "meeting" event (the session itself)
      2. "decision" events when decision language is detected
      3. "friction" events for contradictions (NAND operators) and conflict language
      4. "milestone" events for significant findings (falls back if <3 total)
    """

    def __init__(self, model: Any = None):
        # model: anything with .complete() — MockModel, OpenAICompatModel, etc.
        self.model = model

    def mine(
        self,
        transcript: str,
        source_id: str,
        api: EventAPI,
        *,
        participants: list[str] | None = None,
        session_started_at: str | None = None,
        extract_entities: bool = True,
        entity_stage=None,
        batch_id: str | None = None,
        content_dedup: bool = True,
        dedup_threshold: float = 0.84,
        session_date: str | None = None,
        sdk=None,
        on_point_written: Callable[[str], None] | None = None,
        _on_transcript_item: Callable[[str], None] | None = None,
    ) -> dict:
        """Run extraction pipeline on a conversation transcript.

        Returns (plan §6.1, back-compatible): the Phase-1 keys
        {events, points, operators, event_ids} plus the Phase-2 extension
        {entities, objects, dedup_hits, drafts}:
          - entities: number of extracted entity mentions
          - objects:  number of Object nodes reified/wired for those entities
          - dedup_hits: number of duplicate decision Points flagged by the
            two-tier content dedup (W-2, #784); dedup_wired/dedup_deferred
            break down draft-prior (wired) vs live-prior (deferred) hits
          - drafts:  number of extraction Points created with status 'draft'

        Phase-4 (W-3, #990): every extraction Point is stamped with a
        ``batch_id`` (auto-generated per call when not given, plan §4.4) and
        the batch runs the EpSafeCommit W-3 gate (draft-only, no auto-wire,
        grounding drift ≤2% via mean_grounding — #779). Additive result keys:
          - batch_id: the batch this call produced
          - batch_status: "committed" (W-3 pass — drafts enter the review
            queue), "quarantined" (W-3 fail — promote_point is blocked on
            the batch's Points until a re-run passes, J-5), or "not_gated"
            (standalone log mode — no projection, gate skipped)
          - batch_reason: the W-3 failure reason when quarantined, or the
            skip explanation when not_gated

        #2354 (E-review of epic #2349): the post-gate verdict sweep's report —
        {examined, queued, auto_accepted, skipped_reviewed, batch_quarantined,
        threshold, auto_accept, decisions}. Every undecided correction
        conflict is stamped `reviewDecision='queued'`; auto-accept (keep) fires
        only when TORTOISE_VERDICT_AUTO_ACCEPT is on AND the EP belief clears
        TORTOISE_VERDICT_THRESHOLD. None when no SDK/projection.

        ``entity_stage`` injects a deterministic mock (EntityStageMock, plan
        §7 preamble) for tests; None → LLM stage (or rule fallback when no
        model is configured).
        """
        started_at = session_started_at or _now()
        batch_id = batch_id or ulid()

        # 1. Run extractor: Points + IMPL/NAND operators
        from tortoise import ep_visibility as _ep

        hook_active = _ep.get_ep_write_hook() is not None
        log = getattr(api, "log", None)
        log_durable = log is not None and bool(getattr(log, "durable", True))
        proj = getattr(api, "projection", None)
        applied_point_ids: dict[str, int] = {}
        applied_event_ids: set[str] = set()
        track_writes = on_point_written is not None or hook_active or _on_transcript_item is not None
        guarded = _GuardedExtraction(api, applied_point_ids, hook_active=hook_active) if track_writes else None
        _obs_token = None
        if track_writes:
            # A durable log can contain earlier extractions of this source.
            # Scope the read-back to the points this call actually writes.
            api.current_run = ulid()
            if not log_durable and proj is not None:
                from tortoise import live_write as _live_write

                def _observe_scratch_fold(ev: dict) -> None:
                    if isinstance(ev, dict):
                        et = ev.get("type")
                        if et == "PointAdded":
                            pt = ev.get("point") if isinstance(ev.get("point"), dict) else {}
                            pid = pt.get("id") or ev.get("id")
                            if isinstance(pid, str) and pid:
                                applied_point_ids[pid] = applied_point_ids.get(pid, 0) + 1
                        elif et == "EventRecorded":
                            ev_obj = ev.get("event") if isinstance(ev.get("event"), dict) else {}
                            eid = ev_obj.get("eventId") or ev_obj.get("id") or ev.get("eventId") or ev.get("id")
                            if isinstance(eid, str) and eid:
                                applied_event_ids.add(eid)

                _obs_token = _live_write._CACHE_FOLD_OBSERVER.set(_observe_scratch_fold)
        try:
            extractor = self._make_extractor()
            try:
                extractor.run(transcript, source_id, guarded or api)
            finally:
                if guarded is not None:
                    # Read once, before reporting consumes the proposal scopes.
                    # A durable append counts even if the subsequent fold raised.
                    points, operators = self._collect_recent(api, source_id, guarded)
                    if log_durable or proj is None:
                        for point in points:
                            pid = point.get("id")
                            if isinstance(pid, str) and pid:
                                applied_point_ids[pid] = applied_point_ids.get(pid, 0) + 1
                    for pid in applied_point_ids:
                        reported = guarded.report(pid)
                        if not reported and _on_transcript_item is not None:
                            _on_transcript_item(pid)
                    if on_point_written is not None:
                        for pid in applied_point_ids:
                            on_point_written(pid)

            # 2. Collect what was just produced by reading back from the log
            if guarded is None:
                points, operators = self._collect_recent(api, source_id)

            # 3. Derive session-level EventRecorded events
            events = self._derive_events(
                transcript, source_id, points, operators,
                participants=participants,
                started_at=started_at,
            )

            # 4. Emit events via API log + projection. Serialize the existence
            # check + emit so concurrent miners never both report the same event
            # as newly created, and recognize both nested (`event.eventId`/`id`)
            # and flat canonical `EventRecorded` log entries.
            event_ids = []
            new_event_ids: list[str] = []
            # MCP and directory callers have already checked their transcript.
            # Direct callers need the same boundary for derived events, even
            # when the extractor returned no points.
            if hook_active and events and _on_transcript_item is None:
                transcript_scope = _ep.check_ep_write(transcript)

                def _on_transcript_item(item_id: str) -> None:
                    _ep.notify_ep_write(
                        "item_written", item_id=item_id, content=transcript,
                        target_scope_id=transcript_scope,
                    )

            event_cb = _on_transcript_item
            if event_cb is None and not hook_active and on_point_written is not None:
                event_cb = on_point_written

            if event_cb is not None and events:
                candidate_ids = [ev["eventId"] for ev in events if ev.get("eventId")]
                try:
                    with _MINED_EVENT_LOCK:
                        existing_event_ids = _event_recorded_ids(log) if log_durable or proj is None else set()
                        if candidate_ids and proj is not None:
                            res = proj.g.query(
                                "MATCH (e:Event) WHERE e.eventId IN $ids RETURN e.eventId",
                                params={"ids": candidate_ids},
                            )
                            for row in res.result_set:
                                if row and isinstance(row[0], str):
                                    existing_event_ids.add(row[0])
                        for ev in events:
                            eid = ev["eventId"]
                            event_ids.append(eid)
                            try:
                                self._emit_event(api, ev)
                            except Exception:
                                persisted = (
                                    ((log_durable or proj is None) and eid in _event_recorded_ids(log))
                                    or (not log_durable and eid in applied_event_ids)
                                )
                                if (not log_durable and proj is not None
                                        and not persisted and eid not in existing_event_ids):
                                    try:
                                        persisted = bool(proj.g.query(
                                            "MATCH (e:Event {eventId:$id}) RETURN e.eventId LIMIT 1",
                                            params={"id": eid},
                                        ).result_set)
                                    except Exception:
                                        logger.exception("Cannot confirm event after mining failure")
                                if persisted and eid not in existing_event_ids:
                                    existing_event_ids.add(eid)
                                    new_event_ids.append(eid)
                                raise
                            persisted = log_durable or proj is None or (eid in applied_event_ids)
                            if persisted and eid not in existing_event_ids:
                                existing_event_ids.add(eid)
                                new_event_ids.append(eid)
                finally:
                    for eid in new_event_ids:
                        event_cb(eid)
            else:
                for ev in events:
                    event_ids.append(ev["eventId"])
                    self._emit_event(api, ev)
        finally:
            if _obs_token is not None:
                from tortoise import live_write as _live_write

                _live_write._CACHE_FOLD_OBSERVER.reset(_obs_token)

        # 5. Phase-2 entity extraction + Object reification (W-1, DE2E-1)
        entities: list[dict] = []
        objects_wired = 0
        dedup_hits = 0  # #784: real count comes from dedup_report below
        drafts = sum(1 for p in points if p.get("status", "draft") == "draft")
        if extract_entities:
            try:
                entities = extract_conversation_entities(
                    transcript, source_id, api,
                    model=self.model, entity_stage=entity_stage,
                )
            except Exception:
                logger.exception("entity extraction failed for %s", source_id)
                entities = []
            objects_wired = self._reify_entities(
                transcript, source_id, api, entities, points, events,
            )

        # Phase-4 (W-3, #990): stamp the batch on every extraction Point
        # (post-hoc bulk write — the extractor is untouched), then run the
        # EpSafeCommit gate over the batch. Pass → committed (drafts enter
        # the review queue); fail → batch quarantined (promote_point blocks).
        point_ids = [p.get("id") for p in points if p.get("id")]
        if point_ids and api.projection is not None:
            api.projection.g.query(
                "MATCH (n:Point) WHERE n.id IN $ids SET n.batch_id = $bid",
                params={"ids": point_ids, "bid": batch_id},
            )
        # W-2 content dedup (#784): flag duplicate decision Points against
        # existing decisions (hash + embedding tiers); draft priors get the
        # "already decided" IMPL wired immediately, live priors defer to
        # promotion (Variant C). Requires the SDK for operator creation —
        # flag-only when sdk is None.
        dedup_report = None
        dedup_error = None
        if content_dedup and point_ids and sdk is not None:
            try:
                dedup_report = sdk._dedup_content_candidates(
                    point_ids, threshold=dedup_threshold, sdk_for_wiring=sdk)
            except Exception as exc:
                # Surface, don't swallow: a silent no-op made the feature look
                # like 'no duplicates found' (#784 review).
                logger.exception("content dedup failed for batch %s", batch_id)
                dedup_error = f"content dedup failed: {exc}"

        # Phase-4 temporal wiring (W-4, #786): validFrom + NAND/CORRECTS
        # candidates for contradictory decision Points.
        temporal_report = None
        if api.projection is not None and point_ids:
            try:
                temporal_report = self._temporal_wire(
                    transcript, source_id, api, point_ids,
                    session_date=session_date, sdk=sdk)
            except Exception:
                logger.exception("temporal wiring failed for batch %s", batch_id)

        batch_status = "not_gated"
        batch_reason = "no projection — W-3 gate skipped (standalone log mode)"
        if api.projection is not None:
            from tortoise.analyze import grounding_snapshot  # noqa: I001
            # EpSafeCommit/quarantine_batch are module-level (defined below);
            # reference via module for clarity at the call site.
            from . import mining as _mining
            try:
                # Grounding drift protects the LIVE graph against batch
                # side-effects. Actual ordering: extraction has already
                # completed here, and extraction writes only drafts (excluded
                # from the live-only mean), so pre and post normally agree
                # (~0 drift) — the check guards against concurrent live
                # changes landing between the two reads (e.g. a parallel
                # promote_point on the same graph), which would trip the
                # ≤2% mean ceiling and quarantine the batch.
                pre = grounding_snapshot(api.projection)["mean"]
                gate = _mining.EpSafeCommit(api.projection, batch_id)
                res = gate.run(point_ids, grounding_before=pre,
                               grounding_after=grounding_snapshot(
                                   api.projection)["mean"])
                if res["ok"]:
                    batch_status = "committed"
                    batch_reason = None
                else:
                    batch_status = "quarantined"
                    batch_reason = res.get("reason")
            except Exception:
                logger.exception("W-3 gate failed for batch %s — quarantining", batch_id)
                try:
                    _mining.quarantine_batch(api.projection, batch_id,
                                             reason="W-3 gate error (pipeline wiring)")
                except Exception:
                    logger.exception("quarantine_batch failed for %s", batch_id)
                batch_status = "quarantined"
                batch_reason = "W-3 gate error (pipeline wiring)"

        # #2354 uncertainty-verdict sweep (E-review of epic #2349): the batch
        # is now committed or quarantined, so a correction conflict's
        # live-prior candidate can be put into the explicit decision state.
        # The sweep only QUEUES, or auto-accepts (keep) a candidate whose
        # EP belief clears the configurable threshold when the operator has
        # opted in (default off) — it never closes or rejects a queued
        # decision. See tortoise/review_verdicts.py.
        verdict_sweep = None
        verdict_sweep_error = None
        if api.projection is not None and point_ids and sdk is not None:
            try:
                from .probabilistic_supersession import evaluate_and_record_supersession
                from .review_verdicts import VerdictLayer
                verdict_sweep = VerdictLayer(sdk).sweep(batch_id=batch_id)
                # #16672 (Wave 2C.2): evaluate probabilistic 3-band supersession
                # for temporal replacement candidates in this batch.
                _tc_rows = api.projection.g.ro_query(
                    "MATCH (n:Point) WHERE n.batch_id = $bid "
                    "AND n.temporal_candidate = true AND n.temporal_target_id IS NOT NULL "
                    "RETURN n.id, n.temporal_target_id",
                    params={"bid": batch_id},
                ).result_set
                for _cand_id, _target_id in _tc_rows:
                    if _cand_id and _target_id:
                        try:
                            evaluate_and_record_supersession(
                                sdk, str(_target_id), str(_cand_id), label="Point",
                            )
                        except ValueError:
                            # One refused candidate (e.g. an already-superseded
                            # target) must not abort the rest of the sweep.
                            logger.warning(
                                "skipping temporal candidate %s -> %s",
                                _target_id, _cand_id, exc_info=True,
                            )
            except Exception as exc:
                # Surface it like the W-2 dedup block does (:337): a sweep that
                # never ran must not be indistinguishable from "queued nothing".
                # `verdict_sweep is None` alone is a silent limbo restatement
                # (every candidate stays temporal_reviewed IS NULL, and the
                # batch is already committed by the W-3 gate, so nothing retries).
                logger.exception("verdict sweep failed for batch %s", batch_id)
                verdict_sweep_error = f"verdict sweep failed: {exc}"

        return {
            "events": len(events),
            "points": len(points),
            "operators": len(operators),
            "event_ids": event_ids,
            "entities": len(entities),
            "objects": objects_wired,
            
            "drafts": drafts,
            "batch_id": batch_id,
            "batch_status": batch_status,
            "batch_reason": batch_reason,
            "dedup_hits": (dedup_report or {}).get("hits", dedup_hits),
            "dedup_wired": (dedup_report or {}).get("wired_draft_to_draft", 0),
            "dedup_deferred": (dedup_report or {}).get("deferred_live_prior", 0),
            "dedup_error": dedup_error,
            "temporal_wired": (temporal_report or {}).get("wired_nand", 0),
            # #12067: the temporal NANDs the CLOSED MECHANISM SET refused (the
            # pair already carried another mechanism). Surfaced next to the
            # count it subtracts from, so a caller reading `temporal_wired: 0`
            # can tell "no contradiction found" from "the contradiction was
            # refused" — the same reason `dedup_error` sits beside `dedup_hits`.
            "temporal_nand_refused": (temporal_report or {}).get(
                "nand_refused_pairs", []),
            "temporal_candidates": (temporal_report or {}).get("candidates", 0),
            "temporal_replacements": (temporal_report or {}).get(
                "replacement_candidates", 0),
            "verdict_sweep": verdict_sweep,
            "verdict_sweep_error": verdict_sweep_error,
        }

    # ── Phase-4 temporal belief wiring (W-4, #786, DE2E-6) ────────
    # #438 boundary carve-out: TemporalWire runs ONLY inside the mining
    # post-pass (this method, called from mine()) with explicit
    # source_session provenance — it never discovers connections between
    # EXISTING points without a conversation trigger.

    # Refute cues → contradictory (NAND); supersede cues → explicit
    # replacement (CORRECTS via supersede_point after review).
    _TEMPORAL_REFUTE_CUES = (
        "wrong", "revert", "disagree", "incorrect", "no longer",
        "not correct", "mistake", "changed our mind", "supersede",
        "replacement", "replace",
    )
    _TEMPORAL_REPLACE_CUES = ("supersede", "changed our mind", "replacement",
                             "replace")

    def _temporal_wire(self, transcript: str, source_id: str, api,
                       point_ids: list[str],
                       session_date: str | None = None,
                       sdk=None) -> dict:
        """W-4 post-pass: stamp validFrom and wire temporal NAND/CORRECTS
        edges between conversation-extracted decision Points (#786).

        For each new DRAFT decision Point sharing an aboutObject Object with
        a prior decision Point:
          - prior DRAFT → NAND draft-to-draft (create_operator
            promote_source=False — operator node is draft too)
          - prior LIVE → NO wire at extraction; the point is surfaced as a
            temporal candidate (live-prior rule, R11) and the NAND is wired
            at promotion (live→live, promote_point)
          - explicit-replacement cues → replacement candidate; after review
            + promotion the prior is superseded (CORRECTS + outdated:true)

        validFrom = session frontmatter date (R5 — NOT ingest time). An
        **undated** session stamps no ``validFrom`` at all: the valid-time
        start is left absent, which ``docs/ONTOLOGY.md`` §4.7 defines as an
        **open/unbounded start** — the honest representation when the date is
        unknown, and never the write wall clock (transaction time, a
        different fact). ``createdAt`` still carries the ingest instant on
        the transaction-time axis (#3654).

        The cost of going absent, stated rather than implied: an **undated
        successor** contributes no ``validFrom``, so ``supersede_point``
        resolves the predecessor's ``validTo`` from the successor's
        ``createdAt`` and the two windows **overlap** — a query inside the
        overlap reports ``ambiguous`` rather than a single point. That is
        the §4.7 trade (honesty over a fabricated contiguous window) and
        never a wrong answer.

        Returns {"wired_nand": n, "candidates": n, "replacement_candidates": n}.
        """
        proj = getattr(api, "projection", None)
        if proj is None or not point_ids:
            return {"wired_nand": 0, "candidates": 0, "replacement_candidates": 0}
        # Normalize the session date to an ISO-8601 string: YAML frontmatter
        # can yield datetime.date objects ('date: 2026-07-01') which crash the
        # SET, and non-ISO strings corrupt ORDER BY chronology (#1080 review).
        if session_date is None or not str(session_date).strip():
            # No valid-time start to write — §4.7 absent ⇒ open start.
            # The EMPTY string is the other undated form and must land here
            # too: it reaches this method when a caller passes ``""`` or when
            # the frontmatter carries an empty ``startedAt`` (``date or
            # startedAt`` yields None for a MISSING date, but an empty
            # ``startedAt`` survives the ``or``). ``""`` is neither absent nor
            # a start, and since the #6140 ruling the read path READS it as an
            # open start — i.e. it says the same thing as absent, but less
            # honestly: it stores a value that names no instant, so every
            # reader has to know the ruling to get the same answer, and the
            # write boundary warns about it. Store ``None``: the open start
            # WITHOUT the valueless datum. It is strictly better than the wall
            # clock this fallback replaced (#3654).
            vf = None
        elif hasattr(session_date, "isoformat"):
            # YAML frontmatter dates arrive as datetime.date/datetime objects
            # ('date: 2026-07-01') — normalize to ISO-8601 (#1080 review).
            vf = session_date.isoformat()
        else:
            # STRIP, don't just test the stripped form. Undated-ness above is
            # decided on `str(...).strip()`, so storing it unstripped would
            # write `" 2026-07-01"` — a value that names no instant, which the
            # read path now treats as NO START RECORDED (an OPEN start, the
            # #6140 ruling) rather than as the date the caller meant. So the
            # harm is not invisibility: it is that a DATED session silently
            # becomes an undated one. Whitespace carries no meaning around an
            # ISO instant.
            vf = str(session_date).strip()
        report = {"wired_nand": 0, "candidates": 0, "replacement_candidates": 0}
        wired_pairs: set[tuple[str, str]] = set()  # (newer, older) — one NAND per pair
        # #5359: the miner writes only the START, so the effective window is
        # (session date, STORED validTo). Refuse when that would INVERT the
        # window — routed through the same one-home guard the caller-prop
        # writers use (the predicate is
        # `commit_schema.validate_validity_window`). Lazy import: `sdk` imports
        # this module lazily in turn, so neither may import the other at module
        # load.
        from .sdk import _refuse_inverted_point_window
        for pid in point_ids:
            rows = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.content, n.pointKind, n.status",
                params={"id": pid},
            ).result_set
            if not rows:
                continue
            content, kind, status = rows[0]
            if kind != "decision" or status != "draft" or not content:
                continue
            # validFrom: the session date when the frontmatter carries one
            # (R5 — real session date, not ingest time). An undated session
            # writes nothing: §4.7 reads an absent validFrom as an open
            # start, so the NAND/candidate logic below is unchanged (#3654).
            if vf is not None:
                # #5359: the miner writes only the START, so refuse when it
                # would INVERT the window against a STORED validTo. On the
                # undated leg nothing is proposed, so there is no window to
                # check — hence inside the branch, not before it.
                _refuse_inverted_point_window(
                    proj.g, {"validFrom": vf}, point_id=pid)
                proj.g.query(
                    "MATCH (n:Point {id:$id}) SET n.validFrom = $vf",
                    params={"id": pid, "vf": vf},
                )
            low = content.lower()
            if not any(c in low for c in self._TEMPORAL_REFUTE_CUES):
                continue
            replace = any(c in low for c in self._TEMPORAL_REPLACE_CUES)
            # Prior decisions on the same topic (shared aboutObject Object).
            priors = proj.g.query(
                "MATCH (p:Point {id:$pid})-[:aboutObject]->(o:Object)"
                "<-[:aboutObject]-(prior:Point) "
                "WHERE prior.id <> $pid "
                "AND prior.pointKind = 'decision' "
                "AND (prior.status = 'draft' OR prior.status = 'live') "
                "RETURN prior.id, prior.status",
                params={"pid": pid},
            ).result_set
            if not priors:
                continue
            for prior_id, prior_status in priors:
                if prior_status == "draft":
                    # Draft-to-draft NAND (operator node draft too) — exactly
                    # one per pair even when both sides carry refute cues
                    # (#1080 review: the loop would otherwise wire D2→D1 AND
                    # D1→D2, doubling the EP penalty).
                    pair = tuple(sorted((pid, prior_id)))
                    if pair in wired_pairs:
                        continue
                    wired_pairs.add(pair)
                    if sdk is not None:
                        # ⛔ #12067: the pair may ALREADY carry a mechanism (an IMPL
                        # from the same mining pass, or a pre-closure graph), and
                        # the closed set refuses a second one. The refusal is a
                        # `ValueError`, and before this arm it escaped
                        # `_temporal_wire` into `mine`'s own `except Exception`
                        # (mining.py:344-348), so the WHOLE temporal pass was
                        # abandoned for that batch: every remaining point lost its
                        # validFrom stamp and its candidate queueing, and EVERY
                        # temporal key in the report read 0 (`temporal_wired`,
                        # `temporal_candidates`, `temporal_replacements`) — which
                        # reads exactly like "there was no contradiction to wire".
                        # Counted and named instead, so the drop is visible in the
                        # report; a non-closure `ValueError` still propagates
                        # exactly as before.
                        try:
                            sdk._create_operator("NAND", pid, [prior_id],
                                                promote_source=False)
                        except ValueError as _exc:
                            if "mechanism set is CLOSED" not in str(_exc):
                                raise
                            logger.warning(
                                "mining: temporal NAND %s→%s NOT wired — the "
                                "pair already carries another mechanism "
                                "(#12067 closed set): %s", pid, prior_id, _exc)
                            report.setdefault("nand_refused_pairs", []).append(
                                [pid, prior_id])
                        else:
                            report["wired_nand"] += 1
                else:
                    # Live prior → review-queue candidate, wire at promotion.
                    # Target list (a single slot would silently drop earlier
                    # live priors — #1080 review).
                    current = proj.g.query(
                        "MATCH (n:Point {id:$id}) RETURN n.temporal_target_ids",
                        params={"id": pid},
                    ).result_set
                    ids = list(current[0][0] or []) if current and current[0][0] else []
                    if prior_id not in ids:
                        ids.append(prior_id)
                    proj.g.query(
                        "MATCH (n:Point {id:$id}) "
                        "SET n.temporal_candidate = true, "
                        "n.temporal_target_ids = $ts, "
                        "n.temporal_target_id = $t, "
                        "n.temporal_replacement = $r, "
                        "n.source_session = $ss",
                        params={"id": pid, "ts": ids, "t": prior_id,
                                "r": replace, "ss": source_id},
                    )
                    report["candidates"] += 1
                    if replace:
                        report["replacement_candidates"] += 1
        return report

    # ── Phase-2 entity reification (W-1 write phase, DE2E-1) ──────

    @staticmethod
    def _object_id(name: str) -> str:
        """Deterministic canonical Object id (plan §4.1/§4.4): ``obj_`` +
        sha256 of the domain-separated canonical name, truncated to 16 hex
        chars (64 bits — collision-resistant vs the old 48-bit [:12], which
        collided once punctuation-stripping canonicalization was added,
        "Foo.Bar" == "FooBar") — via the existing ids.content_hash helper
        (no third sha256)."""
        return "obj_" + content_hash(f"obj:{_canonical_name(name)}")[:16]

    def _reify_entities(
        self,
        transcript: str,
        source_id: str,
        api: EventAPI,
        entities: list[dict],
        points: list[dict],
        events: list[dict],
    ) -> int:
        """W-1 write phase (plan §4.1/§4.4, DE2E-1): reify each extracted
        entity as an Object node via the reification rule (ObjectRegistered
        event + deterministic canonical id), then wire:

          - (Point)-[:aboutObject]->(Object) for Points mentioning the entity
          - (Event)-[:aboutObject]->(Object) for session events about the entity
          - (Point).eventId -> meeting Event (provenance property, #1417)
          - (Source)-[:references]->(Event) completing the chain
            Point -[:extractedFrom]-> Source -[:references]-> Event

        Note (#1417): provenance lives on the point's eventId property, not
        an aboutEvent edge (ONTOLOGY §3.4 reserves aboutEvent for content).

        Deliberately bypasses the legacy _create_about_edges auto-detect path
        (projection/edges.py:69-111) so no :Subject stub nodes are created for
        extracted entities (DE2E-1 step 6). Returns the number of Object nodes
        reified. In log-only mode (no projection) ObjectRegistered events are
        emitted for the audit trail and the count is returned without wiring.
        """
        proj = api.projection
        if proj is None:
            # Log-only mode: emit ObjectRegistered events for the audit trail;
            # graph wiring is projection-bound.
            wired = 0
            for ent in entities:
                name = ent["name"]
                if not self._reifiable_name(name, transcript):
                    continue
                api.add_object(name, **self._kind_kwargs(ent),
                               id=self._object_id(name),
                               canonical_name=_matching_key(name), title=name)
                wired += 1
            return wired

        meeting_event = f"meeting-{source_id}"
        wired = 0
        for ent in entities:
            name = ent["name"]
            if not self._reifiable_name(name, transcript):
                continue
            canonical = _matching_key(name)
            api.add_object(name, **self._kind_kwargs(ent),
                           id=self._object_id(name),
                           canonical_name=canonical, title=name)
            # #5509: the canonical id is the one this write just supplied —
            # `_upsert_object`'s ON MATCH writes `o.id=coalesce($id, o.id)`, so
            # the node the name-MERGE matched carries it. The re-fetch that used
            # to live here (`MATCH (o:Object {name:$name}) RETURN o.id` →
            # `result_set[0][0]`) resolved identity by NAME and could hand back
            # ANOTHER same-name carrier's id, wiring the mention's aboutObject
            # edges onto a node this call did not write (DE2E-8's idempotency
            # is an id fact, not a name read).
            oid = self._object_id(name)
            # Point side: deterministic mention-based wiring
            for p in points:
                content = p.get("content", "")
                if name.lower() in content.lower():
                    proj.create_about_edge(p["id"], oid, "aboutObject")
            # Event side: the meeting event always; derived events whose
            # object text mentions the entity
            proj.create_about_edge(meeting_event, oid, "aboutObject")
            for ev in events:
                if ev.get("eventId") != meeting_event and \
                        name.lower() in str(ev.get("object", "")).lower():
                    proj.create_about_edge(ev["eventId"], oid, "aboutObject")
            wired += 1

        # #1417: point provenance is the eventId property, NOT the aboutEvent
        # content edge (ONTOLOGY §3.4). Stamp each extracted point's
        # provenance surface to the meeting Event (session-occurrence anchor,
        # DE2E-1); aboutEvent stays clean for content.
        pids = [p["id"] for p in points if p.get("id")]
        if pids:
            proj.g.query(
                "MATCH (n:Point) WHERE n.id IN $ids SET n.eventId=$eid",
                params={"ids": pids, "eid": meeting_event},
            )
        # Complete the provenance chain: Source -[:references]-> Event
        proj.link_source_to_entity(source_id, meeting_event, "Event")
        return wired

    # ── Internal helpers ───────────────────────────────────────────

    @staticmethod
    def _kind_kwargs(ent: dict) -> dict:
        """The ``objectKind`` keyword for one extracted entity — or none at all.

        #9572: `ConversationMiner` used to forward ``ent["objectKind"]``
        unconditionally, and ``extractor._normalize_entity`` had already
        normalized an ABSENT kind to ``'other'`` — so a conversation that merely
        MENTIONED a stored ``capability`` Object reset it to ``other`` on the
        fold's ``ON MATCH o.objectKind=coalesce($ok, o.objectKind)``. The
        discriminator is forwarded only when the model actually named one; a
        first create then takes the fold's ``ON CREATE`` default (``'other'``),
        and a re-create leaves a stored kind alone.

        ``objectKind_named`` is absent on hand-built entity dicts (callers and
        tests that already carry a real kind): treat those as named, which is
        the pre-#9572 behaviour for every such caller.
        """
        if ent.get("objectKind_named", True):
            return {"object_kind": ent["objectKind"]}
        return {}

    @staticmethod
    def _reifiable_name(name: str, transcript: str) -> bool:
        """DE2E-review (substring wiring): a name must be ≥3 chars and appear
        verbatim in the transcript before it is reified/wired — otherwise
        short or absent names over-wire via substring matches ("port 16379"
        vs "port 1637")."""
        name = (name or "").strip()
        return len(name) >= 3 and name.lower() in transcript.lower()

    def _make_extractor(self):
        if self.model is not None:
            return LLMExtractor(self.model, self.model)
        return MockExtractor()

    def _collect_recent(self, api: EventAPI, source_id: str | None = None,
                        guarded: _GuardedExtraction | None = None) -> tuple[list[dict], list[dict]]:
        """Collect PointAdded and OperatorAdded events from the current run.

        A guarded point may carry an explicit provenance run. Attribute it by
        proposal id only within this invocation's journal suffix. Otherwise
        filter by run and source. A corpus loop reusing ONE EventAPI
        across files must never inherit a prior file's points — otherwise
        cross-session aboutObject/aboutEvent wiring, wrong per-session event
        content, duplicate derived events, and re-mine stacking occur.
        """
        run_id = getattr(api, "current_run", None)
        points: list[dict] = []
        operators: list[dict] = []
        remaining_unsequenced = guarded.unsequenced_snapshot() if guarded is not None else None
        for index, ev in enumerate(api.log.read_all()):
            kind = ev.get("type")
            if kind not in ("PointAdded", "OperatorAdded"):
                continue
            point = ev.get("point", {})
            if kind == "PointAdded" and guarded is not None and guarded.declined_point(index):
                continue
            if (
                kind == "PointAdded"
                and guarded is not None
                and guarded.owns_point(index, ev, remaining_unsequenced=remaining_unsequenced)
            ):
                points.append(point)
            else:
                prov = point.get("provenance", {})
                if run_id and prov.get("run_id") != run_id:
                    continue
                if source_id is not None and prov.get("source_id") != source_id:
                    continue
                (points if kind == "PointAdded" else operators).append(point)
        return points, operators

    def _derive_events(
        self,
        transcript: str,
        source_id: str,
        points: list[dict],
        operators: list[dict],
        *,
        participants: list[str] | None = None,
        started_at: str | None = None,
    ) -> list[dict]:
        """Derive session-level EventRecorded events from extraction results."""
        ts = started_at or _now()
        source = f"conversation:{source_id}"
        parts = participants or self._extract_participants(transcript)

        events: list[dict] = []

        # Event 1: The meeting itself
        events.append(self._make_event(
            event_id=f"meeting-{source_id}",
            event_kind="meeting",
            subject=f"transcript:{source_id}",
            object=self._summary_line(transcript, points),
            source=source,
            participants=parts,
            started_at=ts,
        ))

        # Event 2-n: Decisions (from cue words in point content)
        decision_idx = 1
        for p in points:
            content = p.get("content", "")
            if self._has_cue(content, _DECISION_WORDS):
                events.append(self._make_event(
                    event_id=f"decision-{source_id}-{decision_idx}",
                    event_kind="decision",
                    subject=parts[0] if parts else "unknown",
                    object=content[:200],
                    source=source,
                    participants=parts,
                    started_at=ts,
                    parent_event=f"meeting-{source_id}",
                ))
                decision_idx += 1

        # Event n+: Friction (from NAND operators + conflict language)
        friction_idx = 1
        for op in operators:
            otype = op.get("operator", {}).get("op_type", "")
            if otype == "NAND":
                events.append(self._make_event(
                    event_id=f"friction-{source_id}-{friction_idx}",
                    event_kind="friction",
                    subject="extraction",
                    object=op.get("content", "")[:200],
                    source=source,
                    participants=parts,
                    started_at=ts,
                    parent_event=f"meeting-{source_id}",
                ))
                friction_idx += 1

        # Check point content for friction/conflict language (in addition to NAND operators)
        # A point already covered by a NAND operator is skipped — NAND is the
        # stronger signal and was already captured above (issue #325).
        nand_inputs = {
            iid
            for op in operators
            if op.get("operator", {}).get("op_type") == "NAND"
            for iid in op.get("operator", {}).get("inputs", [])
        }
        seen_friction_content: set[str] = set()
        for p in points:
            content = p.get("content", "")
            if p.get("id") not in nand_inputs and self._has_cue(content, _FRICTION_WORDS):
                # Dedup by full content — the same conflict repeated across
                # points must not flood the log with identical friction events
                # (a 100-char prefix could collide between distinct conflicts).
                if content in seen_friction_content:
                    continue
                seen_friction_content.add(content)
                events.append(self._make_event(
                    event_id=f"friction-{source_id}-{friction_idx}",
                    event_kind="friction",
                    subject="extraction",
                    object=content[:200],
                    source=source,
                    participants=parts,
                    started_at=ts,
                    parent_event=f"meeting-{source_id}",
                ))
                friction_idx += 1

        # Fallback: if <3 events, add milestone events for significant content
        milestone_idx = 1
        while len(events) < 3:
            # Pick the next significant point as a milestone
            for p in points:
                content = p.get("content", "")
                if len(content) > 60 and self._has_cue(content, _MILESTONE_WORDS):
                    # Check if already captured as another event type
                    already = any(
                        e["eventKind"] in ("decision", "friction")
                        and content[:100] in e.get("object", "")
                        for e in events
                    )
                    if not already:
                        events.append(self._make_event(
                            event_id=f"milestone-{source_id}-{milestone_idx}",
                            event_kind="milestone",
                            subject=parts[0] if parts else "unknown",
                            object=content[:200],
                            source=source,
                            participants=parts,
                            started_at=ts,
                            parent_event=f"meeting-{source_id}",
                        ))
                        milestone_idx += 1
                        if len(events) >= 3:
                            break
            break  # ponytail: single pass only

        # Absolute fallback: add generic session event
        fallback_idx = 1
        while len(events) < 3:
            # Capture longest point as generic observation
            if points:
                longest = max(points, key=lambda p: len(p.get("content", "")))
                content = longest.get("content", "")
                if content and not any(content[:100] in e.get("object", "") for e in events):
                    events.append(self._make_event(
                        event_id=f"observation-{source_id}-{fallback_idx}",
                        event_kind="observation",
                        subject=parts[0] if parts else "unknown",
                        object=content[:200],
                        source=source,
                        participants=parts,
                        started_at=ts,
                        parent_event=f"meeting-{source_id}",
                    ))
                    fallback_idx += 1
                else:
                    break  # can't produce more unique events
            else:
                break  # no points at all

        return events

    # ⛔ ONE ENCODE PER WRITE (#13447): the record write and the fold below both
    # encode this row's text; the decorator binds one memo across the pair, so the
    # second encode is free (`derived_embedding.one_encode_scope`).
    @staticmethod
    @derived_embedding.one_encode_scope
    def _emit_event(api: EventAPI, event: dict) -> None:
        """Emit an EventRecorded event to the log + projection."""
        record = {
            "version": "1.0",
            "type": "EventRecorded",
            "event": event,
            "createdAt": _now(),
        }
        # #5475 (residual): this emitter builds its OWN envelope (the nested
        # ``event`` shape, not ``_emit``'s flat one), so it bypassed the gate at
        # ``EventAPI._emit`` — one more live seam that could install a pack by
        # writing a kind. Nested on purpose: ``eventKind`` sits inside
        # ``record["event"]``, which is exactly the shape
        # ``kind_spellings_in_payload`` walks. Before the append (the commit
        # point) so a refusal leaves the journal and the fold untouched.
        # ``EventAPI._refuse_unapproved_kinds(api, ...)`` is called UNBOUND, not
        # ``api._refuse_unapproved_kinds(...)``: this staticmethod is exercised
        # by duck-typed API doubles (the #7951 ordering test's bare ``_API``),
        # and the rule that decides whether there is anything to gate lives with
        # the class. A double whose ``projection`` carries no graph handle
        # abstains, exactly as a projection-less lane does.
        EventAPI._refuse_unapproved_kinds(api, record)
        # #13331 — ONE CHOKEPOINT (epic #7879 surface S2): append → record →
        # cache fold is ONE call. This miner builds its OWN envelope and used to
        # append directly, which made it the second spelling of the ordering
        # contract; it now shares the SDK's and `EventAPI._emit`'s.
        #
        # DURABILITY IS READ, not assumed (#9231 review P1): the miner appends
        # to `api.log`, which may be the MCP lane's temp scratch buffer. The
        # seam must see that, or a scratch buffer files a row the journal can
        # never replay.
        from tortoise import live_write

        from .live import fill_event_fold_defaults

        fill_event_fold_defaults(record)
        live_write.write(
            record, log=api.log, durable=getattr(api.log, "durable", True),
            projection=api.projection,
            scope_label="conversation_miner._emit_event")

    @staticmethod
    def _make_event(
        *,
        event_id: str,
        event_kind: str,
        subject: str,
        object: str,
        source: str,
        participants: list[str] | None = None,
        started_at: str | None = None,
        parent_event: str | None = None,
    ) -> dict:
        return {
            "eventId": event_id,
            "eventKind": event_kind,
            "subject": subject,
            "object": object,
            "startedAt": started_at or _now(),
            "endedAt": None,
            "parentEvent": parent_event,
            "childEvents": [],
            "participants": participants or [],
            "classificationLevel": "internal",
            "format": "jsonl",
            "source": source,
        }

    @staticmethod
    def _has_cue(text: str, words: tuple[str, ...]) -> bool:
        low = text.lower()
        return any(w in low for w in words)

    @staticmethod
    def _summary_line(transcript: str, points: list[dict]) -> str:
        """First meaningful line for a brief meeting object."""
        for p in points:
            content = p.get("content", "")
            if len(content) >= 30:
                return content[:200]
        # fallback: first non-empty line from transcript
        for line in transcript.splitlines():
            stripped = line.strip()
            if len(stripped) > 20 and ":" in stripped:
                return stripped[stripped.index(":") + 1:].strip()[:200]
        return transcript.splitlines()[0][:200] if transcript else "(empty)"

    @staticmethod
    def _extract_participants(transcript: str) -> list[str]:
        """Extract unique speaker names from transcript."""
        speaker_re = re.compile(r"^\s*([A-Z][\w .'-]{0,40}):", re.MULTILINE)
        seen = set()
        for m in speaker_re.finditer(transcript):
            name = m.group(1).strip()
            if name and name not in seen:
                seen.add(name)
        return sorted(seen)


# ── Module-level convenience ────────────────────────────────────────

def mine_conversation(
    transcript: str,
    source_id: str,
    api: EventAPI,
    *,
    model: Any | None = None,
    participants: list[str] | None = None,
    extract_entities: bool = True,
    entity_stage=None,
    content_dedup: bool = True,
    dedup_threshold: float | None = None,
    session_date: str | None = None,
    sdk=None,
    on_point_written: Callable[[str], None] | None = None,
    _on_transcript_item: Callable[[str], None] | None = None,
) -> dict:
    """Convenience: mine a conversation transcript → Events + Points + Objects.

    Returns (plan §6.1, back-compatible): Phase-1 keys {events, points,
    operators, event_ids} plus Phase-2 {entities, objects, dedup_hits, drafts}
    plus Phase-4 {batch_id, batch_status, batch_reason} (W-3 wiring, #990 —
    see ConversationMiner.mine for the exact semantics, incl. the
    "not_gated" standalone-log state).
    ``content_dedup`` (default True) enables the two-tier content dedup for
    decision Points (W-2, #784); ``dedup_threshold`` defaults to the pinned
    review band 0.84 (θ from the bge-small calibration milestone, #1349 T14
    — was 0.60 under all-MiniLM). Pass ``sdk=`` to
    enable operator wiring (draft-prior alreadyDecided links); without it
    dedup is skipped entirely (a warning is logged).
    """
    if content_dedup and sdk is None:
        logger.warning(
            "content dedup enabled but no sdk passed to mine_conversation — "
            "dedup is skipped entirely (pass sdk= to enable; #784)")
    miner = ConversationMiner(model)
    return miner.mine(transcript, source_id, api,
                      participants=participants,
                      extract_entities=extract_entities,
                      entity_stage=entity_stage,
                      batch_id=None,  # auto-generated per call (#990)
                      content_dedup=content_dedup,
                      dedup_threshold=dedup_threshold,
                      session_date=session_date,
                      on_point_written=on_point_written,
                      _on_transcript_item=_on_transcript_item,
                      sdk=sdk)


def mine_corpus(
    directory: str,
    *,
    extract_entities: bool = True,
    progress_file: str | None = None,
    model: Any | None = None,
    event_log_path: str | None = None,
) -> dict:
    """Batch-mine a session corpus (J-1, plan §6.1) into a fresh embedded DB.

    Convenience wrapper over :func:`mine_corpus_with_sdk` — creates an
    isolated embedded graph next to the corpus directory. Callers that want
    to mine into an existing org graph use
    ``TortoiseSDK.mine_knowledge_from_directory``.
    ``event_log_path`` routes mining events to the given JSONL log (default:
    the SDK's configured event log, or a fallback next to the DB path).
    """
    import os as _os  # noqa: I001
    import hashlib as _hashlib
    from tortoise.sdk import TortoiseSDK

    db_path = _os.path.join(
        _os.path.dirname(_os.path.abspath(directory)) or ".",
        f".mine-{_hashlib.md5(directory.encode()).hexdigest()[:8]}.db",
    )
    sdk = TortoiseSDK(db_path, event_log_path=event_log_path)
    try:
        return mine_corpus_with_sdk(
            sdk, directory,
            extract_entities=extract_entities,
            progress_file=progress_file,
            model=model,
            event_log_path=event_log_path,
        )
    finally:
        sdk.close()


def mine_corpus_with_sdk(
    sdk,
    directory: str,
    *,
    extract_entities: bool = True,
    progress_file: str | None = None,
    model: Any | None = None,
    event_log_path: str | None = None,
    content_dedup: bool = True,
    dedup_threshold: float = 0.84,
) -> dict:
    """Batch-mine a session corpus (J-1, plan §6.1) through an existing SDK.

    COMPOSES the SDK's ingest_corpus (security, resume, file_hash — R17): the
    directory is validated and files ingested (AgentSession event index) by
    the shared machinery; this pass then mines every file whose content hash
    does not already match its indexed Event AND whose session Event carries
    a mined marker for that exact hash (mined_hash skip — DE2E-N8, round-2
    review: file_hash alone conflates "indexed by ingest" with "already
    mined", so a corpus indexed by a standalone ingest_corpus was never
    mined).

    R17 / review hardening (in addition to ingest's own gate):
    - the directory security validation (ingest_dir_is_safe) runs BEFORE any
      file I/O — the pre-index scan never reads an unsafe directory;
    - symlinked *.md entries are never read (host-file read + LLM
      exfiltration when model= is set) — surfaced as non-retryable errors;
    - duplicate-sessionId files are deduped to ONE primary per sessionId
      (first in sorted order, mirroring ingest) — non-primary copies are
      skipped and surfaced as non-retryable errors;
    - a fresh run boundary (api.current_run) is set per file so each
      session's mine sees only its own points (no cross-session wiring).

    ``event_log_path`` routes mining events to the given JSONL log; default:
    the SDK's configured event log, else a fallback next to the DB path.

    Returns {sessions, ingested, updated, skipped, failed, entities, objects,
    dedup_hits, drafts, errors:[{file, error, retryable}]}.
    """
    import os as _os  # noqa: I001
    import hashlib as _hashlib
    from pathlib import Path

    from tortoise.api import EventAPI
    from tortoise.log import EventLog
    from .security import ingest_dir_is_safe

    # ── R17: directory security validation BEFORE any file I/O. The pre-index
    # scan reads host files — an unsafe directory (relative, `..`, or outside
    # TORTOISE_INGEST_BASE_DIR) must never be walked here, matching
    # ingest_corpus's own gate (which runs later, after this scan). ──
    ingest_base = None
    raw_base = _os.environ.get("TORTOISE_INGEST_BASE_DIR")
    if raw_base:
        ingest_base = _os.path.realpath(_os.path.expanduser(raw_base))
    if not ingest_dir_is_safe(directory, ingest_base):
        raise ValueError(
            f"Unsafe ingest directory: {directory!r}. Directory must be "
            f"absolute, contain no '..' components, and resolve under "
            f"TORTOISE_INGEST_BASE_DIR when set ({ingest_base or '<unset>'})."
        )

    # ── Pre-ingest scan: capture which files are ALREADY indexed AND mined
    # with the CURRENT content hash (unchanged re-run / duplicate session
    # file, DE2E-N8). Must run BEFORE ingest_corpus so first-run files are
    # not mistaken for already-indexed. The skip requires BOTH the session
    # Event's file_hash AND its mined_hash (stamped after a successful mine
    # below) to equal the current content hash — ingest_corpus always
    # creates/updates the session Event (file_hash set) INCLUDING on the
    # first mine, so a file_hash-only match would silently skip a corpus
    # that a standalone ingest_corpus indexed but never mined (the
    # documented "mine into an existing org graph" flow no-ops; round-2
    # review). Symlinks are skipped (R17); duplicate sessionIds are deduped
    # to one primary per sessionId (#280 parity). ──
    from .session_indexer import _FM_RE
    proj = sdk._get_proj()
    errors: list[dict] = []
    files: list[tuple[Path, str]] = []
    scanned: list[str] = []  # every *.md found by the walk (sessions count)
    pre_indexed: set[str] = set()
    _frontmatter_of: dict[str, dict] = {}
    _primary_sessions: dict[str, str] = {}
    for fp in sorted(Path(directory).rglob("*.md")):
        rel = str(fp)
        scanned.append(rel)
        if fp.is_symlink():
            errors.append({"file": rel,
                           "error": "symlinked file skipped (R17: the corpus "
                                     "walk must not follow symlinks)",
                           "retryable": False})
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except Exception as e:
            # unreadable file — surface it (non-retryable) and skip; ingest
            # counts it as failed but the mining-pass errors list must too
            errors.append({"file": rel, "error": str(e), "retryable": False})
            continue
        m = _FM_RE.match(text)
        frontmatter: dict = {}
        if m:
            try:
                import yaml as _yaml
                parsed = _yaml.safe_load(m.group(1))
                if isinstance(parsed, dict):
                    frontmatter = parsed
                    for _k in ("format", "version", "title",
                               "sessionId", "session_id", "agent"):
                        if _k in frontmatter and frontmatter[_k] is not None:
                            frontmatter[_k] = str(frontmatter[_k])
            except Exception:
                pass
        _frontmatter_of[rel] = frontmatter
        session_id = frontmatter.get("sessionId") or frontmatter.get("session_id") \
            or f"file_{fp.stem}"
        # #280 parity: duplicate sessionId → first-in-sorted-order file wins;
        # non-primary copies are skipped (deterministic, non-retryable —
        # re-running changes nothing) instead of being re-mined every run
        # (event flapping, LLM spend, non-convergence).
        _primary = _primary_sessions.get(session_id)
        if _primary is not None and _primary != rel:
            errors.append({"file": rel,
                           "error": f"duplicate sessionId '{session_id}' "
                                    f"(primary file: {_primary}) — non-primary "
                                    f"copy skipped",
                           "retryable": False})
            continue
        _primary_sessions.setdefault(session_id, rel)
        file_hash = _hashlib.sha256(text.encode()).hexdigest()
        rows = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.file_hash, e.mined_hash",
            params={"eid": f"session_{session_id}"},
        ).result_set
        # Round-2 review: skip only when the session was BOTH indexed at this
        # content hash AND actually mined at this content hash. A session
        # Event created by a standalone ingest_corpus has file_hash but no
        # mined_hash — it must still be mined (missing marker -> re-mine).
        if (rows and rows[0] and rows[0][0] == file_hash
                and rows[0][1] == file_hash):
            pre_indexed.add(rel)
        files.append((fp, text))

    from . import ep_visibility as _ep

    file_scopes: dict[str, tuple[str, str | None]] = {}
    if _ep.get_ep_write_hook() is not None:
        for fp, text in files:
            rel = str(fp)
            if rel in pre_indexed:
                continue
            frontmatter = _frontmatter_of.get(rel, {})
            session_id = frontmatter.get("sessionId") or frontmatter.get("session_id") \
                or f"file_{fp.stem}"
            if _primary_sessions.get(session_id, rel) != rel:
                continue
            file_scopes[rel] = (text, _ep.check_ep_write(text))

    _ingest_kwargs: dict[str, Any] = {}
    if _ep.get_ep_write_hook() is not None:
        _ingest_kwargs["_prefetched_texts"] = {
            rel: text for rel, (text, _) in file_scopes.items()
        }

        def _notify_committed_session(rel_path: str, event_id: str) -> None:
            if rel_path not in file_scopes:
                return
            _ftext, _fscope = file_scopes[rel_path]
            _ep.notify_ep_write(
                "item_written", item_id=event_id, content=_ftext,
                target_scope_id=_fscope,
            )

        _ingest_kwargs["_on_session_committed"] = _notify_committed_session

    ingest = sdk._ingest_corpus(
        directory, eventKind="AgentSession", extract_metadata=False,
        progress_file=progress_file, **_ingest_kwargs,
    )

    # ── Event-log routing (DE2E-review): mine through the SDK's own event
    # log when one exists (events stay on the canonical store path); an
    # explicit event_log_path overrides; the fallback lives NEXT TO THE DB
    # PATH (not next to the corpus dir). ──
    log = None
    if event_log_path is not None:
        log = EventLog(event_log_path)
    elif sdk._get_event_log() is not None:
        log = sdk._get_event_log()
    else:
        db_path = getattr(sdk, "_db_path", None)
        anchor = (_os.path.dirname(_os.path.abspath(db_path)) if db_path
                  else _os.path.dirname(_os.path.abspath(directory)) or ".")
        log = EventLog(_os.path.join(
            anchor,
            f".mine-events-{_hashlib.md5(directory.encode()).hexdigest()[:8]}.jsonl",
        ))
    api = EventAPI(log, initiated_by="extractor", agent_id="mining-pilot",
                   projection=proj)
    api._ingest_cache = {}  # mining always processes fresh (CLI parity)

    miner = ConversationMiner(model)
    entities = objects = dedup_hits = drafts = 0
    for fp, prefetched_text in files:
        rel = str(fp)
        if rel in pre_indexed:
            continue  # unchanged re-run — ingest reported it as skipped
        text = file_scopes[rel][0] if rel in file_scopes else prefetched_text
        frontmatter = _frontmatter_of.get(rel, {})
        session_id = frontmatter.get("sessionId") or frontmatter.get("session_id") \
            or f"file_{fp.stem}"
        if _primary_sessions.get(session_id, rel) != rel:
            continue  # non-primary copy of a duplicate sessionId (already errored)
        # Run boundary: one fresh run per file, so _collect_recent never
        # inherits a prior file's points (cross-session aboutObject/aboutEvent
        # wiring, wrong per-session event content, re-mine stacking).
        api.current_run = ulid()
        try:
            # #786: session frontmatter date becomes validFrom (R5) when
            # present; when absent, no validFrom is stamped at all — an
            # absent start is open/unbounded (§4.7, #3654).
            session_date = None
            try:
                from .session_indexer import _parse_frontmatter
                fm = _parse_frontmatter(text)
                session_date = fm.get("date") or fm.get("startedAt")
            except Exception:
                session_date = None
            _on_written = None
            if rel in file_scopes:
                _ftext, _fscope = file_scopes[rel]
                _seen_file_items: set[str] = set()

                def _on_written(
                    item_id: str,
                    *,
                    _t: str = _ftext,
                    _s: str | None = _fscope,
                    _seen: set[str] = _seen_file_items,
                ) -> None:
                    if not item_id or item_id in _seen:
                        return
                    _seen.add(item_id)
                    _ep.notify_ep_write(
                        "item_written", item_id=item_id, content=_t,
                        target_scope_id=_s,
                    )

            res = miner.mine(text, f"session_{session_id}", api,
                             extract_entities=extract_entities,
                             participants=ConversationMiner._extract_participants(text),
                             content_dedup=content_dedup,
                             dedup_threshold=dedup_threshold,
                             session_date=session_date,
                             _on_transcript_item=_on_written,
                             sdk=sdk)
            entities += res["entities"]
            objects += res["objects"]
            dedup_hits += res["dedup_hits"]
            drafts += res["drafts"]
        except (_ep.EPWriteQuarantinedError, _ep.EPWriteDeniedError):
            raise
        except Exception as e:
            errors.append({"file": rel, "error": str(e), "retryable": True})
            continue
        # Round-2 review: stamp a mined marker on the session Event (content
        # hash actually mined) so the next run's pre-scan can skip an
        # unchanged re-mine while still mining ingest-only sessions. The
        # marker is only stamped on SUCCESS — a failed/retried file keeps its
        # stale-or-absent marker and is re-mined next run. `MATCH` is a no-op
        # if ingest never created the session Event (e.g. lock-held skip).
        proj.g.query(
            "MATCH (e:Event {eventId:$eid}) SET e.mined_hash = $h, "
            "e.mined_at = $t",
            params={"eid": f"session_{session_id}",
                    "h": _hashlib.sha256(text.encode()).hexdigest(),
                    "t": _now()},
        )

    # failed = union of per-file failures across both passes (a file that
    # fails ingest AND mining is counted once)
    failed_files = {e.get("file") for e in ingest.get("errors", [])} | \
        {e.get("file") for e in errors}

    return {
        "sessions": len(scanned),
        "ingested": ingest.get("ingested", 0),
        "updated": ingest.get("updated", 0),
        "skipped": ingest.get("skipped", 0),
        "failed": len(failed_files),
        "entities": entities,
        "objects": objects,
        "dedup_hits": dedup_hits,
        "drafts": drafts,
        "errors": errors,
    }

# ── Phase-4 EP-safe batch commit gate (#785) ──────────────────────────

class EpSafeCommit:
    """W-3 EP-safe batch commit gate (plan §2 W-3, §4.5, §7 DE2E-8).

    Verifies an extraction batch BEFORE it enters the review queue:
      1. every extraction Point is `status: draft` (no SDK #131 edge
         auto-promotion leak for extraction paths)
      2. no operator auto-wire — batch operator nodes are not live AND every
         incident operator edge connects only draft endpoints (W-2/W-4
         draft-to-draft-only rule; live prior → review queue, never a draft→live
         edge)
      3. mean-grounding snapshot drift pre/post batch ≤ max_grounding_drift
         (Gate B tooling; #779 `mean_grounding`)

    Pass → batch COMMITTED (drafts enter the review queue; a previously
    quarantined batch is un-quarantined by the re-run pass — recovery loop,
    J-5). Fail → batch QUARANTINED (promote_point blocks on its Points until
    the cause is fixed and the batch re-runs clean).

    `proj` is a FalkorProjection (or anything exposing ``.g.query``) — the
    mining pipeline passes ``api.projection``; SDK callers pass
    ``sdk._get_proj()``. `grounding_fn` is the injectable mean-grounding seam:
    ``Callable[[], float]``; None resolves `tortoise.analyze.mean_grounding`
    (#779) and records the gate as unavailable/skipped until it lands.
    """

    def __init__(self, proj, batch_id: str, *,
                 max_grounding_drift: float = 0.02,
                 grounding_fn=None):
        self.proj = proj
        self.batch_id = batch_id
        self.max_grounding_drift = max_grounding_drift
        self._grounding_fn = grounding_fn if grounding_fn is not None \
            else _default_grounding_fn()

    # ── W-3 check 1: all extraction Points draft ───────────────────
    def verify_draft_only(self, point_ids: list[str]) -> list[dict]:
        """Return violations: batch Points that are not (explicitly) draft.

        Missing/unknown Points and any non-draft status (live/retracted/…) are
        violations — the batch must be 100% draft or it fails closed.
        """
        point_ids = list(point_ids)
        if not point_ids:
            return []
        rows = self.proj.g.query(
            "MATCH (n:Point) WHERE n.id IN $ids RETURN n.id, n.status",
            params={"ids": point_ids},
        ).result_set
        by_id = {row[0]: row[1] for row in rows}
        violations = []
        for pid in point_ids:
            status = by_id.get(pid)
            if pid not in by_id:
                violations.append({"id": pid, "reason": "not_found"})
            elif status != "draft":
                violations.append({"id": pid, "reason": "status_not_draft",
                                   "status": status})
        return violations

    # ── W-3 check 2: no operator auto-wire ─────────────────────────
    def verify_no_auto_wire(self, point_ids: list[str], *,
                            operator_ids: list[str] | None = None) -> list[dict]:
        """Return auto-wire violations for the batch's operator subgraph.

        Checks every incident operator node (given explicitly or discovered
        from the batch Points' edges): the operator node itself must not be
        live (extraction creates draft operator nodes — #780
        `create_operator(promote_source=False)`; on main the event path
        defaults operator nodes to live, which IS the R7 leak this catches),
        and every edge endpoint must be draft (draft-to-draft only).
        """
        point_ids = list(point_ids)
        if operator_ids is None:
            if not point_ids:
                return []
            rows = self.proj.g.query(
                "MATCH (o:Point {is_operator:true})-[r]->(n:Point) "
                "WHERE n.id IN $ids RETURN DISTINCT o.id",
                params={"ids": point_ids},
            ).result_set
            operator_ids = [row[0] for row in rows]
        violations = []
        for oid in operator_ids:
            op_rows = self.proj.g.query(
                "MATCH (o:Point {id:$id}) RETURN o.status",
                params={"id": oid},
            ).result_set
            if not op_rows:
                violations.append({"id": oid, "reason": "operator_not_found"})
                continue
            op_status = op_rows[0][0]
            # Canonical read model (tortoise/live.py): a missing raw status is
            # LIVE (projection coalesce default). Since #5089 BOTH doors write a
            # status ('live' promoting / 'draft' extraction), so raw NULL is now
            # the LEGACY/graph-migration shape only — but the gate must still
            # refuse it, because a legacy NULL operator is live by that same
            # coalesce (#944 review). Explicit 'draft' is the ONLY clean state.
            if (op_status or "live") == "live":
                violations.append({"id": oid, "reason": "operator_node_live",
                                   "status": op_status})
            # endpoints: every operator edge target must be draft
            eps = self.proj.g.query(
                "MATCH (o:Point {id:$oid})-[r]->(s:Point) "
                "RETURN s.id, s.status",
                params={"oid": oid},
            ).result_set
            for sid, st in eps:
                # missing status = implicit live (projection coalesce default)
                if (st or "live") != "draft":
                    violations.append({
                        "id": oid, "reason": "endpoint_live",
                        "endpoint_id": sid, "status": st,
                    })
        return violations

    # ── W-3 check 3: grounding snapshot drift ──────────────────────
    def _grounding_check(self, grounding_before: float | None,
                         grounding_after: float | None) -> dict:
        if self._grounding_fn is None:
            return {
                "status": "skipped",
                "note": "mean_grounding unavailable until #779 — gate skipped",
                "before": grounding_before, "after": grounding_after,
                "drift": None, "max_drift": self.max_grounding_drift,
            }
        if grounding_before is None:
            # Fail closed once the Gate B helper exists: a caller that skips
            # the pre-snapshot gets a hard gate, not a silent skip (#944
            # review). Pre-#779 the fn is None and this branch is unreachable.
            return {
                "status": "fail",
                "note": "grounding_before required when mean_grounding is available",
                "before": None, "after": grounding_after,
                "drift": None, "max_drift": self.max_grounding_drift,
            }
        try:
            after = grounding_after if grounding_after is not None \
                else self._grounding_fn()
            drift = abs(after - grounding_before)
        except Exception as exc:  # noqa: BLE001, RUF100
            return {
                "status": "fail",
                "note": f"grounding computation error: {exc}",
                "before": grounding_before, "after": grounding_after,
                "drift": None, "max_drift": self.max_grounding_drift,
            }
        ok = drift <= self.max_grounding_drift
        return {
            "status": "pass" if ok else "fail",
            "before": grounding_before, "after": after, "drift": drift,
            "max_drift": self.max_grounding_drift,
        }

    # ── W-3 gate ───────────────────────────────────────────────────
    def run(self, point_ids: list[str], *,
            operator_ids: list[str] | None = None,
            grounding_before: float | None = None,
            grounding_after: float | None = None) -> dict:
        """Run the full W-3 gate over a completed extraction batch.

        Returns {batch_id, ok, committed, quarantined, checks, reason}.
        Pass → :Batch status committed (un-quarantines on recovery re-run).
        Fail → quarantine_batch() with the first failing check's reason.
        """
        non_draft = self.verify_draft_only(point_ids)
        auto_wired = self.verify_no_auto_wire(point_ids, operator_ids=operator_ids)
        grounding = self._grounding_check(grounding_before, grounding_after)

        checks = {
            "all_points_draft": not non_draft,
            "non_draft_points": non_draft,
            "no_auto_wire": not auto_wired,
            "auto_wired": auto_wired,
            "grounding": grounding,
            "non_empty": len(point_ids) > 0,
        }
        failures = []
        if not point_ids:
            # Fail closed: an all-fail extraction produces zero Points and
            # must quarantine (plan J-1) — a vacuous pass would mark a
            # nonexistent batch committed (#944 review).
            failures.append("empty_batch")
        if non_draft:
            failures.append("points_not_draft")
        if auto_wired:
            failures.append("operator_auto_wire")
        if grounding.get("status") == "fail":
            failures.append("grounding_drift")

        prev = _batch_node(self.proj, self.batch_id)
        if failures:
            reason = (
                f"W-3 failed: {', '.join(failures)} "
                f"({len(point_ids)} points, batch {self.batch_id})"
            )
            quarantine_batch(self.proj, self.batch_id, reason=reason)
            return {
                "batch_id": self.batch_id,
                "ok": False,
                "committed": False,
                "quarantined": True,
                "reason": reason,
                "checks": checks,
            }

        recovered = (prev or {}).get("status") == BATCH_STATUS_QUARANTINED
        _upsert_batch(self.proj, self.batch_id, status=BATCH_STATUS_COMMITTED,
                      point_count=len(point_ids))
        return {
            "batch_id": self.batch_id,
            "ok": True,
            "committed": True,
            "quarantined": False,
            "recovered": recovered,
            "checks": checks,
        }
