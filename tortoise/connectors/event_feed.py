"""Transport-neutral connector event feed (#7881, epic #17497).

WHY THIS MODULE EXISTS
======================
A connector is a live feed of changes in an external system of record, not only
a corpus to poll into statements. This module is the provider-agnostic event
seam over the durable ``#2639`` Postgres worker
(``connector_sync_jobs`` / ``SELECT ... FOR UPDATE SKIP LOCKED``):

* :class:`ConnectorEvent` — one canonical event envelope: a deterministic
  ``event_id``, the graph records it produces (``EventRecorded`` /
  ``ObjectRegistered`` / ``SubjectAdded``), an idempotency key, and the
  coordinate an erasure tombstone can match.
* :class:`ConnectorEventAdapter` — the provider interface. An adapter knows how
  to poll events from a committed cursor (:meth:`poll_events`) and how to turn
  a verified webhook delivery into a content-free :class:`WebhookNudge`. The
  webhook **never writes the graph** and **never carries content**: it only
  enqueues a scoped re-diff job on the same durable queue (INTEGRATION-
  ARCHITECTURE §6 / AD-4). Scheduled polling is the source of truth; a missed
  webhook is healed by the next cursor poll.
* :class:`EventFeedIngress` — the authenticated ingress. It verifies the
  provider delivery, resolves its idempotency key (``X-GitHub-Delivery`` for
  GitHub, deterministic hash fallback), and enqueues through the worker.
* :func:`admit_connector_events` — the ONE journaled write door for events.
  Records go through ``sdk._get_proj()`` / ``sdk._apply_and_journal`` (the
  journaled door ``GitHubIndexer`` uses, #7951), never through a raw
  ``proj.apply``. Identity is the deterministic ``eventId`` / Object id, so a
  replay or a second producer (webhook-triggered poll after the indexer) MERGEs
  the existing nodes instead of minting duplicates. A repeated issue
  close/reopen transition mints a monotonic ``-2``/``-3`` suffix only when the
  existing node is a *different* occurrence; a replay of the same occurrence
  resolves to the same node.

BOUNDARIES
==========
* The event feed reuses the ``#2639`` worker queue, leases, config-generation
  fence, cursor completion and retry/dead-letter semantics. It adds no second
  scheduler, queue or event store (AD-1).
* The graph write is journaled (`_apply_and_journal`), so ``recover_from_log``
  / ``rebuild_all`` reproduce what the feed wrote.
* The seam is connector-generic: adding Linear or Slack is an adapter that
  implements :class:`ConnectorEventAdapter`; the shared ingress, worker branch
  and admission path need no provider branch.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = [
    "ConnectorEvent",
    "ConnectorEventAdapter",
    "ConnectorEventBatch",
    "EventAdmissionReport",
    "EventFeedIngress",
    "WebhookNudge",
    "admit_connector_events",
    "build_connector_event_worker",
    "event_record_identities",
    "event_source_urls",
]

_logger = logging.getLogger(__name__)

_ISSUE_TRANSITION_KINDS = frozenset({
    "github.issue.closed", "github.issue.reopened",
})


# ── envelopes ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ConnectorEvent:
    """One provider-neutral event ready for graph admission.

    ``records`` are canonical journal records (``ObjectRegistered``,
    ``SubjectAdded``, ``EventRecorded``) built by the provider mapper. They are
    applied in order, so an Object is materialized before a lifecycle Event
    folds onto it.
    """

    provider: str
    event_id: str
    event_kind: str
    subject: str
    occurred_at: str | None = None
    delivery_key: str = ""
    records: tuple[Mapping[str, Any], ...] = ()
    properties: Mapping[str, Any] = field(default_factory=dict)
    world_coordinate: str = ""
    signature: str = ""

    @property
    def dedup_key(self) -> str:
        return self.delivery_key or self.event_id

    def as_metric(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "event_id": self.event_id,
            "event_kind": self.event_kind,
            "subject": self.subject,
            "occurred_at": self.occurred_at,
            "dedup_key": self.dedup_key,
        }


@dataclass(frozen=True)
class ConnectorEventBatch:
    """One adapter event poll: canonical events plus the cursor they imply."""

    events: tuple[ConnectorEvent, ...] = ()
    next_cursor: Mapping[str, Any] | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WebhookNudge:
    """A verified webhook delivery reduced to a content-free re-diff hint.

    The nudge carries identity only (provider, delivery key, event type,
    locator, optional ignored reason). No payload content crosses this boundary.
    """

    provider: str
    delivery_key: str
    event_type: str
    locator: str = ""
    idempotency_key: str = ""
    ignored: bool = False
    reason: str = "accepted"

    @property
    def queue_key(self) -> str:
        return self.idempotency_key or f"{self.provider}:webhook:{self.delivery_key}"


class ConnectorEventAdapter(Protocol):
    """Provider-neutral connector event interface (#7881).

    A provider adapter owns its auth/transport/normalization and exposes:
    ``provider``, ``poll_events`` (cursor-based reconciliation — the reliable
    baseline), and webhook verification/parsing for providers that support it.
    """

    provider: str

    def poll_events(
        self,
        *,
        connector: Mapping[str, Any],
        cursor: Mapping[str, Any] | None,
        credential: str | None,
    ) -> ConnectorEventBatch: ...

    def verify_webhook(
        self,
        *,
        headers: Mapping[str, str],
        body: bytes,
        secret: str | None = None,
        connector: Mapping[str, Any] | None = None,
    ) -> bool: ...

    def parse_webhook(
        self,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        connector: Mapping[str, Any] | None = None,
    ) -> WebhookNudge | None: ...


@dataclass(frozen=True)
class EventAdmissionReport:
    """Outcome of admitting one batch of connector events."""

    submitted: int = 0
    created: int = 0
    deduped: int = 0
    withheld: int = 0
    records_created: int = 0
    records_deduped: int = 0
    created_record_ids: tuple[str, ...] = ()
    created_event_ids: tuple[str, ...] = ()
    withheld_event_ids: tuple[str, ...] = ()
    created_record_ids_by_event: tuple[tuple[str, tuple[str, ...]], ...] = ()
    touched_record_ids_by_event: tuple[tuple[str, tuple[str, ...]], ...] = ()


# ── admission (the ONE journaled door) ──────────────────────────────────────


def _record_identity(record: Mapping[str, Any]) -> tuple[str, str]:
    rtype = str(record.get("type") or "")
    if rtype == "EventRecorded":
        return "Event", str(record.get("eventId") or record.get("id") or "")
    if rtype == "ObjectRegistered":
        return "Object", str(record.get("id") or "")
    if rtype == "SubjectAdded":
        return "Subject", str(record.get("id") or "")
    return "Entity", str(record.get("id") or record.get("eventId") or "")


def event_record_identities(event: ConnectorEvent) -> tuple[str, ...]:
    """Every deterministic node identity an event's records address."""
    out: list[str] = []
    for record in event.records:
        _label, identity = _record_identity(record)
        if identity:
            out.append(identity)
    return tuple(out)


def event_source_urls(event: ConnectorEvent) -> tuple[str, ...]:
    """Source URLs an event's records may implicitly materialize/use."""
    out: list[str] = []
    for record in event.records:
        url = record.get("sourceUrl")
        if isinstance(url, str) and url.strip() and url.strip() not in out:
            out.append(url.strip())
    return tuple(out)


def _node_exists(proj: Any, label: str, key: str) -> bool:
    if not key:
        return False
    if label == "Object":
        rows = proj.g.query(
            "MATCH (n:Object {id:$id}) RETURN count(n) AS n",
            params={"id": key}).result_set
    elif label == "Subject":
        rows = proj.g.query(
            "MATCH (n:Subject {id:$id}) RETURN count(n) AS n",
            params={"id": key}).result_set
    else:
        rows = proj.g.query(
            "MATCH (n:Event) WHERE n.id = $id OR n.eventId = $id "
            "RETURN count(n) AS n",
            params={"id": key}).result_set
    return bool(rows and rows[0][0])


def _event_node(proj: Any, event_id: str) -> dict[str, Any] | None:
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.id = $id OR e.eventId = $id "
        "RETURN e.eventId, e.eventKind, e.endedAt, e.observedAt LIMIT 1",
        params={"id": event_id}).result_set
    if not rows:
        return None
    row = rows[0]
    return {
        "eventId": row[0],
        "eventKind": row[1],
        "endedAt": row[2],
        "observedAt": row[3] if len(row) > 3 else None,
    }


_EVENT_NON_STORED = frozenset({
    "type", "id", "eventId", "event", "embedding", "labels", "assignees",
    "itemState", "textDigest", "aboutLinks", "sourceObjectId",
    "targetObjectId", "_skos_inferred",
})
_OBJECT_KEY_ALIASES = {"object_kind": "objectKind"}
_SUBJECT_KEY_ALIASES = {"subject_kind": "subjectKind"}


def _node_props(proj: Any, label: str, key: str) -> dict[str, Any] | None:
    if label == "Event":
        rows = proj.g.query(
            "MATCH (n:Event) WHERE n.id = $id OR n.eventId = $id "
            "RETURN properties(n) LIMIT 1", params={"id": key}).result_set
    elif label == "Object":
        rows = proj.g.query(
            "MATCH (n:Object {id:$id}) RETURN properties(n) LIMIT 1",
            params={"id": key}).result_set
    elif label == "Subject":
        rows = proj.g.query(
            "MATCH (n:Subject {id:$id}) RETURN properties(n) LIMIT 1",
            params={"id": key}).result_set
    else:
        rows = []
    if not rows or not isinstance(rows[0][0], Mapping):
        return None
    return dict(rows[0][0])


def _record_changed(
    proj: Any,
    record: Mapping[str, Any],
    label: str,
    identity: str,
) -> bool:
    """True when re-folding ``record`` would change an existing live node.

    A changed record must be JOURNALED (not merely re-folded with
    ``journal=False``), or a replay/rebuild reverts the live graph to the
    previous state. Unchanged records stay journal-quiet.
    """
    existing = _node_props(proj, label, identity)
    if existing is None:
        return False
    if label == "Event":
        expected = {
            k: v for k, v in record.items()
            if k not in _EVENT_NON_STORED
        }
    elif label == "Object":
        expected = {
            _OBJECT_KEY_ALIASES.get(k, k): v
            for k, v in record.items()
            if k not in ("type", "id")
        }
    elif label == "Subject":
        expected = {
            _SUBJECT_KEY_ALIASES.get(k, k): v
            for k, v in record.items()
            if k not in ("type", "id")
        }
    else:
        return True
    return any(existing.get(key) != value
               for key, value in expected.items())


def _source_exists(proj: Any, url: str) -> bool:
    rows = proj.g.query(
        "MATCH (s:Source) WHERE s.url = $url OR s.id = $url "
        "RETURN count(s) AS n", params={"url": url}).result_set
    return bool(rows and rows[0][0])


def _source_id(proj: Any, url: str) -> str | None:
    rows = proj.g.query(
        "MATCH (s:Source) WHERE s.url = $url OR s.id = $url "
        "RETURN s.id LIMIT 1", params={"url": url}).result_set
    if rows and rows[0][0]:
        return str(rows[0][0])
    return None


def _same_occurrence(
    existing: Mapping[str, Any],
    record: Mapping[str, Any],
) -> bool:
    """Is the existing Event node the same occurrence as this record?

    The connector's content contract (#8010/#8019) makes the canonical fields
    converge across webhook/poll/indexer producers. A close occurrence is
    identified by its ``endedAt``; a reopen (``endedAt=None``) by
    ``observedAt`` when both carry one (a replay has the same issue
    ``updated_at``; a second reopen has a later one). A pre-existing node
    written by an older producer without ``observedAt`` matches on kind and
    ``endedAt`` so a replay never mints a duplicate beside the indexer's node.
    """
    if str(existing.get("eventKind") or "") != str(record.get("eventKind") or ""):
        return False
    rec_ended = record.get("endedAt")
    if rec_ended is not None:
        return str(existing.get("endedAt") or "") == str(rec_ended)
    ex_obs = existing.get("observedAt")
    rec_obs = record.get("observedAt")
    if ex_obs and rec_obs:
        return str(ex_obs) == str(rec_obs)
    return existing.get("endedAt") is None


def _latest_issue_transition(
    proj: Any, base: str,
) -> dict[str, Any] | None:
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH $prefix "
        "AND e.eventId <> $created_id "
        "AND e.eventKind IN ['github.issue.closed', 'github.issue.reopened'] "
        "RETURN e.eventId, e.eventKind, e.endedAt, e.observedAt",
        params={"prefix": base + "-", "created_id": base + "-created"},
    ).result_set
    if not rows:
        return None

    def _suffix_num(eid: str) -> int:
        tail = eid.rsplit("-", 1)
        if len(tail) == 2 and tail[1].isdigit():
            return int(tail[1])
        return 1

    latest = max(
        rows,
        key=lambda r: (str(r[3] or r[2] or ""), _suffix_num(str(r[0]))),
    )
    return {"eventId": str(latest[0]), "eventKind": str(latest[1])}


def _resolve_event_record(
    proj: Any,
    record: Mapping[str, Any],
    event: ConnectorEvent,
) -> tuple[dict[str, Any], bool]:
    """Resolve the eventId for a lifecycle event and whether it exists.

    Issue transitions are anchored to the graph's latest transition state, so
    a replay after an edit dedups to the existing occurrence while a genuine
    later transition gets the next monotonic ``-N`` suffix (the indexer's P1-3
    timeline rule). A frozen creation record is never mutated.
    """
    rec = dict(record)
    eid = str(rec.get("eventId") or rec.get("id") or "")
    event_kind = str(rec.get("eventKind") or event.event_kind or "")
    label, _ = _record_identity(rec)
    if label != "Event" or not eid:
        return rec, _node_exists(proj, label, eid)

    existing = _event_node(proj, eid)
    if existing is None:
        return rec, False
    if eid.endswith("-created") and event_kind in (
            "github.issue.open", "github.issue.closed"):
        base = eid[:-len("-created")]
        existing_kind = str(existing.get("eventKind") or "")
        desired = "closed" if event_kind == "github.issue.closed" else "open"
        latest = _latest_issue_transition(proj, base)
        if latest is None and existing_kind == event_kind:
            if (desired == "open"
                    or str(existing.get("endedAt") or "")
                    == str(rec.get("endedAt") or "")):
                # Frozen creation record replay (#1792 P1-2) — true no-op.
                return rec, True
            # First observed closed, then re-closed at a distinct closed_at:
            # convert into a transition instead of swallowing the occurrence.
        elif latest is not None:
            latest_state = ("closed"
                            if latest["eventKind"] == "github.issue.closed"
                            else "open")
            if latest_state == desired:
                # The graph already carries the current state (states evicted
                # while the item stayed in that state): point at the latest
                # occurrence so admission treats it as a no-op.
                rec["eventId"] = latest["eventId"]
                if rec.get("id") != latest["eventId"]:
                    rec["id"] = latest["eventId"]
                rec["eventKind"] = latest["eventKind"]
                return rec, True
        new_kind = ("github.issue.closed" if desired == "closed"
                    else "github.issue.reopened")
        suffix = "-closed" if desired == "closed" else "-reopened"
        event_kind = new_kind
        rec["eventKind"] = new_kind
        eid = base + suffix
        rec["eventId"] = eid
        if rec.get("id") != eid:
            rec["id"] = eid
        existing = _event_node(proj, eid)
        if existing is None:
            return rec, False

    if event_kind not in _ISSUE_TRANSITION_KINDS:
        return rec, True
    match = re.search(r"-(closed|reopened)(?:-\d+)?$", eid)
    if match is None:
        return rec, True
    base = eid[:match.start()]
    suffix = "-" + match.group(1)
    desired = "closed" if event_kind == "github.issue.closed" else "open"
    latest = _latest_issue_transition(proj, base)
    if latest is not None:
        latest_state = ("closed"
                        if latest["eventKind"] == "github.issue.closed"
                        else "open")
        if latest_state == desired:
            # Replay (possibly after an edit) of the latest occurrence.
            rec["eventId"] = latest["eventId"]
            if rec.get("id") != latest["eventId"]:
                rec["id"] = latest["eventId"]
            rec["eventKind"] = latest["eventKind"]
            return rec, True
    first_candidate = base + suffix
    if _event_node(proj, first_candidate) is None:
        rec["eventId"] = first_candidate
        rec["id"] = first_candidate
        return rec, False
    suffix_n = 2
    while True:
        candidate = f"{first_candidate}-{suffix_n}"
        if _event_node(proj, candidate) is None:
            rec["eventId"] = candidate
            rec["id"] = candidate
            return rec, False
        suffix_n += 1


def admit_connector_events(
    sdk: Any,
    events: Sequence[ConnectorEvent],
    *,
    coordinate_gate: Callable[[ConnectorEvent], bool] | None = None,
    admission_scope: Mapping[str, Any] | None = None,
    ledger_record: Callable[[str, str], None] | None = None,
) -> EventAdmissionReport:
    """Admit canonical connector events through the journaled SDK door.

    Every record is applied with ``sdk._apply_and_journal`` (journal first, then
    fold — the #7951 contract). Existing nodes are re-folded with
    ``journal=False`` so a replay of a previously journaled node updates
    deterministically without growing the journal or minting a second node.
    ``admission_scope`` stamps the connector tenancy fields on every record so
    the erasure sweep can find and delete event-feed-created nodes;
    ``coordinate_gate`` is the erasure control: a blocked event is withheld
    before any write.
    """
    events = tuple(events)
    if not events:
        return EventAdmissionReport()

    proj = sdk._get_proj()
    apply_and_journal = sdk._apply_and_journal

    submitted = created = deduped = withheld = 0
    records_created = records_deduped = 0
    created_ids: list[str] = []
    created_event_ids: list[str] = []
    withheld_event_ids: list[str] = []
    created_by_event: list[tuple[str, tuple[str, ...]]] = []
    touched_by_event: list[tuple[str, tuple[str, ...]]] = []

    for event in events:
        event_key = event.event_id or event.subject
        if coordinate_gate is not None and not coordinate_gate(event):
            withheld += 1
            withheld_event_ids.append(event_key)
            continue
        submitted += 1
        event_was_created = False
        event_was_existing = False
        event_created_ids: list[str] = []
        event_touched_ids: list[str] = []
        coordinate = (event.world_coordinate or event.subject
                      or event.event_id or "").strip()
        pre_source_urls: list[str] = []
        for raw_record in event.records:
            url = raw_record.get("sourceUrl")
            if (isinstance(url, str) and url.strip()
                    and url.strip() not in pre_source_urls
                    and not _source_exists(proj, url.strip())):
                pre_source_urls.append(url.strip())
        for raw_record in event.records:
            record, existed = _resolve_event_record(proj, raw_record, event)
            record = dict(record)
            if admission_scope:
                for key, value in admission_scope.items():
                    if value is not None:
                        record.setdefault(key, value)
            if coordinate:
                record.setdefault("externalCoordinate", coordinate)
            label, identity = _record_identity(record)
            if label == "Event":
                event_was_created = event_was_created or not existed
                event_was_existing = event_was_existing or existed
            record_eid = str(record.get("eventId") or "")
            frozen_history = (
                label == "Event" and existed
                and (record_eid.endswith("-created")
                     or str(record.get("eventKind") or "")
                     in _ISSUE_TRANSITION_KINDS)
            )
            if frozen_history:
                # Preserve the historical occurrence's content; only the
                # erasure-scope props may be stamped onto a pre-existing node.
                existing_props = _node_props(proj, "Event", identity) or {}
                if existing_props.get("eventKind"):
                    record["eventKind"] = existing_props["eventKind"]
                if "endedAt" in existing_props:
                    record["endedAt"] = existing_props.get("endedAt")
                if existing_props.get("observedAt") is not None:
                    record["observedAt"] = existing_props["observedAt"]
                else:
                    record.pop("observedAt", None)
            existing_scope = (_node_props(proj, "Event", identity)
                              if existed and label == "Event" else None) or {}
            scope_missing = (
                existed and label == "Event" and bool(
                    admission_scope or coordinate)
                and any(
                    existing_scope.get(k) != v
                    for k, v in {
                        **(admission_scope or {}),
                        **({"externalCoordinate": coordinate}
                           if coordinate else {}),
                    }.items()
                )
            )
            changed = (_record_changed(proj, record, label, identity)
                       if existed else True)
            if (existed and (changed or scope_missing) and identity
                    and (not frozen_history or scope_missing)):
                event_touched_ids.append(identity)
                if ledger_record is not None:
                    ledger_record(coordinate, identity)
            if not existed and identity and ledger_record is not None:
                ledger_record(coordinate, identity)
            if not frozen_history or scope_missing:
                apply_and_journal(
                    proj, record,
                    journal=(not existed) or changed or scope_missing)
            if existed:
                records_deduped += 1
            else:
                records_created += 1
                if identity:
                    created_ids.append(identity)
                    event_created_ids.append(identity)
        for url in pre_source_urls:
            sid = _source_id(proj, url)
            if sid:
                if ledger_record is not None:
                    ledger_record(coordinate, sid)
                records_created += 1
                created_ids.append(sid)
                event_created_ids.append(sid)
        created_by_event.append((event_key, tuple(event_created_ids)))
        touched_by_event.append((event_key, tuple(event_touched_ids)))
        if event_was_created:
            created += 1
            created_event_ids.append(event_key)
        elif (event_was_existing
              or any(r.get("type") == "EventRecorded"
                     for r in event.records)):
            deduped += 1
        elif event_created_ids:
            created += 1
            created_event_ids.append(event_key)
        else:
            deduped += 1

    return EventAdmissionReport(
        submitted=submitted,
        created=created,
        deduped=deduped,
        withheld=withheld,
        records_created=records_created,
        records_deduped=records_deduped,
        created_record_ids=tuple(created_ids),
        created_event_ids=tuple(created_event_ids),
        withheld_event_ids=tuple(withheld_event_ids),
        created_record_ids_by_event=tuple(created_by_event),
        touched_record_ids_by_event=tuple(touched_by_event),
    )


# ── ingress (verify -> idempotency key -> durable enqueue) ──────────────────


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value or "")
    return ""


class EventFeedIngress:
    """Authenticated webhook ingress over the durable sync queue (#7881).

    The ingress never writes the graph and never stores payload content: it
    verifies the provider delivery, derives a stable idempotency key, and
    enqueues a ``trigger='webhook'`` job on the #2639 worker. Duplicate
    deliveries are absorbed by the queue's idempotency key space.
    """

    def __init__(self, worker: Any) -> None:
        self.worker = worker

    def _resolve_adapter(self, source_type: str) -> Any:
        resolver = getattr(self.worker, "get_adapter", None)
        if callable(resolver):
            return resolver(source_type)
        adapters = getattr(self.worker, "_adapters", {}) or {}
        return adapters.get(source_type)

    def handle_webhook(
        self,
        *,
        org_id: str,
        connector_id: str,
        source_type: str,
        event_type: str,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
        body: bytes | str,
        secret: str | None = None,
        connector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        adapter = self._resolve_adapter(source_type)
        if adapter is None:
            return {
                "status_code": 404,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "unknown_connector_source_type",
            }
        verify = getattr(adapter, "verify_webhook", None)
        parse = getattr(adapter, "parse_webhook", None)
        if not callable(verify) or not callable(parse):
            return {
                "status_code": 400,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "event_adapter_lacks_webhook_support",
            }
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if not raw_body:
            return {
                "status_code": 400,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "invalid_webhook_payload",
            }
        # The signed body is the ONLY payload authority: parse from the exact
        # bytes that were verified, never from a caller-supplied dict.
        try:
            parsed_payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {
                "status_code": 400,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "invalid_webhook_payload",
            }
        if not isinstance(parsed_payload, Mapping):
            return {
                "status_code": 400,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "invalid_webhook_payload",
            }
        # Resolve the connector BEFORE verification so the adapter can use its
        # per-connector secret/config (never only a process-wide secret). A
        # lookup failure fails CLOSED (503) — GitHub retries; falling back to a
        # process-wide secret would verify a tenant's delivery with the wrong
        # key.
        if connector is None:
            cp = getattr(self.worker, "cp", None)
            if cp is not None:
                try:
                    from tortoise import supabase_control as sc
                    connector = sc.connector_by_id(
                        cp, org_id, connector_id)
                except Exception as exc:
                    _logger.warning(
                        "connector webhook lookup failed type=%s",
                        type(exc).__name__)
                    return {
                        "status_code": 503,
                        "accepted": False,
                        "enqueued": False,
                        "duplicate": False,
                        "reason": "connector_lookup_failed",
                    }
                if connector is None:
                    return {
                        "status_code": 404,
                        "accepted": False,
                        "enqueued": False,
                        "duplicate": False,
                        "reason": "connector_not_found",
                    }
                # Per-connector webhook secret lives in the encrypted
                # credential (never the public config column). Decrypt it when
                # the caller did not supply an explicit secret.
                if secret is None:
                    try:
                        row = sc.connector_by_id_with_secret(
                            cp, org_id, connector_id)
                        enc = (row or {}).get("credential_enc")
                        if enc:
                            from tortoise.crypto import decrypt_token_for
                            decrypted = decrypt_token_for(
                                str(enc), org_id=org_id,
                                table="connectors", column="credential_enc",
                            )
                            parsed_cred = json.loads(decrypted)
                            if isinstance(parsed_cred, Mapping):
                                for ck in ("webhook_secret", "webhookSecret"):
                                    cv = parsed_cred.get(ck)
                                    if isinstance(cv, str) and cv:
                                        secret = cv
                                        break
                    except Exception as exc:
                        _logger.warning(
                            "connector webhook secret decrypt failed type=%s",
                            type(exc).__name__)
        try:
            verified = bool(verify(
                headers=headers, body=raw_body, secret=secret,
                connector=connector))
        except Exception as exc:
            _logger.warning(
                "connector webhook verification failed type=%s",
                type(exc).__name__)
            verified = False
        if not verified:
            return {
                "status_code": 403,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "invalid_webhook_signature",
            }
        try:
            nudge = parse(
                event_type=event_type,
                payload=parsed_payload,
                headers=headers,
                connector=connector,
            )
        except Exception as exc:
            _logger.warning(
                "connector webhook parse failed event_type=%s type=%s",
                event_type, type(exc).__name__)
            return {
                "status_code": 400,
                "accepted": False,
                "enqueued": False,
                "duplicate": False,
                "reason": "webhook_parse_failed",
            }
        if nudge is None:
            return {
                "status_code": 200,
                "accepted": True,
                "enqueued": False,
                "duplicate": False,
                "reason": "ignored_event",
            }
        if nudge.ignored:
            return {
                "status_code": 200,
                "accepted": True,
                "enqueued": False,
                "duplicate": False,
                "reason": nudge.reason,
            }
        now_fn = getattr(self.worker, "current_time", None)
        enqueue_kwargs: dict[str, Any] = {
            "trigger": "webhook",
            "idempotency_key": nudge.queue_key,
        }
        if callable(now_fn):
            enqueue_kwargs["now"] = now_fn()
        result = self.worker.enqueue(org_id, connector_id, **enqueue_kwargs)
        reason = str(result.get("reason") or "")
        return {
            "status_code": 202 if result.get("enqueued") else 200,
            "accepted": True,
            "enqueued": bool(result.get("enqueued")),
            "duplicate": reason == "duplicate_idempotency_key",
            "reason": reason,
            "job_id": result.get("job_id"),
            "delivery_key": nudge.delivery_key,
        }

    receive_webhook = handle_webhook


def stable_delivery_key(*parts: Any) -> str:
    """Deterministic digest fallback when a provider sends no delivery header."""
    material = json.dumps(parts, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def build_connector_event_worker(cp: Any, *, sdk: Any = None,
                                 sdk_factory: Any = None,
                                 adapters: Mapping[str, Any] | None = None,
                                 **worker_kwargs: Any) -> Any:
    """Construct a durable worker with the built-in GitHub event adapter.

    The GitHub adapter is registered under the ``github`` connector source
    type; it resolves each connector's repo from its own row, so one adapter
    serves all tenants. Additional provider adapters (Linear/Slack) plug in
    through ``adapters`` without touching the shared path.
    """
    from tortoise.connectors.github import GitHubConnector
    from tortoise.connectors.sync_worker import ConnectorSyncWorker

    merged: dict[str, Any] = {"github": GitHubConnector()}
    if adapters:
        merged.update(adapters)
    return ConnectorSyncWorker(
        cp, sdk=sdk, sdk_factory=sdk_factory, adapters=merged,
        **worker_kwargs,
    )
