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
from dataclasses import dataclass, field, replace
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
        return (self.idempotency_key
                or f"{self.provider}:webhook:{self.event_type}:{self.delivery_key}")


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


def _issue_object_state(proj: Any, record: Mapping[str, Any],
                        base: str) -> bool | None:
    """Return True=closed / False=open for the issue's live Object, or None."""
    oid = str(record.get("targetObjectId") or base)
    rows = proj.g.query(
        "MATCH (o:Object {id:$id}) RETURN o.isClosed, o.pipelineSlot, "
        "o.pipelineStageId, o.status", params={"id": oid},
    ).result_set
    if not rows:
        return None
    row = rows[0]
    if (row[0] is True or str(row[1] or "") == "terminal"
            or str(row[2] or "") == "done" or str(row[3] or "") == "closed"):
        return True
    if (row[0] is False or str(row[1] or "") == "active"
            or str(row[2] or "") == "in_progress"
            or str(row[3] or "") == "open"):
        return False
    return None


def _issue_transition_rows(proj: Any, base: str) -> list[dict[str, Any]]:
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.eventId STARTS WITH $prefix "
        "AND e.eventId <> $created_id "
        "AND e.eventKind IN ['github.issue.closed', 'github.issue.reopened'] "
        "RETURN e.eventId, e.eventKind, e.endedAt, e.observedAt",
        params={"prefix": base + "-", "created_id": base + "-created"},
    ).result_set
    return [
        {"eventId": str(r[0]), "eventKind": str(r[1]),
         "endedAt": r[2], "observedAt": r[3] if len(r) > 3 else None}
        for r in rows
    ]


def _transition_suffix_num(event_id: str) -> int:
    tail = event_id.rsplit("-", 1)
    if len(tail) == 2 and tail[1].isdigit():
        return int(tail[1])
    return 1


def _parse_iso(value: Any) -> Any:
    from datetime import UTC, datetime
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _transition_time(row: Mapping[str, Any]) -> str:
    return str(row.get("observedAt") or row.get("endedAt") or "")


def _stale_reopen_match(
    proj: Any, base: str, record: Mapping[str, Any],
) -> str | None:
    """Reuse an existing open/reopened occurrence for a stale cursor replay.

    A replay from an older cursor carries an open item whose observedAt is
    strictly before a close that already happened later. Without this check
    the later-close graph looks closed and the replay would mint a spurious
    ``-reopened-2`` and flip the Object back open.
    """
    rows = _lifecycle_rows(proj, base)
    closed_rows = [r for r in rows
                   if r["eventKind"] == "github.issue.closed"]
    if not closed_rows:
        return None
    latest_close = max(closed_rows, key=_row_occurrence_key)
    close_ts = _transition_time(latest_close)
    incoming = str(record.get("observedAt") or record.get("endedAt") or "")
    if not close_ts or not incoming:
        return None
    ld, rd = _parse_iso(incoming), _parse_iso(close_ts)
    if ld is not None and rd is not None:
        if not (ld < rd):
            return None
    elif not (str(incoming) < str(close_ts)):
        return None
    reopened_rows = [r for r in rows
                     if r["eventKind"] == "github.issue.reopened"]
    if reopened_rows:
        latest_reopen = max(
            reopened_rows, key=lambda r: _transition_suffix_num(r["eventId"]))
        return str(latest_reopen["eventId"])
    created = _event_node(proj, base + "-created")
    if created is not None and str(created.get("eventKind") or "") in (
            "github.issue.open", "github.issue.closed"):
        return base + "-created"
    return None


def _event_is_stale_lifecycle(proj: Any, event: ConnectorEvent) -> bool:
    """True when this event replays an issue lifecycle occurrence that a later
    close has already superseded (stale cursor snapshot)."""
    for raw in event.records:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("eventKind") or "")
        if not kind.startswith("github.issue."):
            continue
        eid = str(raw.get("eventId") or raw.get("id") or "")
        match = re.search(r"-(created|closed|reopened)(?:-\d+)?$", eid)
        if match is None:
            continue
        base = eid[:match.start()]
        rows = _lifecycle_rows(proj, base)
        latest = _latest_lifecycle_row(rows)
        if latest is None:
            continue
        latest_ts = _transition_time(latest)
        incoming = str(raw.get("observedAt") or raw.get("endedAt")
                       or event.occurred_at or "")
        if not latest_ts or not incoming:
            continue
        ld, rd = _parse_iso(incoming), _parse_iso(latest_ts)
        if ld is not None and rd is not None:
            if ld < rd:
                return True
        elif str(incoming) < str(latest_ts):
            return True
    return False


def _lifecycle_rows(proj: Any, base: str) -> list[dict[str, Any]]:
    """All lifecycle occurrences for an issue, including a closed/open
    ``-created`` record (a first-observed closed issue has no ``-closed``)."""
    rows = _issue_transition_rows(proj, base)
    created = _event_node(proj, base + "-created")
    if (created is not None
            and str(created.get("eventKind") or "") in (
                "github.issue.open", "github.issue.closed")):
        rows.append({
            "eventId": base + "-created",
            "eventKind": str(created.get("eventKind") or ""),
            "endedAt": created.get("endedAt"),
            "observedAt": created.get("observedAt"),
        })
    return rows


def _row_occurrence_key(row: Mapping[str, Any]) -> Any:
    from datetime import UTC, datetime
    ts = _parse_iso(_transition_time(row)) or datetime.min.replace(tzinfo=UTC)
    eid = str(row.get("eventId") or "")
    suffix = eid.rsplit("-", 1)
    num = int(suffix[1]) if len(suffix) == 2 and suffix[1].isdigit() else 1
    return (ts, num)


def _latest_lifecycle_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    return max(rows, key=_row_occurrence_key)


def _event_is_stale_pr(proj: Any, event: ConnectorEvent) -> bool:
    """True when a PR EventRecorded regresses the Event node's current state
    (PRs share one deterministic eventId across state changes). Older
    snapshots are stale, and github.pr.merged is terminal regardless of tie."""
    for raw in event.records:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("eventKind") or "")
        if not kind.startswith("github.pr."):
            continue
        eid = str(raw.get("eventId") or raw.get("id") or "")
        existing = _event_node(proj, eid)
        if existing is None:
            continue
        existing_kind = str(existing.get("eventKind") or "")
        # github.pr.merged is terminal: an older/non-merged snapshot must
        # never regress it, even when second-precision timestamps tie.
        if (existing_kind == "github.pr.merged"
                and kind != "github.pr.merged"):
            return True
        existing_ts = str(existing.get("observedAt")
                         or existing.get("endedAt") or "")
        incoming = str(raw.get("observedAt") or raw.get("endedAt")
                       or event.occurred_at or "")
        if existing_ts and incoming:
            ld, rd = _parse_iso(incoming), _parse_iso(existing_ts)
            if ld is not None and rd is not None:
                if ld < rd:
                    return True
            elif incoming < existing_ts:
                return True
    return False


_TRELLO_CARD_CREATED = "trello.card.created"
_TRELLO_CARD_UPDATED = "trello.card.updated"
_TRELLO_CARD_MOVED = "trello.card.moved"
_TRELLO_CARD_ARCHIVED = "trello.card.archived"
_TRELLO_CARD_RESTORED = "trello.card.restored"
_TRELLO_CARD_DELETED = "trello.card.deleted"
_TRELLO_CARD_CLOSED_KINDS = frozenset({
    _TRELLO_CARD_ARCHIVED, _TRELLO_CARD_DELETED,
})


def _carry_trello_event_kind(proj: Any,
                             event: ConnectorEvent) -> ConnectorEvent:
    """Reconcile a cursor-less Trello replay with the live Event it re-offers.

    A card reuses ONE deterministic Event id (``trello-card-{cardId}``) across
    its whole lifecycle. A cursor reset (reconnect / credential rotation)
    leaves the next poll no predecessor to diff against, so every card is
    re-offered as ``trello.card.created`` while the Object payload is the
    card's CURRENT state. The Object must still fold, but blindly copying the
    old Event kind would contradict the incoming state (an open card labelled
    archived forever, or an archive mislabelled as an edit) and blindly
    applying the replay would relabel the Event ``created`` and drift its
    ``endedAt`` to the reconnect time.

    So derive the Event kind from the live Event kind + the incoming
    ``itemState.closed`` and keep the established ``endedAt`` whenever the
    resulting kind is still closed. A ``deleted`` record carries only opaque
    cursor fields, so it inherits the live Event's display ``object`` and
    ``startedAt`` instead of overwriting them.
    """
    records: list[Mapping[str, Any]] | None = None
    carried_kind = event.event_kind
    for index, raw in enumerate(event.records):
        if not isinstance(raw, Mapping):
            continue
        kind_in = str(raw.get("eventKind") or "")
        if not kind_in.startswith("trello.card."):
            continue
        eid = str(raw.get("eventId") or raw.get("id") or "")
        existing = _event_node(proj, eid)
        if existing is None:
            continue
        existing_kind = str(existing.get("eventKind") or "")
        existing_ended = existing.get("endedAt")

        if kind_in == _TRELLO_CARD_DELETED:
            props = _node_props(proj, "Event", eid) or {}
            patched = dict(raw)
            changed = False
            if props.get("object") and patched.get("object") != props["object"]:
                patched["object"] = props["object"]
                changed = True
            if (not str(patched.get("startedAt") or "")
                    and props.get("startedAt")):
                patched["startedAt"] = props["startedAt"]
                changed = True
            if changed:
                if records is None:
                    records = [r for r in event.records]
                records[index] = patched
            continue

        if kind_in != _TRELLO_CARD_CREATED:
            # A card that is ALREADY closed keeps its archive instant across
            # later edits and moves on the cursor-present path too: those
            # arrive as `updated`/`moved` with endedAt = the poll's now, which
            # would otherwise overwrite the closed instant every poll.
            if raw.get("endedAt") is not None and existing_ended:
                if records is None:
                    records = [r for r in event.records]
                patched = dict(raw)
                patched["endedAt"] = existing_ended
                records[index] = patched
            continue
        if not existing_kind:
            continue
        item_state = raw.get("itemState")
        if isinstance(item_state, Mapping) and "closed" in item_state:
            incoming_closed = bool(item_state.get("closed"))
        else:
            incoming_closed = bool(raw.get("endedAt"))
        was_closed = existing_kind in _TRELLO_CARD_CLOSED_KINDS
        existing_ended_set = (existing_ended is not None
                              and str(existing_ended) != "")
        if was_closed:
            if incoming_closed:
                # A live card cannot be `deleted`: the replay's closed state
                # reconciles to archived (the cursor path does the same).
                new_kind = (_TRELLO_CARD_ARCHIVED
                            if existing_kind == _TRELLO_CARD_DELETED
                            else existing_kind)
                new_ended = existing_ended or raw.get("endedAt")
            else:
                new_kind, new_ended = _TRELLO_CARD_RESTORED, None
        elif existing_kind == _TRELLO_CARD_CREATED and existing_ended_set:
            # First-observed-closed card (created + endedAt): still closed keeps
            # the original instant; now open is a restore.
            if incoming_closed:
                new_kind, new_ended = existing_kind, existing_ended
            else:
                new_kind, new_ended = _TRELLO_CARD_RESTORED, None
        elif incoming_closed:
            new_kind = _TRELLO_CARD_ARCHIVED
            new_ended = existing_ended or raw.get("endedAt")
        elif existing_ended_set:
            new_kind, new_ended = _TRELLO_CARD_RESTORED, None
        else:
            new_kind, new_ended = existing_kind, existing_ended
        if records is None:
            records = [r for r in event.records]
        patched = dict(raw)
        patched["eventKind"] = new_kind
        patched["endedAt"] = new_ended
        records[index] = patched
        carried_kind = new_kind
    if records is None:
        return event
    if carried_kind != event.event_kind:
        # Keep the envelope consistent with the reconciled record: any
        # consumer of `event_kind` (metrics/ledger) must see the same
        # transition the graph writes, and the signature must not claim the
        # superseded kind.
        old_kind = event.event_kind or ""
        signature = event.signature
        if signature:
            tail = (signature.split("|", 1)[1]
                    if "|" in signature and signature.startswith(old_kind)
                    else signature)
            signature = f"{carried_kind}|{tail}"
        return replace(event, records=tuple(records),
                       event_kind=carried_kind, signature=signature)
    return replace(event, records=tuple(records))


def _latest_transition_of_kind(
    proj: Any, base: str, event_kind: str,
) -> dict[str, Any] | None:
    rows = [r for r in _issue_transition_rows(proj, base)
            if r["eventKind"] == event_kind]
    if not rows:
        return None
    return max(rows, key=lambda r: _transition_suffix_num(r["eventId"]))


def _closed_occurrence(
    proj: Any, base: str, ended_at: Any, created: Mapping[str, Any],
) -> str | None:
    if (str(created.get("eventKind") or "") == "github.issue.closed"
            and str(created.get("endedAt") or "") == str(ended_at or "")):
        return f"{base}-created"
    for row in _issue_transition_rows(proj, base):
        if (row["eventKind"] == "github.issue.closed"
                and str(row["endedAt"] or "") == str(ended_at or "")):
            return row["eventId"]
    return None


def _next_free_transition_id(proj: Any, base: str, suffix: str) -> str:
    first = base + suffix
    if _event_node(proj, first) is None:
        return first
    n = 2
    while _event_node(proj, f"{first}-{n}") is not None:
        n += 1
    return f"{first}-{n}"


def _set_event_id(rec: dict[str, Any], event_id: str,
                  event_kind: str | None = None) -> dict[str, Any]:
    rec["eventId"] = event_id
    rec["id"] = event_id
    if event_kind is not None:
        rec["eventKind"] = event_kind
    return rec


def _resolve_event_record(
    proj: Any,
    record: Mapping[str, Any],
    event: ConnectorEvent,
) -> tuple[dict[str, Any], bool]:
    """Resolve the eventId for a lifecycle event and whether it exists.

    Issue transitions dedup against the graph's live Object state and the
    occurrence's stable fields (close ``endedAt``; open is idempotent when the
    graph is already open), not producer timestamps. A genuine later transition
    gets the next monotonic ``-N`` suffix; a frozen creation record is never
    mutated.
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
        desired_closed = event_kind == "github.issue.closed"
        if desired_closed:
            match = _closed_occurrence(proj, base, rec.get("endedAt"), existing)
            if match is not None:
                if match == eid:
                    return rec, True
                _set_event_id(rec, match, "github.issue.closed")
                return rec, True
        else:
            graph_closed = _issue_object_state(proj, rec, base)
            reopened = _latest_transition_of_kind(
                proj, base, "github.issue.reopened")
            if str(existing.get("eventKind") or "") == "github.issue.open":
                if graph_closed is not True:
                    return rec, True
                stale = _stale_reopen_match(proj, base, rec)
                if stale is not None:
                    return rec, True
            elif reopened is not None and graph_closed is False:
                _set_event_id(rec, reopened["eventId"],
                              "github.issue.reopened")
                return rec, True
            elif graph_closed is True:
                stale = _stale_reopen_match(proj, base, rec)
                if stale is not None:
                    _set_event_id(rec, stale, "github.issue.reopened")
                    return rec, True
        new_kind = ("github.issue.closed" if desired_closed
                    else "github.issue.reopened")
        suffix = "-closed" if desired_closed else "-reopened"
        _set_event_id(rec, _next_free_transition_id(proj, base, suffix),
                      new_kind)
        return rec, False

    if event_kind not in _ISSUE_TRANSITION_KINDS:
        return rec, True
    match = re.search(r"-(closed|reopened)(?:-\d+)?$", eid)
    if match is None:
        return rec, True
    base = eid[:match.start()]
    desired_closed = event_kind == "github.issue.closed"
    if desired_closed:
        if (str(existing.get("eventKind") or "") == "github.issue.closed"
                and str(existing.get("endedAt") or "")
                == str(rec.get("endedAt") or "")):
            return rec, True
        created_node = _event_node(proj, base + "-created") or {}
        found = _closed_occurrence(
            proj, base, rec.get("endedAt"), created_node)
        if found is not None:
            _set_event_id(rec, found, "github.issue.closed")
            return rec, True
        _set_event_id(
            rec,
            _next_free_transition_id(proj, base, "-closed"),
            "github.issue.closed",
        )
        return rec, False
    graph_closed = _issue_object_state(proj, rec, base)
    reopened = _latest_transition_of_kind(
        proj, base, "github.issue.reopened")
    if reopened is not None and graph_closed is not True:
        _set_event_id(rec, reopened["eventId"], "github.issue.reopened")
        return rec, True
    if graph_closed is True:
        stale = _stale_reopen_match(proj, base, rec)
        if stale is not None:
            _set_event_id(rec, stale, "github.issue.reopened")
            return rec, True
    _set_event_id(
        rec,
        _next_free_transition_id(proj, base, "-reopened"),
        "github.issue.reopened",
    )
    return rec, False


def _bind_connector_events(proj, events: Sequence[ConnectorEvent],
                           scope: Mapping[str, Any] | None) -> tuple[ConnectorEvent, ...]:
    """Bind once, before the worker gates, journals or compensates a batch."""
    from tortoise.github_identity import bind_records, issue_bindings

    events = tuple(events)
    bindings = issue_bindings(
        proj, (r["targetObjectId"] for e in events if e.provider == "github"
               for r in e.records if r.get("sourceKind") == "github_issue"
               and r.get("targetObjectId")), scope)
    bound = []
    for event in events:
        if event.provider == "github" and event.event_kind.startswith("github.issue."):
            records = tuple(dict(r) for r in event.records)
            bind_records(bindings, records)
            for record in records:
                if record.get("sourceKind") != "github_issue" or not record.get("targetObjectId"):
                    continue
                stored = bindings[record["targetObjectId"].lower()]
                coordinate = stored.get("externalCoordinate") or record["subject"]
                if coordinate.lower() != record["subject"].lower():
                    raise ValueError("Conflicting GitHub issue coordinate")
                event = replace(
                    event, records=records, event_id=record["eventId"], subject=record["subject"],
                    world_coordinate=coordinate,
                    delivery_key=event.delivery_key.replace(
                        f"poll:{event.event_id}:", f"poll:{record['eventId']}:", 1))
                break
        bound.append(event)
    return tuple(bound)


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

    return _admit_bound_events(
        sdk, _bind_connector_events(sdk._get_proj(), events, admission_scope),
        coordinate_gate=coordinate_gate, admission_scope=admission_scope,
        ledger_record=ledger_record)


def _admit_bound_events(
    sdk: Any, events: Sequence[ConnectorEvent], *,
    coordinate_gate: Callable[[ConnectorEvent], bool] | None,
    admission_scope: Mapping[str, Any] | None,
    ledger_record: Callable[[str, str], None] | None,
) -> EventAdmissionReport:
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
        event = _carry_trello_event_kind(proj, event)
        stale_replay = (
            _event_is_stale_lifecycle(proj, event)
            or _event_is_stale_pr(proj, event)
        )
        created_event_id = ""
        event_was_existing = False
        event_created_ids: list[str] = []
        event_touched_ids: list[str] = []
        coordinate = (event.world_coordinate or event.subject
                      or event.event_id or "").strip()
        pre_source_urls: list[str] = []
        if not stale_replay:
            for raw_record in event.records:
                url = raw_record.get("sourceUrl")
                if (isinstance(url, str) and url.strip()
                        and url.strip() not in pre_source_urls
                        and not _source_exists(proj, url.strip())):
                    pre_source_urls.append(url.strip())
        for raw_record in event.records:
            record, existed = _resolve_event_record(proj, raw_record, event)
            record = dict(record)
            label, identity = _record_identity(record)
            if stale_replay:
                # A stale replay must not drift canonical state or journal;
                # its Event dedups against the live occurrence and never
                # reports a created Event.
                if label == "Event":
                    event_was_existing = True
                    records_deduped += 1
                continue
            if label != "Subject":
                if admission_scope:
                    for key, value in admission_scope.items():
                        if value is not None:
                            record.setdefault(key, value)
                if coordinate:
                    record.setdefault("externalCoordinate", coordinate)
            if label == "Event":
                if not existed:
                    created_event_id = identity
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
                scope_keys = set(admission_scope or {})
                scope_keys.add("externalCoordinate")
                skip_keys = scope_keys | {"type", "id", "eventId"}
                for key in list(record.keys()):
                    if key in skip_keys:
                        continue
                    if key in existing_props:
                        record[key] = existing_props[key]
                    elif key != "eventKind":
                        record.pop(key, None)
                if existing_props.get("eventKind"):
                    record["eventKind"] = existing_props["eventKind"]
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
                    and label != "Subject"
                    and (not frozen_history or scope_missing)):
                event_touched_ids.append(identity)
                if ledger_record is not None:
                    ledger_record(coordinate, identity)
            if (not existed and identity and ledger_record is not None
                    and label != "Subject"):
                ledger_record(coordinate, identity)
            preserve_existing_subject = label == "Subject" and existed
            if (not preserve_existing_subject
                    and (not frozen_history or scope_missing)):
                apply_and_journal(
                    proj, record,
                    journal=(not existed) or changed or scope_missing)
            if existed:
                records_deduped += 1
            else:
                records_created += 1
                if identity and label != "Subject":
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
        if created_event_id:
            created += 1
            created_event_ids.append(created_event_id)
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
        cp = getattr(self.worker, "cp", None)
        if connector is None and cp is not None:
            try:
                from tortoise import supabase_control as sc
                connector = sc.connector_by_id(cp, org_id, connector_id)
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
        if cp is not None and connector is not None and secret is None:
            # Per-connector webhook secret lives in the encrypted credential
            # (never the public config column). Decrypt it when the caller did
            # not supply an explicit secret (even when connector was passed).
            from tortoise import supabase_control as sc
            try:
                row = sc.connector_by_id_with_secret(
                    cp, org_id, connector_id) or connector
            except Exception as exc:
                _logger.warning(
                    "connector webhook secret lookup failed type=%s",
                    type(exc).__name__)
                return {
                    "status_code": 503,
                    "accepted": False,
                    "enqueued": False,
                    "duplicate": False,
                    "reason": "connector_lookup_failed",
                }
            enc = row.get("credential_enc")
            if enc:
                try:
                    from tortoise.crypto import decrypt_token_for
                    decrypted = decrypt_token_for(
                        str(enc), org_id=org_id,
                        table="connectors", column="credential_enc",
                    )
                except Exception as exc:
                    _logger.warning(
                        "connector webhook secret decrypt failed type=%s",
                        type(exc).__name__)
                    return {
                        "status_code": 503,
                        "accepted": False,
                        "enqueued": False,
                        "duplicate": False,
                        "reason": "connector_secret_decrypt_failed",
                    }
                parsed_cred = None
                try:
                    parsed_cred = json.loads(decrypted)
                except (ValueError, TypeError):
                    parsed_cred = None
                if isinstance(parsed_cred, Mapping):
                    for ck in ("webhook_secret", "webhookSecret"):
                        cv = parsed_cred.get(ck)
                        if isinstance(cv, str) and cv:
                            secret = cv
                            break
                if secret is None:
                    # A connector credential exists but carries no webhook
                    # secret: fail closed rather than accepting a deployment-
                    # wide secret for a tenant connector.
                    secret = ""
        effective_source_type = (
            str(connector.get("source_type") or "")
            if isinstance(connector, Mapping) else ""
        ) or source_type
        adapter = self._resolve_adapter(effective_source_type)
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
    """Construct a durable worker with the built-in provider adapters.

    The GitHub and Trello adapters are registered under their connector source
    types; each resolves its target scope from the connector row, so one
    adapter serves all tenants. Additional provider adapters (Linear/Slack)
    plug in through ``adapters`` without touching the shared path.
    """
    from tortoise.connectors.github import GitHubConnector
    from tortoise.connectors.notion import NotionSyncAdapter
    from tortoise.connectors.sync_worker import ConnectorSyncWorker
    from tortoise.connectors.trello import TrelloConnector

    # `github` implements the event-feed adapter (poll_events); `notion`
    # (#18082) implements the item sync adapter (poll -> SyncBatch of
    # provenance-backed ConnectorSyncItems). The worker branches per adapter
    # on poll_events, so both ride the same queue/lease/cursor seam.
    merged: dict[str, Any] = {
        "github": GitHubConnector(),
        "notion": NotionSyncAdapter(),
        # #18052: Trello cards mirror into core:WorkItem via poll_events.
        "trello": TrelloConnector(),
    }
    if adapters:
        merged.update(adapters)
    return ConnectorSyncWorker(
        cp, sdk=sdk, sdk_factory=sdk_factory, adapters=merged,
        **worker_kwargs,
    )
