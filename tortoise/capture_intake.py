"""#14342: the capture INTAKE queue — accepted work that is not yet processed.

## The defect this module removes

`POST /v1/sessions` reserves one of `hosted_api._CAPTURE_MAX_IN_FLIGHT` capture
slots at ADMISSION and **refuses** the request over that ceiling:

    {"code":"capture_capacity_saturated","in_flight":8,"limit":8,"retry_after":30}   (429)

Every refusal pushed the turn back onto the client, and the client's second
producer (`agent-infra/extensions/reflect-hook.ts`) parked a recovery copy in
`~/.tortoise/session-events/` — a folder nothing ever drained: 106 MB / 22
day-files / 17 894 records, measured on the owner's box 2026-11-25 (#14342).
That folder is not a duplicate store; **it is the failure parking lot**, and its
size is the size of the refusal.

For a background memory product, refusing an agent's turn is the one thing that
must never happen: the agent has already moved past the turn and cannot retry it.

## ⛔ WHERE THE TEXT LIVES — the placement rule, and it is not negotiable

**No turn's text is ever written to FalkorDB.** The queue row is an INDEX; the
conversation body is a file on the tenant's staged volume, and the row carries
only a POINTER plus a FINGERPRINT:

    row  : item_id, org_id, graph, session_id, staged_path, content_sha256,
           enqueued_at, attempts, state, last_error, failed_at, rearms
    body : <stage root>/<org dir>/<item_id>.body      (staged, never in a graph)

This is `docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 (owner, 2026-10-08:
*Postgres is the system of record; FalkorDB is a derived hot cache*) and §9.1
(owner, 2026-09-23: *"the narrative is not something we're suggesting to store in
the graph (same as raw) but store in supabase"* — where "supabase" means the
DATABASE, not the object bucket, and where the shipped state of #10000/#10017 is
recorded as *"0 turn nodes and no node carrying a turn's text"*).

⛔ **WHY THE EARLIER REVISION OF THIS MODULE WAS WRONG, SAID PLAINLY (#14707
review P1-a).** It stored `payload = body.model_dump(mode="json")` — every
`conversation[].content` — as `i.payload` on a `:CaptureIntake` node, and claimed
the row was therefore "durable under §2.0". Both halves were false. FalkorDB is
the **RAM-resident** layer, so at the plan's own ~2.5 MB/row bound the measured
908-row backlog of 2026-11-21 was up to **~2.3 GB of raw transcript in the hot
cache** — the exact hazard the capacity refusal at `hosted_api.py`'s
`_CAPTURE_MAX_IN_FLIGHT` comment exists to avoid ("~2 MBs on a 4 GB VM"). And a
row in the graph is not in the record: `tortoise-rebuild` replays the JOURNAL, no
journal record describes this node, so a documented recovery path DROPPED every
queued row while the client had already pruned its spool entry on our 2xx.

⛔ **THE PLACEMENT IS A PRODUCT RULE, NOT AN OPERATIONAL ONE.** Tortoise ships
hosted AND self-hosted. On self-hosted the CUSTOMER pays for the RAM, on hardware
we do not control, so a graph-inflation regression is invisible to us until they
hit it. A rule enforced only on the hosted tier would ship a defect that surfaces
in the customer's own deployment — which is why it lives here, in code that runs
in both.

**The staging shape is `batch_ingest.stage_text`'s** (`tortoise/batch_ingest.py`,
`stage_text` — atomic tmp + `os.replace`, both path components PROVEN to resolve
inside the base by `tortoise.security.resolve_under_base`, one file per item).
That module is the correct precedent for keeping text OUT of the graph, and this
module copies the shape rather than inventing a second one. ⚠️ It is the SHAPE
that is copied, not the directory: batch bodies are documents staged under
`_batches/`, and a capture body is not a document, so it stages under
`_capture_intake/` with the same containment proof and the same atomic write.

## The four invariants, all enforced HERE rather than by a caller

1. ⛔ **ASSUME-ACCEPTED MEANS RECORDED.** `accept()` returns only after (a) the
   body is on disk AND (b) the row exists in the store. A failure to write either
   is RAISED — never swallowed into a would-be success — because the caller
   answers 2xx on the strength of it. The client treats any 2xx as filed and may
   prune its spool entry, so a body or row that did not land is a destroyed turn
   (#10479).
2. ⛔ **NO DEPTH CEILING EVER DROPS WORK.** `CAPTURE_QUEUE_MAX_DEPTH` is a
   **PUBLISHING** threshold, not a refusal and not a pacer: at or above it the
   queue still accepts and the condition is published on the 202's `intake`
   block (`depth`, `over_depth`, `position` — see `_capture_intake_ack`).
   ⛔ `stats()` is this module's own accessor for those numbers; it is NOT wired
   into `/health`, which publishes the counters only, because a deploy-wide depth
   would have to scan every tenant's graph on a health path that collects no I/O
   (plan §6 records that withdrawal). What bounds intake GROWTH is the door's per-org ingest
   window (`commit_ingest_admit`, charged before the accept — see
   `hosted_api._capture_accept_into_intake`'s caller), not this number. The
   ceiling exists so an operator can SEE a stuck drain instead of discovering
   it from a 106 MB folder.
3. ⛔ **A CLAIMED ITEM IS NEVER LOST BY THE CLAIM.** Claiming is a state
   transition inside one statement (`queued` → `extracting`); an item whose
   worker died is reclaimed by `reclaim_stale()` after
   `CAPTURE_INTAKE_RECLAIM_AFTER_S` — the same lease shape the drain claim uses
   on the client (`tortoise/drain_claim.py`), and for the same reason: a crash
   must not convert an accepted turn into a missing one.
4. ⛔ **EXHAUSTION AND PARKING ARE NOT DELETION, AND NEITHER IS TERMINAL.**
   Past `CAPTURE_INTAKE_MAX_ATTEMPTS` the item moves to `failed`; a VERDICT about
   the org (402 quota, 409 recording-off, 422) parks it there immediately. In
   both cases the row STAYS in the store with its last error, and
   `rearm_failed()` puts it back in the queue after a backoff — because those
   refusals are CONDITIONS that change, and the client has already pruned its
   copy, so a terminal park is a lost conversation (#14707 review P1-b). The
   row is not deleted until the capture path reports a terminal outcome.

## What this module deliberately does NOT do

* It does not extract, embed, or write memory. The body is handed back verbatim
  to the capture path; this module has no opinion about its content.
* It does not delete anything on `accept`, `claim` or `fail`. `finish()` is the
  only row deletion, and it runs only after the capture path reported a terminal
  outcome.
* It stores NO credential — not in the row and not in the staged body. The
  envelope carries `org_id`, the resolved graph name, and the two control-plane
  graph ids the accepting request's own tenancy resolver answered
  (`graph_id`, `default_graph_id` — the org-field whitelist D5 records); the
  worker's drain binds its record tenant from those, because a background sweep
  has no credential to re-resolve against (#14707 review P1). No key, token or
  hash is ever copied to disk or to a graph.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

__all__ = [
    "CAPTURE_INTAKE_LABEL",
    "CAPTURE_INTAKE_MAX_ATTEMPTS",
    "CAPTURE_INTAKE_REARM_AFTER_S",
    "CAPTURE_INTAKE_REARM_BATCH",
    "CAPTURE_INTAKE_RECLAIM_AFTER_S",
    "CAPTURE_INTAKE_STAGE_SUBDIR",
    "CAPTURE_QUEUE_MAX_DEPTH",
    "CaptureIntake",
    "CaptureIntakeItem",
    "GraphIntakeStore",
    "IntakeCounters",
    "IntakeState",
    "IntakeStoreUnavailable",
    "MemoryIntakeStore",
    "RecordIntakeStore",
    "StagedBodyUnavailable",
    "capture_intake_stage_root",
    "enrol_staged_bodies",
    "item_id_for",
    "read_staged_meta",
    "staged_body_paths",
]


#: The record label of one accepted-but-unprocessed capture. A dedicated label
#: (rather than a flag on `:Session`) because the queue's lifecycle is NOT the
#: session's: a session can be captured once and queued many times (a TRUE
#: retry), and a queued item can be dropped after its session was already
#: recorded — the two must be countable independently.
CAPTURE_INTAKE_LABEL = "CaptureIntake"

#: The subdirectory of the tenant's storage root the capture BODIES are staged
#: in. Bodies never touch a graph (see the placement block above), so this
#: directory is the durable copy of every accepted-but-unprocessed turn.
CAPTURE_INTAKE_STAGE_SUBDIR = "_capture_intake"

#: How many times a drain may attempt one item before it is parked as `failed`.
#: Small on purpose: the capture path's own retry semantics are `capture_key`
#: idempotency plus the #2335 TRUE-retry lane, so an item that fails this many
#: times is a systemic fault (a broken graph handle, a bad body), not
#: transient contention. Parking it keeps it VISIBLE — and, since #14707's
#: review, `rearm_failed` brings it back rather than ending its life.
CAPTURE_INTAKE_MAX_ATTEMPTS = 5

#: How long a claim may sit before another drain may take it over. Generous:
#: one capture is ~19 s of model calls on a 4-core box, and the reclaim window
#: must exceed the longest legitimate capture by a wide margin or a healthy
#: drain's own item would be stolen mid-flight.
CAPTURE_INTAKE_RECLAIM_AFTER_S = 900.0

#: How long a PARKED (`failed`) item waits before `rearm_failed` puts it back in
#: the queue. ⛔ Parking is a VISIBILITY state, not a verdict on the
#: conversation's life (#14707 review P1-b): the parked classes are org
#: CONDITIONS — 402 quota, 409 recording-off, 400 turn cap, 422 — and every one
#: of them changes. The client has already pruned its spool copy on our 202, so
#: a terminal park is a permanently lost turn.
CAPTURE_INTAKE_REARM_AFTER_S = 1800.0

#: The SECOND re-arm tier: after `_REARM_FAST_TIERS` re-arms an item parks for
#: this long instead. A condition that has survived several re-arms is either
#: still true (the org is still over quota next month) or the item can never
#: pass — either way, retrying it every 30 minutes re-burns a model call per
#: pass for no gain. The row is never dropped: it stays `failed` and visible.
CAPTURE_INTAKE_REARM_SLOW_AFTER_S = 21600.0

#: How many re-arms run on the FAST tier before an item drops to the slow one.
CAPTURE_INTAKE_REARM_FAST_TIERS = 3

#: How many PARKED rows one re-arm pass may put back in the queue. A boot/sweep
#: must not re-arm an entire backlog in one statement (#16514): a tenant with
#: hundreds of parked rows re-armed at once burned the shared burst credits and
#: drained them item-by-item against the same org-wide refusal.
CAPTURE_INTAKE_REARM_BATCH = 16


# #17817 (Task 7 / AT4): the BOUNDED recovery SLICE.
#
# A recovery slice is one bounded increment of index rebuild: it must finish in
# a couple of seconds so the sweep can re-slice at the fast cadence under
# healthy recovery, instead of the 60 s pass that made a large surviving
# backlog take tens of minutes to enumerate. Every cap below
# is a hard per-slice bound; the cursor persists across slices AND restarts so
# successive slices make forward progress over a backlog larger than one cap.
CAPTURE_RECOVERY_MAX_ENROLL = 256      # rows a slice may write
CAPTURE_RECOVERY_MAX_SCAN = 1024       # staged bodies a slice may examine
CAPTURE_RECOVERY_MAX_HEADER_BYTES = 64 * 1024   # header bytes read per file
CAPTURE_RECOVERY_MAX_HASH_BYTES = 64 * 1024 * 1024  # bytes hashed per slice
CAPTURE_RECOVERY_MAX_DB_ROWS = 256     # index rows read per slice query
CAPTURE_RECOVERY_MAX_WALL_S = 2.0      # wall-clock budget per slice
#: How many blocked bodies the cursor remembers before rewinding to the
#: earliest dropped one. Bounded so the cursor file cannot grow without
#: limit (#17882 review P1).
_DEFERRED_KEEP_MAX = 8192


def _log_warning_deferred_overflow(total: int, kept: int) -> None:
    """Surface a deferred-memory overflow (never silent)."""
    logging.getLogger(__name__).warning(
        "capture recovery deferred backlog overflow: %s blocked bodies, "
        "remembering %s — the rest are re-discovered on the next full walk",
        total, kept)


def rearm_delay_s(rearms: int) -> float:
    """How long a parked row with this many re-arms waits before `rearm_failed`.

    ⛔ TWO TIERS, NOT A DOUBLING CURVE (#14707 review): the first
    `CAPTURE_INTAKE_REARM_FAST_TIERS` re-arms wait `CAPTURE_INTAKE_REARM_AFTER_S`
    (30 min) and every later one waits `CAPTURE_INTAKE_REARM_SLOW_AFTER_S` (6 h)
    — a single 12x step straight to the slow tier. The wait is measured from the
    row's `failed_at`. Both stores' `rearm_failed` apply exactly this rule (the
    graph store in `_REARM_CYPHER`); this is the one spelling for a reader that
    holds the row — the status surface — so it cannot invent a third shape.
    """
    return (CAPTURE_INTAKE_REARM_SLOW_AFTER_S
            if int(rearms) >= CAPTURE_INTAKE_REARM_FAST_TIERS
            else CAPTURE_INTAKE_REARM_AFTER_S)


#: A staged body is only ENROLLED (turned into a queue row by
#: `enrol_staged_bodies`) once it is older than this. Two reasons, one order:
#: a fresh accept writes the body and then the row, so enrolling inside that
#: window would race the accept for no benefit; and a body whose row was deleted
#: by `finish()` is normally unlinked within milliseconds, so the grace window is
#: what stops a completed capture being re-enrolled by a listing taken between
#: the two steps. A resurrection inside the crash window is harmless — the
#: capture path is idempotent by `capture_key` (plan D5, falsifier 3).
CAPTURE_INTAKE_ENROL_GRACE_S = 600.0

#: The OVER-DEPTH publishing threshold (see invariant 2). Not a refusal, not a
#: drop, and NOT a pacer: intake growth is bounded by the door's per-org ingest
#: window, which is charged before an accept is written.
CAPTURE_QUEUE_MAX_DEPTH = 512

#: Attempts are stored per item; this backoff spaces a retry out so a
#: persistently failing item cannot spin the drain. Mirrors `batch_ingest`'s
#: ceiling shape rather than inventing a second schedule.
_RETRY_BASE_S = 15.0
_RETRY_MAX_S = 600.0

#: The envelope version of a staged body. Bumped when the envelope's shape
#: changes, so a rollback reads an OLD body rather than mis-parsing a new one.
_ENVELOPE_VERSION = 1

#: The row's column order, in ONE place: the Cypher `RETURN`s and `_row_dict`
#: both read it, so a column added to a statement cannot silently shift a field.
_ROW_COLUMNS = (
    "item_id", "org_id", "graph", "session_id", "staged_path", "content_sha256",
    "enqueued_at", "attempts", "state", "last_error", "failed_at", "rearms",
)


class IntakeState(StrEnum):
    """The item's state. There are no other states — a state machine with an
    unlisted member is how a row becomes invisible to every query."""

    QUEUED = "queued"
    EXTRACTING = "extracting"
    FAILED = "failed"


class IntakeStoreUnavailable(RuntimeError):
    """The store could not be read or written.

    ⛔ Raised, never swallowed on the accept path: `accept()` returning an item
    is the CALLER's licence to answer 2xx. A store that cannot write must make
    the door refuse with a retryable 503, which keeps the turn on the client
    (the safe direction) instead of acknowledging work that was never stored.
    """


class StagedBodyUnavailable(IntakeStoreUnavailable):
    """The staged BODY could not be produced from its row.

    A subclass of :class:`IntakeStoreUnavailable` on purpose: from the caller's
    side "the store is unreachable" and "the body this row points at is gone"
    are the same fact — the item cannot be processed — and the settle path
    already classifies that fault class. The distinct type is what lets the
    message name which half failed.
    """


def item_id_for(now: float | None = None) -> str:
    """A FIFO-sortable, collision-free item id.

    ⛔ The ordering IS the id. `claim_next` orders by `item_id` and nothing else,
    so an id that does not sort by arrival time would make the queue LIFO under
    load — and a LIFO intake starves the oldest turn, which is the opposite of
    "the head falls monotonically" (D1's capstone).

    ⛔ It is ALSO the staged body's filename, so it must be one safe path
    component: digits, `_` and hex only, which is what the two format fields
    produce.
    """
    ts = time.time() if now is None else now
    return f"ci_{int(ts * 1000):013d}_{uuid.uuid4().hex[:12]}"


# ── the staged body: the placement rule, in code ───────────────────────────
def capture_intake_stage_root() -> str | None:
    """Where accepted-but-unprocessed BODIES are staged, or `None`.

    `TORTOISE_CAPTURE_INTAKE_STAGE_DIR` wins; otherwise the tenant's document
    storage root (`TORTOISE_INGEST_BASE_DIR`) is used with
    `_capture_intake/` under it, which is the volume `fly.toml` mounts at
    `/data` — i.e. the SAME durable mount the document staging already uses,
    not a fresh local spool.

    ⛔ `None` means "we cannot store the turn", and the door answers a retryable
    503 on it. It must never mean "store it in the graph instead": that is the
    placement this module exists to enforce, and a fallback would silently
    reinstate it on exactly the deployment that did not configure a volume.
    """
    direct = os.environ.get("TORTOISE_CAPTURE_INTAKE_STAGE_DIR")
    if direct:
        return direct
    base = os.environ.get("TORTOISE_INGEST_BASE_DIR")
    if not base:
        return None
    return os.path.join(base, CAPTURE_INTAKE_STAGE_SUBDIR)


def _org_dir_component(org_id: str) -> str:
    """One safe directory name per tenant, and never a traversal.

    The readable half keeps a directory identifiable to an operator reading the
    volume; the digest half is what makes two tenants that sanitise to the same
    string land in different directories. `resolve_under_base` still has the
    final word on containment — this is a naming helper, not the safety proof.
    """
    readable = "".join(c if (c.isalnum() or c in "-._") else "_"
                       for c in str(org_id))[:48] or "org"
    digest = hashlib.sha256(str(org_id).encode("utf-8")).hexdigest()[:8]
    return f"{readable}-{digest}"


def _body_path(root: str, org_id: str, item_id: str) -> str:
    """Resolve one body's path, PROVEN to stay inside ``root``.

    Same rule as `batch_ingest.stage_text`: `resolve_under_base` realpaths BOTH
    sides, so a symlink or `..` component that escapes the root is refused
    rather than written through. A caller-supplied component that cannot be
    proven contained is a `ValueError`, never a best-effort write.
    """
    from tortoise.security import resolve_under_base

    org_dir = resolve_under_base(
        os.path.join(root, _org_dir_component(org_id)), root)
    if org_dir is None:
        raise ValueError(
            f"capture intake stage dir for org {org_id!r} does not resolve "
            f"inside {root!r} — refusing to stage outside it")
    target = resolve_under_base(os.path.join(org_dir, f"{item_id}.body"),
                               str(org_dir))
    if target is None:
        raise ValueError(
            f"item id {item_id!r} does not resolve inside {str(org_dir)!r} — "
            "refusing to stage outside it")
    return str(target)


def _envelope_header(*, item_id: str, org_id: str, graph: str | None,
                     session_id: str, enqueued_at: float,
                     graph_id: str | None = None,
                     default_graph_id: str | None = None) -> dict:
    """The FIRST LINE of a staged body: everything a re-enrol or a drain's
    tenant resolution needs, and nothing that carries a turn's text.

    ⛔ It is a separate line ON PURPOSE. `enrol_staged_bodies` has to read the
    tenancy of every staged body it finds, and reading a 2.5 MB payload to learn
    an `org_id` would make a recovery pass cost the sum of the backlog. One
    `readline` per file answers it.

    ⛔ THE RESOLVED TENANCY, NEVER A CREDENTIAL (#14707 review P1). A background
    drain has no credential to re-resolve against, so the two graph ids the
    ACCEPTING REQUEST's tenancy resolver already answered travel here beside
    `org_id` and the graph name. They are `public.graphs` ids — the org-field
    whitelist D5 records — never a key, token or hash. Without them a recovered
    tenant's drain (a) binds no record tenant (`no_tenant` on every hosted
    write, so the turn lands in the cache and not in the system of record),
    (b) keys the same-session 409 on `org_{id}` instead of the graph the row
    lives in, and (c) reads the DEFAULT graph's `session_recording` override
    instead of the custom graph's.
    """
    header = {
        "v": _ENVELOPE_VERSION,
        "item_id": item_id,
        "org_id": org_id,
        "graph": graph,
        "session_id": session_id,
        "enqueued_at": float(enqueued_at),
    }
    if graph_id:
        header["graph_id"] = str(graph_id)
    if default_graph_id:
        header["default_graph_id"] = str(default_graph_id)
    return header


def stage_body(root: str, *, item_id: str, org_id: str, graph: str | None,
               session_id: str, enqueued_at: float,
               payload: Mapping[str, Any],
               graph_id: str | None = None,
               default_graph_id: str | None = None) -> tuple[str, str]:
    """Stage one capture body OUTSIDE every graph. Returns ``(path, sha256)``.

    The bytes are written BEFORE the row exists — the order is the promise: an
    ACK must never name a turn we cannot read back (`batch_ingest` records the
    same ordering for the same reason).

    Written atomically (tmp + `os.replace`) so a crash mid-accept leaves either
    no file or a whole one, and two items can never collide. `content_sha256`
    covers the whole file, so a truncated or edited body is REFUSED at read time
    rather than captured as if it were the turn the client sent.
    """
    target = _body_path(root, org_id, item_id)
    directory = os.path.dirname(target)
    header = json.dumps(
        _envelope_header(item_id=item_id, org_id=org_id, graph=graph,
                         session_id=session_id, enqueued_at=enqueued_at,
                         graph_id=graph_id, default_graph_id=default_graph_id),
        separators=(",", ":"), sort_keys=True)
    # ⛔ ONE LINE OF HEADER, THEN THE PAYLOAD: the payload is dumped on ONE line
    # too (`ensure_ascii` escapes every control character, so a turn containing
    # a newline cannot break the split), which is what lets a recovery pass read
    # the header without reading the body.
    body = json.dumps(dict(payload), separators=(",", ":"), default=str)
    # #17515: the raw turn payload is the staged body on disk; encrypt it with
    # the org's DEK when enabled, leaving the first-line header readable to the
    # enrolment/recovery pass. content_sha256 covers the stored (encrypted) blob.
    try:
        from tortoise.column_crypto import encrypt_column_text
    except ImportError:  # pragma: no cover — path-loaded harness without package
        pass
    else:
        body = encrypt_column_text(
            body,
            org_id=org_id,
            graph_id=str(graph_id or ""),
            table="capture_intake",
            row_key=item_id,
            column="staged_body",
        )
    blob = f"{header}\n{body}"
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".stage-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(blob)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target, hashlib.sha256(blob.encode("utf-8")).hexdigest()


def read_staged_meta(path: str) -> dict:
    """The staged body's header line only — no payload read.

    Raises :class:`StagedBodyUnavailable` on anything unreadable or unversioned,
    including a SHORT file (a truncated header is not a header).
    """
    try:
        # #17817 (AT4): `max_header` — the header is ONE small JSON line, so a
        # file whose first "line" is the whole payload (no newline, a corrupt
        # write, a foreign writer) must not be read into memory by a recovery
        # pass. Read BYTES (the cap is a byte cap: a multi-byte UTF-8 header
        # could otherwise pass a character-count check at >64 KiB — #17882
        # review P3), at most the cap plus one byte.
        with open(path, "rb") as fh:
            raw_line = fh.readline(CAPTURE_RECOVERY_MAX_HEADER_BYTES + 1)
        line = raw_line.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # #17882 review P1: a NON-UTF-8 first line raises UnicodeDecodeError (a
        # ValueError, not OSError). Letting it escape aborts the WHOLE recovery
        # slice for one corrupt/foreign file — the exact "one bad body wedges
        # recovery" shape the header cap exists to prevent.
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} is unreadable: "
            f"{type(exc).__name__}: {exc}") from exc
    if len(raw_line) > CAPTURE_RECOVERY_MAX_HEADER_BYTES:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} carries no header line within "
            f"{CAPTURE_RECOVERY_MAX_HEADER_BYTES} bytes")
    try:
        meta = json.loads(line)
    except (ValueError, RecursionError) as exc:
        # A deeply nested header (`[[[[…`) raises RecursionError, not
        # ValueError — same rule as the decode error above.
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} has no readable header: {exc}"
        ) from exc
    if not isinstance(meta, dict) or meta.get("v") != _ENVELOPE_VERSION:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} carries envelope version "
            f"{meta.get('v') if isinstance(meta, dict) else None!r}, this build "
            f"reads {_ENVELOPE_VERSION}")
    return meta


def read_staged_body(path: str, expected_sha256: str) -> dict:
    """Read a staged body, VERIFY its fingerprint, and return its payload.

    ⛔ The verification is the point of `content_sha256`: without it a pointer
    says where a body *was*, and a half-written or replaced file would be
    captured as the turn. A mismatch raises rather than captures.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            blob = fh.read()
    except OSError as exc:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} is unreadable: "
            f"{type(exc).__name__}: {exc}") from exc
    actual = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    # ⛔ AN EMPTY FINGERPRINT IS NOT "verification passed" (#14707 review P3):
    # the module's invariant is that `content_sha256` covers the whole file, so
    # a row that carries none (a legacy/foreign writer, a dataclass default) must
    # be REFUSED rather than capturing whatever bytes are on disk.
    if not expected_sha256:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} carries no recorded content_sha256 — "
            "refusing to capture bytes that cannot be verified")
    if actual != expected_sha256:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} does not match its fingerprint "
            f"(recorded {expected_sha256[:16]}…, measured {actual[:16]}…) — "
            "refusing to capture bytes that are not the ones accepted")
    header, _, body = blob.partition("\n")
    try:
        meta = json.loads(header)
    except ValueError as exc:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} is not a readable envelope: {exc}"
        ) from exc
    if not isinstance(meta, dict) or meta.get("v") != _ENVELOPE_VERSION:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} carries an unsupported envelope "
            f"version; this build reads {_ENVELOPE_VERSION}")
    if isinstance(meta.get("org_id"), str) and isinstance(meta.get("item_id"), str):
        try:
            from tortoise.column_crypto import decrypt_column_text
        except ImportError:  # pragma: no cover
            pass
        else:
            body = decrypt_column_text(
                body,
                org_id=meta["org_id"],
                graph_id=str(meta.get("graph_id") or ""),
                table="capture_intake",
                row_key=meta["item_id"],
                column="staged_body",
            )
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} is not a readable envelope: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise StagedBodyUnavailable(
            f"staged capture body {path!r} carries no payload object")
    return payload


def staged_body_paths(root: str) -> list[tuple[str, float]]:
    """Every staged body under ``root`` with its mtime, oldest first.

    Used by the recovery/enrol pass. Bounded to two directory levels by
    construction (`<root>/<org dir>/<item>.body`) and it never follows a symlink
    out of the root: a body it cannot prove contained is skipped, not read.
    """
    from tortoise.security import resolve_under_base

    found: list[tuple[str, float]] = []
    try:
        org_dirs = os.scandir(root)
    except OSError:
        return found
    with org_dirs:
        for entry in org_dirs:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if resolve_under_base(entry.path, root) is None:
                continue
            try:
                bodies = os.scandir(entry.path)
            except OSError:
                continue
            with bodies:
                for body in bodies:
                    if not body.name.endswith(".body"):
                        continue
                    path = resolve_under_base(body.path, str(entry.path))
                    if path is None:
                        continue
                    try:
                        found.append((str(path), body.stat().st_mtime))
                    except OSError:
                        continue
    # #17817 (AT4): a TOTAL order (mtime, path). mtime alone is not one: two
    # bodies written in the same filesystem tick compare equal, `scandir` order
    # is arbitrary, and a slice CURSOR keyed on it would skip bodies on one
    # slice and re-visit them on the next. Path is the deterministic tie-break
    # the cursor's `after` comparison assumes.
    found.sort(key=lambda pair: (pair[1], pair[0]))
    return found


def enrol_staged_bodies(root: str, put: Callable[[dict], None], *,
                        now: float,
                        grace_s: float = CAPTURE_INTAKE_ENROL_GRACE_S,
                        limit: int = CAPTURE_RECOVERY_MAX_ENROLL,
                        existing_ids: Callable[
                            [str, str | None], Any] | None = None,
                        seen: Callable[[dict], None] | None = None,
                        cursor: dict | None = None,
                        max_scan: int | None = None,
                        max_hash_bytes: int | None = None,
                        max_wall_s: float | None = None,
                        ) -> list[dict]:
    """Turn staged bodies that have no row back into queue rows.

    ⛔ **THIS IS WHAT MAKES A GRAPH REBUILD NON-LOSSY, AND IT IS WHY THE
    `#14712` RESIDUAL IS GONE RATHER THAN TRACKED.** The durable copy of an
    accepted turn is the staged BODY (see the placement block); the row is an
    index over it. A rebuild replays the journal and therefore lands no
    `:CaptureIntake` node, but nothing under the stage root is touched by a
    rebuild — so the index can be REBUILT by listing the bodies, which is what
    this function does. An accepted turn can no longer be destroyed by a
    recovery operation, which is the whole of what `#14712` recorded.

    The PUT is an insert-if-absent (`MERGE … ON CREATE SET`), so a body whose row
    still exists is a no-op rather than a reset: re-enrolment can never clear a
    live row's attempts, state or backoff.

    ⛔ **AND A BODY THAT ALREADY HAS A ROW IS SKIPPED, NOT RE-ENROLLED
    (#14707 review P2).** `existing_ids(org_id, graph)` answers the item ids the
    tenant's index already holds (`IntakeStore.item_ids`), or `None` when that
    index could not be read this pass. Without it a 60 s sweep walked every body
    older than the grace window, read and SHA-256'd its WHOLE file (up to the
    plan's ~2.5 MB bound), issued a `MERGE` no-op and counted it as "enrolled" —
    inflating `/health.intake.enrolled` by one per body per minute, and, because
    the walk is oldest-mtime-first and `limit` is a cap, letting 256 already
    indexed bodies consume the whole budget so an ORPHANED body whose mtime
    ranked past them was never reached (the exact loss this pass exists to
    repair). `None` from the callback means the index is unreadable: this pass
    enrols NOTHING for that tenant and retries on the next one, rather than
    re-writing rows it cannot see and calling them recoveries.

    ⛔ **`seen` IS NOT `put` — IT FIRES FOR EVERY READABLE BODY, INCLUDING THE
    ONES THIS PASS SKIPS AS ALREADY INDEXED (#14707 review P1).** The two
    questions are different: `put` is about rebuilding a LOST index, while a
    caller that keeps a per-process tenant registry needs to know which tenants
    still have outstanding work — and a body whose row SURVIVED a restart is
    skipped by `existing_ids` and would otherwise be invisible to it. That is the
    difference between "the rebuild is non-lossy" and "a stranded queue resumes
    without new traffic".

    Returns the envelopes it enrolled, so a caller can log (or drain) exactly
    what it recovered.
    """
    cutoff = float(now) - max(0.0, float(grace_s))
    cap = max(1, int(limit))
    enrolled: list[dict] = []
    entries: list[tuple[dict, str, str, str, str | None, float]] = []
    truncated = False
    paths = staged_body_paths(root)
    # #17817 (AT4): a restart-persistent CURSOR. Slices walk the oldest-first
    # listing in bounded increments; `cursor["after"] = [mtime, path]` is where
    # the last SETTLED entry stopped, so a backlog larger than `max_scan` still
    # finishes over successive slices (and across a restart, because the caller
    # persists this dict). A slice that reaches the end of the listing CLEARS
    # the cursor, so the next one starts again at the oldest body and picks up
    # anything new.
    #
    # ⛔ THE CURSOR ADVANCES ONLY FOR AN ENTRY THIS SLICE FULLY SETTLED
    # (enrolled, already-indexed, or permanently unreadable) — never for an
    # entry it merely SCANNED, and never past one whose tenant index could not
    # be read or whose row could not be written. Otherwise a truncated slice
    # would skip bodies past the cursor and strand accepted turns until the
    # whole listing wrapped (review P1).
    if cursor is not None and cursor.get("after"):
        try:
            after_m, after_p = cursor["after"]
            paths = [(p, m) for p, m in paths
                     if (float(m), p) > (float(after_m), str(after_p))]
        except Exception:
            cursor.pop("after", None)
    # ⛔ BLOCKED ENTRIES ARE RE-ATTEMPTED FIRST (review P1). A body whose tenant
    # index could not be read is NOT settled, but the slice's CURSOR still moves
    # on past it (otherwise one permanently unreadable tenant would pin the
    # cursor and the `max_scan` window forever, hiding every newer body). Its
    # `(mtime, path)` is remembered in `cursor["deferred"]` and prepended to the
    # next slice's work list, bounded to `CAPTURE_RECOVERY_MAX_SCAN`.
    all_deferred_in: list[tuple[str, float]] = []
    if cursor is not None:
        raw_deferred = cursor.get("deferred")
        # #17882 review P2: a CORRUPT persisted value (`{"deferred": 1}`) must
        # not raise TypeError out of the slice — the cursor is our own state
        # file and an unreadable shape is treated as "no deferred entries".
        if not isinstance(raw_deferred, (list, tuple)):
            raw_deferred = ()
        for entry in raw_deferred:
            try:
                m, p = entry
                all_deferred_in.append((str(p), float(m)))
            except Exception:
                continue
    # ⛔ A DEFERRED RETRY NEVER SPENDS THE FORWARD WINDOW (#17882 review P1).
    # Deferred entries are re-attempted at most HALF the scan budget and are
    # not charged against `max_scan`: charging them let >= max_scan blocked
    # bodies pin every slice to re-scanning only themselves — no forward
    # progress, no new body ever enrolled, and the sweep spinning at the fast
    # cadence forever.
    #
    # The ones NOT re-attempted this slice are CARRIED FORWARD on the cursor
    # (review P1): dropping them lost their retry record while the cursor had
    # already moved past them.
    _slice_budget = int(max_scan) if max_scan is not None else 64
    deferred_in = all_deferred_in[: max(0, _slice_budget // 2)]
    deferred_carry = all_deferred_in[max(0, _slice_budget // 2):]
    #: Deferred entries pulled into THIS slice's work list. Any still here after
    #: the settlement loop (a wall/cap/hash break stopped before reaching them)
    #: is carried forward — otherwise they are neither retried nor remembered
    #: (#17882 review P1).
    attempted_deferred = dict((p, m) for p, m in deferred_in)
    deferred_paths = set(attempted_deferred)
    # ⛔ DEFERRED RETRIES GET THEIR OWN TIME BUDGET (#17882 review P1). They
    # used to be prepended to the same work list and drawn from the same
    # `max_wall_s` as the forward window: a deferred set whose header reads (or
    # per-id probes) alone cost the slice wall left the loop breaking before a
    # single forward entry was examined — the cursor never advanced and the
    # round-robin re-prepended the same set forever (a permanent livelock).
    # Now they run first under at most HALF the wall budget, and the forward
    # window ALWAYS gets the rest.
    started = time.monotonic()
    deferred_budget = (
        None if max_wall_s is None else max(0.0, float(max_wall_s) / 2.0))
    deferred_started = started
    forward_paths = paths
    #: Stamped at the FIRST forward entry (never before the deferred retries,
    #: whose header reads must not be charged to the forward window).
    forward_started: list[float] | None = None
    scanned = 0
    examined = 0
    seen_paths = {p for p, _m in forward_paths}
    _work: list[tuple[str, float, bool]] = [
        (p, m, True) for p, m in deferred_in if p not in seen_paths
    ] + [(p, m, False) for p, m in forward_paths]
    for path, mtime, _is_deferred in _work:
        if float(mtime) > cutoff:
            # Oldest-first: everything after this is younger than the grace
            # window too, so the slice is done.
            if not _is_deferred:
                break
            continue
        if (not _is_deferred and max_scan is not None
                and scanned >= max(0, int(max_scan))):
            truncated = True
            break
        if _is_deferred:
            if (deferred_budget is not None and examined > 0
                    and (time.monotonic() - deferred_started)
                    >= deferred_budget):
                truncated = True
                continue
        else:
            if forward_started is None:
                forward_started = [time.monotonic()]
            # Gate on an entry already examined in THIS phase: the first
            # forward entry always gets processed (progress guarantee).
            if (max_wall_s is not None and scanned > 0
                    and (time.monotonic() - forward_started[0])
                    >= max(1e-9, float(max_wall_s))):
                truncated = True
                break
        examined += 1
        if not _is_deferred:
            scanned += 1
        try:
            meta = read_staged_meta(path)
        except StagedBodyUnavailable:
            # A body we cannot even read the header of is not enrolled — but it
            # is also NOT deleted: it stays on disk, where an operator can see
            # it, which is the safe direction for bytes that may be a turn.
            # It IS settled for cursor purposes, and it is carried into the
            # SETTLEMENT loop (review P1) so the cursor crosses it IN ORDER:
            # advancing during the scan would let the cursor jump past entries
            # the settlement loop has not reached yet.
            entries.append((None, path, "", "", None, mtime))
            continue
        item_id = str(meta.get("item_id") or "")
        org_id = str(meta.get("org_id") or "")
        graph = (str(meta["graph"]) if meta.get("graph") is not None
                 else None)
        if not item_id or not org_id:
            entries.append((None, path, "", "", None, mtime))
            continue
        entries.append((meta, path, item_id, org_id, graph, mtime))
    # ⛔ SEEN BEFORE THE EXISTENCE CHECK — FOR THE WHOLE PASS (#14712). A caller
    # that resolves the tenant from envelope headers (`hosted_api`'s enrolment)
    # must have seen EVERY body before any `existing_ids` read, or an older
    # body that names no graph id is asked about before the newer body that
    # names it. One header read per body, and one `seen` sweep before the walk.
    if seen is not None:
        for meta, _path, _item_id, _org_id, _graph, _mtime in entries:
            if meta is not None:
                seen(meta)
    hashed_bytes = 0
    settled = 0
    #: Bodies this slice could NOT settle (unreadable tenant index, or a
    #: membership probe that could not answer). Kept on the cursor for the next
    #: slice; the cursor itself still advances so the scan window is not pinned.
    deferred_out: list[list] = []
    #: Entries the slice finished with — SETTLED or BLOCKED (deferred) alike.
    #: The wall-budget gate uses THIS, not `settled`: a slice led by blocked
    #: bodies (failing tenant opens / probes) never incremented `settled`, so
    #: the gate never fired and a long deferred list blew the slice budget
    #: (#17882 review P1).
    processed = 0
    forward_settle_started: list[float] | None = None
    deferred_settle_started = time.monotonic()
    for meta, path, item_id, org_id, graph, mtime in entries:
        _entry_is_deferred = path in deferred_paths
        if max_wall_s is not None and processed > 0:
            if _entry_is_deferred:
                if (deferred_budget is not None
                        and (time.monotonic() - deferred_settle_started)
                        >= deferred_budget):
                    truncated = True
                    continue
            else:
                if forward_settle_started is None:
                    forward_settle_started = [time.monotonic()]
                if ((time.monotonic() - forward_settle_started[0])
                        >= max(1e-9, float(max_wall_s))):
                    truncated = True
                    break
        elif not _entry_is_deferred and forward_settle_started is None:
            forward_settle_started = [time.monotonic()]
        processed += 1
        if meta is None:
            # Permanently unreadable header / malformed envelope: settled
            # (never enrolled, retrying it forever would wedge the slice).
            attempted_deferred.pop(path, None)
            settled += 1
            _cursor_advance(cursor, mtime, path)
            continue
        # ⛔ THE EXISTENCE CHECK COMES BEFORE THE BUDGET, THE HASH AND THE PUT:
        # an already-indexed body costs one header read and nothing else.
        if existing_ids is not None:
            known = existing_ids(org_id, graph)
            if known is None:
                # An UNREADABLE index is not a verdict — settle nothing for
                # this entry, remember it for the next slice, and keep going.
                truncated = True
                attempted_deferred.pop(path, None)
                deferred_out.append([float(mtime), path])
                _cursor_advance(cursor, mtime, path)
                continue
            try:
                already = item_id in known
            except IdIndexUnavailable:
                truncated = True
                attempted_deferred.pop(path, None)
                deferred_out.append([float(mtime), path])
                _cursor_advance(cursor, mtime, path)
                continue
            if already:
                attempted_deferred.pop(path, None)
                settled += 1
                _cursor_advance(cursor, mtime, path)
                continue
        if len(enrolled) >= cap:
            truncated = True
            break
        if max_hash_bytes is not None:
            try:
                _size = os.path.getsize(path)
            except OSError:
                attempted_deferred.pop(path, None)
                settled += 1
                _cursor_advance(cursor, mtime, path)
                continue
            # One over-budget file is still allowed when nothing has been hashed
            # yet, so a body larger than the whole slice budget can never wedge
            # the cursor on itself forever.
            if hashed_bytes > 0 and (hashed_bytes + _size) > int(max_hash_bytes):
                truncated = True
                break
            hashed_bytes += int(_size)
        content_sha256 = _sha256_of_file(path)
        if not content_sha256:
            attempted_deferred.pop(path, None)
            settled += 1
            _cursor_advance(cursor, mtime, path)
            continue
        row = {
            "item_id": item_id,
            "org_id": org_id,
            "graph": graph,
            "session_id": str(meta.get("session_id") or ""),
            "staged_path": path,
            "content_sha256": content_sha256,
            "enqueued_at": float(meta.get("enqueued_at") or mtime),
            "attempts": 0,
            "state": IntakeState.QUEUED.value,
            "last_error": None,
            "failed_at": None,
            "rearms": 0,
        }
        put(row)
        attempted_deferred.pop(path, None)
        enrolled.append(meta)
        settled += 1
        _cursor_advance(cursor, mtime, path)
    if cursor is not None:
        # Newly blocked entries FIRST (this slice's), then the deferred ones
        # this slice did not have budget to re-attempt.
        combined: list[list] = list(deferred_out)
        known_deferred = {(round(float(e[0]), 6), str(e[1]))
                          for e in deferred_out if len(e) == 2}
        # Entries pulled in for retry that the loop never reached ride along too.
        carry = list(deferred_carry) + list(attempted_deferred.items())
        for p, m in carry:
            if (round(float(m), 6), str(p)) not in known_deferred:
                combined.append([float(m), str(p)])
                known_deferred.add((round(float(m), 6), str(p)))
        if combined:
            # ⛔ ROUND-ROBIN, NOT HEAD-FIRST (#17882 review P1). The retry
            # budget is taken from the FRONT of this list, so entries that were
            # re-attempted and blocked again go to the BACK: a permanently
            # failing tenant can no longer occupy the whole retry budget and
            # keep every later blocked body from ever being retried.
            tried_keys = {(round(float(m), 6), str(p)) for p, m in deferred_in}
            untried = [e for e in combined
                       if (round(float(e[0]), 6), str(e[1])) not in tried_keys]
            retried = [e for e in combined
                       if (round(float(e[0]), 6), str(e[1])) in tried_keys]
            if not untried and len(retried) > 1:
                # Everyone was attempted: still ROTATE, or the same head would
                # consume the retry budget on every slice and the tail would
                # never be retried (#17882 review P1).
                retried = retried[1:] + retried[:1]
            combined = untried + retried
            # Bounded so the cursor file cannot grow without limit. The cap
            # trims the TAIL (least-recently blocked) — the cursor is NOT
            # rewound here: rewinding on every overflow made the cursor
            # oscillate between two blocked positions and never advance past
            # them (#17882 review P1). A body dropped by the cap is
            # re-discovered when the cursor completes its pass / re-walks.
            keep = max(1, int(_DEFERRED_KEEP_MAX))
            if len(combined) > keep:
                # ⛔ A BOUNDED DEFERRED MEMORY CANNOT REMEMBER EVERY BLOCKED
                # BODY (#17882 review P1). Trimming is surfaced (a warning and
                # `deferred_overflow`) rather than silent, and a trimmed body is
                # re-discovered by the process-start full re-walk
                # (`hosted_api._CAPTURE_RECOVERY_CURSOR_WARMED`) or whenever the
                # cursor completes a pass. Raising the cap to a realistic
                # ceiling keeps that pathological case far away in practice.
                _log_warning_deferred_overflow(len(combined), keep)
                cursor["deferred_overflow"] = True
            cursor["deferred"] = combined[:keep]
        else:
            cursor.pop("deferred", None)
        cursor["truncated"] = bool(truncated) or bool(combined)
        if not truncated and not combined:
            cursor.pop("after", None)
    return enrolled


def _cursor_advance(cursor: dict | None, mtime: float, path: str) -> None:
    """Advance the persisted slice cursor MONOTONICALLY (#17882 review P1).

    A deferred retry is an entry from BEFORE the cursor, so assigning the
    cursor from it rewound the slice to an older position and made every later
    slice re-walk the whole backlog. This only ever moves the cursor forward.
    """
    if cursor is None:
        return
    key = [float(mtime), str(path)]
    current = cursor.get("after")
    try:
        if (isinstance(current, (list, tuple)) and len(current) == 2
                and [float(current[0]), str(current[1])] > key):
            return
    except (TypeError, ValueError):
        pass
    cursor["after"] = key


def _cursor_rewind(cursor: dict | None, mtime: float, path: str) -> None:
    """Move the persisted slice cursor BACK to an entry that must be redone."""
    if cursor is None:
        return
    key = [float(mtime), str(path)]
    current = cursor.get("after")
    try:
        if (isinstance(current, (list, tuple)) and len(current) == 2
                and [float(current[0]), str(current[1])] < key):
            return
    except (TypeError, ValueError):
        pass
    cursor["after"] = key


def bounded_item_ids(store: Any, limit: int) -> set[str]:
    """A tenant's index ids, bounded to `limit` rows (#17817, AT4).

    The three shipped stores all accept `limit=`. A test double or a foreign
    implementation of the `IntakeStore` protocol that predates the bound is
    called without it rather than failing the whole recovery pass — the bound is
    a recovery-cost cap, never a correctness requirement of the caller.
    """
    try:
        return set(store.item_ids(limit=limit))
    except TypeError:
        return set(store.item_ids())


class IdIndexUnavailable(RuntimeError):
    """The bounded membership probe could not answer (review P1)."""


class BoundedIdIndex:
    """Membership over a tenant's intake index without materializing all of it.

    #17817 (AT4): the recovery slice reads at most
    `CAPTURE_RECOVERY_MAX_DB_ROWS` ids (`item_ids(limit=...)`). A TRUNCATED
    prefetch is not a "not indexed" verdict, so membership for an id outside it
    falls back to the store's own bounded single-row probe (`has_item`, a
    `SELECT 1 ... LIMIT 1` / `LIMIT 1` cypher). Without that fallback a tenant
    with more rows than the cap would have every body past the cap re-hashed and
    re-MERGE'd on every slice and counted as "enrolled".
    """

    __slots__ = ("_ids", "_probe", "_truncated")

    def __init__(self, ids: set[str], probe: Callable[[str], bool] | None,
                 truncated: bool = False) -> None:
        self._ids = ids
        self._probe = probe
        self._truncated = truncated

    def __contains__(self, item_id: object) -> bool:
        key = str(item_id)
        if key in self._ids:
            return True
        if not self._truncated or self._probe is None:
            return False
        try:
            return bool(self._probe(key))
        except Exception as exc:
            # ⛔ A PROBE THAT COULD NOT ANSWER IS NOT "not indexed" (review P1):
            # `False` would re-hash and re-write the body on evidence we do not
            # have. The slice treats this like an unreadable index.
            raise IdIndexUnavailable(
                f"capture intake membership probe failed for {key!r}: "
                f"{type(exc).__name__}: {exc}") from exc


def _sha256_of_file(path: str) -> str:
    # `hashlib.file_digest` (3.11+) rather than a read loop with `.update`: one
    # call, no chunk arithmetic, and it streams the file instead of reading it.
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        return ""


@dataclass(frozen=True)
class CaptureIntakeItem:
    """One accepted capture.

    ⛔ **IT CARRIES NO TEXT** (#14707 review P1-a). `staged_path` +
    `content_sha256` are the whole of the body's presence here; the conversation
    lives in the staged file and in no graph. `body()` is the one way to read it
    back, and it verifies the fingerprint first.
    """

    item_id: str
    org_id: str
    graph: str | None
    session_id: str
    staged_path: str
    content_sha256: str
    enqueued_at: float
    attempts: int = 0
    state: str = IntakeState.QUEUED.value
    last_error: str | None = None
    failed_at: float | None = None
    rearms: int = 0

    def as_row(self) -> dict:
        """The wire/db shape. Pointer and fingerprint only — never the payload."""
        return {
            "item_id": self.item_id,
            "org_id": self.org_id,
            "graph": self.graph,
            "session_id": self.session_id,
            "staged_path": self.staged_path,
            "content_sha256": self.content_sha256,
            "enqueued_at": float(self.enqueued_at),
            "attempts": int(self.attempts),
            "state": str(self.state),
            "last_error": self.last_error,
            "failed_at": (float(self.failed_at)
                          if self.failed_at is not None else None),
            "rearms": int(self.rearms),
        }

    def body(self) -> dict:
        """Read the staged payload, fingerprint-verified."""
        return read_staged_body(self.staged_path, self.content_sha256)


def _item_from_row(row: Mapping[str, Any]) -> CaptureIntakeItem:
    def _float(name: str) -> float | None:
        value = row.get(name)
        return float(value) if value is not None else None

    return CaptureIntakeItem(
        item_id=str(row["item_id"]),
        org_id=str(row["org_id"]),
        graph=(str(row["graph"]) if row.get("graph") is not None else None),
        session_id=str(row["session_id"]),
        staged_path=str(row.get("staged_path") or ""),
        content_sha256=str(row.get("content_sha256") or ""),
        enqueued_at=float(row.get("enqueued_at") or 0.0),
        attempts=int(row.get("attempts") or 0),
        state=str(row.get("state") or IntakeState.QUEUED.value),
        last_error=(str(row["last_error"])
                    if row.get("last_error") is not None else None),
        failed_at=_float("failed_at"),
        rearms=int(row.get("rearms") or 0),
    )


class IntakeStore(Protocol):
    """The storage seam. One implementation per substrate, no business logic."""

    def put(self, item: CaptureIntakeItem) -> None: ...

    def item_ids(self, limit: int | None = None) -> set[str]: ...

    def has_item(self, item_id: str) -> bool: ...

    def has_any_row(self) -> bool: ...

    def claim_next(self, now: float, *,
                   exclude_sessions: Sequence[str] = ()) -> CaptureIntakeItem | None: ...

    def complete(self, item_id: str) -> None: ...

    def release(self, item_id: str, *, error: str, now: float,
                next_attempt_at: float | None,
                terminal: bool, refund_attempt: bool = False) -> None: ...

    def depth(self) -> int: ...

    def oldest_queued_at(self) -> float | None: ...

    def reclaim_stale(self, now: float,
                      after_s: float = CAPTURE_INTAKE_RECLAIM_AFTER_S, *,
                      exclude_sessions: Sequence[str] = ()) -> int: ...

    def rearm_failed(self, now: float,
                     limit: int | None = None) -> int: ...

    def rows(self, *, state: str | None = None,
             limit: int = 100) -> list[CaptureIntakeItem]: ...

    def session_item(self,
                     session_id: str) -> CaptureIntakeItem | None: ...


class MemoryIntakeStore:
    """Process-local store — tests and single-process dev only.

    ⛔ NOT the production store, and the difference is the whole point of the
    module: a queue held in RAM is lost on restart, which is the exact class of
    loss the intake exists to remove. Production wires `RecordIntakeStore` when
    the record is armed, and `GraphIntakeStore` otherwise.
    """

    def __init__(self) -> None:
        self._rows: dict[str, dict] = {}
        self._lock = threading.Lock()

    def put(self, item: CaptureIntakeItem) -> None:
        with self._lock:
            self._rows[item.item_id] = item.as_row()

    def put_row(self, row: Mapping[str, Any]) -> None:
        """Insert a row IF ABSENT — the enrol path's shape, mirrored here."""
        with self._lock:
            self._rows.setdefault(str(row["item_id"]), dict(row))

    def item_ids(self, limit: int | None = None) -> set[str]:
        """Every item id that already has a row — the enrol pass's skip set."""
        with self._lock:
            ids = sorted(self._rows)
            if limit is not None:
                ids = ids[: max(0, int(limit))]
            return set(ids)

    def has_item(self, item_id: str) -> bool:
        with self._lock:
            return item_id in self._rows

    def has_any_row(self) -> bool:
        with self._lock:
            return bool(self._rows)

    def claim_next(self, now: float, *,
                   exclude_sessions: Sequence[str] = ()) -> CaptureIntakeItem | None:
        with self._lock:
            for item_id in sorted(self._rows):
                row = self._rows[item_id]
                if row["state"] != IntakeState.QUEUED.value:
                    continue
                if row["session_id"] in exclude_sessions:
                    continue
                if float(row.get("next_attempt_at") or 0.0) > now:
                    continue
                row["state"] = IntakeState.EXTRACTING.value
                row["attempts"] = int(row.get("attempts") or 0) + 1
                row["claimed_at"] = now
                return _item_from_row(row)
            return None

    def complete(self, item_id: str) -> None:
        with self._lock:
            self._rows.pop(item_id, None)

    def release(self, item_id: str, *, error: str, now: float,
                next_attempt_at: float | None, terminal: bool,
                refund_attempt: bool = False) -> None:
        with self._lock:
            row = self._rows.get(item_id)
            if row is None:
                return
            row["state"] = (IntakeState.FAILED.value if terminal
                            else IntakeState.QUEUED.value)
            row["last_error"] = error
            row["claimed_at"] = None
            row["next_attempt_at"] = next_attempt_at
            # ⛔ `failed_at` is what `rearm_failed` measures the backoff from, so
            # a terminal release MUST stamp it and a requeue MUST clear it —
            # otherwise a row that was parked and then retried keeps its old
            # stamp and is re-armed instantly.
            row["failed_at"] = float(now) if terminal else None
            if refund_attempt:
                row["attempts"] = max(0, int(row.get("attempts") or 0) - 1)

    def depth(self) -> int:
        with self._lock:
            return sum(1 for r in self._rows.values()
                       if r["state"] == IntakeState.QUEUED.value)

    def oldest_queued_at(self) -> float | None:
        with self._lock:
            envs = [float(r["enqueued_at"]) for r in self._rows.values()
                    if r["state"] == IntakeState.QUEUED.value]
            return min(envs) if envs else None

    def reclaim_stale(self, now: float,
                      after_s: float = CAPTURE_INTAKE_RECLAIM_AFTER_S, *,
                      exclude_sessions: Sequence[str] = ()) -> int:
        """The same lease reclaim the graph store does (see its docstring).

        Present on BOTH stores: a drain that only survives a kill on one
        substrate is a drain whose kill-survival depends on configuration.
        """
        cutoff = float(now) - float(after_s)
        with self._lock:
            reclaimed = 0
            for row in self._rows.values():
                if row["state"] != IntakeState.EXTRACTING.value:
                    continue
                if row["session_id"] in exclude_sessions:
                    continue
                claimed_at = row.get("claimed_at")
                if claimed_at is None or float(claimed_at) > cutoff:
                    continue
                row["state"] = IntakeState.QUEUED.value
                row["claimed_at"] = None
                row["next_attempt_at"] = None
                row["last_error"] = ("previous drain stopped before this item "
                                     "finished (claim reclaimed)")
                reclaimed += 1
            return reclaimed

    def rearm_failed(self, now: float,
                     limit: int | None = None) -> int:
        """Put PARKED rows back in the queue once their backoff has elapsed.

        The two tiers and the reason they exist are the graph store's (see
        `GraphIntakeStore.rearm_failed`); this implementation must agree with it
        or a lane's recovery behaviour would depend on which store it got.

        Order is `(failed_at, item_id)` and `limit` bounds how many rows one
        pass may re-arm (None re-arms the whole eligible set, preserving the
        pre-#16514 behaviour).
        """
        fast_cut = float(now) - CAPTURE_INTAKE_REARM_AFTER_S
        slow_cut = float(now) - CAPTURE_INTAKE_REARM_SLOW_AFTER_S
        cap = None if limit is None else max(0, int(limit))
        with self._lock:
            eligible: list[tuple[float, str, dict]] = []
            for item_id, row in self._rows.items():
                if row["state"] != IntakeState.FAILED.value:
                    continue
                failed_at = row.get("failed_at")
                if failed_at is None:
                    continue
                rearms = int(row.get("rearms") or 0)
                cutoff = slow_cut if rearms >= CAPTURE_INTAKE_REARM_FAST_TIERS \
                    else fast_cut
                if float(failed_at) > cutoff:
                    continue
                eligible.append((float(failed_at), item_id, row))
            eligible.sort(key=lambda entry: (entry[0], entry[1]))
            rearmed = 0
            for _failed_at, _item_id, row in eligible:
                if cap is not None and rearmed >= cap:
                    break
                rearms = int(row.get("rearms") or 0)
                row["state"] = IntakeState.QUEUED.value
                row["attempts"] = 0
                row["rearms"] = rearms + 1
                row["failed_at"] = None
                row["claimed_at"] = None
                row["next_attempt_at"] = float(now)
                rearmed += 1
            return rearmed

    def rows(self, *, state: str | None = None,
             limit: int = 100) -> list[CaptureIntakeItem]:
        with self._lock:
            out = [
                _item_from_row(r) for _, r in sorted(self._rows.items())
                if state is None or r["state"] == state
            ]
            return out[:limit]

    def session_item(self, session_id: str) -> CaptureIntakeItem | None:
        """The OLDEST live row for one session, else the oldest PARKED one.

        ⛔ The parked half is not decoration (#14707 review P1-b). A row that
        parked used to answer NOTHING on the 202's `status_url`, so the one
        address the client was given said "unknown session" for a turn we
        accepted — the state had no reader at all, which is how a lost
        conversation looked like an ordinary 404.
        """
        with self._lock:
            live = None
            parked = None
            for _, row in sorted(self._rows.items()):
                if row["session_id"] != session_id:
                    continue
                if row["state"] == IntakeState.FAILED.value:
                    if parked is None:
                        parked = _item_from_row(row)
                    continue
                if live is None:
                    live = _item_from_row(row)
            return live if live is not None else parked


#: One statement does the claim, so two workers cannot both win it. FalkorDB
#: (and Neo4j) execute a single `MATCH … SET … RETURN` atomically per row;
#: a read-then-write pair would let both see `queued`.
_CLAIM_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) "
    "WHERE i.state = $queued AND (i.next_attempt_at IS NULL OR i.next_attempt_at <= $now) "
    "  AND NOT (i.session_id IN $excluded) "
    "WITH i ORDER BY i.item_id ASC LIMIT 1 "
    "SET i.state = $extracting, i.claimed_at = $now, "
    "    i.attempts = coalesce(i.attempts, 0) + 1 "
    "RETURN " + ", ".join(f"i.{c}" for c in _ROW_COLUMNS)
)

#: ⛔ THE ROW CARRIES NO PAYLOAD (#14707 review P1-a). A pointer and a
#: fingerprint, and nothing that carries a turn's text — see the module
#: docstring's placement block. Anyone adding a `payload` property here is
#: reinventing the defect this statement's shape exists to remove.
_PUT_CYPHER = (
    f"MERGE (i:{CAPTURE_INTAKE_LABEL} {{item_id: $item_id}}) "
    "ON CREATE SET i.org_id = $org_id, i.graph = $graph, "
    "              i.session_id = $session_id, i.staged_path = $staged_path, "
    "              i.content_sha256 = $content_sha256, "
    "              i.enqueued_at = $enqueued_at, i.attempts = $attempts, "
    "              i.state = $state, i.last_error = $last_error, "
    "              i.failed_at = $failed_at, i.rearms = $rearms "
    "RETURN i.item_id"
)

#: The enrol pass's skip set (#14707 review P2): the item ids this tenant's
#: index already holds, read ONCE per pass instead of an existence read per
#: staged body. One statement, no payload, no text.
_ITEM_IDS_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) RETURN i.item_id ORDER BY i.item_id ASC"
)
_ITEM_IDS_LIMIT_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) RETURN i.item_id ORDER BY i.item_id ASC "
    "LIMIT $limit"
)
_HAS_ITEM_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{item_id: $item_id}}) RETURN 1 LIMIT 1"
)
_HAS_ANY_ROW_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) RETURN 1 LIMIT 1"
)

_COMPLETE_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{item_id: $item_id}}) DETACH DELETE i"
)

_RELEASE_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{item_id: $item_id}}) "
    "SET i.state = $state, i.last_error = $error, i.claimed_at = null, "
    "    i.next_attempt_at = $next_attempt_at, i.failed_at = $failed_at, "
    "    i.attempts = CASE WHEN $refund AND coalesce(i.attempts, 0) > 0 "
    "                      THEN coalesce(i.attempts, 0) - 1 "
    "                      ELSE coalesce(i.attempts, 0) END "
    "RETURN i.item_id"
)

_DEPTH_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) WHERE i.state = $queued "
    "RETURN count(i)"
)

_OLDEST_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) WHERE i.state = $queued "
    "RETURN min(i.enqueued_at)"
)

_ROWS_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) "
    "WHERE $state IS NULL OR i.state = $state "
    "RETURN " + ", ".join(f"i.{c}" for c in _ROW_COLUMNS) + " "
    "ORDER BY i.item_id ASC LIMIT $limit"
)

#: `reclaim_stale`: an item claimed by a worker that died is `extracting`
#: forever unless something takes it back. Same lease shape as the client's
#: drain claim (`tortoise/drain_claim.py`), same reason.
_RECLAIM_STALE_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) "
    "WHERE i.state = $extracting AND i.claimed_at IS NOT NULL "
    "  AND NOT (i.session_id IN $excluded) "
    "  AND i.claimed_at <= $cutoff "
    "SET i.state = $queued, i.claimed_at = null, i.next_attempt_at = null, "
    "    i.failed_at = null, i.last_error = $error "
    "RETURN count(i)"
)

#: `rearm_failed`: a PARKED row is re-queued once its backoff elapses.
#: ⛔ TWO CUTOFFS, ONE STATEMENT, and the split is deliberate: the tier is a
#: property of the ROW (`rearms`), so the cutoff has to be chosen per row. Doing
#: it in Cypher with two predicates keeps the decision in the same atomic
#: statement as the write — a read-then-write would let two drains re-arm the
#: same row and reset `attempts` twice. `exp()` is not portable across the
#: engines this store runs on, hence two cutoffs rather than a computed delay.
_REARM_MATCH = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL}) "
    "WHERE i.state = $failed AND i.failed_at IS NOT NULL "
    "  AND ( (coalesce(i.rearms, 0) < $fast_tiers "
    "         AND i.failed_at <= $cutoff_fast) "
    "     OR (coalesce(i.rearms, 0) >= $fast_tiers "
    "         AND i.failed_at <= $cutoff_slow) ) "
    "WITH i ORDER BY i.failed_at ASC, i.item_id ASC "
)
_REARM_WRITE = (
    "SET i.state = $queued, i.attempts = 0, i.claimed_at = null, "
    "    i.next_attempt_at = $now, i.failed_at = null, "
    "    i.rearms = coalesce(i.rearms, 0) + 1, i.last_rearmed_at = $now "
    "RETURN count(i)"
)
_REARM_CYPHER = _REARM_MATCH + _REARM_WRITE


class GraphIntakeStore:
    """The durable store: one `:CaptureIntake` node per accepted capture.

    `query` is injected — `(cypher, params) -> result_set` — so this class holds
    no handle and no tenancy of its own (the caller owns both, exactly as
    `tortoise/batch_ingest.GraphBatchStore` does).

    ⛔ **THE NODE IS AN INDEX, NOT THE QUEUE'S RECORD, AND THAT IS THE POINT.**
    It holds a pointer and a fingerprint; the accepted turn's TEXT is a staged
    body on the tenant's storage volume (`stage_body`), per
    `STORAGE-ARCHITECTURE.md` §2.0/§9.1 — FalkorDB is the RAM-resident cache and
    raw turn text must never be in it. The earlier docstring here claimed the row
    "lands in the org's RECORD graph … durable under §2.0", which was false twice
    over: the graph is not the record, and the payload it carried was exactly the
    text §9.1 puts in Postgres. `#14712` recorded the loss that claim hid; the
    staging placement plus `enrol_staged_bodies` is what closes it.

    ⛔ Nothing here reads or writes a credential. `org_id` and the resolved graph
    name are the only tenancy facts stored on the ROW; the staged envelope also
    carries the accepting request's resolved graph ids (`graph_id`,
    `default_graph_id`) so a background drain can bind the same record tenant
    without a credential (#14707 review P1) — never a key, token or hash.
    """

    def __init__(self, query: Callable[..., Iterable], *,
                 label: str = CAPTURE_INTAKE_LABEL) -> None:
        self._query = query
        self.label = label

    def _run(self, cypher: str, params: Mapping[str, Any]) -> list:
        """Run one statement and return its ROWS.

        ⛔ THE ROWS LIVE ON `.result_set` (#14707 review P3). `proj.g.query`
        returns FalkorDB's `QueryResult`, which is NOT iterable, so the previous
        `list(result)` raised `TypeError` on EVERY statement — `put`, `claim`,
        `complete`, `release`, `depth`, `rows`, `session_item` and
        `reclaim_stale` — i.e. the whole store, on the only substrate production
        wires. Measured on a real engine: `put` -> `TypeError: 'QueryResult'
        object is not iterable`, so `accept()` answered the door's retryable 503
        for every over-capacity capture and the queue never accepted anything.
        The sibling `batch_ingest.GraphBatchStore._q` reads `.result_set` for the
        same reason; this store now does the same, and the conversion is INSIDE
        the `try` so an engine fault surfaces as the one fault class the callers
        classify instead of a bare `TypeError`.

        `getattr(result, "result_set", result)` keeps a plain list answer (and
        the narrowed fake interpreters the unit tests use) working: the seam's
        contract is "gave me rows", and both shapes satisfy it.
        """
        try:
            result = self._query(cypher, params=dict(params))
            rows = getattr(result, "result_set", result)
            return [] if rows is None else list(rows)
        except Exception as exc:  # noqa: BLE001, RUF100 - normalised to ONE fault class
            raise IntakeStoreUnavailable(
                f"capture intake store query failed: {type(exc).__name__}: {exc}"
            ) from exc

    def put(self, item: CaptureIntakeItem) -> None:
        self.put_row(item.as_row())

    def put_row(self, row: Mapping[str, Any]) -> None:
        """Insert a row IF ABSENT — never a reset (the enrol path's shape)."""
        self._run(_PUT_CYPHER, dict(row))

    def item_ids(self, limit: int | None = None) -> set[str]:
        """Every item id that already has a row — the enrol pass's skip set.

        ⛔ ONE read per tenant per pass, not one per staged body: the index is
        the only thing that can say which bodies are already rows (#14707
        review P2). #17817 (AT4): a bounded read when `limit` is given — the
        recovery pass caps it at `CAPTURE_RECOVERY_MAX_DB_ROWS` and resolves any
        truncated membership through the bounded `has_item` probe.
        """
        if limit is None:
            rows = self._run(_ITEM_IDS_CYPHER, {})
        else:
            rows = self._run(_ITEM_IDS_LIMIT_CYPHER,
                             {"limit": max(0, int(limit))})
        return {str(r[0]) for r in rows if r and r[0] is not None}

    def has_item(self, item_id: str) -> bool:
        rows = self._run(_HAS_ITEM_CYPHER, {"item_id": str(item_id)})
        return bool(rows)

    def has_any_row(self) -> bool:
        return bool(self._run(_HAS_ANY_ROW_CYPHER, {}))

    def claim_next(self, now: float, *,
                   exclude_sessions: Sequence[str] = ()) -> CaptureIntakeItem | None:
        rows = self._run(_CLAIM_CYPHER, {
            "excluded": list(exclude_sessions),
            "queued": IntakeState.QUEUED.value,
            "extracting": IntakeState.EXTRACTING.value,
            "now": float(now),
        })
        if not rows:
            return None
        return _item_from_row(_row_dict(rows[0]))

    def complete(self, item_id: str) -> None:
        self._run(_COMPLETE_CYPHER, {"item_id": item_id})

    def release(self, item_id: str, *, error: str, now: float,
                next_attempt_at: float | None, terminal: bool,
                refund_attempt: bool = False) -> None:
        self._run(_RELEASE_CYPHER, {
            "item_id": item_id,
            "state": (IntakeState.FAILED.value if terminal
                      else IntakeState.QUEUED.value),
            "error": error,
            "next_attempt_at": next_attempt_at,
            "failed_at": float(now) if terminal else None,
            "refund": bool(refund_attempt),
        })

    def depth(self) -> int:
        rows = self._run(_DEPTH_CYPHER, {"queued": IntakeState.QUEUED.value})
        return int(rows[0][0]) if rows and rows[0] else 0

    def oldest_queued_at(self) -> float | None:
        rows = self._run(_OLDEST_CYPHER, {"queued": IntakeState.QUEUED.value})
        if not rows or not rows[0] or rows[0][0] is None:
            return None
        return float(rows[0][0])

    def rows(self, *, state: str | None = None,
             limit: int = 100) -> list[CaptureIntakeItem]:
        return [_item_from_row(_row_dict(r))
                for r in self._run(_ROWS_CYPHER,
                                   {"state": state, "limit": int(limit)})]

    def session_item(self, session_id: str) -> CaptureIntakeItem | None:
        """The live row for one session if there is one, else its parked row.

        ⛔ Keyed on `session_id` — the 202's `status_url` addresses the SESSION,
        and a session can be queued many times (a TRUE retry), so the OLDEST live
        row is the one the caller's address is about. The parked arm is what
        makes a parked row READABLE at the address we handed out; before it, the
        status address answered "unknown session" for a turn we had accepted
        (#14707 review P1-b).
        """
        rows = self._run(_SESSION_CYPHER, {
            "session_id": session_id,
            "failed": IntakeState.FAILED.value,
        })
        if rows:
            return _item_from_row(_row_dict(rows[0]))
        parked = self._run(_PARKED_SESSION_CYPHER, {
            "session_id": session_id,
            "failed": IntakeState.FAILED.value,
        })
        if parked:
            return _item_from_row(_row_dict(parked[0]))
        return None

    def reclaim_stale(self, now: float,
                      after_s: float = CAPTURE_INTAKE_RECLAIM_AFTER_S, *,
                      exclude_sessions: Sequence[str] = ()) -> int:
        """Return items whose worker died to `queued`.

        ⛔ A claim is a LEASE, not a move: without this, a process that dies
        between `claim_next` and `complete` converts an accepted turn into an
        invisible one (`extracting` forever, which no query for `queued` will
        ever see again). The reclaim is bounded by `after_s`, which must exceed
        the longest legitimate capture.
        """
        rows = self._run(_RECLAIM_STALE_CYPHER, {
            "excluded": list(exclude_sessions),
            "extracting": IntakeState.EXTRACTING.value,
            "queued": IntakeState.QUEUED.value,
            "cutoff": float(now) - float(after_s),
            "error": ("previous drain stopped before this item finished "
                      "(claim reclaimed)"),
        })
        return int(rows[0][0]) if rows and rows[0] else 0

    def rearm_failed(self, now: float,
                     limit: int | None = None) -> int:
        """Put PARKED rows back in the queue once their backoff has elapsed.

        ⛔ WHY THIS EXISTS AT ALL (#14707 review P1-b). The parked classes are
        org CONDITIONS — 402 quota, 409 recording-off, 400 turn cap, 422 — and
        every one of them changes. The client pruned its spool copy on our 202,
        so `failed` as a terminal state IS the lost conversation #10479 forbids.
        Parking stays, because a visible row is how an operator sees the
        condition; it just stops being the end of the row's life.

        Order is deterministic (`failed_at`, then `item_id`) and `limit` bounds
        one pass so a boot/sweep cannot re-arm an entire backlog at once
        (#16514); None means no limit (the pre-#16514 behaviour).
        """
        params: dict[str, Any] = {
            "failed": IntakeState.FAILED.value,
            "queued": IntakeState.QUEUED.value,
            "fast_tiers": CAPTURE_INTAKE_REARM_FAST_TIERS,
            "cutoff_fast": float(now) - CAPTURE_INTAKE_REARM_AFTER_S,
            "cutoff_slow": float(now) - CAPTURE_INTAKE_REARM_SLOW_AFTER_S,
            "now": float(now),
        }
        cypher = _REARM_CYPHER
        if limit is not None:
            cypher = _REARM_MATCH + "LIMIT $limit " + _REARM_WRITE
            params["limit"] = max(0, int(limit))
        rows = self._run(cypher, params)
        return int(rows[0][0]) if rows and rows[0] else 0


#: `session_item`: what the 202's `status_url` reads. Bounded by the session,
#: not by the queue — `_ROWS_CYPHER` scans the whole queue.
_SESSION_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{session_id: $session_id}}) "
    "WHERE i.state <> $failed "
    "RETURN " + ", ".join(f"i.{c}" for c in _ROW_COLUMNS) + " "
    "ORDER BY i.item_id ASC LIMIT 1"
)

#: …and the PARKED arm, so the address we handed out can say what happened to a
#: turn we accepted instead of answering "unknown session".
_PARKED_SESSION_CYPHER = (
    f"MATCH (i:{CAPTURE_INTAKE_LABEL} {{session_id: $session_id}}) "
    "WHERE i.state = $failed "
    "RETURN " + ", ".join(f"i.{c}" for c in _ROW_COLUMNS) + " "
    "ORDER BY i.item_id ASC LIMIT 1"
)


def _row_dict(row: Any) -> dict:
    """Accept the two shapes FalkorDB drivers return a row in.

    A `RETURN` of N columns arrives as a positional row (list/tuple) from
    `proj.g.query`; a dict row arrives from other drivers and from the memory
    store. Normalising here keeps the column order in ONE place
    (`_ROW_COLUMNS`), so a column added to a query cannot silently shift a field.
    """
    if isinstance(row, Mapping):
        return dict(row)
    return dict(zip(_ROW_COLUMNS, list(row), strict=False))


# ── the RECORD store (#14712) ─────────────────────────────────────────────
#
# PostgreSQL SQL, not Cypher: the intake row is now a durable RECORD row, so
# the accepted-but-unprocessed queue survives a FalkorDB wipe/rebuild. One
# statement per protocol method; `claim_next` uses a single `SELECT ... FOR
# UPDATE SKIP LOCKED` + `UPDATE ... FROM` so two drains cannot claim the same
# item. No mutating `proj.g.query` call appears anywhere in this store.
_RECORD_SELECT_COLUMNS = ", ".join(f"i.{column}" for column in _ROW_COLUMNS)

_RECORD_PUT_SQL = (
    "INSERT INTO public.capture_intake "
    "(org_id, graph_id, item_id, graph, session_id, staged_path, "
    " content_sha256, enqueued_at, attempts, state, last_error, failed_at, "
    " rearms, claimed_at, next_attempt_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (org_id, graph_id, item_id) DO NOTHING"
)

_RECORD_ITEM_IDS_SQL = (
    "SELECT item_id FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s"
)
# #17817 (AT4): a BOUNDED index read. `item_ids` is a recovery query, so it must
# never materialize an unbounded id set on a tenant with a large surviving
# backlog (`CAPTURE_RECOVERY_MAX_DB_ROWS`). `has_item` carries the per-body
# probe that keeps the enrolment skip test exact when the prefetch is truncated.
_RECORD_ITEM_IDS_LIMIT_SQL = (
    "SELECT item_id FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s "
    "ORDER BY item_id ASC LIMIT %s"
)
_RECORD_HAS_ITEM_SQL = (
    "SELECT 1 FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s AND item_id = %s LIMIT 1"
)
# #17817 (AT4): "does this tenant hold ANY row" is `SELECT 1 LIMIT 1`, not a
# full id-set materialization — the drain's forget-tenant gate asks it on every
# pass, so it must not cost the size of the backlog.
_RECORD_HAS_ANY_ROW_SQL = (
    "SELECT 1 FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s LIMIT 1"
)

_RECORD_CLAIM_SQL = (
    "WITH next_item AS ( "
    "  SELECT item_id FROM public.capture_intake "
    "  WHERE org_id = %s AND graph_id = %s AND state = %s "
    "    AND (next_attempt_at IS NULL OR next_attempt_at <= %s) "
    "    AND session_id <> ALL(%s::text[]) "
    "  ORDER BY enqueued_at ASC, item_id ASC "
    "  LIMIT 1 FOR UPDATE SKIP LOCKED "
    ") "
    "UPDATE public.capture_intake AS i "
    "SET state = %s, claimed_at = %s, "
    "    attempts = COALESCE(i.attempts, 0) + 1 "
    "FROM next_item AS n "
    "WHERE i.org_id = %s AND i.graph_id = %s AND i.item_id = n.item_id "
    "RETURNING " + _RECORD_SELECT_COLUMNS
)

_RECORD_COMPLETE_SQL = (
    "DELETE FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s AND item_id = %s"
)

_RECORD_RELEASE_SQL = (
    "UPDATE public.capture_intake "
    "SET state = %s, last_error = %s, claimed_at = NULL, "
    "    next_attempt_at = %s, failed_at = %s, "
    "    attempts = CASE WHEN %s::boolean AND COALESCE(attempts, 0) > 0 "
    "                    THEN COALESCE(attempts, 0) - 1 "
    "                    ELSE COALESCE(attempts, 0) END "
    "WHERE org_id = %s AND graph_id = %s AND item_id = %s"
)

_RECORD_DEPTH_SQL = (
    "SELECT count(*) FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s AND state = %s"
)

_RECORD_OLDEST_SQL = (
    "SELECT min(enqueued_at) FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s AND state = %s"
)

_RECORD_ROWS_SQL = (
    "SELECT " + _RECORD_SELECT_COLUMNS + " FROM public.capture_intake AS i "
    "WHERE i.org_id = %s AND i.graph_id = %s AND i.state = %s "
    "ORDER BY i.item_id ASC LIMIT %s"
)
_RECORD_ROWS_ALL_SQL = (
    "SELECT " + _RECORD_SELECT_COLUMNS + " FROM public.capture_intake AS i "
    "WHERE i.org_id = %s AND i.graph_id = %s "
    "ORDER BY i.item_id ASC LIMIT %s"
)

_RECORD_SESSION_SQL = (
    "SELECT " + _RECORD_SELECT_COLUMNS + " FROM public.capture_intake AS i "
    "WHERE i.org_id = %s AND i.graph_id = %s AND i.session_id = %s "
    "ORDER BY CASE WHEN i.state = %s THEN 1 ELSE 0 END ASC, "
    "         i.item_id ASC LIMIT 1"
)

_RECORD_RECLAIM_SQL = (
    "WITH reclaimed AS ( "
    "  UPDATE public.capture_intake "
    "  SET state = %s, claimed_at = NULL, next_attempt_at = NULL, "
    "      failed_at = NULL, last_error = %s "
    "  WHERE org_id = %s AND graph_id = %s AND state = %s "
    "    AND claimed_at IS NOT NULL AND claimed_at <= %s "
    "    AND session_id <> ALL(%s::text[]) "
    "  RETURNING 1 "
    ") SELECT count(*) FROM reclaimed"
)

_RECORD_REARM_ELIGIBLE_SQL = (
    "SELECT item_id FROM public.capture_intake "
    "WHERE org_id = %s AND graph_id = %s AND state = %s "
    "  AND failed_at IS NOT NULL "
    "  AND ((COALESCE(rearms, 0) < %s AND failed_at <= %s) "
    "    OR (COALESCE(rearms, 0) >= %s AND failed_at <= %s)) "
    "ORDER BY failed_at ASC, item_id ASC "
)
_RECORD_REARM_WRITE_SQL = (
    "), updated AS ( "
    "  UPDATE public.capture_intake AS i "
    "  SET state = %s, attempts = 0, claimed_at = NULL, next_attempt_at = %s, "
    "      failed_at = NULL, rearms = COALESCE(i.rearms, 0) + 1, "
    "      last_rearmed_at = %s "
    "  FROM eligible AS e "
    "  WHERE i.org_id = %s AND i.graph_id = %s AND i.item_id = e.item_id "
    "  RETURNING 1 "
    ") SELECT count(*) FROM updated"
)


def _record_row_to_dict(row: Any) -> dict:
    """Normalise a psycopg row to the `_row_dict` column-order dict."""
    if isinstance(row, Mapping):
        return dict(row)
    return dict(zip(_ROW_COLUMNS, list(row), strict=False))


class RecordIntakeStore:
    """The DURABLE record-backed store for the capture intake queue (#14712).

    One row per accepted capture in `public.capture_intake`, scoped by the
    record tenant `(org_id, graph_id)`. This is the store production selects
    when the record is armed; a graph-only deployment keeps `GraphIntakeStore`.

    Every operation opens a connection (an injected `connect`/`connection` for
    tests, or `record_serve.open_record()` in production), installs the record's
    tenant scope through `record_projection.scope_connection` (so the RLS
    policies see `app.current_org_id` and the role posture is verified), runs
    ONE parameterized statement, and commits. `claim_next` is atomic across
    workers via `SELECT ... FOR UPDATE SKIP LOCKED` inside one UPDATE statement.
    """

    def __init__(self, org_id: str, graph_id: str, *,
                 connect: Callable[[], Any] | None = None,
                 connection: Any | None = None,
                 dsn: str | None = None,
                 label: str = CAPTURE_INTAKE_LABEL,
                 scope_fn: Callable[[Any, str], Any] | None = None) -> None:
        if not (isinstance(org_id, str) and org_id):
            raise ValueError("RecordIntakeStore needs a non-empty org_id")
        if not (isinstance(graph_id, str) and graph_id):
            raise ValueError("RecordIntakeStore needs a non-empty graph_id")
        self.org_id = org_id
        self.graph_id = graph_id
        self.label = label
        self._connect = connect
        self._connection = connection
        self._dsn = dsn
        self._scope_fn = scope_fn

    # ── connection / transaction seam ──────────────────────────────────────
    def _scope_cursor(self, conn: Any) -> Any:
        if self._scope_fn is not None:
            return self._scope_fn(conn, self.org_id)
        from tortoise.record_projection import scope_connection

        return scope_connection(conn, self.org_id)

    def _open_connection(self) -> Any:
        if self._connection is not None:
            return self._connection
        if self._connect is not None:
            return self._connect()
        from tortoise.record_serve import open_record

        return open_record(self._dsn)

    def _execute(self, sql: str, params: tuple[Any, ...], *,
                 fetch_all: bool = False, fetch_one: bool = False) -> Any:
        conn = None
        cur = None
        try:
            conn = self._open_connection()
            cur = self._scope_cursor(conn)
            cur.execute(sql, params)
            if fetch_all:
                rows = cur.fetchall() or []
            elif fetch_one:
                rows = cur.fetchone()
            else:
                rows = None
            commit = getattr(conn, "commit", None)
            if callable(commit):
                commit()
            return rows
        except IntakeStoreUnavailable:
            raise
        except Exception as exc:
            if conn is not None:
                rollback = getattr(conn, "rollback", None)
                if callable(rollback):
                    with contextlib.suppress(Exception):
                        rollback()
            raise IntakeStoreUnavailable(
                f"capture intake record store failed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        finally:
            if cur is not None:
                with contextlib.suppress(Exception):
                    cur.close()
            if conn is not None and self._connection is None:
                with contextlib.suppress(Exception):
                    conn.close()

    # ── the IntakeStore protocol ───────────────────────────────────────────
    def put(self, item: CaptureIntakeItem) -> None:
        self.put_row(item.as_row())

    def put_row(self, row: Mapping[str, Any]) -> None:
        """Insert a row IF ABSENT — never a reset (the enrol path's shape)."""
        row_org = row.get("org_id")
        if row_org is not None and str(row_org) != self.org_id:
            raise IntakeStoreUnavailable(
                "capture intake row org_id does not match the record tenant"
            )
        item_id = str(row.get("item_id") or "")
        if not item_id:
            raise IntakeStoreUnavailable("capture intake row has no item_id")
        failed_at = row.get("failed_at")
        self._execute(_RECORD_PUT_SQL, (
            self.org_id,
            self.graph_id,
            item_id,
            (str(row["graph"]) if row.get("graph") is not None else None),
            str(row.get("session_id") or ""),
            str(row.get("staged_path") or ""),
            str(row.get("content_sha256") or ""),
            float(row.get("enqueued_at") or 0.0),
            int(row.get("attempts") or 0),
            str(row.get("state") or IntakeState.QUEUED.value),
            (str(row["last_error"])
             if row.get("last_error") is not None else None),
            float(failed_at) if failed_at is not None else None,
            int(row.get("rearms") or 0),
            (float(row["claimed_at"]) if row.get("claimed_at") is not None
             else None),
            (float(row["next_attempt_at"])
             if row.get("next_attempt_at") is not None else None),
        ))

    def item_ids(self, limit: int | None = None) -> set[str]:
        """Index ids, BOUNDED when `limit` is given (#17817, AT4)."""
        if limit is None:
            rows = self._execute(
                _RECORD_ITEM_IDS_SQL, (self.org_id, self.graph_id),
                fetch_all=True)
        else:
            rows = self._execute(
                _RECORD_ITEM_IDS_LIMIT_SQL,
                (self.org_id, self.graph_id, max(0, int(limit))),
                fetch_all=True)
        return {str(r[0]) for r in rows if r and r[0] is not None}

    def has_item(self, item_id: str) -> bool:
        row = self._execute(
            _RECORD_HAS_ITEM_SQL,
            (self.org_id, self.graph_id, str(item_id)), fetch_one=True)
        return bool(row)

    def has_any_row(self) -> bool:
        row = self._execute(
            _RECORD_HAS_ANY_ROW_SQL, (self.org_id, self.graph_id),
            fetch_one=True)
        return bool(row)

    def claim_next(self, now: float, *,
                   exclude_sessions: Sequence[str] = ()) -> CaptureIntakeItem | None:
        row = self._execute(_RECORD_CLAIM_SQL, (
            self.org_id, self.graph_id, IntakeState.QUEUED.value, float(now),
            list(exclude_sessions), IntakeState.EXTRACTING.value, float(now), self.org_id, self.graph_id,
        ), fetch_one=True)
        if not row:
            return None
        return _item_from_row(_record_row_to_dict(row))

    def complete(self, item_id: str) -> None:
        self._execute(_RECORD_COMPLETE_SQL,
                      (self.org_id, self.graph_id, item_id))

    def release(self, item_id: str, *, error: str, now: float,
                next_attempt_at: float | None, terminal: bool,
                refund_attempt: bool = False) -> None:
        self._execute(_RECORD_RELEASE_SQL, (
            (IntakeState.FAILED.value if terminal else IntakeState.QUEUED.value),
            error,
            next_attempt_at,
            float(now) if terminal else None,
            bool(refund_attempt),
            self.org_id, self.graph_id, item_id,
        ))

    def depth(self) -> int:
        row = self._execute(_RECORD_DEPTH_SQL, (
            self.org_id, self.graph_id, IntakeState.QUEUED.value), fetch_one=True)
        return int(row[0]) if row and row[0] is not None else 0

    def oldest_queued_at(self) -> float | None:
        row = self._execute(_RECORD_OLDEST_SQL, (
            self.org_id, self.graph_id, IntakeState.QUEUED.value), fetch_one=True)
        if not row or row[0] is None:
            return None
        return float(row[0])

    def rows(self, *, state: str | None = None,
             limit: int = 100) -> list[CaptureIntakeItem]:
        if state is None:
            rows = self._execute(
                _RECORD_ROWS_ALL_SQL,
                (self.org_id, self.graph_id, int(limit)), fetch_all=True)
        else:
            rows = self._execute(
                _RECORD_ROWS_SQL,
                (self.org_id, self.graph_id, state, int(limit)),
                fetch_all=True)
        return [_item_from_row(_record_row_to_dict(r)) for r in rows]

    def session_item(self, session_id: str) -> CaptureIntakeItem | None:
        row = self._execute(_RECORD_SESSION_SQL, (
            self.org_id, self.graph_id, session_id,
            IntakeState.FAILED.value,
        ), fetch_one=True)
        if not row:
            return None
        return _item_from_row(_record_row_to_dict(row))

    def reclaim_stale(self, now: float,
                      after_s: float = CAPTURE_INTAKE_RECLAIM_AFTER_S, *,
                      exclude_sessions: Sequence[str] = ()) -> int:
        row = self._execute(_RECORD_RECLAIM_SQL, (
            IntakeState.QUEUED.value,
            "previous drain stopped before this item finished (claim reclaimed)",
            self.org_id, self.graph_id, IntakeState.EXTRACTING.value,
            float(now) - float(after_s), list(exclude_sessions),
        ), fetch_one=True)
        return int(row[0]) if row and row[0] is not None else 0

    def rearm_failed(self, now: float,
                     limit: int | None = None) -> int:
        eligible_sql = _RECORD_REARM_ELIGIBLE_SQL
        params: list[Any] = [
            self.org_id, self.graph_id, IntakeState.FAILED.value,
            CAPTURE_INTAKE_REARM_FAST_TIERS,
            float(now) - CAPTURE_INTAKE_REARM_AFTER_S,
            CAPTURE_INTAKE_REARM_FAST_TIERS,
            float(now) - CAPTURE_INTAKE_REARM_SLOW_AFTER_S,
        ]
        if limit is not None:
            eligible_sql = eligible_sql + "LIMIT %s "
            params.append(max(0, int(limit)))
        eligible_sql = eligible_sql + "FOR UPDATE SKIP LOCKED "
        sql = ("WITH eligible AS ( " + eligible_sql
               + _RECORD_REARM_WRITE_SQL)
        params.extend([
            IntakeState.QUEUED.value, float(now), float(now),
            self.org_id, self.graph_id,
        ])
        row = self._execute(sql, tuple(params), fetch_one=True)
        return int(row[0]) if row and row[0] is not None else 0


@dataclass
class IntakeAcceptance:
    """What the door tells the caller about one acceptance."""

    item_id: str
    session_id: str
    enqueued_at: float
    #: `None` when `depth()` could not be read — the acceptance still stands
    #: (the row is what matters); the count is an observability nicety and must
    #: never fail an accept.
    position: int | None = None
    depth: int | None = None
    over_depth: bool = False

    def as_payload(self) -> dict:
        out: dict = {
            "item_id": self.item_id,
            "session_id": self.session_id,
            "accepted_at": self.enqueued_at,
            "status": "queued",
        }
        if self.position is not None:
            out["position"] = self.position
        if self.depth is not None:
            out["depth"] = self.depth
        out["over_depth"] = self.over_depth
        return out


@dataclass
class IntakeCounters:
    """Counters since process start — observability only, never a verdict.

    ⛔ A SEPARATE object from :class:`CaptureIntake` because the queue is built
    per REQUEST (the store is tenant-scoped, so one object cannot serve two
    tenants). Without this seam every caller would mint its own counters and
    every published number would read as zero — the "observability that cannot
    observe" shape.
    """

    accepted: int = 0
    completed: int = 0
    failed: int = 0
    rearmed: int = 0
    deferred: int = 0
    enrolled: int = 0
    #: How many times a drain's `rearm()` could not read/update the store.
    #: ⛔ A SEPARATE COUNTER, not `failed`: `failed` counts PARKED TURNS, and a
    #: store error is the opposite fact — a re-arm that did not happen, so the
    #: parked rows stay parked with no way to tell "nothing due" from "the
    #: re-arm path is broken".
    rearm_failures: int = 0
    #: When the last item was parked and its CLASS. ⛔ The `failed` COUNT alone
    #: says a turn was parked but never WHY, and the whole point of parking is
    #: that a human can act on it (#14707 review P1-b: "publish a `failed`
    #: count/reason on `/health` so the state has a reader").
    #: ⛔ A CLASS (curated code + HTTP status), NEVER the raw exception text (#14707
    #: review F1): `/health` is PUBLIC and this object is process-wide across
    #: tenants, so a raw message carried a staged path, a graph id, quota figures
    #: and provider/driver text from whichever tenant failed last. The full text
    #: is logged server-side; the published field names the class only.
    last_failure_at: float | None = None
    last_failure_code: str | None = None
    last_failure_status: int | None = None
    #: ⛔ THE INCREMENTS ARE NOT ATOMIC WITHOUT THIS (#14707 review): the SAME
    #: object is bumped from the graph-pool threads (`accept` runs inside
    #: `_graph_offload`), from every per-tenant drain thread (`rearm`,
    #: `rearm_failures`) and from the sweep (`enrolled`). `x += 1` is a
    #: read-modify-write, so two concurrent over-capacity captures can both read
    #: N and both store N+1 — on `/health`, the operator's reading of a burst.
    #: `_CAPTURE_CAPACITY_REFUSED_TOTAL` was pinned under a lock for exactly this
    #: reason; the counters are the same class of shared datum.
    _lock: threading.Lock = field(default_factory=threading.Lock,
                                  repr=False, compare=False)

    def bump(self, name: str, n: int = 1) -> None:
        """Add `n` to one counter under the lock. The ONLY writer path."""
        with self._lock:
            setattr(self, name, int(getattr(self, name) or 0) + int(n))

    def note_failure(self, code: str | None, at: float, *,
                     status: int | None = None) -> None:
        """Record a parked/failed turn by CLASS (code + status), never raw text."""
        with self._lock:
            self.failed += 1
            self.last_failure_at = float(at)
            self.last_failure_code = str(code) if code is not None else None
            self.last_failure_status = int(status) if status is not None else None


@dataclass
class CaptureIntake:
    """The queue's policy layer: accept, claim, settle, publish depth.

    Holds no storage of its own (`store`) and no clock of its own (`now`), so
    every rule below is testable without a graph, a server or a sleep.
    """

    store: IntakeStore
    now: Callable[[], float] = time.time
    max_attempts: int = CAPTURE_INTAKE_MAX_ATTEMPTS
    depth_ceiling: int = CAPTURE_QUEUE_MAX_DEPTH
    counters: IntakeCounters = field(default_factory=IntakeCounters)
    #: Where bodies are staged. A CALLABLE, not a path: the seam is resolved at
    #: the moment it is used (so a test can inject one, and a process that
    #: receives its configuration after import is not frozen to `None`).
    stage_root: Callable[[], str | None] = capture_intake_stage_root

    # ── the door ───────────────────────────────────────────────────────────
    def accept(self, *, org_id: str, graph: str | None, session_id: str,
               payload: Mapping[str, Any],
               graph_id: str | None = None,
               default_graph_id: str | None = None) -> IntakeAcceptance:
        """Stage the body, write the row, return what to tell the caller.

        ⛔ ORDER IS THE PROMISE, and it is `batch_ingest`'s: the BODY is written
        before the ROW exists (an ACK must never name a turn we cannot read
        back), and the row is written before this returns.

        ⛔ Raises `IntakeStoreUnavailable` if the body could not be staged or the
        row could not be written. The caller MUST NOT answer 2xx on that path:
        the client prunes its spool entry the moment it sees a 2xx, so an
        unstored item is a destroyed turn (#10479). A 503 keeps the turn where it
        still exists.
        """
        root = self.stage_root()
        if not root:
            # ⛔ NO FALLBACK TO THE GRAPH. A deployment with no staging volume
            # cannot accept work; saying so is the safe direction, and a silent
            # fallback would reinstate the placement §9.1 forbids on exactly the
            # deployment that noticed nothing.
            raise IntakeStoreUnavailable(
                "no capture intake staging directory is configured "
                "(TORTOISE_CAPTURE_INTAKE_STAGE_DIR, or TORTOISE_INGEST_BASE_DIR "
                "with _capture_intake/ under it) — the accepted turn cannot be "
                "stored outside the graph, so the capture is refused")
        now = float(self.now())
        item_id = item_id_for(now)
        staged_path, content_sha256 = stage_body(
            root, item_id=item_id, org_id=str(org_id),
            graph=(str(graph) if graph else None), session_id=str(session_id),
            enqueued_at=now, payload=payload,
            graph_id=graph_id, default_graph_id=default_graph_id)
        item = CaptureIntakeItem(
            item_id=item_id,
            org_id=str(org_id),
            graph=(str(graph) if graph else None),
            session_id=str(session_id),
            staged_path=staged_path,
            content_sha256=content_sha256,
            enqueued_at=now,
            attempts=0,
            state=IntakeState.QUEUED.value,
        )
        # ⛔ DEPTH IS READ BEFORE THE PUT (#14707 review P3): the item itself is
        # not ahead of itself. `position` is the depth the item found when it
        # arrived (D2's "the queue depth ahead of it"); reading after `put()`
        # made every position one too high, and the first item in an empty queue
        # report `position: 1`.
        depth_before = self._safe_depth()
        try:
            self.store.put(item)
        except BaseException:
            # ⛔ A row that did not land must not leave its body behind: nothing
            # points at it, so it would be an orphan the recovery pass would
            # enrol as though it had been accepted.
            with contextlib.suppress(OSError):
                os.unlink(staged_path)
            raise
        self.counters.bump("accepted")
        depth_after = None if depth_before is None else depth_before + 1
        return IntakeAcceptance(
            item_id=item.item_id,
            session_id=item.session_id,
            enqueued_at=now,
            position=depth_before,
            depth=depth_after,
            over_depth=(depth_after is not None
                        and depth_after >= self.depth_ceiling),
        )

    # ── the drain ──────────────────────────────────────────────────────────
    def reclaim(self, *, exclude_sessions: Sequence[str] = ()) -> int:
        """Return any dead drain's claimed items to the queue. Idempotent.

        Called at the START of a drain (not on a timer): the only moment a stale
        claim can be acted on is when a drain is about to run anyway.
        """
        try:
            return int(self.store.reclaim_stale(
                float(self.now()), exclude_sessions=exclude_sessions))
        except Exception:  # noqa: BLE001, RUF100 - a reclaim failure must not stop a drain
            return 0

    def rearm(self, limit: int | None = None) -> int:
        """Re-queue PARKED items whose backoff has elapsed. Idempotent.

        Next to `reclaim()` for the same reason: both are "make previously
        accepted work runnable again", and both are only useful at the start of a
        drain. ⛔ Unlike `reclaim`, a failure here IS counted — a store that
        cannot re-arm is a store silently keeping conversations parked.

        `limit` bounds the rows one pass re-arms (None = no limit, the
        pre-#16514 behaviour).
        """
        try:
            now = float(self.now())
            if limit is None:
                n = int(self.store.rearm_failed(now))
            else:
                n = int(self.store.rearm_failed(now, limit=limit))
        except Exception:  # noqa: BLE001, RUF100 - a re-arm failure must not stop a drain
            # ⛔ COUNTED **AND** LOGGED (#14707 review): the counter is what an
            # operator reads on `/health`, the log line is what says WHY. A
            # silent return here left the two facts indistinguishable from
            # "nothing was due".
            self.counters.bump("rearm_failures")
            logging.getLogger(__name__).warning(
                "capture intake re-arm failed — parked rows stay parked until "
                "the store answers", exc_info=True)
            return 0
        self.counters.bump("rearmed", n)
        return n

    def next_item(self, *, exclude_sessions: Sequence[str] = ()) -> CaptureIntakeItem | None:
        """Claim the oldest runnable item, respecting per-item backoff."""
        return self.store.claim_next(float(self.now()), exclude_sessions=exclude_sessions)

    def body(self, item: CaptureIntakeItem) -> dict:
        """The item's staged payload, fingerprint-verified.

        Raises :class:`StagedBodyUnavailable` — never returns an empty payload —
        because an item whose body is gone is a fact the drain must report, not
        a turn it may silently capture as nothing.
        """
        return item.body()

    def finish(self, item: CaptureIntakeItem) -> None:
        """Terminal success: the ONLY row deletion, then the body is released.

        ⛔ Called only after the capture path reported a terminal outcome. An
        item deleted on a merely-attempted pass is the silent loss class.

        The body is unlinked AFTER the row: a crash between the two leaves an
        orphan file, and `enrol_staged_bodies`' grace window plus the capture
        path's `capture_key` idempotency make re-enrolling it a no-op rather than
        a duplicate capture. The reverse order would leave a live row pointing at
        nothing, which the drain could only park.
        """
        self.store.complete(item.item_id)
        self.counters.bump("completed")
        with contextlib.suppress(OSError):
            os.unlink(item.staged_path)

    def fail(self, item: CaptureIntakeItem, error: str, *,
             failure_code: str | None = None,
             failure_status: int | None = None) -> str:
        """Requeue with backoff, or park as `failed` past the attempt bound.

        Returns the state the item now has, so the caller's log line names the
        truth instead of assuming a requeue.

        ⛔ THE ATTEMPT IS ALWAYS CHARGED HERE, which is what keeps the bound
        REACHABLE (#14707 review P2). An earlier revision also routed
        `500`/`502`/`503`/`504` through `defer()`'s refund, so a persistent 5xx
        re-entered the whole pipeline every 15 s forever, never parked, was
        invisible in `failed`, and re-burned extraction tokens per pass. The
        classes that must NOT park a turn (capacity, a same-session capture in
        flight, our own store refusal) are CONDITIONS and go through `defer()`;
        a fault the item keeps failing on is the bound's business.
        """
        now = float(self.now())
        terminal = int(item.attempts) >= int(self.max_attempts)
        next_at = None
        if not terminal:
            delay = min(_RETRY_BASE_S * (2 ** max(0, int(item.attempts) - 1)),
                        _RETRY_MAX_S)
            next_at = now + delay
        self.store.release(item.item_id, error=error, now=now,
                           next_attempt_at=next_at, terminal=terminal)
        if terminal:
            self.counters.note_failure(failure_code or "attempts_exhausted", now,
                                       status=failure_status)
            return IntakeState.FAILED.value
        return IntakeState.QUEUED.value

    def defer(self, item: CaptureIntakeItem, error: str,
              delay_s: float = _RETRY_BASE_S) -> str:
        """Put an item back WITHOUT charging it an attempt.

        ⛔ The distinction this exists for (#14707 review P1/P2): a CONDITION —
        capacity, a same-session capture already in flight, our own store
        answering 503 — is not the item's fault, so counting it against
        `CAPTURE_INTAKE_MAX_ATTEMPTS` would convert a busy box into a `failed`
        row. The set is CLOSED and small on purpose: widening it is how the
        attempt bound became unreachable, which is the defect this method's
        caller-side split exists to keep out.
        """
        now = float(self.now())
        self.store.release(item.item_id, error=error, now=now,
                           next_attempt_at=now + max(0.0, float(delay_s)),
                           terminal=False, refund_attempt=True)
        self.counters.bump("deferred")
        return IntakeState.QUEUED.value

    # ── observability ──────────────────────────────────────────────────────
    def park(self, item: CaptureIntakeItem, error: str, *,
             failure_code: str | None = None,
             failure_status: int | None = None) -> str:
        """Park an item as `failed` NOW, on a verdict that cannot change YET.

        ⛔ `fail()` exists for the ATTEMPT BOUND; this exists for a refusal that
        is about the ITEM or the ENTRY (the org does not fit its quota, recording
        is off, the payload is over the turn cap). Retrying those five times over
        four minutes cannot change the answer, and while it waits the row is the
        queue's head. Parking keeps it VISIBLE (`failed`, with the refusal as
        `last_error`) — the design's "exhaustion is not deletion" rule, applied
        one step earlier than the bound.

        ⛔ **PARKING IS NOT THE END OF THE ROW'S LIFE** (#14707 review P1-b).
        Those refusals are CONDITIONS OF THE ORG that change, and the client has
        already pruned its copy, so a terminal park is a lost conversation.
        `rearm()` puts the row back after `CAPTURE_INTAKE_REARM_AFTER_S`, with a
        longer tier after `CAPTURE_INTAKE_REARM_FAST_TIERS` re-arms. The row is
        never dropped.
        """
        now = float(self.now())
        self.store.release(item.item_id, error=error, now=now,
                           next_attempt_at=None, terminal=True)
        self.counters.note_failure(failure_code or "parked", now,
                                   status=failure_status)
        return IntakeState.FAILED.value

    def has_rows(self) -> bool:
        """True when this tenant's index holds ANY row — in ANY state.

        ⛔ NOT `depth()` (which counts only `queued`): a parked `failed` row, a
        `queued` row still inside its backoff and an `extracting` row whose
        worker died are all invisible to `claim_next(now)` — and all three are
        work this tenant still has. A caller asking "may I forget this tenant"
        is asking THIS question (#14707 review P1).

        #17817 (AT4): asked as `SELECT 1 ... LIMIT 1` (`has_any_row`) rather
        # than by materializing the whole id set. The drain asks this on EVERY
        # loop iteration, so the old shape cost the size of the tenant's backlog
        # per iteration — 3,100 rows on the measured box, times every slice.
        """
        probe = getattr(self.store, "has_any_row", None)
        if callable(probe):
            return bool(probe())
        # A pre-bound store (protocol without `has_any_row`/`limit`) keeps its
        # old answer rather than raising TypeError on every drain iteration.
        return bool(self.store.item_ids())

    def _safe_depth(self) -> int | None:
        try:
            return int(self.store.depth())
        except Exception:  # noqa: BLE001, RUF100 - a count must never fail an accept
            return None

    def stats(self) -> dict:
        """This module's own view of the queue: depth, oldest age, over-depth.

        ⛔ NOT the `/health` shape, and the earlier docstring said it was
        (#14707 review P3): `_capture_health` publishes the COUNTERS only, and a
        deploy-wide depth would have to scan every tenant's graph on a health
        path that collects no I/O. This accessor has no production caller — it is
        the module's own seam for a tool or an operator, and the numbers the
        DOOR publishes are `acceptance.as_payload()`'s `depth`/`over_depth`.
        Claiming `/health` here made the plan's /health promise look delivered
        when §6 had already withdrawn it.
        """
        c = self.counters
        try:
            depth = int(self.store.depth())
        except IntakeStoreUnavailable:
            return {"available": False, "accepted": c.accepted,
                    "completed": c.completed, "failed": c.failed}
        oldest = None
        try:
            oldest = self.store.oldest_queued_at()
        except IntakeStoreUnavailable:
            oldest = None
        now = float(self.now())
        return {
            "available": True,
            "depth": depth,
            "oldest_age_s": (round(now - oldest, 3)
                             if oldest is not None else None),
            "over_depth": depth >= self.depth_ceiling,
            "depth_ceiling": self.depth_ceiling,
            "accepted": c.accepted,
            "completed": c.completed,
            "failed": c.failed,
            "rearmed": c.rearmed,
            "deferred": c.deferred,
        }
