"""#3963 — the durable capture spool (Python leg: Claude Code hooks + CLI).

The defect this closes: capture happened ONLY on `SessionEnd`, a hook Claude
Code cancels at its ~1.5 s default timeout (a measured run took 9.26 s — #3754)
and which does not fire at all on a user interrupt. An interrupted or
laptop-closed session therefore filed NOTHING, invisibly. The transcript is
already durable on disk; what is lost is the *filing*.

Cadence — cheap capture FREQUENTLY, costly extraction DEFERRED
(``~/.pi/agent/state/research-capture-cadence-precedent.md`` §c):

* **cheap**: every capture appends only the NEW turns to a local write-ahead log
  (``<spool>/entries/<key>.turns.jsonl``). The append is O(new turns) — the
  session-sized read belongs to the caller's snapshot, not to a rewrite here.
* **deferred**: the network POST (which triggers server-side LLM extraction) is
  attempted by ``tortoise session capture`` and, at the next opportunity, by
  ``tortoise session drain`` — wired into the SessionStart hook. Session end
  stays a final flush, not the mechanism of record.

There is deliberately NO "every N turns" constant: the field converges on
per-turn capture with deferred extraction, and no product ships a
product-defined N (research §c.2).

Bounds are COUNT and BYTES — never time. #3870 (owner) ruled that the local
capture spool is type-2 user data kept "until the user deletes it", and that a
TTL / max-age / "prune after N days" CONTRADICTS that ruling. A count or byte
bound is a size bound, not a clock — and **it is an ADMISSION bound, not an
eviction trigger**: only a FILED entry (whose content is already on the wire) or
a quarantined `.orphan` (unreachable to every surface) may ever be reclaimed. A
spool at a ceiling with nothing reclaimable is SATURATED: it REFUSES the write,
records the refusal, keeps the backlog, and reports `capture: SATURATED`. The
oldest undelivered entry is never reaped to make room (capture-loss, 2026-11-01;
supersedes #6388).

Idempotency: ``session_id`` remains the SERVER's upsert key. On top of it the
client derives a content-addressed capture key
``sha256(session_id \\0 sha256(turns))`` — stable across replays, distinct when
the conversation actually changed. A snapshot whose capture key was already
filed short-circuits before the network, so replaying a spool twice files ONE
session and issues ONE POST. The same key is what makes #3713's in-flight 409
benign: a 409 is retried, and the retry replays rather than losing the write.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from tortoise.capture_receipts import capture_outcome, may_keep_entry
from tortoise.session_attribution import sanitize_attribution_field

__all__ = [
    "CAPTURE_RECORDING_DISABLED_CODE",
    "DEFAULT_BOUNDS",
    "DISCARD_BYTES_EXCEEDED",
    "DISCARD_CORRUPT",
    "DISCARD_CORRUPT_IDENTITY",
    "DISCARD_COUNT_EXCEEDED",
    "DISCARD_ENTRY_GROWTH_REFUSED",
    "DISCARD_ENTRY_TOO_LARGE",
    "DISCARD_HTTP_REJECTED",
    "DISCARD_SPOOL_SATURATED",
    "DISCARD_TRANSCRIPT_EMPTY",
    "DISCARD_TRANSCRIPT_TORN",
    "PROBE_SESSION_ID_PREFIX",
    "SESSION_HARNESSES",
    "Bounds",
    "FlushSummary",
    "PostOutcome",
    "Snapshot",
    "backoff_delay",
    "capture_health_line",
    "capture_key",
    "capture_status_path",
    "classify_failure",
    "clear_terminal_failure",
    "conflict_refusal",
    "content_digest",
    "count_pending_captures",
    "entry_key",
    "flush_spool",
    "is_probe_session_id",
    "is_spooled",
    "list_spool_metas",
    "outcome_unrecorded",
    "quota_refusal",
    "read_capture_status",
    "read_discards",
    "read_spool_meta",
    "read_spool_turns",
    "refusal_code",
    "refusal_code_list",
    "refusal_label",
    "remove_spool_entry",
    "reset_terminal_entries",
    "spool_dir",
    "unrecorded_captures",
    "write_capture_status",
    "write_spool_entry",
]

# The spool is CAPPED, not sampled (agent-infra#2100): these two ceilings are what bound the
# per-turn synchronous prune, so a backlogged spool can never make a turn's own
# work grow without limit. They are deliberately NOT lowered to the measured
# incident's size — a blocked box's captures are the user's data, and evicting
# them to make a number look better is the data loss the retry policy exists to
# avoid. Both legs share the directory and a parity test pins the pair equal.
SPOOL_MAX_ENTRIES = 20000
SPOOL_MAX_TOTAL_BYTES = 256 * 1024 * 1024
# Must exceed the SERVER's legal maximum, or a legal capture is discarded as
# oversized: 500 turns x 5000 chars x up to 4 UTF-8 bytes/char ~= 10 MB, plus
# the envelope. (A 4 MiB ceiling silently discarded legal CJK sessions.)
SPOOL_MAX_ENTRY_BYTES = 16 * 1024 * 1024
#: The durable per-box capture STATUS record, in the spool ROOT (agent-infra#2100).
#: ONE file for BOTH legs — the Pi leg (`SPOOL_STATUS_FILE`) writes and reads this
#: same name with the same shape, and both legs share one spool directory, so a
#: second record would let the two surfaces of one box disagree about whether it
#: is blocked (the false PASS agent-infra#2100 exists to remove).
CAPTURE_STATUS_FILE = "status.json"
#: The dedupe stamp for REFUSALS, in the spool ROOT beside ``status.json``.
#:
#: A refused session is refused on EVERY turn (the Pi hook snapshots at each
#: `turn_end`) and has no spool entry to carry a marker, so without a stamp the
#: ledger grows one line per turn for the session's whole life — inside the spool
#: root, counted against no ceiling. Bookkeeping only: never a record of the
#: capture state, never read as a verdict.
CAPTURE_REFUSAL_STAMP_FILE = ".refusal-stamp.json"
#: How many DISTINCT refused (session, reason) pairs the stamp remembers.
#:
#: One slot was not enough: the shape this seam is built for is an indefinite
#: keyless backlog, where MORE THAN ONE session is refused while the spool sits
#: unchanged. With a single stamp, A and B overwrite each other and each then
#: appends one ledger line per turn — the amplifier the stamp exists to close,
#: still open at N lines/turn. Bounded on purpose: an unbounded map would just be
#: the append-only file it replaced. Oldest-written pair is evicted first, so the
#: worst case is a RE-record (the safe direction), never a silent drop.
CAPTURE_REFUSAL_STAMP_MAX = 32
#: The server's machine-readable 402 categories. #4614 made the 402 carry one
#: precisely because capture clients are FORBIDDEN from prose-matching the
#: message; the Pi leg names the same two (`QUOTA_EXCEEDED_CODE`,
#: `COHORT_COST_CAP_CODE`), so the operator reads the same cause from either.
QUOTA_EXCEEDED_CODE = "quota_exceeded"
COHORT_COST_CAP_CODE = "cohort_cost_cap"
_REFUSAL_CODES = (QUOTA_EXCEEDED_CODE, COHORT_COST_CAP_CODE)
#: #14350 (D1): the server's machine-readable CAPACITY category
#: (``hosted_api._CAPTURE_CAPACITY_CODE``). Declared here for the same reason as
#: the two 402 categories above: this client ships independently of the server,
#: so it names the category rather than matching prose, and the Pi leg names the
#: same string.
#:
#: ⛔ Why a CAPACITY refusal is special at all. It is the one RETRIED refusal in
#: this module that is charged to NOBODY: every other refusal the spool retries is
#: a verdict about the ENTRY and so is charged to its ``attempts``. (A PERMANENT
#: refusal is never RETRIED — it is quarantined, which advances ``attempts`` and then
#: marks the entry terminal, so no pass POSTs it again; #7708.) ⚠️ "Charged
#: to the entry" also does NOT mean "not recorded on the box": the two questions are
#: INDEPENDENT, and ``_record_capture_status``'s docstring is their one home — its
#: axes list is the rule, not this comment.
#: A capacity refusal is a verdict about the BOX, in the same instant, for every
#: entry: the server is simply running ``_CAPTURE_MAX_IN_FLIGHT`` captures right
#: now. Charging it to the entry is what turned a 908-entry backlog into
#: ``attempts`` 10–17 — one saturated pass charged EVERY entry, and exponential
#: backoff then pushed most of them hours out, so the head stopped falling while
#: every surface reported a drain in progress (#14342 §7.3).
CAPTURE_CAPACITY_CODE = "capture_capacity_saturated"
#: #14700: the server's machine-readable IN-FLIGHT-CONFLICT category
#: (``hosted_api._CAPTURE_SESSION_IN_FLIGHT_CODE``).
#:
#: ⛔ Why this is a SECOND code and not the capacity one. Both refusals arrive on
#: ``POST /v1/sessions`` and both clear by waiting, which is why this client used
#: to fold them into one anonymous ``deferred`` count — and that fold is the
#: defect: a ``429`` says the BOX is full (wait for a slot) while a ``409`` says
#: THIS session is being captured by somebody else (wait for the winner, then
#: replay). One label for two causes means the operator cannot triage a log line
#: at all, which is what #14700's measured record showed: the 2026-11-25 line
#: read ``HTTP 409 retry_after=30s`` — no ``code``, no message, no cause.
#:
#: Declared here for the same reason as the 402 and capacity codes above: this
#: client ships independently of the server, so it NAMES the category rather than
#: matching prose. ⛔ Both legs name it — `tortoise/pi-hooks/tortoise-capture.ts`
#: carries the same constant and the same classifier (`conflictRefusal`), because
#: the two legs share ONE spool directory and ONE `status.json`, so a label only
#: the Python leg writes would read as an unlabelled refusal from the other.
CAPTURE_IN_FLIGHT_CODE = "capture_session_in_flight"
#: #14700: the org-POLICY ``409`` on the same route — "Session recording is
#: disabled for this team/graph" (``hosted_api._CAPTURE_RECORDING_DISABLED_CODE``).
#:
#: ⛔ THE ONLY ``409`` ON THIS ROUTE THAT DOES NOT CLEAR BY WAITING. A human
#: switches recording on (the dashboard, or
#: ``tortoise_manage_sources(enable, agent_sources)``); a retry never can. So this
#: code — and ONLY this code — is routed to the terminal arm in ``_flush_one``:
#: recorded, KEPT on disk (#7708 never unlinks the turn log) and re-armed by
#: ``session drain --retry-terminal``. Charging it to ``attempts`` instead spent a
#: backoff PER ATTEMPT — re-charged on every later pass that found the entry past
#: that attempt's window, and never ended — and left the turn unfiled behind a
#: label an operator read as "we are over quota" — the defect #14700 measured.
CAPTURE_RECORDING_DISABLED_CODE = "capture_recording_disabled"
#: The class name a ``409`` gets when the server sent NO category.
#:
#: ⛔ BOTH of this route's conflicts are typed as of #14700 — the in-flight
#: duplicate carries ``capture_session_in_flight`` and the org-policy arm carries
#: ``capture_recording_disabled`` (``hosted_api._capture_recording_disabled_body``)
#: — so an UNTYPED ``409`` is no longer "the one without a code": it is a server
#: OLDER than the typed body (#14704 typed the first arm, #14700 the second), a
#: proxy or gateway that rewrote the body, or a future server arm. The client
#: therefore names the MECHANISM it can actually observe (a refusal on the
#: resource's STATE) and leaves the server's bytes in ``detail`` for the operator.
#: Naming it ``capture_recording_disabled`` would assert a cause this leg never saw
#: — the same lie as describing a 409 as a capacity refusal — and, since that code
#: is the terminal one, would strand a capture whose only problem was two writers
#: racing one session (#3129), a condition that clears by itself.
CAPTURE_STATE_CONFLICT_CODE = "capture_state_conflict"
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 6 * 60 * 60
#: #14350: how many times ONE pass yields to a capacity refusal before it gives
#: up and lets the next opportunity continue.
#:
#: The drain runs DETACHED (``session-start.sh`` backgrounds it with ``nohup``),
#: so waiting costs the box nothing but the claim — but an unbounded wait would
#: hold the claim for as long as the box is busy, which is the opposite of what a
#: lease is for. Three yields honour the server's own ``retry_after`` (30 s) up to
#: three times, ≈90 s of politeness, after which the pass ends and reports
#: ``capacity_stopped``. The head has still not RISEN (nothing was charged and no
#: backoff was armed), so monotone progress is preserved either way; the next
#: SessionStart resumes from the same oldest entry.
DRAIN_CAPACITY_YIELDS = 3
#: #14350: the drain's EXPLICIT in-flight ceiling.
#:
#: ONE POST at a time, per box. This is the ceiling the epic asks for, and it is
#: a *cap on how much of the server's capture budget the drain may hold*, not a
#: throughput knob: the server admits ``_CAPTURE_MAX_IN_FLIGHT`` = 8 concurrent
#: captures for the whole box (live captures + every drainer), so a drainer
#: holding c slots leaves 8 − c for the user. At c = 1 a live capture is refused
#: only when seven OTHER live captures are in flight; at c = N (N concurrent
#: drains — the pre-#14350 shape) the drain alone can take all eight, which is the
#: measured refusal this issue starts from. One POST at a time is also what makes
#: the ceiling OBSERVABLE: the value is a property of the loop below, not of a
#: pool, so no configuration can raise it without editing this file.
#:
#: ⛔ WHAT IT ACTUALLY BOUNDS, stated because the first version of this comment
#: overstated it (#14423 review, P2). It is **1 POST per PASS**, and the claim is
#: what makes that "per box": every UNTARGETED pass takes the spool claim first, so
#: concurrent untargeted passes cannot overlap at all. A TARGETED pass
#: (``only_session_id`` — the live session's own shutdown filing) takes no claim on
#: purpose, so it can POST while the claim holder is awaiting one; the box's real
#: worst case is therefore **2** in flight, not 1, and it is 2 only in that
#: overlap. That is the number this constant should be read as: it is a per-pass
#: ceiling, and the claim — not this constant — is what serialises the passes.
#: ⚠️ No test asserts the per-pass property itself: the constant is read by no code
#: (it is a stated ceiling), and the loop below issues one POST at a time by
#: construction. The test pins the value and the claim serialisation, and this
#: note is where the difference is written down rather than implied away.
DRAIN_MAX_IN_FLIGHT = 1
# `attempts` is clamped to this before `backoff_delay` computes 2**(n-1): the
# backoff saturates (30 * 2**10 > 6 h) long before, and a corrupt stored value
# of 10**400 would otherwise try to materialise an astronomically large int.
_MAX_ATTEMPTS = 64

#: An entry that can never be filed: its bytes exceed ``max_entry_bytes``, so no
#: attempt could ever succeed. RECORDED and KEPT when the entry already exists on
#: disk (marked ``terminal_failure``, never retried) — never unlinked (capture-loss
#: residual 5). It used to be the ONE branch that deleted a PREVIOUSLY SPOOLED
#: capture: a 1 KB conversation was destroyed by one oversized turn, below every
#: other ceiling. A fresh snapshot that is oversized was never on disk, so there
#: the record alone is the whole story — and NOTHING was retained, which is why
#: retention is a property of the RECORD (``retained``) and not of this reason.
DISCARD_ENTRY_TOO_LARGE = "entry_too_large"
#: A write that would take an EXISTING entry past ``max_entry_bytes`` while the
#: content already on disk is UNDER that bound. The write is refused and the
#: stored entry is left EXACTLY as it was — legal and fileable, not retried-less.
#: Marking it terminal instead (what `entry_too_large` did when the on-disk
#: content was fine) abandoned a conversation the server would have accepted: the
#: drain skips a terminal entry forever and `count_pending_captures` excludes it,
#: so a perfectly legal capture sat on disk uncounted and undelivered. A refused
#: GROWTH is a delay, exactly like a refused new session.
DISCARD_ENTRY_GROWTH_REFUSED = "entry_growth_refused"
DISCARD_COUNT_EXCEEDED = "spool_count_exceeded"
DISCARD_BYTES_EXCEEDED = "spool_total_bytes_exceeded"
#: The spool is at a ceiling with NOTHING evictable, so a NEW session is
#: REFUSED rather than deleting an undelivered one. A refusal is a DELAY (the
#: harness's own session log still holds the conversation); a cap eviction is a
#: LOSS — ``_discard_entry`` unlinks the turn log and no surface can deliver it.
DISCARD_SPOOL_SATURATED = "spool_saturated"
#: The turn log is ABSENT or ZERO BYTES: there is provably no transcript to
#: keep, so the entry (meta + empty log) is removed. This is the ONLY
#: transcript-related reason that may unlink.
DISCARD_TRANSCRIPT_EMPTY = "transcript_empty"
#: A transcript that cannot be read at all (EACCES, EISDIR, non-UTF-8 bytes).
DISCARD_TRANSCRIPT_UNREADABLE = "transcript_unreadable"
#: The turn log EXISTS with bytes but yields no parseable turn — a torn UTF-8
#: append (CJK/emoji, written raw), a non-UTF-8 tail, or a path that is not a
#: readable file. The entry is RECORDED and KEPT (marked terminal), NEVER
#: unlinked: the intact prefix — or the only copy — is still on disk, and a
#: read/decode failure must never delete user data (#7708 follow-up).
DISCARD_TRANSCRIPT_TORN = "transcript_torn"
#: An UNEXPECTED failure while filing one entry (a bug, not a classification):
#: recorded and backed off, but the entry is KEPT — an internal bug must never
#: delete user data.
DISCARD_ENTRY_FAILED = "entry_failed"
#: The spool's own `entries/` listing cannot be read — every capture is invisible.
DISCARD_SPOOL_UNREADABLE = "spool_unreadable"
DISCARD_CORRUPT = "corrupt_entry"
#: A turn in the incoming snapshot carries a source identity that is present
#: but NOT a non-empty string (``doc_id``/``source_id``/``source_ref``). The
#: write is REFUSED before anything is read or written, and the stored entry
#: (if any) is left byte-identical — serialising it would silently drop the
#: label and file an unlabelled turn (#16006).
DISCARD_CORRUPT_IDENTITY = "corrupt_source_identity"
#: The META could not be READ: EACCES/EACCES-adjacent I/O refusals (``EIO``,
#: ``EISDIR``, ``ESTALE``) or an ``ENOENT`` that raced another drain's unlink.
#: We never saw the bytes, so we know nothing about whether they are valid
#: (#11802).
#:
#: Distinct from ``DISCARD_CORRUPT``, which now means only "the bytes were read
#: and are not a usable meta". The two used to share one ``except OSError`` /
#: ``except JSONDecodeError`` arm, and the shared arm reported a READ refusal as
#: "meta is not valid JSON" — a statement about bytes the process never opened —
#: then quarantined the turn log and unlinked the meta.
#:
#: This arm RECORDS and KEEPS (``retained: True``): the meta and its turn log
#: stay where they are and the next drain retries. A read refusal is a property
#: of WHO IS ASKING, not of the entry — the same file is often perfectly
#: readable a second later or by another uid — so destroying it turns a
#: permission mismatch into permanent loss. The meta is also the only copy of
#: the ``session_id``/``client_captured_at`` that anchor the ``AgentSession``
#: Event (``docs/ONTOLOGY.md`` §5, content-addressed ``eventId``) and of the
#: retry state, so removing it makes the entry unfilable by any verb
#: (``_quarantine_log`` says so itself).
DISCARD_META_UNREADABLE = "meta_unreadable"
#: A filesystem error while writing the spool — recorded, never silent.
DISCARD_WRITE_FAILED = "spool_write_failed"
#: A PERMANENT HTTP refusal (4xx). The entry is RECORDED and KEPT (#7708): the
#: turn log on disk is the only copy, and a permanent refusal is a *filing*
#: failure, not a *capture* failure. The entry is marked terminal
#: (``terminal_failure``) so the drain does not retry it — a terminal, recorded
#: state, never a silent drop and never an unlink.
DISCARD_HTTP_REJECTED = "http_rejected"

#: Discard reasons where the entry is NOT removed — the capture is still on the
#: spool, so it is not a loss.
#:
#: Everything else in the ledger reached it through ``_discard_entry``, which
#: records and then UNLINKS the turn log + meta: a real loss.
#:
#: The distinction exists because a caller's exit code must answer "was anything
#: LOST?" — never "is the ledger non-empty?". ``DISCARD_ENTRY_FAILED`` is an
#: internal bug (an unexpected raise while filing); ``DISCARD_HTTP_REJECTED`` is
#: a permanent refusal; ``DISCARD_ENTRY_TOO_LARGE`` is an entry no attempt could
#: ever file. In ALL cases the entry is kept (backed off, marked terminal), so
#: treating any as a failure would report a capture as lost while it is still on
#: disk (#3971, #7708).
#:
#: ⛔ RETENTION IS A PROPERTY OF THE CASE, NOT OF THE REASON. This set is the
#: fallback for a reason that is retained in EVERY case; a record may say what
#: actually happened with an explicit ``retained`` flag (see
#: `is_lost_discard`). `entry_too_large` needs it: the arm that keeps a
#: previously spooled entry retains everything, while a FRESH oversized snapshot
#: never reached the disk — nothing was retained, and folding the two together
#: made the instrument report a capture that never existed as "not lost".
RETAINED_DISCARD_REASONS = frozenset(
    {DISCARD_ENTRY_FAILED, DISCARD_HTTP_REJECTED, DISCARD_TRANSCRIPT_TORN,
     # A saturation REFUSAL deleted nothing: it is a refusal to ADMIT, recorded
     # so the state is visible. Counting it as a lost capture would report the
     # inverse of what happened (capture-loss review, issue 5).
     DISCARD_SPOOL_SATURATED,
     # A refused GROWTH deleted nothing either: the stored entry is untouched
     # and still fileable, so the capture survives to be delivered.
     DISCARD_ENTRY_GROWTH_REFUSED,
     # An over-bound entry is now RECORDED + KEPT (terminal) instead of unlinked,
     # so it is not a loss either — the same instrument rule: the ledger must not
     # report a destroyed capture when the turn log is still on disk.
     DISCARD_ENTRY_TOO_LARGE,
     # A meta we could not READ is recorded and KEPT (#11802): nothing was read,
     # concluded, quarantined or unlinked, so the entry survives to retry. The
     # arm also writes `retained: True` on the record — this membership is the
     # reading for a record that carries no flag (an older leg's line).
     DISCARD_META_UNREADABLE,
     # A corrupted source identity refuses the write and leaves the stored entry
     # byte-identical — nothing is deleted, so it is never a loss (#16006).
     DISCARD_CORRUPT_IDENTITY})


def is_lost_discard(record: dict) -> bool:
    """True when a ledger record means the entry was REMOVED (a real loss).

    A retained discard (``RETAINED_DISCARD_REASONS``) is recorded only, so the
    capture survives to retry. Use this — not ``summary.discarded`` — to decide
    whether a capture attempt actually lost anything.

    An explicit ``retained`` flag on the record WINS over the reason: the reason
    is shared by arms with opposite outcomes (see
    ``RETAINED_DISCARD_REASONS``), and the record is the only place that knows
    which arm ran. A record without the flag keeps the reason-keyed reading, so
    a ledger line written by an older leg or a hand-written test record still
    classifies.
    """
    retained = record.get("retained")
    if isinstance(retained, bool):
        return not retained
    return record.get("reason") not in RETAINED_DISCARD_REASONS


@dataclass(frozen=True)
class Bounds:
    """The spool's COUNT and BYTE ceilings (never a TTL — see the module doc)."""

    max_entries: int = SPOOL_MAX_ENTRIES
    max_total_bytes: int = SPOOL_MAX_TOTAL_BYTES
    max_entry_bytes: int = SPOOL_MAX_ENTRY_BYTES


DEFAULT_BOUNDS = Bounds()


@dataclass
class Snapshot:
    session_id: str
    turns: list[dict]
    source: str
    machine_id: str
    model: str | None = None
    harness: str = "claude"
    # #3516 §B: which producer captured this session — 'hook' (the in-process
    # hook/CLI leg) or 'store_sync' (the store-sync backstop). It is the ONLY
    # discriminator that makes the hook-liveness check falsifiable: without it
    # the two lanes POST identical rows and a dead hook greens. None (absent)
    # is honest — a backfill/import producer has no lane, and the server stores
    # absence, never a fabricated lane.
    capture_lane: str | None = None
    # #3516 §B / #3515 piece 12: the client's OWN capture instant (unix seconds)
    # and the clock it came from. The floor compares THIS against the install
    # time — never the server's ``capturedAt``, which is the ingest transaction
    # time and so can only ever pass. ``..._source`` values: 'cli_observed'
    # (stamped at hook fire), 'entry_timestamp' (the store-sync lane's clock —
    # the session log entry's own timestamp) or 'unknown' (an admitted backfill
    # gap, which can never count as a pass). 'file_mtime' is a retained legacy
    # member that no producer sends any more.
    client_captured_at: float | None = None
    client_captured_at_source: str | None = None
    # #17320: destination-bound spooling. Endpoint + org + graph are frozen at
    # spool time so a later drain from another repo cannot misroute this capture.
    # Secrets are NEVER part of this metadata.
    destination: dict | None = None
    #: #17320: SHA-256 fingerprint of the capture credential, stored only for
    #: org-unbound destinations so a replay under a different key is held.
    credential_fingerprint: str | None = None
    # Local Pi re-import source for a parked manual retry. Never sent.
    import_transcript_path: str | None = None
    import_turns: int | None = None  # Parsed source count before windowing.
    # None means no observation. A CLI that saw no source before its POST
    # supplies (None, None, None), so it cannot undo a concurrent first
    # snapshot. The digest also detects an in-place growth of the same path.
    import_prior_source: tuple[str | None, int | None, str | None] | None = None


@dataclass
class PostOutcome:
    """What one upload attempt observed. ``body`` is the parsed 2xx body.

    ``retry_after_s`` is the wait the server ADVERTISED on the ``Retry-After``
    HEADER, in seconds (#14700) — unclamped, ``None`` when it advertised none.

    ⛔ Why a header field exists at all, when every other field is body-derived:
    ``POST /v1/sessions`` answers two ``409``s whose distinction is the WAIT. The
    typed one (#14704) repeats it in the body; the PRE-#14704 one carries it only
    in this header over a bare prose body. Without this field the client cannot
    tell "another writer has it, wait 30 s" from "this org has recording switched
    off, no retry clears it" on those deployments — and guessing produced a
    false ``capture: BLOCKED`` on the normal race (review finding). Reading the
    header is not prose-matching (#4614 forbids that, and the header is
    machine-readable).
    """

    ok: bool
    status: int | None = None
    detail: str = ""
    body: dict = field(default_factory=dict)
    retry_after_s: float | None = None


#: The key a 2xx body (and the spool meta of the entry it filed) uses to say the
#: server has NOT recorded whether extraction ran. Set by
#: ``__main__._session_post._refused`` for the ``PENDING`` verdict, which
#: ``session_confirm._extraction_verdict`` returns only when the confirmation read
#: matched the posted turns AND the served ``extraction.outcome_known`` is
#: explicitly ``False`` — #12374, landed as ``5e5845b141`` — and copied onto the
#: spool entry by ``_flush_one`` so the state outlives the run.
#:
#: ⚠️ TWO producers write this key into ONE shared meta, one per leg: the
#: Python-CLI ``_session_post._refused`` above, and — since **#12603** — the Pi
#: leg's confirm-on-refusal READ (``tortoise-capture.ts``
#: ``refusalOutcomeVerdict``: a retryable refusal → ``GET
#: /v1/sessions/<id>`` → turn match → explicit ``extraction.outcome_known:
#: False``). Before #12603 the Pi stamp branch had no live input and ``session
#: health`` on a Pi box reported nothing for a session in exactly this state.
#:
#: ⛔ TWO body shapes reach this vocabulary, and conflating them is how the Pi leg's
#: port went dead (measured in #12460's lane):
#:   * the synthesised confirmation body — ``{"confirmed": "filed" |
#:     "unextracted"}`` (plus ``extraction_mode`` for ``UNEXTRACTED``), and on the
#:     PENDING arm of ``_session_post._refused``, ``{"confirmed": "pending",
#:     "extraction_outcome": "unknown"}``. ``_session_post`` builds it for a
#:     REFUSAL THAT COMMITTED; Python-only, and the Pi hook POSTs to
#:     ``/v1/sessions`` directly so it never sees this shape;
#:   * the raw capture receipt (``hosted_api`` POST ``/v1/sessions``:
#:     ``{session_id, turns, extracted, points, extraction_mode, …}``) — carries
#:     NEITHER ``confirmed`` nor ``extraction_outcome``, so both legs derive what
#:     they can from ``extracted >= 1`` alone (see ``outcome_recorded``). ⛔ NOT
#:     from ``extraction_mode``: it says only that THIS request skipped extraction,
#:     and a keyless re-capture records no outcome at all — a cleared marker there
#:     is the false-PASS direction (PR #12507 review).
UNRECORDED_OUTCOME_KEY = "extraction_outcome"
UNRECORDED_OUTCOME_VALUE = "unknown"


def outcome_unrecorded(body) -> bool:
    """True when a 2xx body says the EXTRACTION OUTCOME was never recorded.

    THE one definition of the state #12379 owns, so the three surfaces that see
    one wire body (the spool drain, the day-file drain and the spool entry's own
    durable marker) cannot drift apart about it.

    ⛔ It is NOT "extracted nothing". A keyless capture (#4188) or a team with
    extraction switched off (#4258) genuinely produced no memory points and the
    server SAYS so (``outcome_known: true``); those keep their priced deferral,
    because re-extracting them is the remedy that works. ⚠️ ``outcome_known`` is
    read off the STORED session (``capture_ok is not None``), not per write: a
    keyless RE-capture writes no new outcome, so a session whose ``capture_ok``
    is NULL (built by a driver that never records one) STAYS ``outcome_known:
    false``, while a session that already carries a recorded lane keeps reading
    true. The re-capture is therefore never evidence either way — which is why
    this marker is stamped from the server's explicit word and never inferred
    from a zero. This marker means the opposite — the server has not said either
    way — so pricing it would offer a re-attempt for a session that may already
    have extracted (the #12362 bug).

    Deliberately narrow and fail-safe: only the explicit marker counts. A body
    from a tree that does not carry #12362, a malformed body, or ``None`` all
    read as "nothing known to be unrecorded" — an absent marker never
    fabricates a trace, and it never suppresses a real one.
    """
    return (isinstance(body, dict)
            and body.get(UNRECORDED_OUTCOME_KEY) == UNRECORDED_OUTCOME_VALUE)


#: The ``confirmed`` verdicts that mean the capture's ending is settled, so a marker
#: standing over one of them is stale. ``filed`` is ``extracted >= 1``
#: (#12374's ``FILED`` verdict); ``unextracted`` is the confirmation read's "durable,
#: no points visible yet" (``session_confirm.UNEXTRACTED``) — a verdict that fires on
#: any zero count BEHIND A TURN MATCH (a non-empty mismatch or a grown set returns
#: ``TURNS_MISSING``, an absent one ``UNKNOWN`` — both defer), not only on a
#: store-only capture, and which
#: ``_session_post`` derives from a GET read of the session — ⚠️ that read
#: qualifies the verdict since #12374 (``_extraction_verdict`` answers
#: ``PENDING`` for an explicit ``outcome_known: False``), so an ``unextracted``
#: confirmation now means "matched turns, no points visible, and the server did
#: not say the outcome is unrecorded". It is still not POSITIVE evidence: a body
#: with no ``extraction`` block reads ``None`` and opens the same verdict.
#: Everything else —
#: ``pending`` (still unknown), ``replayed`` (already captured, says nothing about
#: extraction), an absent verdict, a malformed body — leaves the marker alone.
#:
#: ⛔ A store-only ``extraction_mode`` (``no-provider`` / ``extraction-disabled``,
#: #4188 / #4258) is NOT on this list, and no constant is kept for it: it says
#: only that THIS REQUEST skipped extraction, while the server records the durable
#: outcome only on a non-replay (``hosted_api._record_session_state = (not
#: session_existed) if store_only``) — so a keyless RE-capture records NOTHING yet
#: still reports ``no-provider`` with ``extracted: 0``. Clearing a marker on that
#: destroys the only trace of a session nobody resolved (found in review of
#: PR #12507, verified against ``hosted_api``). The ``unextracted`` verdict reaches
#: this module through the ``confirmed`` vocabulary above instead, which
#: ``_session_post`` derives from a GET read (:func:`session_confirm.confirm_capture`)
#: rather than from the receipt.
RECORDED_OUTCOME_VERDICTS = ("filed", "unextracted")


def outcome_recorded(body) -> bool:
    """True when a 2xx body settles how the capture ended.

    The inverse question to :func:`outcome_unrecorded`, and the ONLY evidence
    allowed to clear the spool marker. It is deliberately narrow: an
    uninformative body (``replayed``, a bare 2xx, a malformed one) must not be
    read as a settled outcome — that reading is what deleted the only trace on
    the routine resume/clear/compact replay path (see ``_flush_one``'s comment).

    ⚠️ RESIDUAL, the counterpart of ``outcomeRecorded`` in
    ``tortoise/pi-hooks/tortoise-capture.ts``: ``unextracted`` is not POSITIVE
    proof that the server recorded an extraction outcome. #12374's
    ``_extraction_verdict`` answers ``PENDING`` for an explicit
    ``outcome_known: False``, so the verdict cannot fire on the measured
    unrecorded state — but a served detail with no ``extraction`` block at all
    (a pre-#3520 server, a fake) reads ``None`` and still opens it. The clause is
    kept because #12379's accepted decision is that a keyless session must stop
    being reported unresolved forever.

    ⛔ TWO body shapes reach this function, and reading only one of them made the
    clear inert on whichever leg saw the other (#12460's verification measured
    exactly that, twice — once on the Pi leg, once here):

      * the **synthesised confirmation** body (``{"confirmed": "filed" |
        "unextracted"}``) ``__main__._session_post`` builds for a REFUSAL that
        turned out to have committed;
      * the **raw capture receipt** (``hosted_api`` POST ``/v1/sessions``:
        ``{session_id, turns, extracted, points, extraction_mode, …}``), which is
        every ROUTINE 2xx on both legs and carries neither ``confirmed`` nor
        ``extraction_outcome``.

    The receipt clause is the same evidence ``session_confirm.confirm_capture``
    turns into its ``FILED`` verdict: ``extracted >= 1`` ⇒ extraction ran. A
    REPLAY reports ``extracted: 0``, so the routine resume/clear/compact path can
    never satisfy it.

    ⛔ ``extracted: 0`` in a normal mode is NOT evidence. The capture handler the
    transport bound abandoned may still be extracting — the server's own "no
    outcome yet" state — so a zero is AMBIGUOUS, not a negative, and reading it
    as one is the #12362 bug wearing the other mask.

    ⛔ A store-only ``extraction_mode`` is NOT evidence either, and is deliberately
    not read here: it says only that THIS REQUEST skipped extraction, while the
    server records the durable outcome only on a non-replay (``hosted_api``:
    ``_record_session_state = (not session_existed) if store_only``) — so a keyless
    RE-capture records nothing yet still reports ``no-provider``. Clearing there
    would destroy the only trace of a session whose outcome was never recorded.
    The ``unextracted`` verdict reaches this leg from a GET confirmation read
    instead, through the ``confirmed`` vocabulary above — and that read is a
    turn-match plus a zero, so it cannot tell a store-only re-capture from a
    resolved store-only outcome either (see the residual below).
    """
    if not isinstance(body, dict):
        return False
    verdict = body.get("confirmed")
    if (isinstance(verdict, str)
            and verdict.strip().lower() in RECORDED_OUTCOME_VERDICTS):
        return True
    extracted = body.get("extracted")
    # ``session_confirm.session_extracted``'s rule exactly: a bool or a
    # non-integer reads as 0, so an odd count can never satisfy the test.
    return (isinstance(extracted, int) and not isinstance(extracted, bool)
            and extracted >= 1)


class _ReadConfirmation(PostOutcome):
    """A read-back confirmed already-stored chat turns without a new 2xx POST."""


class _ConfirmedWhileDisabled(_ReadConfirmation):
    """A read-back confirmed stored chat turns, while the POST returned policy 409."""


class _OriginRemoval(dict):
    """Marks an origin-removal payload so transport refuses text-only confirmation."""


def _recording_accepted(summary: FlushSummary) -> bool:
    """True only when a genuine 2xx POST (not a read confirmation) filed a capture."""
    if summary.filed <= 0:
        return False
    ok_outcomes = [o for o in summary.outcomes.values() if o.ok]
    if not ok_outcomes:
        return True
    return any(not isinstance(o, _ReadConfirmation) for o in ok_outcomes)


@dataclass
class FlushSummary:
    #: POSTs this pass made. ⚠️ It counts EVENTS, not distinct entries: a pass
    #: that yields three times on a capacity refusal and retries the SAME entry
    #: reports ``attempted == 4`` for one capture. Read it with
    #: ``capacity_yields``/``deferred`` beside it — the counter is honest about
    #: what it counts, and a reader who takes it for "entries touched" is the one
    #: making an inference the number never made.
    attempted: int = 0
    filed: int = 0
    deferred: int = 0
    skipped: int = 0
    # Entries INSIDE their backoff window — deferred by a previous refusal, not
    # by anything wrong now. Counted separately from `skipped` because since
    # #4714 moved 402 from "discard" to "defer", a quota-blocked spool reaches a
    # steady state where EVERY drain skips and nothing is attempted: without
    # this counter the drain prints nothing at all and N captures sit unfiled
    # invisibly (the discard ledger used to be the signal).
    held_by_backoff: int = 0
    # Deliberately not attempted: the session that is LIVE right now, held back
    # for its own final flush (see ``exclude_session_id``). Counted separately
    # from ``skipped`` so the drain reports WHICH it did.
    held_back: int = 0
    #: Subset of ``held_back`` held only by the idle-debounce floor (#17757).
    #: Named separately so a drain line distinguishes an idle-held session from
    #: the live-session exclusion or a probe refusal.
    idle_held: int = 0
    # `session verify` probes refused filing (they are synthetic by
    # construction). Separate from `held_back` so a drain can SAY a refusal
    # happened: a silent refusal would leave an operator wondering why a
    # spooled session never lands.
    probe_refusals: list[dict] = field(default_factory=list)
    # Entries marked TERMINAL by a previous permanent refusal: KEPT on disk
    # (never unlinked) but never retried. Counted separately so a spool where
    # every entry is terminal still prints a line on every drain instead of
    # reaching the silent steady state `held_by_backoff` was added to close
    # (#4714); the data-loss consequence of deletion is what #7708 closes.
    terminal: int = 0
    #: agent-infra#2100: how many refusals this pass identified as QUOTA refusals
    #: (402, or a body carrying one of the server's 402 categories). The
    #: difference between "the network is flaky" and "this box's graph allowance
    #: is exhausted": only the second keeps refusing until a human acts, which is
    #: what makes the backlog a named ``capture: BLOCKED (n queued, 402 quota)``
    #: state rather than a growing silent queue.
    quota_refusals: int = 0
    #: agent-infra#2100: the IDENTITY of the last quota refusal this pass saw
    #: (``{"status", "code", "detail"}``) — the count above says HOW MANY, this
    #: says WHICH cause, which is what the durable record and the BLOCKED line
    #: need (the org's spend cap must not read as a plan quota). Mirrors the Pi
    #: leg's ``summary.quota``.
    quota: dict | None = None
    #: #12379: how many of the 2xx answers in THIS pass said the server had not
    #: recorded the extraction outcome (see :func:`outcome_unrecorded`). The
    #: session ids are kept beside the count because a number with no id is not
    #: actionable — the surviving trace a human can act on is the marker on the
    #: entry itself (``unrecorded_captures``), and this pair is what the
    #: drain's own line names.
    unrecorded: int = 0
    unrecorded_sessions: list[str] = field(default_factory=list)
    #: #14350 (D1): this pass did NOT run because another drainer holds the
    #: spool's claim (`tortoise.drain_claim`). The correct answer for the second
    #: of two concurrent drains — every entry it would have attempted is still on
    #: the spool and the HOLDER is working the same list. Distinct from every
    #: other zero-progress state (`held_by_backoff` = refused earlier, `terminal`
    #: = never retried, `held_back` = the live session) because it is the only one
    #: that is another PROCESS's doing.
    held_by_claim: bool = False
    #: #15054 review: this pass was TARGETED (`only_session_id` / `--file <one>`), so
    #: it examined ONE session and silently returned for every other entry
    #: (`_flush_one`'s first filter, which has no counter of its own). Its silence
    #: therefore proves nothing about the rest of the spool, and a writer that read
    #: `attempted == 0` as "nothing is due" let a targeted investigation pass ERASE a
    #: standing crash verdict. Published as a predicate input, not as a count.
    targeted: bool = False
    #: #14350: the pass ENDED early because the server refused a POST for CAPACITY
    #: (``capture_capacity_saturated``). Nothing was charged to the entry's
    #: ``attempts`` and no backoff was armed — that is the difference between this
    #: and a per-entry deferral, and it is what keeps the head monotone.
    capacity_stopped: bool = False
    #: #14350: the identity of that refusal (``{"status", "code"?,
    #: "retry_after"?, "detail"?}``), so the drain line and the durable status
    #: record can name the cause instead of counting a deferral.
    capacity: dict | None = None
    #: #14350: how many times this pass yielded and retried the same entry before
    #: stopping (``DRAIN_CAPACITY_YIELDS`` is the ceiling). Published so a busy
    #: box's drain says it politeness-waited rather than looking stuck.
    capacity_yields: int = 0
    #: #15054 review: how many ATTEMPTS the server refused for CAPACITY. Distinct
    #: from ``capacity_yields``, which counts only the refusals that were followed
    #: by a retry: the refusal that STOPS the pass (the cap, or a targeted pass
    #: that may not yield) breaks out before ``capacity_yields`` is incremented, so
    #: ``capacity_yields`` under-counts refusals by exactly one whenever the pass
    #: ends on one. :attr:`filing_crashed` needs the exact count — it subtracts
    #: these from ``attempted`` to recover the number of FILING attempts, and an
    #: off-by-one there is a false PASS (measured: `attempted=5,
    #: capacity_yields=3, filed=0, entry_failed=1` missed the crash).
    capacity_refusals: int = 0
    #: #14700: the identity of the last STATE-CONFLICT refusal (``409``) this pass
    #: saw — ``{"status", "code", "retry_after"?, "detail"?}``, where ``code`` is
    #: ALWAYS present (see :func:`conflict_refusal`).
    #:
    #: ⛔ WHY THIS IS SEPARATE FROM ``quota``/``capacity`` AND WHY IT DOES NOT
    #: STOP THE PASS. A conflict is about ONE session (two producers filing the
    #: same id, or an org policy refusing this write), so the entries behind it in
    #: the queue may file perfectly well — stopping would turn one racy session
    #: into a stalled backlog. The entry keeps its backoff and the bytes stay in
    #: the spool (the retry is unchanged, #14704's recorded conclusion), so what
    #: this field buys is the LABEL: before it, a ``409`` reached the operator as
    #: the same anonymous ``deferred N`` as a capacity 429, with no ``code``
    #: anywhere, and the measured capture-retry line (#14700, 2026-11-25) was
    #: literally ``HTTP 409 retry_after=30s``.
    conflict: dict | None = None
    #: #14700: how many CONFLICT refusals this pass saw (an entry can be refused
    #: twice if a later pass re-attempts it). The count and the identity are kept
    #: apart for the same reason ``quota_refusals``/``quota`` are.
    conflict_refusals: int = 0
    #: #14700: the conflict that is RECORDABLE as the box's last refusal — a
    #: ``409`` whose class no client-side wait is known to clear, seen on an entry
    #: the pass left PENDING (on its backoff clock). ``None`` means "nothing to
    #: record": either no 409, or every 409 this pass saw was an in-flight race
    #: (which clears itself and is the entry's business, not the box's), or a peer
    #: filed the conflicted content inside the pass.
    #:
    #: ⛔ It is a SEPARATE dict from ``conflict`` above, not a flag beside it, and
    #: that is a review finding: ``conflict`` is last-WINS, so pairing it with a
    #: boolean made the record depend on queue order — a pass that saw a policy
    #: ``409`` and then an in-flight one recorded the in-flight code (and skipped
    #: the record) instead of keeping the standing cause it had already observed.
    conflict_record: dict | None = None
    #: #14700: how many CONFLICT refusals this pass put on an entry's backoff
    #: clock. Conflict-SCOPED on purpose: ``deferred`` is the pass total (it also
    #: counts 5xx/quota deferrals), so subtracting it from ``conflict_refusals``
    #: attributed another entry's deferral to the conflict and suppressed the
    #: skipped clause (review finding, both legs).
    conflict_deferred: int = 0
    #: #14700: how many conflict refusals were followed by ``_entry_is_filed`` —
    #: a concurrent writer filed the same content inside the POST window, so the
    #: conflict RESOLVED. Conflict-scoped for the same reason as the counter above.
    conflict_skipped: int = 0
    #: #14700: how many deferred attempts were refused under each ``code=`` label.
    #: ``deferred N`` alone is the line #14700 measured: it counts refusals without
    #: naming one, so "we are over quota" and "the server refuses this write" read
    #: identically — and only one of those is fixed by waiting. Every deferred
    #: attempt lands in exactly one bucket, and :func:`refusal_code` is total, so an
    #: unlabelled deferral cannot happen. Mirrors the Pi leg's ``refusalCodes``.
    refusal_codes: dict[str, int] = field(default_factory=dict)
    #: #14700 review (P2): how many entries this pass found PARKED by the policy
    #: `409` (``terminal_failure.code == capture_recording_disabled``) — counted
    #: BEFORE any filter, so a TARGETED pass sees them too.
    #:
    #: ⛔ IT IS THE **RE-ARM** LIST, not the standing carry's evidence — the carry
    #: re-derives that at record time (:func:`policy_parked_ids` with no list), so a
    #: peer that parks an entry INSIDE this pass's window cannot make the carry
    #: conclude the evidence is gone. It must be this pass's PASS-START view,
    #: because a pass must not re-arm the entries it just parked. A standing record
    #: that neither a filing nor a human can ever release masks every later cause
    #: (measured: a ``--retry-terminal`` re-arm followed by a genuine 402 left the
    #: box reading `409 recording disabled`
    #: forever — a wrong cause AND a wrong documented remedy). Mirrors the Pi leg's
    #: ``policyParked``.
    policy_parked: int = 0
    #: #14350: the operator line naming WHO holds the claim when this pass gave up
    #: (``held_by_claim``). A count alone cannot be acted on — the pid and the
    #: lease expiry are what tell a human whether to wait or investigate.
    claim_holder: str | None = None
    #: #14350: the pass STOPPED because it no longer held the claim (a peer took
    #: it over after our refresh was missed). Recorded rather than raised: the
    #: correct response is to stop being the second drainer, which the pass has
    #: already done.
    lost_claim: bool = False
    #: ⛔ WHY it stopped, so a WRITE FAILURE is not reported as a peer takeover
    #: (review follow-up to #14518): `"takeover"` (the record is not ours) or
    #: `"write_failed"` (ours, but the lease had expired and the refresh write
    #: could not be published). Mirrors the Pi leg's `lostClaimReason`.
    lost_claim_reason: str | None = None
    #: #14350: the claim could not be CREATED, so this pass ran WITHOUT the
    #: cross-process exclusion. Never a silent state — see
    #: `tortoise.drain_claim.DrainClaimUnavailable` — and never a silent WORRY
    #: either: `claim_unavailable_reason` is what the operator line prints, because
    #: `DrainClaimUnavailable` covers more than one cause (an unwritable root, and an
    #: obstruction at the claim path that `acquire` refused to delete) and a
    #: hard-coded "unwritable spool root" sentence is false for the second (review
    #: finding).
    claim_unavailable: bool = False
    claim_unavailable_reason: str | None = None
    discarded: list[dict] = field(default_factory=list)
    outcomes: dict[str, PostOutcome] = field(default_factory=dict)
    #: #17320: legacy entries with no frozen destination were held rather than
    #: replayed blindly to the current repo's target; and destination-bound
    #: entries whose destination had no resolvable credential were held safely.
    held_unresolved_destination: int = 0
    unresolved_destination_sessions: list[str] = field(default_factory=list)
    held_unresolved_credential: int = 0
    unresolved_credential_sessions: list[str] = field(default_factory=list)

    @property
    def lost(self) -> list[dict]:
        """The ledger records that mean the capture is GONE.

        ``discarded`` is the FULL ledger, retained entries included, because the
        ledger is an audit surface — it must record every anomaly. An exit code
        must key on THIS instead: ``entry_failed`` keeps the entry on the spool
        with a backoff, so it is a deferral, not a loss (#3971).
        """
        return [d for d in self.discarded if is_lost_discard(d)]

    @property
    def filing_crashed(self) -> bool:
        """Every filing attempt in this pass raised an UNCLASSIFIED failure.

        ``entry_failed`` is a DEFERRAL, not a loss (:attr:`lost`), so it must not
        raise: one bad entry may not wedge the drain. But when it is the ONLY
        thing that happened — attempts were made, nothing was filed, and every
        attempt ended in ``entry_failed`` — the pass did not make progress, it
        crashed on every entry it touched, and the cause is a WHOLE-PASS fact
        (a missing dependency) that a per-entry backoff will retry forever. So it
        is also a pass verdict, and the writer the backstop's health line reads
        (``store_sync._record_spool_outcome``) takes it from here: without it a
        crashed pass kept ``{ok: true}`` and the line carried NO ``store-sync
        FAILED`` term at all. Measured on a box whose CLI resolution fell back to
        a `python3` without the CLI's own dependencies: 3,993 attempts, 0 filed,
        and a stored `ok: true`.

        ``attempted`` counts EVENTS, not entries, and a CAPACITY refusal retries the
        SAME entry (`continue`, same index), so every refusal adds one to
        ``attempted`` without adding a filing attempt. Subtracting
        ``capacity_refusals`` is what makes the two comparable — without it a pass
        that was refused on a 429 and THEN crashed reports `failures=1,
        attempted=2` and the crash is missed (measured).

        ⛔ Subtract ``capacity_refusals``, NOT ``capacity_yields``: the refusal
        that STOPS the pass breaks out before ``capacity_yields`` is incremented
        (the cap check and the "targeted pass must never yield" check both precede
        it), so the yield counter is short by one on exactly the saturated boxes
        this verdict exists for. Measured on a real drain (one crashing entry, one
        capacity-refused entry): `attempted=5, capacity_yields=3, filed=0,
        entry_failed=1` — `1 >= 5-3` is false, so a pass that filed nothing and
        crashed every entry it touched still persisted `{ok: true}`.

        ⚠️ There is deliberately no ``attempted > 0`` arm: an entry can raise in
        the steps BEFORE the POST (turn read, digest), which records
        ``entry_failed`` without incrementing ``attempted``. Such a pass filed
        nothing and crashed everything it touched, so it is a crash — an
        ``attempted > 0`` guard would mask precisely that case while adding
        nothing (``failures <= 0`` already covers a pass that attempted nothing).

        ⚠️ The ``filed > 0`` arm is DEFENCE IN DEPTH against the comparison AS
        WRITTEN: a pass with any success cannot reach the failure comparison while
        it is ``failures >= attempted - capacity_refusals``, so removing that arm
        alone reds no row (measured). It is the counterweight to a WIDENED
        comparison (``failures > 0``) — the over-reporting change a future reader
        is most likely to make — and that pair reds the partial-drain row in one
        measurement. A partial drain is progress, never a crash verdict about the
        box.

        ⚠️ This is the RAISING case only. A transport outage does not raise —
        `_session_post` turns every transport failure into a ``PostOutcome`` with
        ``ok=False`` — so a pass whose ONLY failures are deferrals has no
        ``entry_failed`` record and this flag stays false BY DESIGN; that verdict
        belongs to the outcome-classification path, not here. ⛔ That is a statement
        about deferrals ALONE, not about a MIXED pass: an entry can raise before the
        POST (turn read, digest) without incrementing ``attempted``, so a pass with
        one such entry and one transport-deferred entry is a crash (``attempted=1,
        failures=1`` satisfies ``failures >= attempted - capacity_refusals`` — and
        note ``deferred`` reads **2**, not 1, because the raising arm bumps it too;
        the comparison does not use that number, so it is stated here only to stop
        a future reader from "correcting" it back) and it SHOULD be — nothing was
        filed, and an entry did
        raise. The reason token then names ``entry_failed``, which is the one grep
        that leads to the exception text; the outage half is #15053's verdict to
        carry, not this flag's. And a pass can be both a crash and a LOSS (an unlinked
        ``transcript_empty`` entry beside a raising one): this flag says nothing
        about losses — ``lost`` is the axis to read for that.

        ⛔ BUT ONLY FOR A PRE-POST RAISE — and saying "a MIXED pass IS a crash"
        without that qualifier was an OVER-CLAIM this docstring used to make. An
        exception raised FROM the POST (after ``attempted += 1``) leaves the counter
        counting the raise itself, so with ``filed == 0`` every ATTEMPT contributes
        exactly one ``attempted`` — a capacity refusal re-attempts the SAME entry
        (``continue  # same index``), so count attempts, not entries — and the
        attempts partition into raises, capacity refusals, non-capacity deferrals,
        and attempts that are NEITHER: a quarantine for a non-keepable status, or a
        body a concurrent flush filed while the POST was in flight. So
        ``attempted - capacity_refusals = raises + non_capacity_deferrals + NEITHER``,
        ⛔ not ``raises + non_capacity_deferrals``: those last attempts are not
        deferrals and suppress the verdict the same way. What does NOT suppress it is
        a **capacity** refusal — it bumps ``attempted``, ``deferred`` AND
        ``capacity_refusals``, so it cancels out and such a mixed pass IS still a
        crash verdict (measured: `attempted=5, deferred=5, capacity_refusals=4,
        failures=1` -> ``filing_crashed=True``, persisted ``{ok: false, reason:
        'entry_failed'}``). Measured for the two suppressing shapes: 1 raise + 1
        permanent rejection -> `attempted=2, deferred=1, discarded=[entry_failed,
        http_rejected]` -> ``filing_crashed=False``, and the same pass plus a
        capacity refusal -> `attempted=6, deferred=5, capacity_refusals=4` -> still
        ``False``. ⛔ Not ``attempted = raises + deferrals``: the raising arm bumps
        ``deferred`` too, so that form double-counts the raise. Measured on a real
        ``run_sweep``: 2 raises -> ``ok: false, reason: 'entry_failed'``; 1 raise +
        1 transport deferral -> ``attempted=2, deferred=2, discarded=1,
        spool.error=None``, persisted ``{ok: true, reason: null}`` with the crashed
        entry still unfiled;
        1 raise + 2 transport deferrals the same. So a mixed pass is detected ONLY
        when the raise precedes the counter bump OR every other attempt it contains
        is a capacity refusal.

        That residual false PASS is NOT this flag's to close, because the defect is
        the DENOMINATOR including entries whose failure never raised — i.e. exactly
        the arithmetic #15053 owns ("a sweep that filed nothing because its attempts
        failed must report"). Fixing it here would mean subtracting deferrals too,
        which makes this flag claim a verdict about the transport that it cannot
        name. It is recorded there with this measurement rather than papered over
        here.
        """
        if self.filed > 0:
            return False
        failures = sum(1 for d in self.discarded
                       if d.get("reason") == DISCARD_ENTRY_FAILED)
        if failures <= 0:
            return False
        return failures >= self.attempted - self.capacity_refusals


# ── Paths ──────────────────────────────────────────────────────────────────


def spool_dir(env: Mapping[str, str] | None = None) -> Path:
    """The local capture spool. ``TORTOISE_CAPTURE_SPOOL_DIR`` overrides it.

    ``env`` is the environment the CALLER means — pass the env a hook was fired
    under, not this process's. Every lookup below honours it, because a caller
    that pins ``HOME`` (as `session verify` callers do) would otherwise have
    the seam write to one spool and the verification look in another, and
    report a false "nothing to clean up" (#4714 review).

    Fail-safe in tests: a test (or a PROCESS a test spawns) must never reach the
    developer machine's real spool (#3721's trap). Under pytest the path is
    derived DETERMINISTICALLY from the test id, so every process of one test
    shares one spool and none of them touches ``~/.tortoise``.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    override = source.get("TORTOISE_CAPTURE_SPOOL_DIR")
    if override:
        return Path(override)
    test_id = source.get("PYTEST_CURRENT_TEST")
    if test_id:
        digest = hashlib.sha256(_utf8(test_id)).hexdigest()[:16]
        return Path(tempfile.gettempdir()) / "tortoise-capture-spool-tests" / digest
    home = source.get("HOME")
    base = Path(home) if home else Path.home()
    return base / ".tortoise" / "capture-spool"


def _entries_dir(root: Path) -> Path:
    return root / "entries"


def _meta_path(root: Path, session_id: str) -> Path:
    return _entries_dir(root) / f"{entry_key(session_id)}.meta.json"


def _log_path(root: Path, session_id: str) -> Path:
    return _entries_dir(root) / f"{entry_key(session_id)}.turns.jsonl"


def _pi_source_path(root: Path, session_id: str) -> Path:
    return _entries_dir(root) / f"{entry_key(session_id)}.pi-source.json"


def _discard_path(root: Path) -> Path:
    return root / "discarded.jsonl"


# ── Keys ───────────────────────────────────────────────────────────────────


#: The OPTIONAL source-identity keys a turn may carry through the spool
#: (#16006). Only these three, only as non-empty strings, only when present —
#: an absent/empty value is OMITTED (the turn stays byte-identical to a plain
#: chat turn), and a present non-string value is a corrupted identity, REFUSED
#: rather than silently downgraded into an unlabelled turn. Matches
#: ``extractor_v2._PROVENANCE_KEYS`` order, and the TS leg (`serialiseTurn` /
#: `parseSpoolTurns`) carries the same three.
_SOURCE_IDENTITY_KEYS = ("doc_id", "source_id", "source_ref")


def _has_source_identity(turns: Iterable[object]) -> bool:
    """True when any turn carries a source-identity key (#16006).

    Matches ``_canonical_turn``'s inclusion rule: absent, ``None``, and empty
    ``""`` stay plain-chat-equivalent, while any stated non-empty value
    (including malformed non-string/whitespace values, fail-closed) counts as
    carrying source identity so text-only confirmation refuses to prove durability.
    """
    if isinstance(turns, (str, bytes)) or not isinstance(turns, Iterable):
        return False
    return any(
        isinstance(turn, Mapping)
        and any(turn.get(key) not in (None, "") for key in _SOURCE_IDENTITY_KEYS)
        for turn in turns
    )


def _canonical_turn(turn: dict) -> dict:
    """The canonical wire form of one turn: `role`, `content`, then any stated
    source identity, in a fixed key order.

    The fixed order is what makes `content_digest`/`capture_key` byte-identical
    to `_serialise_turn` (the log bytes) and to the TS leg's
    `serialiseTurn`/`contentDigest` for the same turn. A missing `role`/`content`
    or a present, non-empty, whitespace/NON-string identity value raises
    `ValueError`: silently dropping it would turn a labelled turn into an
    unlabelled one.
    """
    if (
        not isinstance(turn, dict)
        or not isinstance(turn.get("role"), str)
        or not isinstance(turn.get("content"), str)
    ):
        raise ValueError("capture turn must carry string 'role' and 'content'")
    obj = {"role": turn["role"], "content": turn["content"]}
    for key in _SOURCE_IDENTITY_KEYS:
        value = turn.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"capture turn {key!r} must be a non-empty string when present, "
                f"got {value!r}")
        obj[key] = value
    return obj


def _turn_prefix_equal(a: dict, b: dict) -> bool:
    """Two turns are the SAME for the append/rewrite decision (#16006).

    A changed `doc_id`/`source_id`/`source_ref` is a DIVERGENCE — a full
    rewrite — never an append that would carry the old label forward silently
    while the snapshot states a new one. Tolerant like the pre-existing `.get()`
    comparison: an absent/empty label compares equal on both sides, so a plain
    chat turn still extends a plain chat prefix byte-for-byte.
    """
    if a.get("role") != b.get("role") or a.get("content") != b.get("content"):
        return False
    return all((a.get(k) or "") == (b.get(k) or "") for k in _SOURCE_IDENTITY_KEYS)


def content_digest(turns: list[dict]) -> str:
    """sha256 of the canonical turns — the dedup + capture-key source."""
    blob = json.dumps(
        [_canonical_turn(t) for t in turns], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(_utf8(blob)).hexdigest()


_DESTINATION_FIELDS = ("endpoint", "org_id", "graph_id")


def _safe_destination_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v:
        return None
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in v):
        return None
    if "," in v:
        return None
    return v


def key_fingerprint(api_key: str | None) -> str | None:
    """One-way fingerprint of a capture credential (never the secret itself)."""
    if not isinstance(api_key, str) or not api_key.strip():
        return None
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def normalize_destination(value: object) -> dict | None:
    """Validate a frozen spool destination carrying ONLY the allowlisted fields.

    ``org_asserted`` records whether ``org_id`` is a PROJECT assertion (from
    ``.tortoise.json``) or only a credential-store hint. Only an assertion is
    sent as ``X-Tortoise-Org``: a store org can drift from its key, and
    repeating it turns that drift into a permanent 403 PROJECT_ORG_MISMATCH.
    Absent reads as asserted (the pre-#17320 contract).
    """
    if not isinstance(value, dict):
        return None
    endpoint = _safe_destination_value(value.get("endpoint"))
    if endpoint is None:
        return None
    endpoint = endpoint.rstrip("/")
    if not endpoint:
        return None
    org_id = _safe_destination_value(value.get("org_id"))
    graph_id = _safe_destination_value(value.get("graph_id"))
    return {"endpoint": endpoint, "org_id": org_id, "graph_id": graph_id,
            "org_asserted": value.get("org_asserted") is not False}


def _meta_destination(meta: object) -> dict | None:
    if not isinstance(meta, dict):
        return None
    # Nested canonical form, plus tolerant flat-key reads for hand/older writes.
    nested = normalize_destination(meta.get("destination"))
    if nested is not None:
        return nested
    flat = {
        "endpoint": meta.get("endpoint"),
        "org_id": meta.get("org_id"),
        "graph_id": meta.get("graph_id"),
    }
    if any(k in meta for k in _DESTINATION_FIELDS):
        return normalize_destination(flat)
    return None


def _same_spool_route(before: dict, after: dict) -> bool:
    return (_meta_destination(before) == _meta_destination(after)
            and before.get("credential_fingerprint") == after.get("credential_fingerprint"))


def destination_key(destination: dict | None) -> tuple[str, str | None, str | None] | None:
    d = normalize_destination(destination)
    if d is None:
        return None
    return (d["endpoint"], d["org_id"], d["graph_id"])


def destination_headers(destination: dict | None) -> dict[str, str]:
    d = normalize_destination(destination)
    if d is None:
        return {}
    headers: dict[str, str] = {}
    if d.get("org_id"):
        headers["X-Tortoise-Org"] = d["org_id"]
    if d.get("graph_id"):
        headers["X-Tortoise-Write-Graph"] = d["graph_id"]
    return headers


def _write_destination_fields(meta: dict, destination: dict | None) -> None:
    if destination is None:
        return
    meta["destination"] = dict(destination)
    meta["endpoint"] = destination["endpoint"]
    meta["org_id"] = destination.get("org_id")
    meta["graph_id"] = destination.get("graph_id")


def _snapshot_destination(snapshot: Snapshot) -> dict | None:
    raw = getattr(snapshot, "destination", None)
    if raw is None:
        raw = {
            "endpoint": getattr(snapshot, "endpoint", None),
            "org_id": getattr(snapshot, "org_id", None),
            "graph_id": getattr(snapshot, "graph_id", None),
        }
    return normalize_destination(raw)


def _key_for_digest(session_id: str, digest: str,
                    destination: dict | None = None) -> str:
    seed = f"{session_id}\u0000{digest}"
    d = normalize_destination(destination)
    if d is not None:
        seed += "\u0000dest\u0000" + json.dumps(
            [d["endpoint"], d["org_id"], d["graph_id"]],
            separators=(",", ":"), ensure_ascii=False,
        )
    return hashlib.sha256(_utf8(seed)).hexdigest()


def capture_key(session_id: str, turns: list[dict],
                destination: dict | None = None) -> str:
    """The stable, content-addressed client idempotency key."""
    return _key_for_digest(session_id, content_digest(turns), destination)


def _saved_sha256(value: object) -> str | None:
    """Keep malformed metadata out of refusal stamps and ledger entries."""
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None


def _matches_saved_chat(meta: dict, turns: list[dict], digest: str) -> bool:
    """Check whether plain-chat turns match saved digest/key (including legacy order)."""
    if "capture_key" not in meta and "content_digest" not in meta:
        return False
    sid = meta.get("session_id")
    if not isinstance(sid, str):
        return False
    dest = _meta_destination(meta)

    def agrees(candidate: str) -> bool:
        return (
            meta.get("content_digest", candidate) == candidate
            and (
                "capture_key" not in meta
                or meta["capture_key"] == _key_for_digest(sid, candidate, dest)
            )
        )

    if agrees(digest):
        return True
    # Legacy writers hashed input order (`content` first) before storing `role` first.
    if all(not _has_source_identity([t]) for t in turns):
        content_first = [{"content": t["content"], "role": t["role"]} for t in turns]
        blob = json.dumps(content_first, separators=(",", ":"), ensure_ascii=False)
        return agrees(hashlib.sha256(_utf8(blob)).hexdigest())
    return False


def _matches_saved_turns(
    meta: dict,
    turns: list[dict],
    digest: str,
    origin_sensitive: bool,
) -> bool:
    """Verify parsed turn log matches saved meta before delivering (#16006)."""
    pending = meta.get("pending_digest")
    if isinstance(pending, str) and pending and pending == digest:
        return True
    sid = meta.get("session_id")
    if not isinstance(sid, str):
        return False
    dest = _meta_destination(meta)
    if origin_sensitive:
        if (
            meta.get("content_digest") == digest
            and meta.get("capture_key") == _key_for_digest(sid, digest, dest)
        ):
            return True
    elif _matches_saved_chat(meta, turns, digest):
        return True
    # Preserve #7708 crash-after-append recovery: the fsync'd append landed but
    # the meta write did not, so the saved meta describes the stored PREFIX.
    # Applies to a labelled prefix too (#16627 review): the digest/key compare is
    # the same exact identity check, and dropping it retained the entry forever.
    tc = meta.get("turns_count")
    if isinstance(tc, int) and not isinstance(tc, bool) and 0 < tc < len(turns):
        prefix = turns[:tc]
        prefix_digest = content_digest(prefix)
        if origin_sensitive:
            matched = (
                meta.get("content_digest") == prefix_digest
                and meta.get("capture_key") == _key_for_digest(sid, prefix_digest, dest)
            )
        else:
            matched = _matches_saved_chat(meta, prefix, prefix_digest)
        if matched:
            return True
    return False


def _retain_unverified(root: Path, meta: dict, digest: str) -> dict:
    """Record a retained refusal when stored turns disagree with saved metadata."""
    saved_key = _saved_sha256(meta.get("capture_key"))
    saved_digest = _saved_sha256(meta.get("content_digest"))
    stamp = hashlib.sha256(
        f"{saved_key or ''}:{saved_digest or ''}:{digest}".encode("ascii")
    ).hexdigest()
    return _record_refusal(root, {
        "session_id": meta["session_id"],
        "capture_key": saved_key,
        "reason": DISCARD_TRANSCRIPT_TORN,
        "retained": True,
        "detail": "turns do not match the saved capture — kept for resubmission",
    }, stamp=stamp)


def _utf8(text: str) -> bytes:
    """Encode for HASHING, tolerating lone surrogates.

    A `session_id` (or turn text) can carry a lone surrogate — JS `JSON.stringify`
    emits one for an unpaired code unit, and a hand-written meta can contain
    anything. `str.encode("utf-8")` raises `UnicodeEncodeError` on those, which
    escaped `entry_key`/`capture_key`/`content_digest` on EVERY leg (crashing
    `session spool` with a traceback, and wedging the drain by making the entry
    unreadable-then-removable-never). `surrogatepass` is deterministic and
    injective, and for every normal id it produces the SAME bytes as plain
    `utf-8`, so no existing key or digest changes. The digest (never the raw id)
    is what lands in a filename.
    """
    return text.encode("utf-8", "surrogatepass")


def entry_key(session_id: str) -> str:
    """Filesystem-safe, collision-resistant stem for a session id."""
    return hashlib.sha256(_utf8(session_id)).hexdigest()[:32]


# ── Failure classification + backoff ───────────────────────────────────────


def classify_failure(status: int | float | None, detail: str = "") -> str:
    """``"retry"`` | ``"policy"`` | ``"permanent"`` — a PROJECTION of the contract.

    The status→class table lives ONCE, in
    :func:`tortoise.capture_receipts.capture_outcome` (``#5051``). This function
    keeps the narrower, pre-existing answer its callers ask — *"may this become
    valid by waiting?"* — so that ``#4675``'s receipt gates (pinned to the exact
    ``retry`` set by ``tests/test_session_confirm.py``) are unchanged by the
    re-declaration. **Consequence sites must not read this**: whether an entry
    may be KEPT is :func:`tortoise.capture_receipts.may_keep_entry` — ``retry``
    and ``policy`` are both kept, and only ``permanent`` terminalises (``#4895``:
    a suspended org's 403 is not a refusal of the bytes).

    TRANSIENT (``"retry"``): no status (network / timeout / an unparseable
    status), 5xx, 3xx (a redirect on a stored api_url must not delete the
    capture), the retryable 4xx family (402/408/425/429), and EVERY 409. On this
    idempotent upsert a 409 is either #3713's in-flight concurrency condition
    (retry then replays) or a policy state (recording disabled) the user can
    reverse — a capture must not be destroyed because recording was briefly
    off. Matching the server's prose is deliberately avoided: the client ships
    independently.

    POLICY (``"policy"``): 401/403/407 — a reversible authorization/entitlement
    refusal, resolved by fixing the credential or the org state rather than by
    re-sending the same bytes.

    402 is TRANSIENT, and calling it permanent destroyed user data (#4714).
    The hosted quota gate refuses a capture whose *estimated* point cost would
    cross the org's cap. Since #4614 that refusal is a STRUCTURED detail, not
    prose:

        {"detail": {"code": "quota_exceeded", "resource": "points",
                     "used": 24956, "limit": 25000, "estimate": 48,
                     "message": "Team points limit reached: 24956 in use + 48
                                  estimated for this capture exceeds 25000."}}

    `est` is computed from the INCOMING capture, so the identical capture
    succeeds the moment a node is freed or the tier changes — exactly the
    "becomes valid by waiting" property that defines transient here. Classified
    permanent, `_flush_one` routed it to `_discard_entry`, which unlinks the
    turn log and meta: the spool's only copy of the user's session was deleted
    by the drain, and the hook's own advice ("run `tortoise session drain` to
    file it") was what triggered the loss. The spool exists to survive a
    transient refusal and file it later; in a quota-bound deployment 402 is the
    transient refusal that actually occurs, so the mechanism was inverted for
    precisely its own use case.

    Not detected by prose: the client ships independently of the server's
    wording, and a capacity/billing refusal is a category, not a string. #4614
    gave the refusal that category (`detail.code`); this classifier still keys
    on the STATUS, deliberately — see the note below.

    ⚠️ The status-keyed verdict is a DATA-SAFETY decision and is NOT narrowed
    by #4614. Now that a category exists, a caller *could* treat a
    `quota_exceeded` 402 as terminal, and that would re-open the exact data
    loss #4714 closed: any entry this drain would otherwise file later would be
    unlinked instead. The category is for REPORTING and for the surfaces that
    can act on it (`website/apps/dashboard`, the `capture-errors` breadcrumb);
    the spool keeps deferring. #5051 has now ANSWERED the question of when a
    refusal is genuinely terminal: only the ``permanent`` class terminalises
    (`capture_receipts.capture_outcome`), and a ``policy`` refusal is kept.

    Any 402 is retried, with the ENTRY's `backoff_delay` capping the cadence —
    carried across turns, so a growing session is retried on the backoff clock
    rather than once per turn. That converts immediate loss into a BOUNDED,
    DEFERRED one: `SPOOL_MAX_ENTRIES` / `SPOOL_MAX_TOTAL_BYTES` still apply, and
    `prune_spool` evicts ONLY the already-filed class (oldest-first within it),
    with a recorded reason. An org that stays over quota therefore loses NO
    undelivered capture at all: nothing can file, so nothing is evictable and the
    spool SATURATES — new work is refused and recorded (`spool_saturated`) while
    the backlog is kept (capture-loss, 2026-11-01). Retry is the safe direction
    here: a bounded, recorded refusal versus irreversible unlink of the only
    copy.

    PERMANENT: every other 4xx — a malformed payload or an out-of-range turn
    count never becomes valid by waiting.
    """
    # Total over "no status", matching the Pi leg's classifyFailure exactly so
    # the two cannot disagree: None (never got one) and a value that is not a
    # usable finite number (an unparseable status). Without the isfinite arm a
    # NaN returned "permanent" while the Pi leg returned "retry" for the same
    # input — a divergence the cross-leg parity test is meant to make
    # impossible.
    #
    # The `math.isfinite` call is WRAPPED, not guarded by an isinstance: an int
    # too large to convert to a float (`math.isfinite(10**400)`) raises
    # OverflowError rather than returning inf, and an escaping error here would
    # DROP the capture — `__main__`'s `_spool_if_retryable` swallows it into
    # "spool write failed", and `_flush_one` reports `entry_failed`. That is
    # strictly worse than either verdict this function can return, and it also
    # made the Python leg diverge from the Pi leg, which pins the same absurd
    # magnitude to Infinity and answers "retry".
    #
    # `capture_outcome` owns all of that totality (including the `bool`-first
    # arm, because in Python a bool IS an int and `math.isfinite(True)` is True —
    # letting one fall through would route a corrupt status to a terminal
    # consequence and destroy a live capture).
    verdict = capture_outcome(status, detail)
    # ``landed`` is not reachable from a correct caller (every leg checks ``ok``
    # first) and projects onto this function's PRE-EXISTING answer for a 2xx
    # (``"permanent"`` — a 2xx is not a failure any caller should route), so
    # this stays a pure re-declaration rather than a behaviour change. Every
    # other class passes through unchanged.
    if verdict == "retryable":
        return "retry"
    return "permanent" if verdict == "landed" else verdict


def quota_refusal(outcome: PostOutcome) -> dict | None:
    """The QUOTA refusal this failed POST represents, or ``None`` (agent-infra#2100).

    :func:`classify_failure` deliberately keeps 402 TRANSIENT (the identical
    capture succeeds once a node frees) — that verdict is unchanged, and this is
    the OTHER question, asked for REPORTING: a 402 (or a body carrying one of the
    server's 402 categories — ``quota_exceeded`` for the plan allowance,
    ``cohort_cost_cap`` for the org's spend cap) is the ORGANIZATION's refusal,
    not this payload's. Naming it is what turns a silent backlog into
    ``capture: BLOCKED (n queued, 402 quota)``.

    The STATUS (and the server's own machine-readable CODE) is the contract,
    never the message: #4614 made the 402 carry a category precisely because
    the client ships independently of the server's prose.
    """
    detail = outcome.detail if isinstance(outcome.detail, str) else ""
    code = next((c for c in _REFUSAL_CODES if c in detail), None)
    status = outcome.status
    if status != 402 and code is None:
        return None
    refusal: dict = {"status": status if status is not None else 402}
    if code is not None:
        refusal["code"] = code
    if detail:
        refusal["detail"] = detail
    return refusal


def capacity_refusal(outcome: PostOutcome) -> dict | None:
    """The CAPACITY refusal this failed POST represents, or ``None`` (#14350).

    The sibling of :func:`quota_refusal`, and typed for the same reason: the
    server publishes ``detail.code = "capture_capacity_saturated"``
    (``hosted_api._CAPTURE_CAPACITY_CODE``) precisely so a capture client — which
    ships independently of the server's prose — can name the condition without
    matching a message.

    ⛔ What the caller does with this is the whole point of D1, and it is NOT
    what it does with a quota refusal. A quota refusal is about the ORGANIZATION
    and is reported (then deferred on the entry's backoff clock, unchanged). A
    CAPACITY refusal is about the BOX at this instant and is evidence about
    NOTHING on the spool — so the drain must not charge it to the entry's
    ``attempts``, and must not arm a backoff from it. It stops the pass instead
    (see :func:`flush_spool`); ``attempts`` then measures what it is for, the
    entry's own refusals, which is what makes the epic's ``attempts ≤ 3``
    falsifiable at all.

    Naming: the server's own category is copied through when it sent one, and
    the class is named when it did not — ``code`` is always
    ``capture_capacity_saturated`` because that is what this function just decided
    the refusal IS; ``detail`` keeps the server's bytes for the operator.
    ``retry_after`` is parsed out of the body when the server sent one (the drain
    honours it instead of inventing a cadence), and every field beyond ``status``
    and ``code`` is OPTIONAL — read it with ``.get``.
    """
    if outcome.ok:
        return None
    detail = outcome.detail if isinstance(outcome.detail, str) else ""
    status = outcome.status
    typed = CAPTURE_CAPACITY_CODE in detail
    # ⛔ THE STATUS IS THE TRIGGER, THE CODE IS THE NAME. Narrowing this to a
    # server that emits the category would leave the measured defect alive on
    # every deployment that does not send one (an older server, an upstream
    # limiter, a proxy): the entry would be charged for a condition that says
    # nothing about it, which is exactly the shape this change removes. A 429 IS
    # a saturation signal by construction.
    if status != 429 and not typed:
        return None
    # ⛔ THE SERVER'S OWN CATEGORY WINS WHEN IT SENT ONE. The capture lane has a
    # SECOND 429 — ``ingest_rate_limited`` (``hosted_api._ingest_rate_limited``) —
    # and relabelling it ``capture_capacity_saturated`` would name a category the
    # server never sent, disagreeing with its own ``/health`` counter about the same
    # refusal (found in review). The status still makes it BOX-level for the
    # charging rule, which is the part that matters here; the code only NAMES it.
    refusal: dict = {
        "status": status if status is not None else 429,
        "code": _parsed_refusal_code(detail) or CAPTURE_CAPACITY_CODE,
    }
    retry_after = _retry_after_seconds(detail)
    if retry_after is not None:
        refusal["retry_after"] = retry_after
    if detail:
        refusal["detail"] = detail
    return refusal


def conflict_refusal(outcome: PostOutcome) -> dict | None:
    """The STATE-CONFLICT refusal this failed POST represents, or ``None`` (#14700).

    The third sibling of :func:`quota_refusal` and :func:`capacity_refusal`, and
    typed for the same reason: a refusal an operator must be able to TRIAGE from
    one log line. Before this, a ``409`` was classified ``retryable`` by status
    alone and fell through to the generic deferral — ``attempts += 1``, a backoff
    armed, ``deferred += 1`` — so the drain printed the same ``filed 0, deferred
    N`` for a full box (a ``429``) and for a session two producers were racing
    (a ``409``), and the measured capture-retry line carried no ``code`` at all
    (#14700, 2026-11-25: ``HTTP 409 retry_after=30s``).

    ⛔ WHAT THIS DOES **NOT** CHANGE: the retry itself. A ``409`` here is
    #3713's in-flight duplicate — the SAME session_id is being captured by a
    concurrent writer (measured: two capture producers installed on one box both
    filing on shutdown), which the server answers with ``Retry-After: 30``. The
    winner finishes, the retry replays and takes the server's replay branch, and
    the content is filed. Treating the conflict as SUCCESS would be wrong
    (#3129: an admission inside that window reads ``capture_ok=NULL`` and can
    still fail), and terminalising it would strand a capture on a condition that
    clears by itself. So the entry keeps its backoff, the bytes stay in the
    spool, and only the NAMING changes.

    ⛔ And the naming is the point, with a BOUNDARY that must be stated because
    the trigger is the status. ``POST /v1/sessions`` has two conflicts: the
    in-flight duplicate (typed ``capture_session_in_flight`` since #14704, with
    ``retry_after``) and an org POLICY conflict (typed
    ``capture_recording_disabled`` since #14700, and deliberately NO
    ``retry_after`` — it is cleared by reversing the policy, not by waiting; the
    codeless prose shape survives only on a server older than the typed body). On a TYPED body the
    label is decidable — the server's own category is copied through, so the two
    conflicts read differently. On an UNTYPED 409 (a pre-#14704 server, an
    upstream proxy, any future arm) the client can only name the class it
    observed, and prose-matching the message is forbidden (#4614): both
    conflicts then read ``capture_state_conflict`` with the server's bytes in
    ``detail``, which is strictly more than the old behaviour gave — an
    operator gets the body, the status and a code — but it is NOT a decision
    the client can make on the server's behalf.

    ``retry_after`` is parsed out of the body when the server sent one (the
    in-flight 409 sends ``30``, matching its header), and every field beyond
    ``status`` and ``code`` is OPTIONAL — read it with ``.get``. ``code`` itself
    is NEVER absent: that is the property that makes an unlabelled 409
    unreachable from this function.
    """
    if outcome.ok:
        return None
    status = outcome.status
    # ⛔ THE STATUS IS THE TRIGGER — and NOT "verbatim the capacity arm's rule",
    # because that arm's trigger is a DISJUNCTION (`429` OR a body naming
    # `capture_capacity_saturated`, #14704's correction). Here it is the status
    # alone: an older server, a proxy or a gateway can conflict without sending
    # the category, and narrowing this to the typed body would leave that
    # deployment's 409 unlabelled — exactly the defect. 409 IS the conflict signal
    # by construction.
    if status != 409:
        return None
    detail = outcome.detail if isinstance(outcome.detail, str) else ""
    code = _parsed_refusal_code(detail) or CAPTURE_STATE_CONFLICT_CODE
    refusal: dict = {
        "status": 409,
        "code": code,
        # #14700: the split BETWEEN the two arms of this route, decided on the
        # machine-readable code and NOT on the status — the status→class table
        # (`capture_receipts.capture_outcome`) says every 409 is retryable, and it
        # is right to: an UNTYPED 409 may be the in-flight race, and destroying a
        # capture on that guess would lose a turn (#7708). Only the server can say
        # which 409 this is, so only a typed POLICY refusal terminalises here.
        # ⛔ `terminal` never means `deleted`: `_quarantine_entry` records the
        # refusal and KEEPS the turn log, and `--retry-terminal` re-arms it.
        "terminal": code == CAPTURE_RECORDING_DISABLED_CODE,
    }
    # The WAIT is the discriminator: the body's when the server typed it (#14704
    # repeats it there), else the ``Retry-After`` header — which is the ONLY place
    # a pre-#14704 server puts it (review finding: without this fallback the
    # normal race on such a deployment was recorded as a standing block).
    retry_after = _retry_after_seconds(detail)
    if retry_after is None:
        retry_after = getattr(outcome, "retry_after_s", None)
    if retry_after is not None:
        refusal["retry_after"] = retry_after
    if detail:
        refusal["detail"] = detail
    return refusal


#: A truncated typed refusal body: the transport caps the response body, and a refusal
#: that survives only as a PREFIX must still be nameable (#14700).
#:
#: ⛔ ANCHORED TO THE ENVELOPE THE PARSER ACCEPTS, and that is the whole point. An
#: unanchored ``"code"`` search is a different, WIDER reader than the parser it
#: stands in for: it found a code at a depth the parser deliberately refuses, and it
#: found one INSIDE a ``message`` that quotes JSON. Measured: a truncated
#: ``{"detail": {"error": {"code": "capture_capacity_saturated"}, …`` answered
#: ``capture_capacity_saturated`` while the same body WHOLE answered ``None`` — and
#: ``{"detail": {"message": "the server said \"code\": \"capture_recording_disabled\"…",
#: "code": "capture_session_in_flight"`` (truncated) answered the code inside the
#: SENTENCE, which ``conflict_refusal`` then marked ``terminal: True``. A repair that
#: widens what counts as the envelope is not a repair.
#:
#: So the prefix form accepts exactly the two hops ``_parsed_refusal_*`` accept —
#: ``{…}`` and ``{"detail": {…}}``, after the transport's ``HTTP <status> — `` prefix
#: is stripped — and nothing deeper.
_ENVELOPE_HEAD = r'\A\s*\{\s*(?:"detail"\s*:\s*\{\s*)?'
_A_QUOTED = r'"(?:[^"\\]|\\.)*"'
#: A truncated typed refusal body's field, ANCHORED to the envelope the JSON parser
#: itself accepts (``{…}`` or ``{"detail": {…}}``) — see `_refusal_field_prefix`.
_REFUSAL_FIELD_PREFIX = {
    # `code` is the first field the server builds, at either hop.
    "code": re.compile(_ENVELOPE_HEAD + r'"code"\s*:\s*"'),
    # `message` follows a `code` field, or stands alone in a body that carries none.
    "message": re.compile(
        _ENVELOPE_HEAD + r'(?:' + _A_QUOTED.join((r'"code"\s*:\s*', r'\s*,\s*'))
        + r')?"message"\s*:\s*"'
    ),
}


def _refusal_field_prefix(detail: str, key: str) -> str | None:
    """``<key>": "…`` out of a typed refusal body that is NOT valid JSON (cut off).

    ``key`` is ``code`` or ``message`` — the two fields both legs name a refusal by.
    Returns ``None`` unless the truncated body still starts as an accepted envelope
    AND reaches ``key``; a body cut before the field, or one whose value has no
    closing quote, answers ``None`` — the honest answer, and the caller then names
    the class itself.
    """
    pattern = _REFUSAL_FIELD_PREFIX.get(key)
    if not detail or pattern is None:
        return None
    # The PI leg composes `HTTP <status> — <body>`; the Python drain passes the raw
    # body. Strip to the first brace, then require the ANCHORED form.
    brace = detail.find("{")
    if brace < 0:
        return None
    head = detail[brace:]
    match = pattern.match(head)
    if not match:
        return None
    rest = head[match.end():]
    value = re.match(r'((?:[^"\\]|\\.)*)', rest)
    if not value:
        return None
    text = value.group(1)
    # ⛔ NO LENGTH BOUND. An earlier cut of this guarded `len(text) > 2000`, which
    # the Pi twin never had — so on a body whose (intact) message exceeded it the two
    # legs disagreed about ONE refusal: Python answered `None` and the ledger printed
    # its generic fallback while the Pi leg carried the server's own sentence. The
    # bound bought nothing either: this leg's transport keeps a machine-readable body
    # up to `__main__._ERROR_JSON_CHARS` (8192), so a value read here cannot exceed
    # ~8 KiB — the figure `_STATUS_DETAIL_CHARS` below is derived from — and the
    # 4096 that bound was reasoned from is the PI leg's suffix cap, not this one's.
    if not text:
        return None
    # A body cut INSIDE the value has no closing quote: refuse rather than hand back
    # a half sentence that reads like the server's own copy.
    if rest[len(text):len(text) + 1] != '"':
        return None
    return text


def _parsed_refusal_code(detail: str) -> str | None:
    """The server's machine-readable ``detail.code``, or ``None``.

    TOTAL, and it never raises: a JSON scalar, a missing/nested/absent code, or a
    non-string value answers ``None`` (the caller then names the class itself).
    Deliberately narrow to a STRING code — an operator-readable line and a durable
    status field both embed it, so a dict or a number would corrupt their grammar.

    ⛔ BUT "NOT VALID JSON" IS NOT "UNREADABLE" (review finding, P2-1): a body CUT
    mid-JSON still answers its code when the anchored ``"code"`` value survived the
    cut whole — that is the ``except`` arm below. ``None`` is the answer when the cut
    fell INSIDE that value, or when the prefix is not the anchored envelope.
    """
    if not detail:
        return None
    try:
        parsed = json.loads(detail)
    except (ValueError, TypeError):
        # ⛔ A CUT body still yields its code (#14700). The transport bounds the
        # response body (`__main__._bounded_error_body`: prose 500, machine-readable
        # 8192), so every typed body measured here now arrives WHOLE — the bound is
        # what saves the graph-layer arm, and this reader is the defence for a body
        # the ceiling still cuts (a typed body past 8192) or for a narrower bound
        # reappearing downstream. The sizes are kept because they are why a flat 500
        # was wrong: on the WIRE (starlette's compact separators, the `{"detail": …}`
        # envelope the client receives) it is 486 chars / 488 B for `default`,
        # 497 / 499 for the `g_<16hex>` id `sdk._graph_create`/`supabase_control`
        # mint — which FITS — and 507 / 509 for the `g_<26hex>` id
        # `_provision_graph` mints through `_short_id()`. So 500 cut the arm a
        # per-graph override on a PROVISIONED graph produces, MID-JSON. (Both are
        # what `graph_identity` calls "the shape every mint produces"; a UUID-shaped
        # id is not a graph id in this product and no row carries one.) Without this
        # fallback that body was named `capture_state_conflict` and retried on the
        # capacity cadence: #14700's defect, on the refusal a per-graph override
        # actually produces.
        return _refusal_field_prefix(detail, "code")
    node: object = parsed
    # ⛔ TWO hops, and the comment states the shapes actually REACHED: depth 0
    # (``{"code": …}``, a bare detail body) and depth 1
    # (``{"detail": {"code": …}}``, FastAPI's envelope). A body nested one level
    # deeper answers ``None`` — it is not a shape either leg produces, and the
    # caller then names the class itself rather than reading a deeper tree.
    for _ in range(2):
        if not isinstance(node, dict):
            return None
        code = node.get("code")
        if isinstance(code, str) and code:
            return code
        node = node.get("detail")
    return None


def _parsed_refusal_message(detail: str) -> str | None:
    """The ``message`` of a typed refusal body, or ``None`` (#14700).

    :func:`_parsed_refusal_code`'s sibling with the same two-hop tolerance
    (``{"message": …}`` and ``{"detail": {"message": …}}``). It exists because
    the policy ``409``'s SENTENCE is what a human has to read: a terminal record
    that named ``capture_recording_disabled`` but dropped the sentence would tell
    an operator that something is disabled without saying what to switch on — and
    the sentence names the remedy (the dashboard, or
    ``tortoise_manage_sources(enable, agent_sessions)``).

    TOTAL: any non-string, absent or empty value answers ``None``, and the caller
    then falls back to its own copy rather than raising.

    ⛔ A TRUNCATED body yields its sentence through the SAME anchored prefix reader
    the code uses (#14700) — but ONLY when the cut falls AFTER the value's closing
    quote, e.g. a LATER field was the one cut. The reader requires the closing
    quote (a half sentence printed as the server's own copy is worse than none), so
    a cut INSIDE the message still answers ``None`` and the caller's generic copy
    stands. Measured on the graph-layer body carrying the `g_<26hex>` id
    `_provision_graph` mints (507 chars on the wire): the message's closing quote is
    the character at index 504, so this reader answers only for cuts of 505 chars or
    more — the old 500-char cap could never reach it, which is why the sentence and
    the code disagree about THAT cut unless a later field was what got cut. The case
    it exists for is exactly that one, and the Pi twin recovers both through one
    function on both legs.
    """
    if not detail:
        return None
    try:
        parsed = json.loads(detail)
    except (ValueError, TypeError):
        return _refusal_field_prefix(detail, "message")
    node: object = parsed
    for _ in range(2):
        if not isinstance(node, dict):
            return None
        message = node.get("message")
        if isinstance(message, str) and message:
            return message
        node = node.get("detail")
    return None


def _retry_after_seconds(detail: str) -> float | None:
    """The server's ``Retry-After`` value from a refusal body, or ``None``.

    TOTAL over every shape: an unparseable body, a JSON scalar, a nested
    ``detail`` object, a string, a negative or non-finite number — each answers
    ``None`` (the caller then falls back to its own bounded cadence) rather than
    raising inside the drain's per-entry guard.
    """
    if not detail:
        return None
    try:
        body = json.loads(detail)
    except (ValueError, TypeError):
        return None
    candidates = [body]
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        candidates.append(body["detail"])
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        value = candidate.get("retry_after")
        number = None
        if isinstance(value, bool):
            number = None
        elif isinstance(value, (int, float)):
            # ⛔ `float(value)` on a huge JSON integer RAISES (OverflowError: int
            # too large to convert to float) — an unparseable-by-magnitude body
            # from a hostile or buggy server would then take down the caller's
            # per-entry loop, which is exactly what this function's TOTAL
            # contract forbids. Found in #14700's review, where the new
            # `conflict_refusal` became the second caller.
            with contextlib.suppress(OverflowError, ValueError, TypeError):
                number = float(value)
        elif isinstance(value, str):
            with contextlib.suppress(ValueError, OverflowError):
                number = float(value)
        if number is not None and math.isfinite(number) and number >= 0:
            return number
    return None


#: A machine-readable ``code`` for EVERY refusal status the capture path can see
#: (#14700). The server's own ``detail.code`` always wins when it sent one; this
#: table is the FALLBACK, and it exists so no retry line can be emitted without
#: a label.
#:
#: ⛔ WHY A FALLBACK IS NEEDED AT ALL. ``reflect-hook``'s measured line
#: (``~/.tortoise/capture-retry.log``, 2026-11-25T21:29:44Z) is
#: ``attempt 2/4, last: HTTP 409 retry_after=30s`` — status and wait, no cause —
#: and its sibling on the same route read ``HTTP 429
#: code=capture_capacity_saturated``. So the gap was not "the server sent no
#: code" in general; it was that only the capacity arm had one, and the status
#: alone was left to carry the meaning. A code per class makes the label a
#: property of the CLIENT rather than of which server build answered.
#:
#: These are CLIENT names, deliberately distinct from the server's categories
#: except where the server already publishes one (the 402/429 arms reuse the
#: published strings, and a 409 reuses ``capture_session_in_flight`` when it
#: carries it). A name invented here never claims a cause: it names the class.
_REFUSAL_CODE_BY_STATUS = {
    400: "capture_bad_request",
    401: "capture_unauthorized",
    402: QUOTA_EXCEEDED_CODE,
    403: "capture_forbidden",
    404: "capture_not_found",
    405: "capture_method_not_allowed",
    406: "capture_not_acceptable",
    407: "capture_proxy_auth_required",
    408: "capture_request_timeout",
    413: "capture_payload_too_large",
    415: "capture_unsupported_media",
    422: "capture_unprocessable",
    425: "capture_too_early",
    429: CAPTURE_CAPACITY_CODE,
}


def refusal_code(status: int | float | None, detail: str = "") -> str:
    """The ``code`` a refusal LINE must print for this status (#14700).

    TOTAL, and never empty: a server-sent ``detail.code`` wins; otherwise the
    class supplies one (``_REFUSAL_CODE_BY_STATUS``, then the class defaults
    below). That is the property #14700 asks for — "if a status has no code
    today, give it one" — because a log reader must never have to infer the
    cause from a bare number, and the alternative (an optional label) is exactly
    how the 409 came to be unlabelled.

    ⛔ This does NOT change any caller's POLICY. It is a NAMING function: the
    retry/defer/keep decision stays with :func:`capture_outcome` (via
    ``may_keep_entry``/``classify_failure``), and the arms in
    :func:`_flush_one` stay where they are. A caller that used this to decide
    what to DO would be re-deriving the status table a second time, which is the
    drift ``capture_receipts`` exists to prevent.
    """
    parsed = _parsed_refusal_code(detail if isinstance(detail, str) else "")
    if parsed:
        return parsed
    # `None`/non-finite: the POST never got an answer, so there is no status to
    # map — the transport is the cause (the Pi leg's `no response` branch).
    #
    # ⛔ `math.isfinite` is applied ONLY to a float. On a huge JSON integer it
    # RAISES `OverflowError` (measured on 3.12: `math.isfinite(10**400)` converts
    # internally and overflows; `math.ceil` does not), which would escape a
    # function whose whole contract is totality — and this is the same class the
    # diff also closes in `_retry_after_seconds` (review finding).
    if status is None or isinstance(status, bool) or not isinstance(status, (int, float)):
        return "capture_no_response"
    if isinstance(status, float) and not math.isfinite(status):
        return "capture_no_response"
    if abs(status) > 1e9:
        # An out-of-range value is not a status any server sends, and converting
        # it for the table lookup is not worth the exception surface. Read it the
        # same way `refusal_label` does, so the two never disagree about one input.
        return "capture_no_response"
    code = int(status)
    if 200 <= code < 300:
        # Not a refusal; `captureOutcome` calls this `landed` and no caller logs
        # a refusal line for it. Total anyway, so a mis-call says so out loud.
        return "capture_landed"
    if 300 <= code < 400:
        return "capture_redirect"
    if code == 409:
        # The conflict the issue is about: `conflict_refusal` already names it,
        # and this keeps the SAME name here so the two surfaces cannot diverge.
        return conflict_refusal(PostOutcome(ok=False, status=code, detail=detail))["code"]
    if code >= 500:
        return "capture_server_error"
    return _REFUSAL_CODE_BY_STATUS.get(code, "capture_client_error")


def refusal_label(status: int | float | None, detail: str = "") -> str:
    """The ONE rendering a retry/refusal LINE uses (#14700).

    ``HTTP <status> code=<code>[ retry_after=<n>s]``, or ``no response
    code=<code>`` when no status arrived — the shape ``reflect-hook``'s worker
    already prints for a typed refusal (``HTTP 429
    code=capture_capacity_saturated retry_after=30s``), so a reader who learned
    that line reads every other one the same way.

    ⛔ ONE renderer, in both legs, because the alternative is the defect: the
    measured 409 line carried ``retry_after`` but no ``code`` while its sibling
    429 carried the code, i.e. two shapes for one field. Nothing here decides
    policy — :func:`refusal_code` only names the class and
    :func:`_retry_after_seconds` only reads the server's own wait.
    """
    code = refusal_code(status, detail)
    # The same guarded normalisation as `refusal_code` (see its comment): a huge
    # int must not raise here either.
    usable = (status is not None and not isinstance(status, bool)
              and isinstance(status, (int, float))
              and (isinstance(status, float) is False or math.isfinite(status))
              and abs(status) <= 1e9)
    head = f"HTTP {int(status)}" if usable else "no response"
    wait = _retry_after_seconds(detail if isinstance(detail, str) else "")
    tail = "" if wait is None else f" retry_after={wait:g}s"
    return f"{head} code={code}{tail}"


def _count_refusal(summary: FlushSummary, code: str) -> None:
    """Charge ONE deferred attempt to its ``code=`` bucket (#14700)."""
    summary.refusal_codes[code] = summary.refusal_codes.get(code, 0) + 1


def refusal_code_list(codes: dict[str, int] | None) -> str:
    """The ``code=`` labels of a pass, as the operator line renders them (#14700).

    ``code=<name> ×n`` when an attempt count is worth seeing, the bare
    ``code=<name>`` for a single one, and — for a pass that deferred NOTHING —
    the literal ``no deferrals``, so the parenthetical never renders as ``()``.
    Never empty for a deferral: `flush_spool` buckets every deferred attempt
    through :func:`refusal_code`, which is total. Mirrors the Pi leg's
    ``refusalCodeList`` so both legs print one grammar.

    ⛔ It says ``no deferrals``, NOT ``no refusals`` (review finding): a
    quarantined entry (the #14700 terminal policy arm) is a refusal that produced
    no deferral, and the old wording printed "no refusals" on the very line whose
    neighbouring `discarded 1` records one — self-contradicting text on an
    operator line, which is the failure mode this whole issue is about.

    Why it exists at all: ``deferred N`` is the line #14700 measured, and it counts
    refusals without naming one — a ``409`` (a policy no wait clears) and a ``429``
    (the box at its ceiling) were the same number on the same line, so an operator
    could not tell which had happened. ``summary.conflict`` names the ``409``; this
    names EVERY deferral, so no refusal class is left anonymous on this line.
    """
    rows = [(code, n) for code, n in (codes or {}).items() if n > 0]
    if not rows:
        return "no deferrals"
    return ", ".join(
        f"code={code} ×{n}" if n > 1 else f"code={code}" for code, n in rows)


def _is_recordable_conflict(refusal: dict) -> bool:
    """Is this `409` the BOX's standing state, or the entry's own race? (#14700)

    ONE predicate, read by both legs' status writer, so the box-vs-entry rule is
    stated once. A conflict is recorded when it is a class NO CLIENT-SIDE WAIT is
    known to clear, which on this route is decidable WITHOUT prose-matching the
    body (#4614 forbids that):

    * ``capture_session_in_flight`` — the server typed it: two producers raced one
      session and the winner finishes in ~30 s. NOT the box's state.
    * a ``409`` whose BODY advertises a wait (``retry_after``) with no ``code`` — a
      proxy that drops the code, a partially-typed build. NOT recorded: a wait in
      the body is the race's signature.
    * a ``409`` with NO wait — the org-policy refusal, "session recording is
      disabled for this team/graph". ``blocked``. (On a current server it arrives
      TYPED as ``capture_recording_disabled``; on a pre-#14700 one it carries no
      ``code`` at all. Either way the ABSENCE of a wait is what decides, which is
      why this predicate is not a code check.)

    ⛔ Not a code check alone: keying on the code was the review finding that made
    this function necessary. An untyped 409 is named ``capture_state_conflict`` by
    :func:`conflict_refusal`, so a code-only gate would promote a pre-#14704
    in-flight race — the normal, ~35%-of-sessions case — into
    ``capture: BLOCKED``, which ``tortoise doctor`` maps to a non-zero exit.

    ⛔ THE WAIT IS READ FROM BOTH PLACES, which is why :class:`PostOutcome` carries
    ``retry_after_s``: the body's when the server typed it (#14704 repeats it
    there), else the ``Retry-After`` HEADER — the only place a pre-#14704 server
    puts it, over a bare PROSE body. Reading the header is what keeps the normal
    race on such a deployment out of the record WITHOUT prose-matching (#4614): the
    header is machine-readable, the sentence is not.

    ⚠️ THE ONE RESIDUAL: a ``409`` with NEITHER a ``code`` NOR a wait, anywhere (a
    proxy that rewrites the body AND strips the header, or a server that sends
    neither). It is recorded, because it is indistinguishable from the policy
    refusal — and a policy block that no retry clears is the error that matters. The
    false-warning direction is bounded: the record supersedes itself as soon as a
    pass FILES something (the ``attempted > 0`` arm is gated on that for a
    conflict-derived record).

    (A typed body that merely loses its ``retry_after`` is still excluded — the code
    gate runs first, which is why that is not the residual.)

    ⛔ THE HEADER PATH IS CLOSED, and it is worth saying because it was once an open
    "the client cannot know": :class:`PostOutcome` DOES carry ``retry_after_s``
    through both legs' transport, and reading it is what keeps the normal
    pre-#14704 race out of the record at all. Prose-matching the legacy body stays
    forbidden (#4614) — the header is machine-readable, the body is not.
    """
    if refusal.get("code") == CAPTURE_IN_FLIGHT_CODE:
        return False
    return refusal.get("retry_after") is None


def header_retry_after(raw: object) -> float | None:
    """Seconds from a ``Retry-After`` HEADER value, or ``None`` (#14700).

    TOTAL over every shape, like :func:`_retry_after_seconds`: absent, empty,
    non-string, a delta-seconds value, an HTTP-date already past (0), a negative
    or non-finite number each answer ``None`` or a sane non-negative float —
    never a raise, because this runs inside the drain's per-entry path.

    Only the form Tortoise (and every proxy in front of it) sends is needed:
    delta-seconds. An HTTP-date answers ``None`` — the client's own backoff then
    applies, which is bounded and identical on a date it could not read.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def backoff_delay(attempts: int) -> int:
    """Exponential backoff for attempt N (1-based), capped at RETRY_MAX_SECONDS."""
    exponent = max(0, attempts - 1)
    return min(RETRY_BASE_SECONDS * (2 ** exponent), RETRY_MAX_SECONDS)


# ── Read/write ─────────────────────────────────────────────────────────────


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    # 0600: the spool holds full conversation text (the same private-file
    # convention ~/.tortoise uses for credentials).
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            # The whole point of the spool is surviving a kill; a rename without
            # an fsync can leave a zero-length file after a power loss.
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.replace(tmp, path)


def _sweep_stale_temp_files(root: Path, max_age_s: float = 300.0) -> None:
    """Remove our own abandoned `*.tmp-<pid>` scratch files.

    A killed process leaves a temp that matches neither the meta glob nor
    ``_entry_bytes``, so it would never be counted or pruned and could grow the
    spool past its byte ceiling forever. These are scratch artifacts, NOT user
    data (the #3870 no-TTL ruling covers captures): an mtime-based sweep of our
    own temp files is safe. Best-effort.
    """
    now = time.time()
    # A drain-claim protocol temp (moving marker/quarantine) owned by a LIVE
    # process is not scratch: deleting it while that process is suspended would
    # let a contender acquire and the resumed owner displace a LIVE holder
    # (#14508 follow-up). The drain_claim scanner owns expiry for those; a dead
    # owner still ages out here on the bound.
    from tortoise import drain_claim
    for directory in (root, _entries_dir(root)):
        for stale in directory.glob("*.tmp-*"):
            if drain_claim.claim_temp_owner_alive(stale):
                continue
            with contextlib.suppress(OSError):
                if now - stale.stat().st_mtime > max_age_s:
                    stale.unlink()


def _serialise_turn(turn: dict) -> str:
    return json.dumps(_canonical_turn(turn), ensure_ascii=False) + "\n"


def _log_has_complete_records(path: Path) -> bool:
    """True when the turn log ends at a record boundary.

    A process killed mid-append leaves a partial line. Appending to it would
    FUSE the new turn into the garbage tail, the tail would then be skipped on
    read-back, and the lost turn would still be counted in the meta digest —
    a silent, unrecoverable loss. The caller rewrites the full log instead.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return True
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"
    except OSError:
        return False


TURNS_OK = "ok"
TURNS_ABSENT = "absent"
TURNS_UNREADABLE = "unreadable"


def _read_turns_state(root: Path, session_id: str) -> tuple[list[dict], str]:
    """``read_spool_turns`` plus WHY it is empty (#12487).

    ``read_spool_turns`` returns ``[]`` for an ABSENT log, an EMPTY log and a log
    it could not open — and ``write_spool_entry`` needs to tell those apart for
    the same reason it needs it for the meta: "nothing stored" and "stored bytes
    I could not see" cannot share one decision. In particular a RESYNC (see
    ``write_spool_entry``'s unusable-meta arm) may move a stored log aside, and
    moving a log this process cannot read is a way to hide a conversation from
    every surface that could deliver it.

    One read, two answers: :func:`read_spool_turns` is the turns half of this.
    """
    path = _log_path(root, session_id)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return [], TURNS_ABSENT
    except OSError:
        return [], TURNS_UNREADABLE
    return _parse_turns(data), TURNS_OK


def read_spool_turns(root: Path, session_id: str) -> list[dict]:
    """Rebuild the conversation from the write-ahead turn log.

    Returns exactly what is stored (any role), because the store is the record
    and the meta's `turns_count`/`content_digest` are computed over it: dropping
    a role here would silently post fewer turns than the digest covers while
    still stamping the entry FILED. Non-conversational roles are filtered at
    CAPTURE time (the CLI notes the drop), never silently at read time.

    Decoding is TOLERANT (`errors="replace"`), mirroring the TS leg's
    `readFileSync(path, "utf8")` — Node replaces an invalid byte rather than
    throwing. A killed/partial append of a multi-byte character (CJK/emoji,
    written raw by `_serialise_turn`) leaves a torn codepoint at the tail; a
    strict decode raised `UnicodeDecodeError` on the WHOLE file and returned
    `[]`, so `_flush_one` recorded `transcript_empty` and UNLINKED the intact
    prefix — the only copy of the conversation (#7708). With `replace`, the
    torn trailing line fails `json.loads` and is SKIPPED while every intact turn
    before it survives.
    """
    return _read_turns_state(root, session_id)[0]


def _parse_turns(data: bytes) -> list[dict]:
    """The tolerant decode + per-line filter — ONE reading for both states."""
    text = data.decode("utf-8", errors="replace")
    turns: list[dict] = []
    # JSONL uses LF. U+2028, U+2029 and U+0085 are legal inside a turn.
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        # #8531 review: the role must be a non-EMPTY string. The writers only
        # ever emit the conversational pair (`__main__._parse_transcript`
        # filters to user/assistant) — an empty role is a value neither leg can
        # produce, so it is a malformed line, not a turn. The TS leg already
        # required `parsed.role.length > 0`; accepting `""` here made the two
        # legs disagree about the SAME bytes: Python filed `{"role":"",...}`
        # as a turn while the Pi leg skipped it and routed the log to
        # `transcript_torn` (terminal + kept). A non-EMPTY role is the writers'
        # contract, so Python is the leg that moves — adding a check can only
        # stop filing a line no writer emits, while relaxing TS could newly
        # file a malformed line.
        role = parsed.get("role") if isinstance(parsed, dict) else None
        if isinstance(role, str) and role and isinstance(parsed.get("content"), str):
            turn = {"role": role, "content": parsed["content"]}
            # #16006: carry the optional identity keys — but only as non-empty
            # strings. A present non-string identity on a stored line is a
            # CORRUPT line (no shipped writer emits one): skipping it is the
            # flag, never a silent downgrade into an unlabelled turn.
            corrupt = False
            for key in _SOURCE_IDENTITY_KEYS:
                value = parsed.get(key)
                if value is None or value == "":
                    continue
                if not isinstance(value, str) or not value.strip():
                    corrupt = True
                    break
                turn[key] = value
            if corrupt:
                continue
            turns.append(turn)
    return turns


def _pi_source_scope(meta: dict) -> list:
    # A filing leaves these fields intact. A new snapshot or route invalidates
    # the override, even if it happens to have the same session ID.
    return [meta.get(k) for k in ("capture_key", "updated_at", "destination",
                                  "credential_fingerprint", "manual_import")]


def _with_pi_source(root: Path, meta: dict) -> dict:
    """Overlay only the local source fields. Both drains own the filing fields."""
    if not isinstance(meta, dict) or meta.get("harness") != "pi" or not isinstance(meta.get("session_id"), str):
        return meta
    try:
        source = json.loads(_pi_source_path(root, meta["session_id"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return meta
    if not isinstance(source, dict) or source.get("scope") != _pi_source_scope(meta):
        return meta
    if isinstance(source.get("transcript_path"), str):
        meta["transcript_path"] = source["transcript_path"]
    if meta.get("manual_import") and isinstance(source.get("import_turns"), int):
        meta["import_turns"] = source["import_turns"]
    return meta


def _refresh_pi_source(root: Path, prior: dict, path: str, count: int | None) -> None:
    """Update an undelivered Pi snapshot's source without rewriting its filing."""
    if _entry_is_filed(prior):
        return
    updates = {"transcript_path": path}
    if prior.get("manual_import") and count is not None:
        updates["import_turns"] = count
    if all(prior.get(k) == v for k, v in updates.items()):
        return
    # Either drain can file between this read and write. Publish the source
    # separately and serialize only with Python's receipt pickup.
    from tortoise.capture_backlog import pi_receipt_lock

    sid = prior["session_id"]
    with pi_receipt_lock():
        current = read_spool_meta(root, sid)
        # A transient drain failure changes only retry timing. Reject a
        # replacement snapshot or a newer move, independently of backoff.
        if (not current or _entry_is_filed(current)
                or _pi_source_scope(current) != _pi_source_scope(prior)
                or any(current.get(k) != prior.get(k) for k in updates)):
            return
        source = {"scope": _pi_source_scope(prior), **updates}
        _atomic_write(_pi_source_path(root, sid), json.dumps(source))


def read_spool_meta(root: Path, session_id: str) -> dict | None:
    try:
        meta = json.loads(_meta_path(root, session_id).read_text(encoding="utf-8"))
        return _with_pi_source(root, meta)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        # `UnicodeDecodeError` is a `ValueError` — see `read_spool_turns`.
        return None


#: The three states of an entry's meta from a WRITER's seat (#12487).
#: ``ok`` — read and usable. ``absent`` — nothing on disk for this session.
#: ``unusable`` — SOMETHING IS ON DISK and it could not be read (EACCES/EIO/
#: EISDIR, a non-UTF-8 body) or could not be used as a meta (invalid JSON, no
#: usable ``session_id``).
PRIOR_META_OK = "ok"
PRIOR_META_ABSENT = "absent"
PRIOR_META_UNUSABLE = "unusable"


def _read_prior_meta(root: Path, session_id: str) -> tuple[dict | None, str]:
    """The prior meta AND why it is not there — absent is not unusable (#12487).

    :func:`read_spool_meta` answers ``None`` for BOTH, which is the right answer
    for a READER (nothing usable either way) and the WRONG one for the WRITER: a
    fresh snapshot and an entry whose bytes it could not use are different
    states, and ``write_spool_entry`` treated them alike by building the new
    entry over ``stored = []``. Measured on this head, with an unreadable meta
    beside a six-turn log, one snapshot carrying a single turn:

    * the write returned ``written: True`` with NO discard record;
    * the turn log fell from **6 lines to 1** — every stored turn outside the
      snapshot's own window destroyed, because ``stored`` was assumed empty, and
      ``extends`` was therefore False so the log was REWRITTEN, not appended;
    * ``filed_key``, ``attempts`` and ``next_attempt_at_ms`` were all wiped, so
      an ALREADY-FILED session read as undelivered and would be re-POSTed
      (#4714's amplification class).

    The lesson is #11802's, one arm over: *a refusal to hand over bytes is not
    evidence about their content*, and it is not evidence about their ABSENCE
    either — a rename into a writable directory needs no read permission on the
    target, so the writer can destroy a file it could not open.

    ``absent`` is only ever concluded from ``ENOENT``. A meta that parsed but
    carries no usable ``session_id`` is ``unusable`` rather than absent for the
    same reason: it IS on disk, and replacing it is a decision the writer is not
    entitled to make. The repairing scan (:func:`list_spool_metas`) is the
    surface that quarantines a genuinely corrupt entry — it keeps the turn log
    as an ``.orphan`` and records the reason (#7708).
    """
    try:
        raw = _meta_path(root, session_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, PRIOR_META_ABSENT
    except (OSError, UnicodeDecodeError):
        return None, PRIOR_META_UNUSABLE
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return None, PRIOR_META_UNUSABLE
    if not isinstance(meta, dict) or not isinstance(meta.get("session_id"), str) \
            or not meta["session_id"]:
        return None, PRIOR_META_UNUSABLE
    return _with_pi_source(root, meta), PRIOR_META_OK


def _entry_bytes(root: Path, session_id: str) -> int:
    total = 0
    for path in (_meta_path(root, session_id), _log_path(root, session_id), _pi_source_path(root, session_id)):
        with contextlib.suppress(OSError):
            total += path.stat().st_size
    return total


def _orphan_paths(root: Path) -> list[Path]:
    """Quarantined turn logs in the entries dir, OLDEST first.

    ``_quarantine_log`` moves a corrupt-meta entry's transcript aside as
    ``<key>.turns.jsonl.orphan[N]``. Nothing else reads that name, so without
    this accounting the bytes are invisible to ``_entry_bytes`` and to the meta
    scan: the spool could grow past ``max_total_bytes`` without bound the moment
    a meta was quarantined (#8531 review). A rename preserves mtime, so an
    orphan carries the age of the transcript it holds and oldest-first eviction
    is deterministic.
    """
    d = _entries_dir(root)
    try:
        with os.scandir(d) as entries:
            names = sorted(e.name for e in entries
                           if ".turns.jsonl.orphan" in e.name)
    except OSError:
        return []
    found: list[tuple[float, str, Path]] = []
    for name in names:
        path = d / name
        if not path.is_file():
            continue
        try:
            found.append((path.stat().st_mtime, name, path))
        except OSError:
            continue
    return [path for _mtime, _name, path in sorted(found)]


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _unreadable_entry_bytes(root: Path, stems: list[str]) -> int:
    """Bytes on disk for entries whose meta this process could NOT read (#12483).

    A retained-unreadable entry (#11802) has no parsed meta, so it is in neither
    ``len(metas)`` nor ``sum(_entry_bytes(...))`` — and its turn log keeps its
    live ``.turns.jsonl`` name, so :func:`_orphan_paths` does not see it either.
    Nothing counted it, and the BYTE CEILING therefore stopped enforcing: with a
    5,000-byte turn log beside one filed entry, ``entries/`` held 5,228 bytes
    while ``spool_saturated(max_total_bytes=1000)`` returned False — writes kept
    being admitted past the ceiling with no refusal and no ``capture:
    SATURATED``. #11802 traded a destroy for uncounted growth; this is the
    accounting half that makes the trade honest.

    ⛔ NOTHING HERE IS EVICTABLE, and that is the point. ``prune_spool`` may only
    evict FILED entries and orphans; an entry with no readable meta cannot be
    ranked, its delivered-ness is unknowable, and its class is REVERSIBLE (fix
    the access — the same rule #10175 states for a saturated spool with nothing
    reclaimable). So these bytes count toward ``total`` and never toward the
    reclaimable credit: a spool pushed over its ceiling by them REFUSES new work
    rather than growing silently, exactly like an all-undelivered backlog.

    ``stat()`` needs no read permission, so an EACCES meta still contributes its
    size — which is the only reason this reading is possible at all.
    """
    d = _entries_dir(root)
    total = 0
    for stem in stems:
        total += _file_size(d / f"{stem}.meta.json")
        total += _file_size(d / f"{stem}.turns.jsonl")
        total += _file_size(d / f"{stem}.pi-source.json")
    return total


def _turn_log_has_content(root: Path, session_id: str) -> bool:
    """Whether the turn log exists with bytes.

    This is the gate between the TWO empty-transcript outcomes (#7708): an
    ABSENT or zero-byte log is `transcript_empty` (removed — provably nothing to
    keep); a log that exists with bytes is `transcript_torn` (recorded, marked
    terminal and KEPT — the bytes on disk may be the only copy). `stat()` does
    not need read permission, so a present-but-unreadable log still counts as
    content and is never deleted.
    """
    return _file_size(_log_path(root, session_id)) > 0


def _same_inode(a: Path, b: Path) -> bool:
    """Whether two paths currently name the same file (dev+ino).

    Used to retire a hard link ONLY when it is still a second name for the
    bytes the live path holds, never to unlink a path another writer moved a
    different file onto (#14374).
    """
    try:
        sa = os.stat(a)
        sb = os.stat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _orphan_slot(src: Path, name_base: Path) -> Path | None:
    """Hard-link ``src`` into a fresh ``<name_base>.orphan[N]`` slot.

    The slot is chosen ATOMICALLY: ``os.link`` fails with ``EEXIST`` when the
    name exists, so two concurrent quarantines can never pick the same suffix
    and have the second overwrite the first's bytes. The source is left in
    place. Returns the orphan path, or None when the link failed.
    """
    target = name_base.with_name(name_base.name + ".orphan")
    suffix = 1
    while True:
        try:
            os.link(src, target)
            return target
        except FileExistsError:
            suffix += 1
            target = name_base.with_name(f"{name_base.name}.orphan{suffix}")
        except OSError:
            return None


def _link_log_orphan(log: Path) -> Path | None:
    """Hard-link ``log`` into a fresh ``.orphan[N]`` slot — source left in place.

    The write path links the old bytes aside and then lands the replacement with
    ONE ``os.replace(tmp, log)``, so the log is never absent (#14374).
    """
    return _orphan_slot(log, log)


def _failed_write_orphan_note(
    orphaned_log: Path | None, log_path: Path, divergent_bytes: int
) -> str | None:
    """Release a linked-aside orphan after a failed write, and describe it.

    Shared by the Phase-1 meta write failure and the log/meta write failure so
    neither path can leave a second link the other collapses (#16627 review).
    """
    if orphaned_log is None:
        return None
    if _same_inode(orphaned_log, log_path):
        dropped = False
        try:
            orphaned_log.unlink()
            dropped = True
        except OSError:
            pass
        return (
            f"the stored turn log was linked aside to {orphaned_log.name}"
            " and then re-collapsed onto the live name because the"
            " replace never landed — the entry still holds its stored"
            " bytes" if dropped else
            f"the stored turn log was linked aside to {orphaned_log.name}"
            " and the replace never landed — the entry still holds its"
            " stored bytes, and the extra link stayed (it could not be"
            " removed) and still counts against the byte ceiling")
    return (
        f"the stored turn log ({divergent_bytes} byte(s)) was"
        f" QUARANTINED to {orphaned_log.name} — preserved on disk for"
        " forensics and still counted against the byte ceiling")


def _quarantine_log(log: Path) -> Path | None:
    """Move a turn log ASIDE instead of unlinking it — kept FOR FORENSICS.

    Used by `list_spool_metas` when the META is corrupt: the transcript has
    nothing to do with the corruption and is the only copy, so deleting it turns
    a bad `meta.json` into permanent data loss (#7708). The live name is
    retired ATOMICALLY into a private probe (never a stat-then-unlink on the
    live name); an empty retired log is dropped (nothing to keep), and a log
    with bytes is hard-linked into a ``<name>.turns.jsonl.orphan[N]`` slot with
    an atomic EEXIST-retry — a log another writer lands at the live name after
    the retire is never touched (#14374).

    NOT re-fileable — the honesty this owes the reader who finds an `.orphan`:
    the entry's key is ``sha256(session_id)[:32]`` and the corrupt meta (the only
    copy of the session id) is REMOVED, so no verb can reconstruct the session
    id the server needs. The bytes are preserved FOR FORENSICS (grep a lost turn,
    recover a prefix by hand), not for a retry. The wording here once said
    "recoverable", which overstated what the name can deliver.
    """
    # ⛔ NO STAT-THEN-UNLINK ON THE LIVE NAME — not even for the empty case: a
    # log another writer lands between a `size <= 0` check and the unlink would
    # be deleted from its only name (#14374). Retire the live name ATOMICALLY
    # into a private probe first, and decide on the probe — a writer that lands
    # a log at the live name afterwards keeps it.
    probe = log.with_name(
        f"{log.name}.orphan.retire.{os.getpid()}.{time.time_ns()}")
    try:
        os.rename(log, probe)
    except OSError:
        # absent, or un-renameable: leave the live name alone
        return None
    if _file_size(probe) <= 0:
        # nothing to keep — drop the retired empty probe
        with contextlib.suppress(OSError):
            probe.unlink()
        return None
    target = _orphan_slot(probe, log)
    if target is None:
        # no orphan slot could be created: put the bytes back under a fresh
        # hard link (never clobbers a log another writer landed meanwhile)
        restored = False
        with contextlib.suppress(OSError):
            os.link(probe, log)
            restored = True
        if restored:
            with contextlib.suppress(OSError):
                probe.unlink()
        # if the link-back failed the name is taken again and the probe keeps
        # its bytes under an orphan-class name — never unlinked
        return None
    # the probe and the orphan are the same inode: drop the private name only
    with contextlib.suppress(OSError):
        probe.unlink()
    return target


def _now_iso() -> str:
    """Microsecond-resolution UTC timestamp.

    Second resolution (strftime without %f) made `prune_spool`'s "oldest first"
    ordering a tie for entries written in the same second, so which entry got
    evicted depended on readdir order. Microseconds make the write order real;
    the `session_id` tiebreak below keeps it deterministic regardless.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def record_discard(root: Path, record: dict) -> dict:
    """Append a discard record — the "never a silent drop" contract."""
    full = {"at": _now_iso(), **record}
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _discard_path(root).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(full, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return full


def _refusal_stamp_path(root: Path) -> Path:
    """The refusal dedupe stamp, in the spool ROOT beside ``status.json``."""
    return root / CAPTURE_REFUSAL_STAMP_FILE


def _read_refusal_stamps(root: Path) -> list[dict]:
    """Every stamped refusal, most recent LAST — a TOTAL read, never a crash.

    Accepts the SINGLE-record shape written before the map existed
    (``{session_id, reason, entries_stamp, record}``) as a one-entry history, so
    an upgrade on a live box does not have to re-learn the refusal it had just
    suppressed.
    """
    try:
        parsed = json.loads(_refusal_stamp_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not isinstance(parsed, dict):
        return []
    history = parsed.get("refusals")
    if isinstance(history, list):
        return [stamp for stamp in history if isinstance(stamp, dict)]
    return [parsed] if "session_id" in parsed else []


def _stem_set_stamp(stems: list[str]) -> str:
    """A stable dedupe stamp for a SET of names (#11802).

    ``_entries_dir_stamp`` answers "is this refusal verdict still true?", so it
    deliberately includes ``entries/`` mtime — which ANY write to the directory
    moves. That is right for an admission refusal and wrong for a set of
    unreadable files: a turn writes a new (readable) meta, the mtime moves, and a
    dir-stamp key therefore suppresses nothing on exactly the per-turn path the
    dedupe exists for. This stamp changes only when the SET changes.

    The TS leg's ``stemSetStamp`` produces the SAME string, so the two legs —
    which share one spool root and one ledger — dedupe each other's records
    rather than each writing its own -- for every entry EITHER leg writes, whose
    stem is an `entry_key()` hex digest. Scope, stated because it is not the whole
    directory: both sort the stem list (Python by code point, JS by UTF-16 code
    unit) and the scan does not filter names to key shape, so a foreign or
    hand-placed file whose ordering differs between the two sorts yields two
    digests, and the legs then record one line each for the same set. Cost, never
    correctness: the retention decision is per entry, not per digest.
    """
    digest = hashlib.sha256("\n".join(stems).encode("utf-8")).hexdigest()[:16]
    return f"set:{digest}"


def _entries_dir_stamp(root: Path) -> str:
    """A cheap fingerprint of the spool state a refusal was measured against.

    ``<digest of the meta-name set>:<entries/ mtime>``, read with ONE ``scandir``
    and no file reads. A refused session's own re-snapshots change NEITHER (a
    refusal writes nothing at all), so the stamp holds across its turns; a drain,
    an admission or a reaping changes at least one, so the next refusal is
    recorded. The NAME DIGEST is what makes membership changes exact — directory
    timestamps are coarse on some filesystems (tmpfs ticks at ~4 ms), so a
    removal and a re-admission inside one tick would otherwise look like the same
    state.

    Fails toward RECORDING — an unreadable ``entries/`` yields a stamp that
    matches nothing measured on a readable spool.
    """
    try:
        with os.scandir(_entries_dir(root)) as entries:
            names = sorted(e.name for e in entries if e.name.endswith(".meta.json"))
        mtime = _entries_dir(root).stat().st_mtime_ns
    except OSError:
        return "unreadable"
    digest = hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:16]
    return f"{digest}:{mtime}"


def _bounds_stamp(bounds: Bounds) -> str:
    """The ceilings a refusal was measured against, as ONE string.

    A refusal stamp is reused by the write path's fast path
    (``_admission_saturated``), and that reuse is only sound for the SAME
    ceilings: a refusal recorded under a tight ``Bounds`` says nothing about a
    call that now offers a larger one. ``"<max_entries>:<max_total_bytes>"`` is
    a single string (not a key/value map) so the Pi leg writes the identical
    bytes without having to agree on a camelCase spelling across two languages.
    """
    return f"{int(bounds.max_entries)}:{int(bounds.max_total_bytes)}"


def _cheap_spool_scan(root: Path) -> tuple[int, int] | None:
    """``(entry count, bytes)`` from ONE ``scandir``, reading NO file.

    The write path asks ``spool_saturated`` on EVERY turn — synchronously from
    the Pi hook's ``turn_end`` — and the real predicate ``json.loads`` every
    meta (measured 1.4 s at 20 000 entries, the ceiling this PR raises 20x).
    That cost is only necessary once the spool is actually NEAR a ceiling, so
    this answers the common case first: both numbers here are UPPER BOUNDS on
    what ``_saturated_for_metas`` computes, which makes "under both ceilings
    here" a proof of "not saturated there".

    ⛔ THE COUNT IS EXACT, AND THAT MATTERS (#14347 review, cycle 4, P1; cycle
    5, P2). The real count is ``len(metas) + unreadable + corrupt + stray_logs``
    (``_scan_spool``'s return). Every ``*.meta.json`` NAME lands in exactly one
    of parsed/unreadable/corrupt, so the meta-name count IS the first three
    terms — it is not merely an upper bound on them. The fourth term is a
    byte-bearing ``<key>.turns.jsonl`` with no sibling meta, the shape the writer
    produces when it stores the log BEFORE the meta and the meta write fails; a
    count read from meta names alone cannot see it, so it is added here from the
    same walk (``stray_stems - meta_stems``), and the zero-byte case is skipped
    because the real predicate skips it too. That keeps the fast exit EXACT
    rather than declining it: returning ``None`` whenever such a log existed
    worked, but nothing reaps a meta-less log (``prune_spool`` reaps metas and
    ``.orphan`` only), so one abandoned session left every later turn paying the
    full parse — measured 137.7 ms -> 690.5 ms per ``_admission_saturated`` on a
    5 000-entry spool.

    Returns ``None`` — never a guess — for anything this scan cannot bound: an
    unreadable directory, a dirent whose stat fails, or a non-regular dirent
    (a symlinked entry would make the byte total an UNDER-count, and an
    under-count is the one direction that could admit a write the real
    predicate refuses). ``None`` simply means "do the full scan".
    """
    try:
        with os.scandir(_entries_dir(root)) as entries:
            names = 0
            total = 0
            meta_stems: set[str] = set()
            stray_stems: set[str] = set()
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    return None
                size = entry.stat(follow_symlinks=False).st_size
                total += size
                if entry.name.endswith(".meta.json"):
                    names += 1
                    meta_stems.add(entry.name[: -len(".meta.json")])
                elif entry.name.endswith(".turns.jsonl") and size > 0:
                    stray_stems.add(entry.name[: -len(".turns.jsonl")])
    except OSError:
        return None
    if stray_stems:
        names += len(stray_stems - meta_stems)
    return names, total


def _refused_at_current_state(
    root: Path,
    session_id: str,
    reason: str,
    bounds: Bounds,
    projected_bytes: int | None,
    replaces_session_id: str | None,
) -> bool:
    """Did THIS session already get refused for THIS reason at THIS spool state?

    A refusal writes nothing at all, so the state it was measured against is the
    state the next turn sees again — and on a saturated box that state is
    re-derived from a full parse of every meta on every single turn (measured
    1.4 s per ``turn_end`` at 20 000 entries). The stamp ``_record_refusal``
    already keeps for the ledger's dedupe answers the same question for free.

    SOUND BY CONSTRUCTION, in both directions:

    * The stamp is ``<meta-name digest>:<entries/ mtime_ns>``, and every way
      saturation can change moves one of those: an admission or a reaping
      changes the NAME SET, while a filed/teminal marker, an entry's growth and
      a quarantine all rename a file INSIDE ``entries/`` and so move its mtime.
      Same stamp therefore means the same metas, the same bytes, the same filed
      set (and the same orphans, which live in ``entries/`` too).
    * A SATURATED verdict is MONOTONE in the projection: the count term is
      identical for the same ``replaces`` shape, and the byte term only grows
      with ``projected_bytes``. So a refusal recorded at a SMALLER-OR-EQUAL
      projection stays true for this one; a write that shrank below what was
      refused is re-scanned rather than guessed.
    * The ceilings must MATCH: a stamp written under a different ``Bounds`` (or
      by a leg that did not record them) proves nothing about this call.

    Anything else returns ``False`` — i.e. pay the real scan. Fails toward
    WORKING, never toward a refusal that outlives its own condition.
    """
    stamp_now = _entries_dir_stamp(root)
    bounds_now = _bounds_stamp(bounds)
    for stamp in _read_refusal_stamps(root):
        if stamp.get("session_id") != session_id:
            continue
        if stamp.get("reason") != reason:
            continue
        if stamp.get("entries_stamp") != stamp_now:
            continue
        if stamp.get("bounds") != bounds_now:
            continue
        if stamp.get("replaces_session_id") != replaces_session_id:
            continue
        recorded = stamp.get("projected_bytes")
        if isinstance(recorded, bool) or not isinstance(recorded, int):
            continue
        if (projected_bytes or 0) < recorded:
            # The write shrank: the projection this refusal proved says nothing
            # about a smaller one. Re-derive it.
            continue
        return True
    return False


def _record_refusal(
    root: Path,
    record: dict,
    *,
    bounds: Bounds | None = None,
    projected_bytes: int | None = None,
    replaces_session_id: str | None = None,
    stamp: str | None = None,
) -> dict:
    """Record a REFUSAL once per (session, reason, spool state).

    A refusal is not a one-off event: a refused session re-snapshots on EVERY
    turn (`write_spool_entry` is called from the Pi hook's `turn_end`), it has
    no `prior` to hang a dedupe marker on (nothing was ever written for it), and
    an unconditional `record_discard` therefore appends one line per turn for as
    long as the box stays saturated. `discarded.jsonl` lives in the spool ROOT
    and is counted against no ceiling, so that is unbounded growth in the very
    directory the "bounded disk" claim is about — the same amplification class
    the `entry_too_large` branch already guards (#4714).

    The key is (session_id, reason, ``entries/`` stamp): the same session,
    refused for the same reason, while the spool itself has not changed, is the
    SAME event. The history holds the last ``CAPTURE_REFUSAL_STAMP_MAX`` distinct
    (session, reason) pairs — a single slot let two concurrently-refused sessions
    overwrite each other and re-amplify per turn, which is the normal state on a
    keyless box, not a corner. A different session, a different reason, or any
    change in the entry set is always recorded; only an indistinguishable repeat
    of the pair's own last observation is suppressed.

    Returns the ledger line either way — the prior one when this is a suppressed
    repeat — so a caller may report "the state" without inventing an event.
    """
    key = (record.get("session_id"), record.get("reason"))
    fingerprint: dict = {
        "session_id": key[0],
        "reason": key[1],
        "entries_stamp": stamp if stamp is not None else _entries_dir_stamp(root),
        # The verdict's INPUTS, alongside its key. `_admission_saturated` reuses
        # this stamp to answer "is this refusal still true?" without a scan, and
        # that reuse is only sound for the same ceilings and a projection no
        # smaller than the one that was refused. Absent (the single-record shape,
        # an older leg) simply never short-circuits: fail toward the scan.
        "bounds": _bounds_stamp(bounds) if bounds is not None else None,
        "projected_bytes": projected_bytes,
        "replaces_session_id": replaces_session_id,
    }
    history = _read_refusal_stamps(root)
    # NB: the loop variable is `observed`, NOT `stamp` — `stamp` is this
    # function's parameter and shadowing it would make any future use after this
    # loop silently read the last history entry (review cycle 4).
    for observed in history:
        if (observed.get("session_id"), observed.get("reason")) != key:
            continue
        if observed.get("entries_stamp") != fingerprint["entries_stamp"]:
            continue
        prior = observed.get("record")
        if isinstance(prior, dict):
            return prior
    full = record_discard(root, record)
    with contextlib.suppress(OSError):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Drop this pair's previous observation, append the fresh one LAST, and
        # keep the window bounded — oldest-written pair evicted first, so the
        # only failure mode an eviction can produce is a re-record.
        refreshed = [stamp for stamp in history
                     if (stamp.get("session_id"), stamp.get("reason")) != key]
        refreshed.append({**fingerprint, "record": full})
        _atomic_write(_refusal_stamp_path(root),
                      json.dumps({"refusals": refreshed[-CAPTURE_REFUSAL_STAMP_MAX:]},
                                 ensure_ascii=False) + "\n")
    return full


def read_discards(root: Path) -> list[dict]:
    path = _discard_path(root)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _remove_entry_files(root: Path, session_id: str) -> None:
    for path in (_meta_path(root, session_id), _log_path(root, session_id), _pi_source_path(root, session_id)):
        with contextlib.suppress(OSError):
            path.unlink()


def is_spooled(root: Path, session_id: str) -> bool:
    """Whether a session currently has a spool entry (meta or turn log)."""
    return _meta_path(root, session_id).exists() or \
        _log_path(root, session_id).exists()


def remove_spool_entry(root: Path, session_id: str) -> None:
    """Unlink a session's spool entry (meta + turn log), best effort.

    Deliberately returns nothing: "did something get removed" and "is anything
    still there" are DIFFERENT questions, and a `bool` that conflates them
    lets a caller report a removal that silently failed — an unlink can fail on
    EACCES or a read-only volume (#4714 review). Callers that must know ask
    `is_spooled` before and after.

    Motivating case: ``session verify`` fires the real seam with a SYNTHETIC
    transcript, so a retryable refusal parks the probe in the durable spool,
    where a drain would POST it into the tenant graph. This is the tidy-up; the
    structural defense is `is_probe_session_id` + the drain's refusal, because
    the codex/cursor seams write from a DETACHED worker that can outlive this
    call.
    """
    _remove_entry_files(root, session_id)


#: A `session verify` probe id, matched STRUCTURALLY — `verify-<harness>-
#: <stamp>-<hex>` per `session_verify._probe_id`.
#:
#: A PREFIX test is not enough, and the difference is destructive: session ids
#: also come from `_local_session_id` (`<transcript-stem>-<digest>`), so a real
#: session file named `verify-my-notes.jsonl` derives the id
#: `verify-my-notes-0e9ebe1a9262`. Under a prefix test that real capture was
#: both refused AND deleted, with a ledger line calling it a probe — silently
#: destroying user data (#4714 review).
PROBE_SESSION_ID_PREFIX = "verify-"
_PROBE_SESSION_ID_RE = re.compile(
    r"verify-[a-z][a-z0-9-]*-\d{8}T\d{6}Z-[0-9a-f]{6}\Z")


def is_probe_session_id(session_id: str) -> bool:
    """Whether ``session_id`` is a ``session verify`` probe (never real data).

    Matches the full probe shape, not the prefix — see `_PROBE_SESSION_ID_RE`.
    This is the only thing preventing synthetic probe content from being
    extracted as memory, so it must stay narrow. A false POSITIVE merely holds
    a real capture back (reversible, and reported); a false NEGATIVE lets a
    probe reach the graph. The prefix match this replaced was worse than either
    — it refused AND deleted real data.

    ⚠️ This regex and `session_verify._probe_id` describe the SAME format in two
    places, and nothing enforces that they agree. `tests/test_session_import_codex.py::
    test_the_probe_match_cannot_drift_from_the_producer` asserts they do, by
    deriving its samples from `_probe_id` — if you change one, that test is what
    tells you to change the other (#4714 review).
    """
    return _PROBE_SESSION_ID_RE.match(session_id) is not None


def _discard_entry(root: Path, meta: dict, reason: str, detail: str = "") -> dict:
    """Record the discard FIRST, then remove the entry files.

    The ledger line is the contract ("never a silent drop"): unlinking first and
    recording second leaves a SIGKILL / ENOSPC window in which an unfiled
    capture is deleted with NO record. Recording first can at worst leave entry
    files behind a record (the next pass records again — a duplicate line, which
    an audit can reconcile; a missing line cannot be).
    """
    record = record_discard(root, {
        "session_id": meta["session_id"],
        "capture_key": meta.get("capture_key"),
        "reason": reason,
        "detail": detail,
    })
    _remove_entry_files(root, meta["session_id"])
    return record


def _quarantine_entry(root: Path, meta: dict, reason: str, detail: str,
                      now_ms: float, *, code: str | None = None,
                      posted_key: str | None = None,
                      posted_digest: str | None = None) -> dict:
    """Record a TERMINAL HTTP refusal WITHOUT unlinking the entry (#7708).

    A permanent 4xx is a *filing* failure, not a *capture* failure: the turn log
    on disk is still the only copy, and deleting it turns one refused payload
    into permanent data loss. The ledger record is written FIRST — the same
    "never a silent drop" ordering as ``_discard_entry`` — and the entry is then
    marked ``terminal_failure`` and KEPT. ``_flush_one`` skips a terminal entry,
    so the drain reaches a final state without the amplification an unmarked
    retry would re-open (#4714).

    The marker is dropped when a later snapshot REBUILDS the meta (the content
    genuinely changed, so a fresh, backoff-gated attempt is correct), so advance
    the entry's window here too: otherwise the first drain after a content change
    would re-POST a still-refused payload at turn cadence instead of on the
    backoff clock.

    The write is guarded on the re-read returning a meta: if a concurrent prune
    removed the entry, resurrecting the meta alone would leave an orphan
    terminal entry with no turn log.

    ``code`` is the SERVER's refusal class, stamped beside the marker so a later
    pass can identify WHICH refusal parked the entry without parsing ``detail``
    (which is prose for an operator, #4614). Only the policy `409` passes one
    today — it is the one class a later pass may re-arm
    (:func:`rearm_policy_parked_entries`), and it must be recoverable from the
    shared meta, because the arm that parks it and the pass that re-arms it are
    different processes (and may be different LEGS).

    #16627: ``policy_stop`` (standing org 409) and ``rejected_key`` /
    ``rejected_failure`` (payload-specific permanent 4xx) are stored
    orthogonally so neither overwrites the other; ``terminal_failure`` is the
    derived projection kept in sync via :func:`_sync_terminal_failure`.
    """
    record = record_discard(root, {
        "session_id": meta["session_id"],
        "capture_key": posted_key if posted_key is not None else meta.get("capture_key"),
        "reason": reason,
        "detail": detail,
    })
    fresh = read_spool_meta(root, meta["session_id"])
    if fresh is None:
        return record
    marker = {
        "reason": reason,
        "detail": detail,
        "at": _now_iso(),
        # Omitted when absent, so a marker written for a content-shaped
        # refusal keeps the shape it always had.
        **(({"code": code}) if code else {}),
    }
    if code == CAPTURE_RECORDING_DISABLED_CODE:
        if _entry_is_filed(fresh):
            return record
        fresh["policy_stop"] = marker
        _sync_terminal_failure(fresh)
    elif reason == DISCARD_HTTP_REJECTED and posted_key is not None and posted_digest is not None:
        fresh_turns = read_spool_turns(root, meta["session_id"])
        if _entry_is_filed(fresh) or not fresh_turns or content_digest(fresh_turns) != posted_digest:
            return record
        pending_val = fresh.get("pending_digest")
        if isinstance(pending_val, str) and pending_val == posted_digest:
            key_matches = True
        else:
            # #16627: a pending marker for ANOTHER digest names a replacement
            # whose log replace never landed, so it does not outrank the
            # on-disk turns the server just rejected (their digest was verified
            # == posted_digest above). Fall back to the saved-content match and
            # let the reconcile below clear the stale marker.
            origin_sens = _has_source_identity(fresh_turns) or fresh.get("origin_sensitive") is True
            key_matches = (
                fresh.get("capture_key") == posted_key
                or _matches_saved_turns(fresh, fresh_turns, posted_digest, origin_sens)
            )
        if not key_matches:
            # An in-flight edit superseded the rejected payload (or a peer filed it).
            return record
        if fresh.get("capture_key") != posted_key or (isinstance(pending_val, str) and pending_val):
            fresh["content_digest"] = posted_digest
            fresh["capture_key"] = posted_key
            fresh["turns_count"] = len(fresh_turns)
            fresh.pop("pending_digest", None)
        fresh["rejected_key"] = posted_key
        fresh["rejected_failure"] = marker
        _sync_terminal_failure(fresh)
    elif reason == DISCARD_HTTP_REJECTED and _policy_stop_marker(fresh) is not None:
        fresh_key = fresh.get("capture_key")
        if isinstance(fresh_key, str) and fresh_key:
            fresh["rejected_key"] = fresh_key
            fresh["rejected_failure"] = marker
        _sync_terminal_failure(fresh)
    else:
        fresh.pop("policy_stop", None)
        fresh["terminal_failure"] = marker
    fresh["attempts"] = _attempts(fresh) + 1
    raw_window = _backoff_ms(fresh)
    prior_window = raw_window if raw_window <= now_ms + RETRY_MAX_SECONDS * 1000 else 0.0
    fresh["next_attempt_at_ms"] = max(
        prior_window,
        now_ms + backoff_delay(fresh["attempts"]) * 1000,
    )
    _write_meta(root, fresh)
    return record


def _terminal_marker(meta: dict) -> dict | None:
    """The entry's ``terminal_failure`` marker, or ``None`` — the ONE total read.

    A truthy NON-dict value (a hand-edited / foreign / corrupt ``meta.json``:
    ``1``, ``true``, ``"yes"``, ``[]``) is NOT a marker. Reading the field by
    TRUTHINESS alone made such an entry append to ``summary.terminal`` on EVERY
    drain — never retried, silent on every surface — while ``session capture``
    raised ``AttributeError`` on ``marker.get(...)``; it was the one read field
    in this module not made total (#8531 review). The safe reading of an
    unusable marker is "not terminal, retry" (the ``_backoff_ms`` reading): the
    entry stays filable, and a genuine refusal re-marks it with a real dict on
    the next attempt. ``clear_terminal_failure`` clears any present value, so
    ``--retry-terminal`` is still the supported exit for a junk marker.
    """
    marker = meta.get("terminal_failure")
    return marker if isinstance(marker, dict) else None


def _policy_stop_marker(meta: dict) -> dict | None:
    """Return the standing policy-409 marker, falling back to legacy ``terminal_failure``."""
    stop = meta.get("policy_stop")
    if isinstance(stop, dict) and stop.get("code") == CAPTURE_RECORDING_DISABLED_CODE:
        return stop
    marker = _terminal_marker(meta)
    if marker is not None and marker.get("code") == CAPTURE_RECORDING_DISABLED_CODE:
        return marker
    return None


def _rejected_marker(meta: dict) -> dict | None:
    """Return the payload-specific 4xx marker iff it matches ``meta['capture_key']``."""
    rejected = meta.get("rejected_failure")
    rejected_key = meta.get("rejected_key")
    if (
        isinstance(rejected, dict)
        and isinstance(rejected_key, str)
        and rejected_key
        and rejected_key == meta.get("capture_key")
    ):
        return rejected
    return None


def _sync_terminal_failure(meta: dict, *, had_managed_marker: bool = False) -> None:
    """Project orthogonal ``policy_stop`` / ``rejected_failure`` into ``terminal_failure``."""
    if "rejected_key" in meta and meta.get("rejected_key") != meta.get("capture_key"):
        meta.pop("rejected_key", None)
        meta.pop("rejected_failure", None)
    policy = _policy_stop_marker(meta)
    rejected = _rejected_marker(meta)
    if policy is not None:
        meta["policy_stop"] = dict(policy)
        meta["terminal_failure"] = dict(policy)
    elif rejected is not None:
        meta["terminal_failure"] = dict(rejected)
    else:
        existing = _terminal_marker(meta)
        if existing is not None and (
            existing.get("code") == CAPTURE_RECORDING_DISABLED_CODE
            or had_managed_marker
        ):
            meta.pop("terminal_failure", None)


def clear_terminal_failure(root: Path, session_id: str, *,
                           reset_backoff: bool = True) -> bool:
    """Clear ONE entry's ``terminal_failure`` marker so a drain retries it.

    ``terminal_failure`` is set by a permanent refusal (#7708) and nothing used to
    clear it, so a capture that a client-side fix (a corrected lane or harness, a
    server-side set widening) would now make fileable stayed stranded forever — the
    operator message named no remedy. This is the supported exit.

    ⛔ NOT THE ONLY CALLER ANY MORE: :func:`rearm_policy_parked_entries` clears the
    one class the box can PROVE has lifted (a policy ``409``, once a capture files),
    because leaving that recovery to a human is a capture that waits forever on a
    box nobody is watching (#14700 review, P2). Every other permanent refusal is
    still this function's to clear.

    Also resets the backoff so the SAME drain actually attempts the entry: the
    marker is only meaningful together with "do not retry", and leaving the
    window in place would defer the very retry this exists to enable. Best-effort
    against a concurrent prune: returns False when there is no terminal entry.

    ⛔ ``reset_backoff=False`` IS THE **AUTOMATIC** CALLER'S RULE, not a knob
    (review finding). An automatic re-arm (`rearm_policy_parked_entries`, on the
    evidence that a capture just FILED) resets nothing, because that evidence is
    box-wide while the refusal may not be: a policy that refuses one graph while
    another files would otherwise re-POST the parked entry and append a duplicate
    ledger line on EVERY filing pass, with ``attempts`` pinned at 1 and the
    exponential backoff that used to damp it gone. Kept, the window means a
    still-refused entry is retried on its own growing clock, and converges.

    Any PRESENT value is cleared — including a junk non-dict one, which
    ``_terminal_marker`` reads as "not terminal" but which must not survive as a
    confusing wart in the meta.
    """
    meta = read_spool_meta(root, session_id)
    if meta is None or not any(
        k in meta
        for k in ("terminal_failure", "policy_stop", "rejected_key", "rejected_failure")
    ):
        return False
    meta.pop("terminal_failure", None)
    meta.pop("policy_stop", None)
    meta.pop("rejected_key", None)
    meta.pop("rejected_failure", None)
    if reset_backoff:
        meta["attempts"] = 0
        meta["next_attempt_at_ms"] = 0
    _write_meta(root, meta)
    return True


def reset_terminal_entries(root: Path, *, cleared_ids: list[str] | None = None) -> int:
    """Clear every terminal marker on the spool; return how many were cleared.

    The enumeration is `list_spool_metas`, so the reset sees exactly the entries
    the drain sees (a corrupt entry is recorded, not skipped silently).
    ``cleared_ids`` optionally collects the ids whose marker was actually
    cleared, so a retry pass can bypass the idle floor for ONLY those entries.
    """
    metas, _discards = list_spool_metas(root)
    cleared = 0
    for meta in metas:
        session_id = meta.get("session_id")
        if isinstance(session_id, str) and session_id \
                and clear_terminal_failure(root, session_id):
            cleared += 1
            if cleared_ids is not None:
                cleared_ids.append(session_id)
    return cleared


def policy_parked_ids(root: Path,
                      metas: Iterable[dict] | None = None) -> list[str] | None:
    """The session ids still PARKED by the policy `409`, in spool order.

    ONE predicate, TWO callers — and that is the point (#14700 review, P1): the
    pass collects them BEFORE its loop for the RE-ARM (it must not re-arm the
    entries this very pass parked), while the status writer asks AGAIN at record
    time for the standing CARRY's evidence. Those are different questions asked at
    different moments, and answering the second with the first's answer made the
    carry decide "the evidence is gone" about a spool a PEER had parked into
    inside our pass window (a targeted pass takes no claim, so this needs no
    contention to reproduce): the record was erased and the parked capture —
    terminal, therefore re-observable by nothing — was never retried.

    ``metas`` lets the pass pass the list it already scanned (one scan per pass);
    passing ``None`` re-lists, which is what the record-time check does.

    ⛔ ``None`` MEANS "COULD NOT TELL", and it is not the same answer as ``[]``
    (review finding, P1). An ``entries/`` this process cannot read comes back from
    ``_scan_spool`` as an EMPTY meta list plus a recorded ``spool_unreadable`` —
    so a caller reading that emptiness as "nothing is parked" concluded the
    standing block's evidence was gone, skipped the carry, and wrote ``ok``. The
    parked capture is terminal, so no later pass re-observes a ``409``, nothing
    files (0 queued), and the capture is stranded behind `capture: OK` for ever —
    reached through a READ REFUSAL, which proves nothing (#11802). A per-entry
    ``meta_unreadable`` is the same ambiguity one level down: the meta that could
    not be read may be a parked one. Both answer ``None``, and the callers treat
    that as "evidence may still be there" — the fail-closed direction.

    The class is the marker's ``code``, stamped by the arm that parked the entry
    (:func:`_quarantine_entry`) — never parsed out of its prose ``detail``.
    """
    if metas is None:
        metas, discards = list_spool_metas(root)
        unreadable = {DISCARD_SPOOL_UNREADABLE, DISCARD_META_UNREADABLE}
        if any(d.get("reason") in unreadable for d in discards):
            return None
    parked: list[str] = []
    for meta in metas:
        session_id = meta.get("session_id")
        if (isinstance(session_id, str) and session_id
                and _policy_stop_marker(meta) is not None):
            parked.append(session_id)
    return parked


def rearm_policy_parked_entries(root: Path, session_ids: Iterable[str]) -> int:
    """Re-arm the entries a POLICY `409` parked, once a capture has been FILED.

    #14700 review (P2): terminalising the policy `409` took the RECOVERY half with
    it. Before this change the same refusal was charged to ``attempts``, so a brief
    policy outage recovered BY ITSELF on the next pass once recording was back on;
    now every queued entry is terminalised in one pass and `reset_terminal_entries`
    has no other caller, so the capture waits on a human running
    ``session drain --retry-terminal`` — and per the P1 above the line that tells
    them to disappeared as soon as one capture filed.

    A pass that FILED a capture is the server saying it accepts captures again, so
    the policy has provably lifted and the entries its refusal parked are filable.
    ⛔ NARROW TO THE ONE REASON: every other ``terminal_failure`` is a property of
    the CONTENT (too large, a torn turn log, a permanent 4xx) and a 2xx for a
    DIFFERENT entry says nothing about it — re-arming those would re-POST payloads
    the server has already refused for their own sake. The class is read from the
    marker's ``code``, stamped by the arm that parked the entry
    (``_quarantine_entry``), never parsed out of its prose ``detail``.

    Best effort, one entry at a time: a concurrent prune between the caller's
    observation and this clear simply clears nothing.

    ⛔ AND IT DOES **NOT** RESET THE BACKOFF (``reset_backoff=False``): see
    :func:`clear_terminal_failure`. A still-refused entry keeps its growing window
    instead of being re-POSTed on every filing pass.

    ⛔ THE GUARD HERE IS THE SECOND OF TWO, deliberately: the caller's list comes
    from :func:`policy_parked_ids`, which already filters on the class, and this
    check makes the function safe for ANY caller (`rearm_policy_parked_entries(root,
    [some_content_shaped_id])` must clear nothing). Both are pinned — the pass-level
    one by the re-arm row, this one by calling the function directly with a
    content-shaped id.
    """
    cleared = 0
    for session_id in session_ids:
        with contextlib.suppress(Exception):
            meta = read_spool_meta(root, session_id)
            if meta is None or _policy_stop_marker(meta) is None:
                continue
            had_policy_stop = "policy_stop" in meta
            meta.pop("policy_stop", None)
            marker = _terminal_marker(meta)
            if marker is not None and marker.get("code") == CAPTURE_RECORDING_DISABLED_CODE:
                meta.pop("terminal_failure", None)
            _sync_terminal_failure(meta, had_managed_marker=had_policy_stop)
            _write_meta(root, meta)
            cleared += 1
    return cleared


def list_spool_metas(root: Path, *, repair: bool = True) -> tuple[list[dict], list[dict]]:
    """All spool metas, with two DISTINCT non-meta outcomes (#11802).

    - ``meta_unreadable`` — the meta could not be READ (``EACCES``/``EIO``/
      ``EISDIR``, an ``ENOENT`` that raced another drain's unlink, or bytes that
      are not UTF-8 — #12484, see :func:`_scan_spool`). Nothing is concluded
      about the entry and NOTHING IS DESTROYED: the record is
      ``retained: True``, the meta and its turn log stay exactly where they are,
      and the next drain retries.
    - ``corrupt_entry`` — the bytes WERE read and are not a usable meta (invalid
      JSON, or valid JSON with no usable ``session_id``). This keeps the #7708
      repair path: record it, quarantine the turn log, remove the meta.

    Sharing one repair between them reported a permission refusal as data
    corruption and destroyed sessions the draining process was never allowed to
    read. Pinned in BOTH directions by ``tests/test_capture_spool.py``.

    A meta that is valid JSON but has no usable ``session_id`` is ALSO corrupt —
    otherwise the drain crashes on `meta["session_id"]` instead of recording it.
    The corrupt META is removed; the turn log is QUARANTINED as ``.orphan`` (or
    removed when empty) — deleting it would destroy the only copy of a
    conversation that the corruption never touched (#7708).

    ``repair=False`` reads the same files and SKIPS the corrupt ones: no ledger
    line, no quarantine, no unlink. That is for a READER that must not mutate
    the spool it describes (`spool_saturated` called from the health line) — the
    repair belongs to the drain's own scan, exactly as
    ``count_pending_captures`` states. An unreadable ``entries/`` is still a
    recorded discard even when ``repair=False``: it is not a change to an entry,
    and a spool that cannot be listed must never read as an empty one.

    ⛔ The retained entries this function does NOT return are still ON DISK, so a
    caller that counts bytes must ask :func:`_scan_spool` for them (#12483).
    """
    metas, discards, _unreadable = _scan_spool(root, repair=repair)
    return metas, discards


def _scan_spool(
    root: Path,
    *,
    repair: bool = True,
) -> tuple[list[dict], list[dict], list[str]]:
    """`list_spool_metas` + the stems of the entries it could NOT read (#12483).

    ⛔ WHY THE THIRD ELEMENT EXISTS. A meta this process cannot read is RETAINED
    (#11802) — and a retained entry that nothing COUNTS is the same accounting
    hole the old destroying behaviour used to hide: both ceilings compute the
    spool's size from PARSED metas, so an unreadable entry is in neither
    ``len(metas)`` nor the byte sum, and its turn log keeps its live
    ``.turns.jsonl`` name so ``_orphan_paths`` does not see it either. Measured
    (#12483): one filed entry plus one unreadable meta with a 5,000-byte turn
    log held **5,228 bytes** in ``entries/``, and
    ``spool_saturated(root, Bounds(max_total_bytes=1000))`` returned **False** —
    writes kept being admitted past the byte ceiling with no refusal and no
    ``capture: SATURATED``.

    The ceilings therefore need the ONE fact the parsed-meta list cannot carry,
    and recovering it with a second walk of ``entries/`` would re-pay the cost the
    health line already consolidates into one scan (#10479, measured 2,221 ms per
    line at 20,000 entries). So the stems come back from the scan that already
    looked at every meta.

    The stems are collected whether or not ``repair`` is on: collecting is not a
    mutation, and the health line — which must not mutate — is one of the two
    readers that need them. Only the LEDGER RECORD is gated on ``repair``.
    """
    metas: list[dict] = []
    discards: list[dict] = []
    # #11802 review cycle 2: an unreadable meta is STATE, not a per-turn event, so
    # it is recorded ONCE per distinct unreadable SET (the aggregate after this
    # loop) rather than once per file per scan.
    unreadable: list[tuple[str, str]] = []
    # Stems whose meta was READ but is unusable (not JSON, wrong shape, no
    # session_id). Separate from `unreadable` because the LEDGER distinguishes
    # them ("cannot read or decode" vs "meta is not valid JSON") — but both are
    # entries this scan cannot see through, so both are handed back to the
    # callers that must COUNT them.
    corrupt: list[str] = []
    d = _entries_dir(root)
    # `Path.is_dir()` is True for a mode-000 directory and `Path.glob` SWALLOWS
    # the EACCES its `scandir` hits — so the old `is_dir()` + glob returned an
    # empty listing for a spool it could not read at all: the drain reported
    # "empty spool" forever, with no ledger line. `os.scandir` raises.
    #
    # There is deliberately NO `d.exists()` pre-check: `Path.exists()` itself
    # RAISES `PermissionError` when a parent lacks traverse permission (a
    # mode-000 spool ROOT), which escaped `flush_spool` and made `session drain`
    # exit 1 with a traceback. Absent-vs-unreadable is decided by the scandir
    # call instead: ENOENT is a fresh install, any other OSError is recorded.
    try:
        with os.scandir(d) as entries:
            # ONE walk, both classes: the meta names this loop reads AND the turn
            # logs a meta-less entry leaves behind (#14347 review, cycle 3,
            # finding 3). A second `scandir` for the log names would undo the
            # one-scan consolidation #10479 measured at 20 000 entries.
            all_names = sorted(e.name for e in entries)
    except FileNotFoundError:
        # A fresh install: absent is not a failure.
        return metas, discards, []
    except OSError as exc:
        discards.append(record_discard(root, {
            "session_id": "spool",
            "reason": DISCARD_SPOOL_UNREADABLE,
            "detail": f"cannot list {d}: {exc}",
        }))
        return metas, discards, []
    names = [name for name in all_names if name.endswith(".meta.json")]
    for name in names:
        path = d / name
        # ⛔ READING and PARSING are two different diagnoses and must not share
        # one handler (#11802). A read refusal proves we never saw the bytes; a
        # parse failure proves we saw them and they are unusable. Collapsing
        # them made this function report "meta is not valid JSON" about files
        # the process never opened, and — worse — act on it destructively.
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            # Every errno in this arm is the same class: the entry was not read,
            # so nothing may be concluded about it. ENOENT here is a race with
            # another drain's unlink — wrong MOMENT, not wrong bytes.
            # Collected, not recorded: see the aggregate after this loop.
            unreadable.append((name[: -len(".meta.json")], str(exc)))
            continue
        except UnicodeDecodeError as exc:
            # The bytes were read in full — they are just not UTF-8 — and that
            # used to take the CORRUPT path below, which QUARANTINES the turn
            # log and UNLINKS the meta (#12484). The two legs share one
            # ``entries/`` directory and the Pi leg's reader
            # (``readFileSync(path, "utf8")``) never throws: Node substitutes
            # U+FFFD, `JSON.parse` succeeds and the entry is FILED. So whichever
            # leg touched the file first decided whether the session was
            # delivered or DESTROYED, on the same bytes.
            #
            # A content classification cannot be the thing that decides a
            # DELIVERY, so undecodable bytes are a READ-class refusal now: the
            # entry is RETAINED (#11802's stance — never destroy what you could
            # not correctly read), it is COUNTED against both ceilings
            # (:func:`_unreadable_entry_bytes`, #12483), and a leg that can use
            # the bytes may still file it. Nothing about the second-order
            # complaint survives either: the record says "cannot read or decode"
            # and carries the codec's own message, instead of claiming a JSON
            # failure `json.loads` never reached.
            #
            # ⚠️ STATED: this does NOT make the two legs agree on FILING. The Pi
            # leg files such an entry (with U+FFFD in the id) and this leg
            # retains it, because filing it here would be unsafe — every read
            # below derives its path from the meta's ``session_id``, so a
            # recovered-with-replacement id addresses a DIFFERENT file name than
            # the one on disk, `read_spool_turns` would return nothing, and
            # ``_flush_one`` would then record ``transcript_empty`` and UNLINK
            # the log. Retention is the only disposition that cannot lose the
            # bytes; what it removes is the DESTRUCTIVE divergence.
            unreadable.append((name[: -len(".meta.json")],
                               f"meta is not valid UTF-8: {exc}"))
            continue
        meta = None
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            meta = None
        stem = path.name[: -len(".meta.json")]
        # #14359 shape 2: every reader/writer addresses an entry by
        # `entry_key(session_id)`, so a meta whose file stem disagrees with its
        # own `session_id` names an entry that is NOT the file on disk. Treating
        # it as a second meta for that session both under-counted the duplicate
        # file's bytes against the byte ceiling and inflated the entry count
        # (`prune_spool` could evict a real filed entry for the phantom slot).
        # It is an unusable meta, counted through the unreadable class like any
        # other corrupt stem — never a duplicate entry.
        usable = (isinstance(meta, dict)
                  and isinstance(meta.get("session_id"), str)
                  and bool(meta["session_id"])
                  and stem == entry_key(meta["session_id"]))
        if not usable:
            # ⛔ COLLECTED WHATEVER `repair` IS — the same rule the read class
            # above follows, for the same reason (#14347 review, cycle 2,
            # finding 2). A corrupt meta is an entry that occupies disk and that
            # `len(metas)` cannot see, so a read-only scan that silently dropped
            # it UNDER-COUNTED the ceiling it was asked about. That is how the
            # write path's admission probe, once it stopped repairing, would have
            # lost a class: `repair=False` returned it to nobody and the bytes
            # stopped enforcing. Collecting is not a mutation; only the ledger
            # record and the quarantine below are.
            corrupt.append(stem)
            if not repair:
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get("session_id"), str) \
                    or not meta["session_id"]:
                why = ("meta has no usable session_id" if meta is not None
                       else "meta is not valid JSON")
            else:
                why = "meta session_id disagrees with its file name"
            discards.append(record_discard(root, {
                "session_id": f"unreadable:{stem}",
                "reason": DISCARD_CORRUPT,
                "detail": f"{why}: {path}",
            }))
            # The corrupt META is removed (the ledger line is its evidence), but
            # the turn log is QUARANTINED, not deleted (#7708): the transcript
            # has nothing to do with the corruption and is the only copy, so a
            # hand-edit of `meta.json` made while fixing a lane — the PR's own
            # threat model — must not destroy it. An absent/empty log is removed.
            _quarantine_log(d / f"{stem}.turns.jsonl")
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        metas.append(_with_pi_source(root, meta))
    # ── #11802: ONE record per distinct unreadable SET ─────────────────────┐
    # An unreadable meta is STATE ("these entries cannot be read by this uid"),
    # not a per-turn event. Recorded per FILE per scan, `discarded.jsonl` grows
    # with turns: the repairing scan also runs on the per-turn write path
    # (`prune_spool`), and 1,356 unreadable entries is the measured population.
    #
    # Two things make this bounded, and the FIRST is the subtle one:
    #  - The dedupe stamp is a digest of the unreadable STEM SET, NOT `entries/`
    #    mtime. A turn writes a NEW (readable) meta, which moves `entries/` mtime
    #    on every turn — so a dir-stamp key suppresses nothing on exactly the path
    #    this exists for. The stem set is unchanged by a new session, so a steady
    #    state is ONE line no matter how many turns pass.
    #  - ONE aggregate per distinct SET consumes ONE slot of the (32-wide)
    #    refusal window, so N unreadable entries in a STABLE set cost one slot,
    #    not N. That is not the same as "cannot crowd the window": the digest is
    #    in the pair key, so K distinct sets occupy up to K slots and can evict an
    #    admission refusal once K approaches 32 (measured, review cycle 4). That
    #    outcome is FAIL-SAFE — `_refused_at_current_state` misses and pays a full
    #    scan instead of short-circuiting, and the evicted refusal simply
    #    re-records once — so it costs work, never correctness. Stated exactly
    #    because the invariant a reader trusts here is what decides whether the
    #    window is safe.
    #
    # ⚠️ The trade, stated: the record names a COUNT and one example path, not one
    # record per entry, so an operator holding only `discarded.jsonl` cannot
    # enumerate all of them from the ledger — they read the count here and list
    # `entries/` for the rest. Boundedness is worth that; an unbounded per-entry
    # ledger is not an audit trail, it is a second problem.
    if unreadable and repair:
        stems = sorted(stem for stem, _msg in unreadable)
        stamp = _stem_set_stamp(stems)
        _stem, example = unreadable[0]
        discards.append(_record_refusal(
            root,
            {
                # The digest is IN the pair key, not only in the stamp. Only ONE
                # observation is remembered per (session_id, reason), so a fixed
                # id would remember just the newest set — and an alternating set
                # (the ENOENT race this very arm names, or real prune churn)
                # would re-record BOTH directions on every alternation, forever.
                # Keying on the set makes each distinct set its own pair: bounded
                # by the 32-wide window — a set is recorded once while the number of
                # DISTINCT unreadable sets seen inside that window stays <= 32; past
                # that a cycling set is evicted and re-records, which costs one
                # ledger line per scan and never correctness.
                "session_id": f"unreadable:{stamp}",
                "reason": DISCARD_META_UNREADABLE,
                # RETAINED: every one of these metas AND its turn log stay on
                # disk, unquarantined and un-unlinked, so the next drain retries.
                # Never a loss — a read refusal is reversible (fix the
                # permission, or run as the uid that owns the file), and each
                # entry keeps its ONLY copy of the session id and retry state.
                "retained": True,
                "detail": (f"cannot read or decode {len(unreadable)} spool meta(s):"
                           f" {example}"
                           " — left in place and retryable; nothing was"
                           " concluded about these entries, so they are NOT"
                           " corrupt entries"),
            },
            stamp=stamp,
        ))
    # ── #14347 review, cycle 3, finding 3: a META-LESS turn log is an entry ──┐
    # The writer stores the log BEFORE the meta (`write_spool_entry`) and
    # `_remove_entry_files` unlinks the meta FIRST, so an ENOSPC or a failed
    # second unlink leaves a byte-bearing `<key>.turns.jsonl` with no meta — and
    # such a file is in neither `metas` (no meta), `unreadable` (built from
    # `*.meta.json` names) nor `_orphan_paths` (matches only `.orphan`). Nothing
    # counted it, so BOTH ceilings were blind to bytes demonstrably on disk:
    # #12483's false PASS, one state over. It goes into the THIRD element with
    # the unreadable stems, because that element is exactly "stems the ceilings
    # must count but no parsed meta can" — and NOT into `unreadable`, which the
    # ledger describes as "cannot read or decode N spool meta(s)" (it is absent,
    # not unreadable, and the ledger may not lie in either direction).
    meta_stems = {name[: -len(".meta.json")] for name in names}
    stray_logs = [
        name[: -len(".turns.jsonl")] for name in all_names
        if name.endswith(".turns.jsonl")
        and name[: -len(".turns.jsonl")] not in meta_stems
        and _file_size(d / name) > 0
    ]
    return metas, discards, sorted(
        [stem for stem, _msg in unreadable] + corrupt + stray_logs)


# #3516 §B / #3515 piece 12: the closed set of clocks a leg may CLAIM. Pinned
# here as well as at the server (`hosted_api._SESSION_CAPTURED_AT_SOURCE_VALUES`)
# because the spool is the leg that can lose the user's conversation: a source
# the server refuses is a 422, and a 422 is classified PERMANENT, so the drain
# would unlink the entry's turn log — the only copy. Normalising here makes that
# refusal unreachable from either spool leg.
CLIENT_CAPTURED_AT_SOURCES = frozenset(
    # #3515 piece 12: `entry_timestamp` is the store-sync backstop's own clock —
    # the JSONL entry's `timestamp`, not the file mtime and not an observation
    # instant. Mirrors `hosted_api._SESSION_CAPTURED_AT_SOURCE_VALUES`.
    {"cli_observed", "entry_timestamp", "file_mtime", "unknown"})

# #7708: the PRODUCER-lane vocabulary, a CLOSED set at the server
# (`hosted_api._SESSION_CAPTURE_LANE_VALUES`). Mirrored here for the same reason
# as the clock set above — the spool is the leg that can lose the conversation,
# and an unrecognised lane reached the wire verbatim, drew a 422, and the drain
# then UNLINKED the only copy. Distinct from the EXTRACTION lane
# (`hosted_api._capture_lane()` returns m2/v2): same word, different meaning.
CAPTURE_LANES = frozenset({"hook", "store_sync"})


#: Server caps on the client-claimed attribution fields
#: (`hosted_api.SessionRequest`): ``machine_id`` ≤256, ``model`` ≤128. Beyond
#: either is a 422, and `classify_failure` reads a 422 as PERMANENT — the entry
#: goes terminal. The WRITERS bound both (`session capture` derives a 64-char
#: sha256 and sanitises `model` to 128), but the WIRE forwarded the on-disk value
#: VERBATIM, so a hand-edited / foreign / corrupt `meta.json` (the PR's own
#: threat model) could put an over-long field on the wire and strand the
#: capture — the same class `_normalise_harness` closed for `harness`
#: (#8531 review).
MACHINE_ID_MAX_LENGTH = 256
MODEL_MAX_LENGTH = 128


def _normalise_machine_id(value: object) -> str | None:
    """A server-legal ``machine_id``, or ``None`` — a TOTAL read for the wire.

    Delegates to the canonical `sanitize_attribution_field` (the same helper the
    writers use), so the writer and the wire cannot disagree about what a legal
    value is. The `isinstance` guard makes the read TOTAL — the raw helper is
    not (`value.strip()` raises `AttributeError` on a non-string), and
    `_flush_one` must never raise on a foreign meta. A non-string or empty value
    is OMITTED (the server field is optional; absence renders unattributed).
    """
    if not isinstance(value, str):
        return None
    return sanitize_attribution_field(value, max_length=MACHINE_ID_MAX_LENGTH)


def _normalise_model(value: object) -> str | None:
    """A server-legal ``model``, or ``None`` — a TOTAL read for the wire.

    Same class as `_normalise_machine_id`, and the same delegation, so a corrupt
    meta cannot draw the 422 that marks the entry terminal (#8531 review).
    """
    if not isinstance(value, str):
        return None
    return sanitize_attribution_field(value, max_length=MODEL_MAX_LENGTH)


def _normalise_lane(value: object) -> str | None:
    """The ONE lane normalisation, used by the writer and every comparison site.

    Returns the value iff it is a recognised lane, else ``None`` ("no lane").
    A non-string or an unrecognised token can therefore never be stored, posted,
    or used as part of a filing identity — the server's 422 for a bad lane is
    unreachable from either spool leg, and a stored falsy lane (``""``, ``0``,
    ``False``, ``[]``, ...) normalises to the SAME ``None`` the payload drops,
    so the skip clause and the compare-and-swap agree with the wire (without
    this, ``"" == None`` is False on both and the entry re-POSTs its whole
    transcript on every drain — the #4714 amplification loop).
    """
    if isinstance(value, str) and value in CAPTURE_LANES:
        return value
    return None


# #7708 follow-up: the HARNESS vocabulary, the SAME class of closed field. The
# server's `SessionRequest._validate_harness` 422s any member outside
# `hosted_api._SESSION_HARNESS_VALUES`, and `_flush_one` forwarded
# `meta.get("harness", "claude")` VERBATIM — so a hand-edited / foreign /
# corrupt `meta.json` (the PR's own threat model) put an illegal harness on the
# wire, drew a 422, and the entry went terminal. Mirrored here (the spool cannot
# import `hosted_api`'s FastAPI stack); a test pins the mirror to the server set.
SESSION_HARNESSES = frozenset({
    "claude", "claude-desktop", "claude-web", "codex", "cursor", "pi",
    "openclaw", "hermes",
    # #15607 stage 2: the Antigravity seam. A harness the server's session
    # literal does not carry cannot be filed AT ALL — the POST 422s at the
    # Pydantic boundary, which is not in `classify_failure`'s transient family,
    # so the turns are neither stored nor spooled and the session is lost
    # rather than deferred (the OpenClaw/Hermes lesson, in one place).
    "antigravity",
    # #2124: the Devin CLI seam, the same requirement as above.
    "devin",
})

#: The CLI alias `sessions import --harness desktop` resolves to the canonical
#: member (`__main__._cmd_sessions_import`); the spool accepts it too so the two
#: paths cannot disagree about what `desktop` means.
_HARNESS_ALIASES = {"desktop": "claude-desktop"}


#: A blank-but-present session id — the spelling `tortoise.ids.
#: session_id_refusal` refuses at the doors, and the one the server 422s. The
#: spool must not put it on the wire (#9599).
def _normalise_session_id(value: object) -> str | None:
    """The wire's session id: a non-blank str, or ``None`` (the server mints).

    Delegates to ``tortoise.ids.session_id_or_absent`` — the SAME rule the doors
    apply (``session_id_refusal``), without importing their refusal TEXT: the
    spool needs the value, not the message. It exists because the spool WIRE and
    the writers must agree about what "a session id" is.

    A padded-but-real id passes through unchanged — #9599's body records those
    as legitimate identities. ⚠️ #9553 is NOT the source of that position: it is
    R5, edge families, and records nothing about padded ids. Refusing or
    trimming a padded id is #9599's open owner question (comment 6342343424),
    not the spool's to decide.

    ⛔ WHY THIS IS A BACKSTOP AND NOT THE FIX. ``None`` makes the server MINT a
    fresh id on every filing, and the drain never reads the id back out of the
    2xx body, so a blank entry that is filed TWICE lands as two sessions. That
    continuity loss is acceptable ONLY for a LEGACY entry — one written before
    the writers refused to store a blank (``__main__._spool_transcript``,
    ``session import``, the backlog replay now treat a blank as ABSENT and use
    their own stable fallback, so a NEW entry cannot carry one). Keeping the
    normaliser is still required: a legacy entry on disk must not become a
    permanent 422 (422 is classified PERMANENT, the drain quarantines the entry,
    and the capture is never filed at all — strictly worse than filing it under
    a minted id).
    """
    from tortoise.ids import session_id_or_absent

    return session_id_or_absent(value)


def _normalise_harness(value: object) -> str:
    """The ONE harness normalisation, used by the writer and the wire.

    Returns a SERVER-LEGAL harness. An unrecognised token (a typo, a foreign
    value from the other leg, a hand-edit) is coerced to the default
    ``"claude"`` rather than dropped: unlike the lane, the harness is not part
    of any filing identity and the server accepts absence, but the CLI's
    documented default is ``claude`` and a missing/foreign value reaching a
    breadcrumb path must not crash it. The coercion is fail-safe and, crucially,
    NEVER a 422 — an unrecognised harness can no longer strand a capture in
    ``terminal_failure``. Returns ``"claude"`` for a non-string.
    """
    if isinstance(value, str):
        resolved = _HARNESS_ALIASES.get(value, value)
        if resolved in SESSION_HARNESSES:
            return resolved
    return "claude"


def _finite_instant(value: object) -> float | None:
    """A usable client capture instant, or `None`.

    `bool` is refused first: it is an `int` subclass, and `True` is not a clock.
    Non-finite values are refused because they do NOT round-trip: `json.dumps`
    emits the non-standard tokens `NaN`/`Infinity`, and the TypeScript leg reads
    meta with a raw `JSON.parse`, which throws on them — so a `NaN` written here
    makes the OTHER leg class this entry `corrupt_entry` and delete its turn log.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        # `float(10**400)` RAISES, and a 400-digit JSON integer is a legal
        # request body. The isinstance check above cannot see it, and
        # `classify_failure` already names this exact trap in this codebase.
        # Returning it would abort the write; `None` is the honest answer.
        return None
    return number if math.isfinite(number) else None


def _stamp_pair(prior: dict | None, snapshot: Snapshot) -> tuple[float | None, str | None]:
    """Resolve the client stamp as a PAIR: the instant with ITS OWN clock.

    The instant and its source are resolved together, never independently. A
    source names the clock that PRODUCED the instant, so pairing a stored
    instant with a later writer's source relabels a real observation with a
    clock that did not make it — and because `unknown` DISABLES the floor while
    an absent source PASSES it, that relabelling flips a verifiable session to
    unverifiable (#3516 §B review: reproduced PASSED -> DISABLED).

    Precedence is first-writer-wins on the INSTANT (matching the lane's monotone
    rule and the server's `coalesce`), and the source is taken from the SAME
    writer. Falsiness is not absence: `0.0` is the epoch, which
    `install_at_unix` deliberately returns as a real value, so it must survive.
    """
    for instant, source in (
        ((prior or {}).get("client_captured_at"),
         (prior or {}).get("client_captured_at_source")),
        (snapshot.client_captured_at, snapshot.client_captured_at_source),
    ):
        at = _finite_instant(instant)
        if at is None:
            continue
        if source is None:
            # piece 12 row 1: the Pi recorder always has a clock and claims NO
            # source, and an absent source PASSES the floor. Absent stays
            # absent — never filled in from the other writer.
            return at, None
        if not isinstance(source, str):
            # A non-string source (a corrupt or hand-crafted meta) would RAISE on
            # the membership test below, and the TS twin's `Set.has` accepts any
            # value — so crashing here is also a leg divergence. Normalise it.
            return at, "unknown"
        # An unrecognised token becomes `unknown`, which DISABLES the floor:
        # dropping it instead would leave the source absent, PASSING a session
        # whose clock we demonstrably cannot name.
        return at, (source if source in CLIENT_CAPTURED_AT_SOURCES else "unknown")
    return None, None


def write_spool_entry(
    root: Path,
    snapshot: Snapshot,
    bounds: Bounds = DEFAULT_BOUNDS,
) -> dict:
    """Write/extend the spool entry for one session snapshot.

    Appends only the NEW turns when the incoming list extends the stored log;
    rewrites fully when history changed (a MAX_TURNS window shift, a branch, a
    compaction) so the log can never silently diverge from the conversation.

    Returns ``{"written": bool, "bytes": int, "discards": [...]}``.
    """
    discards: list[dict] = []
    if not snapshot.turns:
        return {"written": False, "bytes": 0, "discards": discards}
    _snap_dest = _snapshot_destination(snapshot)
    # #16006: a turn carrying a present-but-NON-string source identity is
    # REFUSED before anything is read or written. Serialising it would silently
    # drop the label and file an unlabelled turn — the exact lost-label shape
    # the identity carry exists to prevent. The canonical form is computed up
    # front so the refusal happens before the digest/keys below (which raise on
    # the same corruption).
    try:
        for turn in snapshot.turns:
            _canonical_turn(turn)
    except ValueError as exc:
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "reason": DISCARD_CORRUPT_IDENTITY,
            "retained": True,
            "detail": str(exc),
        }))
        return {"written": False, "bytes": _entry_bytes(root, snapshot.session_id), "discards": discards}
    try:
        _entries_dir(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        # A spool directory that cannot be created is a LOSS — record it.
        discards.append(record_discard(root, {
            "session_id": snapshot.session_id,
            "capture_key": capture_key(snapshot.session_id, snapshot.turns, _snap_dest),
            "reason": DISCARD_WRITE_FAILED,
            "detail": str(exc),
        }))
        return {"written": False, "bytes": 0, "discards": discards}
    meta_path = _meta_path(root, snapshot.session_id)
    log_path = _log_path(root, snapshot.session_id)

    prior, prior_state = _read_prior_meta(root, snapshot.session_id)
    _prior_dest = _meta_destination(prior) if prior is not None else None
    _prior_fp = ((prior or {}).get("credential_fingerprint")
                 if isinstance((prior or {}).get("credential_fingerprint"), str)
                 else None)
    _snap_fp = getattr(snapshot, "credential_fingerprint", None)
    if not isinstance(_snap_fp, str) or not _snap_fp.strip():
        _snap_fp = None
    if _prior_dest is not None:
        _prior_orgless = _prior_dest.get("org_id") is None
        _prior_inferred = _prior_dest.get("org_asserted") is False
        _same_endpoint = (
            _snap_dest is not None
            and _snap_dest.get("endpoint") == _prior_dest.get("endpoint")
        )
        _prior_graph = _prior_dest.get("graph_id")
        _snap_graph = (_snap_dest.get("graph_id")
                       if _snap_dest is not None else None)
        _graph_preserved = _prior_graph is None or _prior_graph == _snap_graph
        _fp_ok = (not _prior_fp
                  or (_snap_fp is not None and _prior_fp == _snap_fp))
        _can_upgrade_org = (
            _prior_orgless
            and _snap_dest is not None
            and _snap_dest.get("org_id") is not None
            and _same_endpoint
            and _graph_preserved
            and _fp_ok
        )
        _assertion_upgrade = (
            _prior_inferred
            and not _prior_orgless
            and _snap_dest is not None
            and _snap_dest.get("org_asserted") is not False
            and _same_endpoint
            and _snap_dest.get("org_id") == _prior_dest.get("org_id")
            and _snap_graph == _prior_graph
            and bool(_prior_fp) and bool(_snap_fp)
            and _prior_fp == _snap_fp
        )
        _fp_conflict = (
            (_prior_orgless or _prior_inferred)
            and bool(_prior_fp)
            and _snap_fp is not None
            and _snap_fp != _prior_fp
        )
        if _can_upgrade_org or _assertion_upgrade:
            destination = _snap_dest
        else:
            destination = _prior_dest
            if _snap_dest is not None and destination_key(_snap_dest) != destination_key(_prior_dest):
                discards.append(_record_refusal(root, {
                    "session_id": snapshot.session_id,
                    "capture_key": capture_key(snapshot.session_id, snapshot.turns, _snap_dest),
                    "reason": "destination_mismatch",
                    "retained": True,
                    "detail": ("this session is already frozen to a different destination; "
                               "refusing to reassign or overwrite it"),
                }))
                return {"written": False, "bytes": _entry_bytes(root, snapshot.session_id),
                        "discards": discards}
            if _fp_conflict or (
                _prior_inferred
                and _snap_fp is not None
                and _snap_dest is not None
                and _snap_dest.get("org_asserted") is not False
                and not _assertion_upgrade
            ):
                discards.append(_record_refusal(root, {
                    "session_id": snapshot.session_id,
                    "capture_key": capture_key(snapshot.session_id, snapshot.turns, _snap_dest),
                    "reason": "destination_mismatch",
                    "retained": True,
                    "detail": ("this session is already frozen to a different capture "
                               "credential; refusing to reassign it"),
                }))
                return {"written": False, "bytes": _entry_bytes(root, snapshot.session_id),
                        "discards": discards}
    else:
        destination = _snap_dest
    _frozen_fp = None
    if destination is not None and (
        destination.get("org_id") is None
        or destination.get("org_asserted") is False
    ):
        _frozen_fp = _prior_fp or _snap_fp
    # #12487: `prior is None` has TWO causes and only one of them is safe to
    # treat as a fresh session. When the meta is UNUSABLE the turn log is still
    # addressable — its path comes from the CALLER's session id, not from the
    # meta — so the stored turns are read anyway and the decision below is made
    # on what is actually on disk.
    # ⛔ AN ABSENT META IS NOT AN EMPTY ENTRY (#14347 review, cycle 3, finding
    # 3). This function writes the LOG first and the meta second, and
    # `_remove_entry_files` unlinks the meta first — so an ENOSPC (the normal
    # condition on the box this PR exists for) or a failed second unlink leaves a
    # byte-bearing `.turns.jsonl` with no meta. Reading that as a fresh session
    # REPLACED the log with no record and no `.orphan`, and its bytes are none of
    # `metas`, `unreadable` or `orphans` — so BOTH ceilings were blind to them:
    # exactly #12483's false PASS, one state over. The log path comes from the
    # CALLER's session id, so the stored turns are as addressable here as they
    # are in the UNUSABLE arm.
    stray_log_bytes = _file_size(log_path)
    meta_absent = prior_state == PRIOR_META_ABSENT
    unusable = (prior_state == PRIOR_META_UNUSABLE
                or (meta_absent and stray_log_bytes > 0))
    # ⛔ `prior is not None` IS NOT "THE ENTRY IS ON DISK" (#14347 review F2).
    # In the UNUSABLE arm `prior` is None BY DEFINITION while the entry — meta
    # AND turn log — is still occupying bytes. Every question that is really
    # about disk occupancy (is this write a REPLACEMENT? does the stored content
    # sit over `max_entry_bytes`?) must ask THIS, not the readability of the
    # meta. Asking the wrong one counted a growth of an unreadable entry TWICE
    # (once through `unreadable_bytes`, once through the un-replaced projection),
    # so the writer refused at ~half the byte ceiling while the health line —
    # which does not project — reported the same spool healthy.
    entry_on_disk = prior_state != PRIOR_META_ABSENT or stray_log_bytes > 0
    # ONE spelling of "why this prior cannot be used": every record below names
    # what is actually on disk, so no arm can describe an ABSENT meta as one it
    # "could not read" (the ledger may not lie in either direction).
    prior_desc = (
        f"the stored meta ({meta_path.name}) is ABSENT and a"
        f" {stray_log_bytes}-byte turn log ({log_path.name}) is the only record"
        " of this entry" if meta_absent else
        f"the stored meta ({meta_path.name}) could not be read or used")
    stored, stored_state = (_read_turns_state(root, snapshot.session_id)
                            if entry_on_disk else ([], TURNS_ABSENT))
    new_digest = content_digest(snapshot.turns)
    labelled = _has_source_identity(snapshot.turns)
    origin_sensitive = (
        labelled
        or (prior or {}).get("origin_sensitive") is True
        or _has_source_identity(stored)
    )
    stored_matches = (
        len(stored) == len(snapshot.turns)
        and (content_digest(stored) == new_digest if stored else not snapshot.turns)
        and (not stored or _log_has_complete_records(log_path))
    )

    # Dedup: an identical snapshot is a no-op (no rewrite, no re-upload) —
    # UNLESS it carries a lane the entry has never had. The lane is metadata,
    # not content: a hook re-snapshot of byte-identical turns would otherwise
    # early-return here and the entry would stay lane-less forever, so a
    # genuinely live hook would read as "not confirmed" (#3516 §B review F6).
    #
    # #7708: BOTH operands are NORMALISED BEFORE the comparison. Reading the raw
    # values would let a stored foreign lane ("bogus") count as "the entry has a
    # lane", so a valid snapshot lane would neither win the resolution nor set
    # `lane_upgrade` — and the byte-identical dedup early-return would then
    # strand the valid lane forever (the hook-reads-not-live false negative
    # #3516 exists to remove). One normaliser, used everywhere.
    _prior_lane = _normalise_lane((prior or {}).get("capture_lane"))
    _snap_lane = _normalise_lane(snapshot.capture_lane)
    lane_upgrade = _snap_lane is not None and _prior_lane is None
    # #3516 §B: the SAME rule for the client stamp, and for the same reason —
    # the stamp is metadata, not content, so a hook re-snapshot of
    # byte-identical turns would otherwise early-return and the entry would stay
    # timeless forever. A stamp the floor cannot see is a floor that cannot run.
    # #3516 §B: judged against the SAME authority the pair resolution uses. A
    # value the guards refuse must not count as "newly stamped": it would bypass
    # the dedup early-return AND skip the filing-marker carry, re-POSTing an
    # already-filed, byte-identical entry — without writing any stamp at all.
    # The TS leg already uses its `finiteInstant` here; this is the mirror.
    stamp_upgrade = (
        _finite_instant(snapshot.client_captured_at) is not None
        and _finite_instant((prior or {}).get("client_captured_at")) is None)
    if (
        prior
        and stored_matches
        and destination_key(_meta_destination(prior)) == destination_key(destination)
        and prior.get("content_digest") == new_digest
        and prior.get("capture_key") == _key_for_digest(snapshot.session_id, new_digest, destination)
        and (not origin_sensitive or prior.get("origin_sensitive") is True)
        and not prior.get("pending_digest")
        and not lane_upgrade
        and not stamp_upgrade
    ):
        if (prior.get("harness") == snapshot.harness == "pi" and snapshot.import_transcript_path
                and (snapshot.import_prior_source is None or snapshot.import_prior_source
                     == (prior.get("transcript_path"), prior.get("import_turns"),
                         prior.get("content_digest")))):
            _refresh_pi_source(root, prior, snapshot.import_transcript_path, snapshot.import_turns)
        return {"written": False, "bytes": _entry_bytes(root, snapshot.session_id), "discards": discards}

    # A delayed manual retry must not overwrite a newer snapshot taken while
    # its POST was in flight. Its source/digest observation is a CAS: a changed
    # stored entry is a newer state, so the stale retry is a no-op.
    if (prior is not None and snapshot.harness == "pi"
            and prior.get("harness") == "pi"
            and snapshot.import_transcript_path
            and snapshot.import_prior_source is not None
            and snapshot.import_prior_source != (
                prior.get("transcript_path"), prior.get("import_turns"),
                prior.get("content_digest"))):
        return {"written": False, "bytes": _entry_bytes(root, snapshot.session_id), "discards": discards}

    # ⛔ THE LOG AXIS IS NOT NESTED INSIDE THE META AXIS (#14347 review, cycle 3,
    # finding F1). `stored_state` is computed above for EVERY on-disk entry, but
    # its only reader used to sit inside `if unusable:` below — so a READABLE
    # meta beside an UNREADABLE turn log skipped the guard entirely, `stored ==
    # []` made `extends` False, and the write reached
    # `_atomic_write(log_path, log_text)`. `os.replace` needs only DIRECTORY
    # write permission, so a mode-`000` log was REPLACED by the snapshot with
    # `written: True` and NO record at all. Measured on the pre-fix head: log 6
    # lines -> 1, `discards == []`, no `.orphan`.
    #
    # This is #11802's recorded rule — "a read refusal is not a corruption;
    # nothing is concluded about the entry and NOTHING IS DESTROYED" — applied
    # one axis over, and it is the same shape the external comparables take for
    # an unreadable SOURCE (restic: an *incomplete* snapshot, exit 3, never a
    # valid-empty replacement; Borg: never repair from an unverified source).
    # So the refusal runs whenever the state is KNOWN, not only when the meta
    # also failed: refuse, retain, leave the entry byte-identical.
    if entry_on_disk and stored_state == TURNS_UNREADABLE:
        # The record says which of the two files could NOT be read. Both arms
        # share `DISCARD_META_UNREADABLE` ("the stored state could not be read",
        # retained, reversible) because a new reason would have to be mirrored
        # into the retention set and the Pi leg for no behavioural gain; the
        # `detail` is what a reader needs, and it is exact in both arms.
        what = (
            f"{prior_desc} — and that turn log could not be read either"
            if unusable else
            f"the stored turn log could not be read (its meta"
            f" {meta_path.name} could)"
        )
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "capture_key": capture_key(snapshot.session_id, snapshot.turns, destination),
            "reason": DISCARD_META_UNREADABLE,
            "retained": True,
            "detail": (
                f"{what}, so this snapshot was REFUSED and the entry left"
                " byte-identical: nothing can be concluded about what is on"
                " disk, and a resync would hide a conversation that some other"
                " uid may still be able to deliver"
            ),
        }, stamp=(f"unusable-meta:{snapshot.session_id}" if unusable
                 else f"unreadable-turns:{snapshot.session_id}")))
        return {"written": False,
                "bytes": _entry_bytes(root, snapshot.session_id),
                "discards": discards}

    extends = (
        len(stored) > 0
        # The log must end at a record boundary, or a torn append would fuse the
        # new turn into the garbage tail (#3963 review).
        and _log_has_complete_records(log_path)
        and len(snapshot.turns) > len(stored)
        and all(
            _turn_prefix_equal(t, snapshot.turns[i])
            for i, t in enumerate(stored)
        )
    )

    # The stored turns and BYTES this write would QUARANTINE if it is admitted —
    # resolved here so the disposition can be decided BEFORE the guards and
    # APPLIED after them (#14347 review F3).
    divergent_turns = 0
    divergent_bytes = 0
    # ⛔ NOTHING ABOUT THE DISPOSITION IS RECORDED YET (#14347 review, cycle 3,
    # finding 2). The admission guard ~250 lines below can still REFUSE this
    # write, and a record emitted here asserted what the write DID — "the write
    # APPENDED N new turn(s)" — for a write that was refused and never happened
    # (measured: `written: False` beside a record claiming the append). The
    # disposition is CARRIED and recorded on the admitted path, once the write it
    # describes has actually happened.
    unusable_disposition: str | None = None
    appended_turns = 0
    if unusable:
        # ⛔ THE WRITE PATH MUST NOT OVERWRITE WHAT IT COULD NOT USE AS A PRIOR
        # (#12487). Measured on this head, with an unreadable meta beside a
        # six-turn log and one snapshot carrying a single turn: the write
        # returned `written: True` with no record, the log fell from 6 lines to
        # 1, and `filed_key`/`attempts`/`next_attempt_at_ms` were wiped — because
        # `stored` was assumed empty, so `extends` was False and the log was
        # REWRITTEN from the snapshot alone.
        #
        # THREE DISPOSITIONS, decided by what is actually knowable:
        #
        # 1. THE LOG CANNOT BE READ EITHER — nothing about this entry is known,
        #    and a resync would MOVE a conversation no surface could then
        #    deliver. REFUSE; the state is reversible (fix the access) and the
        #    entry is left byte-identical. This is #12487's own case.
        # 2. THE SNAPSHOT EXTENDS THE STORED LOG — an append adds only turns that
        #    were not on disk, so it cannot destroy anything. ADMIT it, and write
        #    the meta fresh (repairing the entry). The retry/filing state is the
        #    one thing that cannot be carried (it lived in the unreadable meta);
        #    the server's capture key makes the resulting re-POST idempotent, and
        #    the alternative — never spooling this live session again — turns one
        #    corrupt byte into an ongoing silent loss.
        # 3. THE SNAPSHOT DIVERGES (shorter, a branch, a compaction, a torn
        #    tail) — it cannot be appended and it replaces stored turns the
        #    entry cannot be reconciled with. RESYNC by QUARANTINING the stored
        #    log to `.orphan` (its bytes are PRESERVED for forensics and still
        #    counted by the byte ceiling — `_orphan_paths`) and writing the fresh
        #    snapshot. Never an overwrite: the old bytes stay on disk.
        #
        # The record is stamped by SESSION, not by `entries/` state: an admitted
        # append rewrites the meta, which moves the directory mtime on every
        # turn, so a per-state stamp would re-record per turn forever (#4714's
        # amplification class).
        # (disposition 1 — the log cannot be read either — is enforced ABOVE,
        # outside this arm: the log axis is an axis, not a sub-case of the meta
        # one. See `if entry_on_disk and stored_state == TURNS_UNREADABLE`.)
        if extends:
            unusable_disposition = "append"
            appended_turns = len(snapshot.turns) - len(stored)
        else:
            # ⛔ NOTHING IS MOVED YET (#14347 review F3). The guards BELOW can
            # still REFUSE this write, and a refusal has to leave the entry
            # byte-identical — that is the module's own stated contract ("A
            # refused write therefore repairs nothing itself"). Quarantining
            # here renamed the stored log to `.orphan` BEFORE the decision, so a
            # REFUSED write had already moved the only addressable copy of the
            # transcript the refusal text promised was "kept". The disarm and the
            # record are deferred to the admitted path; refusing here is not a
            # no-op, it is a mutation.
            divergent_turns = len(stored)
            # ⛔ THE GATE IS "THE LOG HAS BYTES", NOT "THE LOG PARSED TO
            # TURNS" (#14347 review, cycle 2, finding 1). `stored` is the PARSED
            # list, so a log that HAS bytes but parses to ZERO turns — a torn
            # first append, a foreign/partial format — left
            # `divergent_turns == 0`, skipped the quarantine entirely, and was
            # OVERWRITTEN by the full-snapshot `_atomic_write` below:
            # `written: True`, no discard record, no `.orphan`. Measured. That is
            # #12487's own signature, reintroduced by gating a BYTE decision on
            # a PARSE result.
            divergent_bytes = _file_size(log_path)
            stored = []
            extends = False
            if divergent_bytes == 0:
                # ⛔ THE FOURTH STATE — and it is NOT disposition 3 (#14347
                # review, cycle 11, finding 2). The meta is unusable and there is
                # NO stored turn log at all, so nothing diverges and nothing can
                # be quarantined: the `if divergent_bytes:` quarantine below is
                # skipped, `quarantine_note` stays None, and the write proceeded
                # with NO record — while both sibling arms RECORD that the entry's
                # retry/filing state could not be carried ("it lived in the
                # unreadable meta"). Measured on both legs at `0bd9cec63fb2`
                # (unreadable meta carrying `filed_key: "K"`, no log):
                # `written: True, discards: []` and the meta's `filed_key` gone.
                # No transcript bytes are at risk here (there are none), so the
                # write is right and the SILENCE is the defect — this is #4714's
                # amplification class: a loss nobody can see.
                unusable_disposition = "fresh"

    # ⛔ THE STORED LOG BYTES THIS NON-EXTENDING WRITE CANNOT USE (#14359 /
    # #14374). On the UNUSABLE-meta arm that is `divergent_bytes` above. On a
    # READABLE meta a log that holds bytes the parse could not use (zero turns)
    # or that ends torn (no complete-record boundary) is the same class: those
    # bytes are linked aside as an orphan before the rewrite, never silently
    # replaced. A DELIBERATE rewrite of a complete, parsed log (a MAX_TURNS
    # window shift, a branch, a compaction) is NOT this class and keeps no
    # orphan — copying a 110 KB log on every turn of a long session would spend
    # the whole byte ceiling on litter (measured: 40 rewrites → 4.39 MB of
    # orphans against 110 KB live).
    if (not unusable and not extends and divergent_bytes == 0
            and _turn_log_has_content(root, snapshot.session_id)
            and (not stored or not _log_has_complete_records(log_path))):
        divergent_bytes = _file_size(log_path)
        divergent_turns = len(stored)
        stored = []
        extends = False

    # The ledger may not lie in EITHER direction: the arm that produced the
    # quarantine describes it accurately (#14374).
    quarantine_arm = "unusable-meta" if unusable else "readable-meta-unusable-bytes"
    quarantine_desc = (
        prior_desc if unusable else
        f"the stored meta ({meta_path.name}) is readable but its turn log holds"
        " bytes this write cannot use")

    if extends:
        log_text = "".join(_serialise_turn(t) for t in snapshot.turns[len(stored):])
    else:
        log_text = "".join(_serialise_turn(t) for t in snapshot.turns)

    appended_bytes = len(log_text.encode("utf-8"))
    log_bytes_after = (_file_size(log_path) if extends else 0) + appended_bytes

    now = _now_iso()
    meta = {
        "version": 1,
        "session_id": snapshot.session_id,
        # #7708 follow-up: normalised at the WRITE, the same class as the lane.
        # An unrecognised harness is coerced to the server-legal default rather
        # than stored and forwarded, where the server's 422 would mark the entry
        # terminal (a stranded capture). The breadcrumb path also keys on this
        # value, so an illegal/absent harness must still resolve.
        "harness": _normalise_harness(snapshot.harness),
        "source": snapshot.source,
        "machine_id": snapshot.machine_id,
        "created_at": (prior or {}).get("created_at", now),
        "updated_at": now,
        "turns_count": len(snapshot.turns),
        "content_digest": new_digest,
        "capture_key": capture_key(snapshot.session_id, snapshot.turns, destination),
        # The backoff belongs to the ENTRY, not to one snapshot. A session that
        # keeps growing writes a new meta on EVERY turn; resetting these here
        # re-armed the retry window each time, so a deferred 402 was re-POSTed at
        # turn cadence with no backoff at all (#4714) — the "capped cadence"
        # this module promises held only for a STATIC entry. A new turn is not a
        # new upload attempt, so carry them forward. The filing path resets them
        # (attempts=0) and a genuinely fresh entry starts at zero.
        "attempts": _attempts(prior or {}),
        "next_attempt_at_ms": _carried_window(prior or {}),
    }
    _write_destination_fields(meta, destination)
    if _frozen_fp:
        meta["credential_fingerprint"] = _frozen_fp
    # #12379: the "extraction outcome was never recorded" marker is STICKY.
    # Carried forward across snapshots like the backoff above, because a growing
    # session rewrites this meta on EVERY turn and the state it describes is not
    # resolved by a new turn: the server's re-capture gate requires a RECORDED
    # failure (`prior_capture_ok is False`), so a NULL-outcome session replays
    # instead of re-extracting, however many times it is sent. Without this carry
    # the only durable trace of a session that can never gain memory points would
    # vanish on its next turn (measured in review).
    #
    # WHO STAMPS AND WHO CLEARS: the drain's own filing CAS (`_flush_one`) does
    # BOTH, and this carry is neither. It stamps when the body says the outcome
    # was never recorded (:func:`outcome_unrecorded`) and CLEARS on the same
    # content's filing when the body instead settles the ending
    # (:func:`outcome_recorded` — `filed` from `extracted >= 1`, `unextracted`
    # from a confirmation read that matched the turns and saw no points). It is a
    # client-side clear, and it is worth taking because keeping the marker over a
    # session the client can no longer do anything about is the permanent false
    # alarm a review measured — ⚠️ but `unextracted` alone does NOT prove the server
    # recorded an outcome: it now means the served qualifier did not say `False`
    # (`_extraction_verdict`, #12374), and a body with no `extraction` block reads
    # `None` and opens it. A keyless RE-capture of a session that ALREADY carries a
    # recorded lane records nothing yet reads the same way; one whose outcome is
    # still NULL reads `pending` and stamps instead (see :func:`outcome_recorded`'s
    # residual). Nothing on the
    # turn path can decide either way, so a new turn only ever PRESERVES what the
    # last filing concluded.
    # ⛔ MIRRORED on the Pi leg — `writeSpoolEntry` in
    # `tortoise/pi-hooks/tortoise-capture.ts` carries the same key forward as a
    # PRESERVATION obligation, because a fresh meta literal there would otherwise
    # erase a Python-stamped entry's marker (the cross-leg gap a reviewer proved).
    # ✅ #12460 CLOSED the residual that used to stand here: that leg's own filing
    # (`flushSpool`) now reads the 2xx body and applies the SAME two predicates
    # (`outcomeUnrecorded` stamps, `outcomeRecorded` clears, anything else leaves
    # the marker alone), so a CLEAR decided on one leg is decided the same way on
    # the other. Both the marker key/value and the recorded-verdict allow-list are
    # pinned equal across the two files by
    # `tests/test_12379_unrecorded_trace.py::test_the_two_legs_share_one_marker_and_verdict_vocabulary`.
    # ⚠️ STATED RESIDUAL: the PREDICATES are identical, the BODIES are not. Python
    # also receives a synthesised `{"confirmed": "unextracted"}` for a refused POST
    # that a confirm-on-refusal GET found committed (`__main__._session_post`), and
    # the Pi leg has no such path — so on a Pi-filing box a keyless session resolved
    # that way keeps the marker until eviction. Fail-SAFE in the sense that matters:
    # the Pi leg can only clear on bodies it actually receives, and each of those is
    # a body this leg would clear on too.
    if (prior or {}).get(UNRECORDED_OUTCOME_KEY) == UNRECORDED_OUTCOME_VALUE:
        meta[UNRECORDED_OUTCOME_KEY] = UNRECORDED_OUTCOME_VALUE
    # A path follows the session. A receipt only covers the posted window
    # and route, including the credential and org assertion outside the key.
    if prior and prior.get("harness") == meta["harness"] == "pi":
        if "transcript_path" in prior:
            meta["transcript_path"] = prior["transcript_path"]
        if prior.get("capture_key") == meta["capture_key"] and _same_spool_route(prior, meta):
            for field in ("backlog_receipt", "backlog_key"):
                if field in prior:
                    meta[field] = prior[field]
    if meta["harness"] == "pi" and snapshot.import_transcript_path:
        meta["transcript_path"] = snapshot.import_transcript_path
        # This snapshot came from an explicit retry. A later live snapshot
        # owns its own window and must not inherit this flag.
        meta["manual_import"] = True
        if snapshot.import_turns is not None:
            meta["import_turns"] = snapshot.import_turns
    # Set-only-when-present, FIRST-WRITER-WINS, and — unlike `model` below,
    # which is never carried forward — carried forward across snapshots. The
    # `prior` lane wins when both are set, so a later snapshot can only FILL IN
    # an absent lane, never RELABEL one: a `store_sync` snapshot can never
    # DOWNGRADE a stored `hook`. That is the pinned contract
    # (docs/plans/2026-08-25-1714-memory-capture-onboarding.md: "the delivery
    # lane is monotone"), and it is the same first-writer-wins rule the SERVER
    # applies (`sdk._write_session_and_turns` coalesce) — the spool must not be
    # the odd leg out, because its lane is what gets delivered. The resolution
    # is TRUTHY (`or`), matching the TypeScript leg byte-for-byte — but it is
    # applied to the NORMALISED operands computed above (#7708), so an
    # unrecognised stored lane can never be written (or re-written) and a valid
    # snapshot lane HEALS a pre-existing foreign one.
    _lane = _prior_lane or _snap_lane
    if _lane:
        meta["capture_lane"] = _lane
    # #3516 §B / #3515 piece 12: the stamp and its clock resolve as a PAIR, so a
    # later writer can never relabel an earlier writer's instant with its own
    # clock. The lane's rule is mirrored: the prior value wins, so a snapshot can
    # only FILL IN an absent stamp, never replace a stored one.
    _cap_at, _cap_src = _stamp_pair(prior, snapshot)
    if _cap_at is not None:
        meta["client_captured_at"] = _cap_at
    if _cap_src:
        meta["client_captured_at_source"] = _cap_src
    if snapshot.model:
        meta["model"] = snapshot.model
    # A re-snapshot whose content is byte-identical to what was already filed
    # keeps the filing marker (the prior branch was unreachable above when the
    # digests matched and the lengths matched — retained for a window shift that
    # lands on identical content).
    # `lane_upgrade` is BELT-AND-BRACES: `_flush_one`'s skip requires
    # `filed_lane == capture_lane`, so a lane-less filing whose lane later
    # appears already fails that clause and re-posts without this guard. Keep it
    # so the marker itself never claims a lane it did not deliver, and note the
    # mechanism lives in the skip clause, not here. (#3516 §B review)
    # The carry must NOT require `stored_matches` outright: the torn-log repair
    # path is exactly where the stored log disagrees with `prior.content_digest`
    # and the snapshot restores the identical turns that were already filed —
    # dropping the marker there re-POSTs a byte-identical, already-filed entry
    # (#3516 §B). A COMPLETE stored log holding different turns is the opposite
    # case (a legacy/foreign log under a stale receipt): there the snapshot is a
    # correction that must be delivered, not marked filed (#16006).
    if (prior and prior.get("content_digest") == new_digest
            and prior.get("filed_key")
            and (stored_matches or not _log_has_complete_records(log_path))
            and not prior.get("pending_digest")
            and not lane_upgrade
            and not stamp_upgrade):
        meta["filed_key"] = prior["filed_key"]
        prior_lane_delivered = prior.get("filed_lane")
        if prior_lane_delivered:
            meta["filed_lane"] = prior_lane_delivered
        # #3516 §B: the STAMP the 2xx actually carried survives the same way the
        # lane does, and for the same reason. `filed_key` is CONTENT-derived and
        # the stamp is METADATA, so a rewrite that dropped the stamp (a torn
        # turn log, a turn-count shift) would leave `_flush_one`'s skip clause
        # seeing `filed_stamp != client_captured_at` and re-POST a
        # byte-identical, ALREADY-FILED entry — the upload-amplification class
        # #4714 guards against. The TS leg already carries it; this is the
        # mirror.
        prior_stamp_delivered = prior.get("filed_stamp")
        if prior_stamp_delivered is not None:
            meta["filed_stamp"] = prior_stamp_delivered
        meta["filed_at"] = prior.get("filed_at")
    if origin_sensitive:
        meta["origin_sensitive"] = True
    # #16627: preserve standing policy_stop across edits, and keep payload-specific
    # rejected_failure only while the entry still holds the exact rejected key.
    prior_policy = _policy_stop_marker(prior) if prior is not None else None
    if prior_policy is not None:
        meta["policy_stop"] = dict(prior_policy)
    if (
        prior is not None
        and isinstance(prior.get("rejected_failure"), dict)
        and isinstance(prior.get("rejected_key"), str)
        and prior.get("rejected_key") == meta["capture_key"]
    ):
        meta["rejected_key"] = prior["rejected_key"]
        meta["rejected_failure"] = dict(prior["rejected_failure"])
    _sync_terminal_failure(meta)

    meta_text = json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
    entry_bytes = len(meta_text.encode("utf-8")) + log_bytes_after

    # Per-entry bound: an entry that can never legally be filed is recorded
    # with a reason rather than written and forgotten — and NEVER unlinked when
    # there is anything on disk to keep (capture-loss residual 5).
    if entry_bytes > bounds.max_entry_bytes:
        detail = (
            f"entry is {entry_bytes} bytes > max_entry_bytes={bounds.max_entry_bytes}")
        # ⛔ THE BOUND IS ASKED TWICE, ABOUT TWO DIFFERENT THINGS. `entry_bytes`
        # is what THIS WRITE would put on disk; what the drain would later POST is
        # what is ALREADY on disk. Marking the entry terminal abandons delivery
        # forever (`_flush_one` skips it, `count_pending_captures` excludes it),
        # so it is only correct when the STORED content is itself over the bound
        # and no attempt could ever file it. When the stored content is under the
        # bound — the reviewer's 1032-byte conversation, destroyed by one
        # oversized turn — the entry is legal and fileable, and all this write
        # needs is to be refused.
        if entry_on_disk:
            on_disk = _entry_bytes(root, snapshot.session_id)
            if on_disk > bounds.max_entry_bytes:
                if prior is None:
                    # The entry is on disk and over the bound, but its META cannot
                    # be read — so it cannot be marked terminal either (#14347
                    # review F2, consequence 4). This used to fall into the
                    # FRESH arm below, which recorded `retained: False` /
                    # `bytes: 0` about an entry that is demonstrably on disk.
                    # Refuse it: retained, counted, and reversible once the bytes
                    # are readable again (`--retry-terminal` needs a meta).
                    discards.append(_record_refusal(root, {
                        "session_id": snapshot.session_id,
                        "capture_key": meta["capture_key"],
                        "reason": DISCARD_ENTRY_TOO_LARGE,
                        "retained": True,
                        "detail": (
                            f"{detail}, and the content already on disk"
                            f" ({on_disk} bytes) is also over that bound, so this"
                            f" entry can never be filed — and {prior_desc}, so it"
                            " cannot be marked terminal either. The write is"
                            " REFUSED and the entry left byte-identical"
                            " (a retained refusal, never a reported loss)"
                        ),
                    }))
                    return {"written": False, "bytes": on_disk,
                            "discards": discards}
                # The stored entry can never be filed: RETAINED and marked
                # terminal, exactly like a permanent HTTP refusal
                # (`_quarantine_entry`, #7708). This branch used to be the one
                # place that deleted a PREVIOUSLY SPOOLED capture: one oversized
                # turn destroyed a small, perfectly fileable transcript, below
                # every other ceiling. A refusal is a delay the operator can
                # reverse (`--retry-terminal`), an unlink is a loss nobody can.
                marker = _terminal_marker(prior)
                if marker is not None \
                        and marker.get("reason") == DISCARD_ENTRY_TOO_LARGE:
                    # Already recorded + terminal for THIS reason: a growing
                    # session re-snapshots on every turn, and a transcript that
                    # cannot shrink below the bound must not append a ledger line
                    # per turn. The retained entry (and its terminal marker) is
                    # the state.
                    return {"written": False, "bytes": on_disk,
                            "discards": discards}
                discards.append(_quarantine_entry(
                    root, prior, DISCARD_ENTRY_TOO_LARGE, detail,
                    int(time.time() * 1000.0)))
                return {"written": False, "bytes": on_disk,
                        "discards": discards}
            # The stored content is UNDER the bound and perfectly fileable; it is
            # THIS WRITE that would cross it. Refuse the growth and leave the
            # entry exactly as it was — filable, counted, and delivered by the
            # next drain. Marking it terminal here was a silent abandonment: a
            # legal capture on disk, never filed, never counted, never reported.
            discards.append(_record_refusal(root, {
                "session_id": snapshot.session_id,
                "capture_key": meta["capture_key"],
                "reason": DISCARD_ENTRY_GROWTH_REFUSED,
                "retained": True,
                "detail": (
                    f"this GROWTH ({entry_bytes} bytes) would take the entry past"
                    f" max_entry_bytes={bounds.max_entry_bytes}, but the content"
                    f" already on disk ({on_disk} bytes) is under that bound —"
                    " the write is REFUSED and the stored entry is left"
                    " untouched and fileable (a refused growth is a delay, not a"
                    " loss)"
                ),
            }))
            return {"written": False, "bytes": on_disk, "discards": discards}
        # A FRESH snapshot that is oversized was never on disk — there is nothing
        # to retain, so the record alone is the whole story. `retained: False`
        # says so ON THE RECORD: this reason's other arm retains everything, and
        # the reason alone cannot tell the two apart (`is_lost_discard`).
        discards.append(record_discard(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_ENTRY_TOO_LARGE,
            "retained": False,
            "detail": detail,
        }))
        return {"written": False, "bytes": 0, "discards": discards}

    # ⛔ ADMISSION CONTROL — never eviction — when the spool is full of work that
    # has never been delivered. Refuse the write, loudly and in the ledger, and
    # KEEP the backlog: its turn logs are the only copy the spool holds, while
    # the conversation this write could not admit is still in the harness's
    # session log. A cap that deletes undelivered work to admit new work destroys
    # exactly what the queue exists to deliver.
    #
    # The question is asked about the spool as it will EXIST AFTER this write
    # (`entry_bytes`, and `replaces_session_id` for a GROWTH) — not about the
    # spool as it is now. Asking about the present left the ceilings unenforceable
    # in both directions: a new entry could cross the byte ceiling on its own, and
    # an EXISTING entry could grow past it with no eviction path at all (measured
    # 3.07x the byte ceiling with an empty ledger — capture-loss residual 6).
    replaces_session_id = snapshot.session_id if entry_on_disk else None
    if _admission_saturated(
        root, bounds,
        session_id=snapshot.session_id,
        projected_bytes=entry_bytes,
        # #14347 review F2: an entry that occupies disk is a REPLACEMENT, whether
        # or not its meta was readable. Passing `None` for the unusable arm made
        # the byte total count the entry twice (its retained bytes, then the full
        # projected entry instead of the delta), which refused growths the health
        # line called healthy.
        replaces_session_id=replaces_session_id,
        # …and a REPLACEMENT adds no COUNT either — the count term now CARRIES
        # the classes that used to be invisible to it (#14347 review, cycle 5,
        # finding 1). The cycle-2 F4 operand was `prior is None`, written when
        # `_saturated_for_metas` counted `len(metas)` alone: back then an entry
        # whose meta could not be read was in NEITHER that list NOR anything
        # else, so it had to be added by hand. `parsed_count` became
        # `len(metas) + unreadable_count` in the same commit, so the same entry
        # is now counted by BOTH operands and the write path over-counts by one:
        # a spool holding one readable plus one read-refused entry at
        # `max_entries=2` reported `draining` and refused the refused entry's own
        # growth — permanently, because `_refused_at_current_state` replays the
        # stamp and the projection only grows. Measured: same spool, same
        # snapshot, only the meta's readability differing → unreadable ⇒
        # `written: False ['spool_saturated']`, readable ⇒ `written: True
        # ['spool_count_exceeded']` (prune evicted the filed entry).
        #
        # The correct question is the POST-WRITE entry count, and it is the same
        # question whether or not the meta was readable: an entry already on disk
        # is already in one of the counted classes, so it adds 0; only a session
        # that is not there at all adds 1.
        adds_entry=(not entry_on_disk),
        # ⛔ THE BYTES THIS WRITE IS ABOUT TO QUARANTINE ARE NOT IN THE
        # PROJECTION (#14347 review, cycle 2, finding 3). The resync renames the
        # stored log to `.orphan` AFTER this decision, so those bytes appear in
        # the post-write total but in neither `entry_bytes` nor
        # `_entry_bytes(replaces)` — an admitted resync could land the spool over
        # `max_total_bytes` and the `prune_spool` on the SAME call would then
        # evict the orphan it had just promised to keep (measured: QUARANTINED
        # followed one line later by `evicted a quarantined log`). Counting them
        # here refuses that resync BEFORE the rename instead of admitting it and
        # then reaping what it preserved. They are NOT reclaimable credit: credit
        # would say "prune may delete them", which is the outcome being avoided.
        pending_orphan_bytes=divergent_bytes,
    ):
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_SPOOL_SATURATED,
            "retained": True,
            "detail": (
                f"spool is at its ceiling (max_entries={bounds.max_entries},"
                f" max_total_bytes={bounds.max_total_bytes}) with NOTHING"
                f" evictable — this {'session GROWTH' if entry_on_disk else 'NEW session'}"
                " was REFUSED rather than evicting an UNDELIVERED entry; the"
                " turns the spool already holds are kept, and any newer turn is"
                " still in the harness session log"
            ),
            # The verdict's inputs, so the NEXT turn of a refused session can be
            # answered from this stamp instead of re-parsing every meta
            # (`_refused_at_current_state`).
        }, bounds=bounds, projected_bytes=entry_bytes,
            replaces_session_id=replaces_session_id))
        return {"written": False,
                "bytes": (_entry_bytes(root, snapshot.session_id)
                          if entry_on_disk else 0),
                "discards": discards}

    quarantine_note: str | None = None
    orphaned_log: Path | None = None
    if divergent_bytes:
        # ⛔ THE LOG IS NEVER ABSENT (#14374). Link the old bytes into a fresh
        # orphan slot FIRST — the log KEEPS its name and its bytes — and let the
        # rewrite below land with ONE atomic `os.replace(tmp, log)`. There is no
        # window where the entry is (meta, no turn log), which every drain reads
        # as "provably empty" and unlinks.
        #
        # ⛔ THE LINK HAPPENS HERE, ON THE ADMITTED PATH ONLY (#14347 F3): the
        # admission guard above can still REFUSE this write, and a refusal must
        # leave the entry byte-identical.
        orphaned_log = _link_log_orphan(log_path)
        if orphaned_log is None:
            discards.append(_record_refusal(root, {
                "session_id": snapshot.session_id,
                "capture_key": meta["capture_key"],
                "reason": DISCARD_META_UNREADABLE,
                "retained": True,
                "detail": (
                    f"{quarantine_desc}, and its stored turn log could not be"
                    f" linked aside ({divergent_turns} parsed turn(s) still at"
                    f" {log_path.name}) — so this snapshot was REFUSED and the"
                    " entry left byte-identical: writing it would overwrite the"
                    " very turns this path exists to preserve"
                ),
            }, stamp=f"{quarantine_arm}-unlinkable:{snapshot.session_id}"))
            return {"written": False,
                    "bytes": _entry_bytes(root, snapshot.session_id),
                    "discards": discards}
        # ⛔ THE RECORD IS CARRIED, NOT EMITTED (#14347 review, cycle 3, finding
        # 2): it says the entry WAS rewritten, and the write below can still
        # fail — a write failure must not leave that claim on the ledger. It is
        # emitted after the write, under its OWN stamp, because this disposition
        # and the append one are two different EVENTS about one session and the
        # shared stamp suppressed the second (a session that appends on turn N
        # and diverges later had its quarantine record swallowed, leaving the
        # earlier "APPENDED … and overwrote nothing" as the ledger's account of
        # turns that had in fact left the queue).
        #
        # The stored log is described by BOTH its bytes and its parsed turns: the
        # gate is the bytes, so a byte-bearing/zero-parse log must not report
        # "the stored 0 turn(s) were quarantined" about 22 bytes of transcript.
        # ⛔ THE NOTE MAY NOT LIE IN EITHER DIRECTION (#14374). Only the
        # unreadable-meta arm loses the retry/filing state (it lived in the
        # unreadable meta); a READABLE meta is carried forward by the meta write
        # above, so the note must not claim otherwise.
        if unusable:
            quarantine_note = (
                f"this snapshot diverges from the stored log, so the stored turn"
                f" log ({divergent_bytes} byte(s), {divergent_turns} parsed turn(s))"
                f" was QUARANTINED to {orphaned_log.name}"
                " — preserved on disk for forensics and still counted against"
                " the byte ceiling — and the entry was rewritten from this"
                " snapshot; the retry/filing state could not be carried forward")
        else:
            quarantine_note = (
                f"the stored turn log ({divergent_bytes} byte(s),"
                f" {divergent_turns} parsed turn(s)) could not be used by this"
                f" write, so it was QUARANTINED to {orphaned_log.name}"
                " — preserved on disk for forensics and still counted against"
                " the byte ceiling — and the entry was rewritten from this"
                " snapshot; the readable meta's retry state (attempts/backoff) was"
                " carried forward — the filing marker was not (content diverged)")


    # #16006: Phase 1 crash-safe invalidation for EVERY non-append replacement
    # of a readable on-disk entry. It runs AFTER the orphan-link refusal above
    # (a refusal must leave the entry byte-identical) and BEFORE the log
    # replace, so a metadata write failure leaves the stored turns untouched
    # and a post-log crash exposes no stale filed_key.
    #
    # #16627 review P2: the pending marker is written for a PLAIN, UNFILED
    # replacement too (branch/compaction/window shift), not only filed /
    # origin-sensitive / already-pending ones. Without it a crash between the
    # log replace and the meta write leaves meta at the old digest while the
    # log holds the new turns — `_matches_saved_turns` then retains the entry
    # on every drain and the capture is never delivered. The marker is the
    # WAL intent record: written BEFORE the log moves, so the drain accepts
    # exactly the digest this writer authorised. The standing 409 marker is
    # carried into the pending meta too (see below), so a replacement never
    # drops a parked policy stop.
    if (
        not extends
        and entry_on_disk
        and prior is not None
    ):
        pending_meta = dict(prior)
        pending_meta["pending_digest"] = new_digest
        if origin_sensitive:
            pending_meta["origin_sensitive"] = True
        # Preserve the standing 409 marker across the Phase-1 replacement —
        # including the legacy shape stored ONLY in terminal_failure, which the
        # pop below would otherwise drop before _sync_terminal_failure can
        # upgrade it (#16627 review P2).
        prior_policy = _policy_stop_marker(prior)
        if prior_policy is not None:
            pending_meta["policy_stop"] = dict(prior_policy)
        for _k in ("filed_key", "filed_lane", "filed_stamp", "filed_at"):
            pending_meta.pop(_k, None)
        if (
            new_digest != prior.get("content_digest")
            or meta["capture_key"] != prior.get("capture_key")
        ):
            pending_meta.pop("rejected_key", None)
            pending_meta.pop("rejected_failure", None)
            pending_meta.pop("terminal_failure", None)
            _sync_terminal_failure(pending_meta)
        try:
            _atomic_write(
                meta_path,
                json.dumps(pending_meta, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as exc:
            phase1_orphan_note = _failed_write_orphan_note(
                orphaned_log, log_path, divergent_bytes)
            discards.append(record_discard(root, {
                "session_id": snapshot.session_id,
                "capture_key": meta["capture_key"],
                "reason": DISCARD_WRITE_FAILED,
                "detail": (f"{exc}; {phase1_orphan_note}"
                           if phase1_orphan_note is not None else str(exc)),
            }))
            return {
                "written": False,
                "bytes": _entry_bytes(root, snapshot.session_id),
                "discards": discards,
            }

    try:
        if extends:
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(log_text)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            # ONE atomic syscall: the log never loses its name (#14374).
            _atomic_write(log_path, log_text)
        _atomic_write(meta_path, meta_text)
    except OSError as exc:
        # ⛔ THE FAILURE RECORD DESCRIBES WHAT ACTUALLY REMAINS ON DISK (#14374):
        # reusing the success note would claim the orphan is preserved even
        # after the cleanup just below unlinked it.
        orphan_note = _failed_write_orphan_note(
            orphaned_log, log_path, divergent_bytes)
        # A filesystem failure (full disk, read-only home) is a LOSS — record
        # it with a reason rather than returning an empty discard list.
        # When the link already ran, its bytes' disposition is stated in the
        # ledger too, or the only visible record of a failed write says nothing
        # about the transcript that left the live queue moments earlier.
        discards.append(record_discard(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_WRITE_FAILED,
            "detail": (f"{exc}; {orphan_note}" if orphan_note is not None
                       else str(exc)),
        }))
        return {"written": False, "bytes": 0, "discards": discards}

    # ⛔ THE DISPOSITION RECORD IS EMITTED HERE — AFTER THE WRITE IT DESCRIBES
    # (#14347 review, cycle 3, finding 2). Emitted above the admission guard, a
    # saturated spool returned `[<"the write APPENDED N new turn(s)">,
    # <spool_saturated refusal>]` for a write that never happened; emitted before
    # `_atomic_write`, a failed write left "the entry was rewritten" standing.
    # Each disposition carries its OWN stamp: they share `(session_id, reason)`,
    # and the dedupe key is that pair plus the stamp, so one stamp made the
    # second disposition's record a suppressed repeat of the first.
    if unusable_disposition == "append":
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_META_UNREADABLE,
            "retained": True,
            "detail": (f"{prior_desc}; the write APPENDED {appended_turns} new"
                       " turn(s) and overwrote nothing; the entry's retry/filing"
                       " state could not be carried forward (it lived in the"
                       " unreadable meta), so the entry may re-POST once"),
        }, stamp=f"unusable-meta-append:{snapshot.session_id}"))
    elif unusable_disposition == "fresh":
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_META_UNREADABLE,
            "retained": True,
            "detail": (f"{prior_desc}; the entry had NO stored turn log, so there"
                       " was nothing to append to or quarantine; the meta was"
                       " rewritten from the snapshot and the entry's retry/filing"
                       " state could not be carried forward (it lived in the"
                       " unreadable meta), so the entry may re-POST once"),
        }, stamp=f"unusable-meta-fresh:{snapshot.session_id}"))
    elif quarantine_note is not None:
        discards.append(_record_refusal(root, {
            "session_id": snapshot.session_id,
            "capture_key": meta["capture_key"],
            "reason": DISCARD_META_UNREADABLE,
            "retained": True,
            "detail": f"{quarantine_desc}; {quarantine_note}",
        }, stamp=f"{quarantine_arm}-diverge:{snapshot.session_id}"))

    discards.extend(prune_spool(root, snapshot.session_id, bounds,
                                keep_orphan=orphaned_log))
    _sweep_stale_temp_files(root)
    return {"written": True, "bytes": _entry_bytes(root, snapshot.session_id), "discards": discards}


def _age_key(meta: dict) -> tuple[str, str, str]:
    """Deterministic oldest-first ordering.

    `updated_at` alone ties for entries written in the same clock tick, which
    made eviction depend on directory order. `session_id` is the final,
    deterministic tiebreak (arbitrary among true ties, but stable).
    """
    # `str(...)` coercion, not a raw tuple: a corrupt-typed `updated_at` (an int
    # from a hand-edited file) raised `TypeError: '<' not supported between
    # instances of 'int' and 'str'` and crashed `session spool`.
    return (
        str(meta.get("updated_at") or ""),
        str(meta.get("created_at") or ""),
        str(meta.get("session_id") or ""),
    )


def _backoff_ms(meta: dict) -> float:
    """`next_attempt_at_ms` as a finite number, however corrupt the stored value is.

    A non-numeric value ("soon", null, a nested dict) raised `ValueError` out of
    `flush_spool` and wedged the drain; 0 means "retry now", which is the safe
    reading.

    A NON-FINITE window is not a window: `inf > now_ms` is true forever, and
    because `write_spool_entry` now carries this field forward, an `inf` would
    have made a growing session permanently un-fileable — it reports "will
    retry" and never can. `float(10**400)` raises `OverflowError` rather than
    returning `inf`, so that is caught too: this helper runs on the WRITE path,
    where an escaping error would break `session spool`'s documented exit 0.
    """
    try:
        raw = meta.get("next_attempt_at_ms") or 0
    except AttributeError:  # a non-dict meta is #4906's class; stay total anyway
        return 0.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        # A REAL number only, mirroring the Pi leg's `clampWindow`
        # (`typeof value === "number"`). `float("1790000000000")` would honour a
        # numeric STRING the Pi leg zeroes — and since the two legs share ONE
        # spool dir, a future string window would make the Python drain HOLD an
        # entry the Pi drain retries, while `_carried_window` wrote the
        # string-derived float back to disk.
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        # `<= 0` as well as non-finite: the Pi leg's `clampWindow` returns 0 for
        # both, and the two legs share ONE spool directory. A negative window is
        # inert at every consumer (it is never `> now_ms`), but leaving it to be
        # written back would put a value on disk that only one leg can produce.
        return 0.0
    return value


def _carried_window(prior: dict) -> float:
    """The prior entry's backoff window, bounded to what the write path can produce.

    `_backoff_ms` makes it a finite number; this makes it a PLAUSIBLE one. A
    legitimately written window is at most ``written_at + RETRY_MAX_SECONDS``
    (``backoff_delay`` saturates there), so anything further out is corrupt — and
    because this value is CARRIED forward it would be re-written on every turn
    and strand the entry permanently, with every surface reporting nothing
    wrong.
    """
    window = _backoff_ms(prior)
    ceiling = time.time() * 1000.0 + RETRY_MAX_SECONDS * 1000
    return window if window <= ceiling else 0.0


def _attempts(meta: dict) -> int:
    """`attempts` as a small non-negative int, however corrupt the stored value is.

    Clamped, because `backoff_delay` computes `2 ** (attempts - 1)` from it and
    a stored `10**400` would try to materialise an astronomically large integer.
    The backoff is fully saturated long before this bound.
    """
    try:
        raw = meta.get("attempts") or 0
    except AttributeError:  # a non-dict meta is #4906's class; stay total anyway
        return 0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        # A REAL number only, matching the Pi leg's `clampAttempts`
        # (`typeof value === "number"`). `int("5")` would accept a numeric
        # STRING and put the entry on attempt 5 — a 16-minute wait — where the
        # Pi leg computes attempt 1, and the two legs share one spool dir.
        # Booleans are ints in Python and are refused for the same reason: no
        # legitimate writer produces one, so it is corrupt input.
        return 0
    try:
        # Through a FLOAT, so the magnitude JS would have parsed to Infinity is
        # read the same way here. `10**400` is a 401-digit integer: Python holds
        # it exactly, but `JSON.parse` yields Infinity and the Pi leg's
        # `Number.isFinite` then yields attempt 0 (a 30 s wait), where a direct
        # `int(raw)` yielded attempt 64 (a SIX-HOUR wait) from the same bytes.
        # Both are retryable, so neither loses the capture — but the two legs
        # must not disagree about a cadence they share one directory for.
        as_float = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(as_float):
        return 0
    return min(max(0, int(as_float)), _MAX_ATTEMPTS)


def _live_unreadable_stems(root: Path, stems: list[str]) -> list[str]:
    """The unreadable stems that are STILL ENTRIES after the scan that found them.

    ``_scan_spool(repair=True)`` unlinks a corrupt meta and renames its turn log
    to ``.orphan`` INSIDE the scan, yet still reports the stem. A COUNT taken from
    that third element therefore counts an entry the same call deleted, and the
    two readers of the element disagreed: ``prune_spool`` has excluded those stems
    since #14347 review cycle 6 ("a count overage that ceased to exist inside the
    same call"), while ``spool_saturated`` wired the raw list straight into
    ``unreadable_count`` — so the public predicate answered SATURATED for a spool
    its own repair had just left able to admit a capture, and answered the
    opposite on the next call (#14347 review, cycle 11, finding 1). Measured at
    ``0bd9cec63fb2``: 2 readable undelivered + 1 corrupt meta at
    ``max_entries=3`` → ``True``, then ``False``.

    One definition, both readers. With ``repair=False`` nothing is unlinked, so
    every stem still has its meta and this is a no-op — the health line must keep
    counting the corrupt entry it can still SEE (it describes the spool it reads).
    """
    entries_dir = _entries_dir(root)
    return [
        stem for stem in stems
        if (entries_dir / f"{stem}.meta.json").exists()
        or (entries_dir / f"{stem}.turns.jsonl").exists()
    ]


def spool_saturated(
    root: Path,
    bounds: Bounds = DEFAULT_BOUNDS,
    *,
    projected_bytes: int | None = None,
    replaces_session_id: str | None = None,
    adds_entry: bool | None = None,
    pending_orphan_bytes: int = 0,
    repair: bool = True,
) -> bool:
    """Is the spool at a ceiling with NOTHING EVICTABLE left to reclaim?

    ``prune_spool`` may only evict FILED entries and ORPHANS, so a spool whose
    live entries are all undelivered cannot shrink: it is SATURATED. That state
    is exactly where a cap silently destroys the product's own data (measured:
    80 ``spool_count_exceeded`` evictions of never-filed sessions on
    pi-cell-3, 2026-11-01), so it is a first-class, reported state rather than
    an eviction trigger. Both ceilings are checked, because either one can bind.

    ⛔ THE EVICTABLE SET IS ``prune_spool``'s, NOT "filed entries only".
    ``prune_spool`` reaps a quarantined ``.orphan`` under the byte ceiling, and
    this predicate folds orphan bytes into ``total`` — so asking "is anything
    FILED?" answered a DIFFERENT question than the one the total implies: a
    spool pushed over its byte ceiling by evictable orphan bytes reported
    SATURATED, refused the write, and therefore never reached the only call
    site that prunes (the write it just refused), so the refusal OUTLIVED its
    own condition and every later capture was refused for a reason prune was
    entitled to clear. Orphan bytes are therefore CREDITED against the byte
    test — prune may delete them, so they are room — while a COUNT overage is
    still only relievable by a filed entry, because prune's orphan pass is
    byte-gated and never touches the count. A quarantined orphan's
    delivered-ness is still unknowable (``_quarantine_log`` removed the meta,
    the only copy of ``filed_key``), which is why it is evicted LAST; it is not
    a reason to call the spool unshrinkable.

    PROJECTION. A write path does not ask about the spool as it is, it asks
    whether the write ITSELF can land: pass the entry's post-write size as
    ``projected_bytes`` (and ``replaces_session_id`` when the write EXTENDS an
    existing entry rather than adding one). Asking about the PRESENT state only —
    "is the spool already at a ceiling?" — leaves both ceilings unenforceable in
    the two directions a write can cross them: a NEW entry may be large enough to
    cross the byte ceiling on its own, and an EXISTING entry may grow past it with
    no eviction path at all (measured 3.07x the byte ceiling with an empty ledger
    — capture-loss residual 6). With a projection the comparison is
    ``>`` (the write must not land OVER a ceiling); without one it stays
    ``>=`` (a spool exactly AT a ceiling has no room for even a zero-byte entry).

    ``repair=False`` keeps the meta scan from MUTATING the spool (no ledger
    line, no quarantine, no unlink): the health line must describe the spool it
    reads, and ``list_spool_metas`` is the drain's repairing scanner
    (``count_pending_captures`` states the same rule). The WRITE path does not
    call this directly — it calls ``_admission_saturated``, which answers the two
    hard cases (provably saturated, definitely not saturated) without scanning and
    leaves the repair to the ``prune_spool`` scan that follows an admitted write
    and to the drain (`flush_spool`), both of which scan with ``repair=True``. A
    refused write therefore repairs nothing itself: nothing about a refusal is a
    change to the spool, and the next drain is the surface that heals it.

    One spool directory, two legs: the Pi leg's ``spoolSaturated`` is the twin
    and states the same rule.
    """
    metas, _, unreadable = _scan_spool(root, repair=repair)
    return _saturated_for_metas(
        root, metas, bounds,
        projected_bytes=projected_bytes,
        replaces_session_id=replaces_session_id,
        adds_entry=adds_entry,
        pending_orphan_bytes=pending_orphan_bytes,
        unreadable_bytes=_unreadable_entry_bytes(root, unreadable),
        # The COUNT population is filtered by what the scan left on disk; the BYTES
        # are not, because a stem whose meta is still present must still weigh.
        # Both readers of the third element share ONE definition (see
        # `_live_unreadable_stems`; #14347 review, cycle 11, finding 1).
        unreadable_count=len(_live_unreadable_stems(root, unreadable)))


def _saturated_for_metas(
    root: Path,
    metas: list[dict],
    bounds: Bounds = DEFAULT_BOUNDS,
    *,
    projected_bytes: int | None = None,
    replaces_session_id: str | None = None,
    adds_entry: bool | None = None,
    pending_orphan_bytes: int = 0,
    unreadable_bytes: int = 0,
    unreadable_count: int = 0,
) -> bool:
    """The ceiling arithmetic of :func:`spool_saturated`, over an ALREADY-READ scan.

    Split out so a caller that has just listed the spool does not list it a
    second time. The health line is that caller: it needs the PENDING COUNT (its
    own walk of `entries/`) and the SATURATION verdict (this walk), and paying
    both turned one `capture: …` line into **two** full scans of every meta at a
    population the cap raise took 1000 → 20 000 — measured 2221 ms per line at
    20 000 entries, of which ~802 ms was the count and ~1539 ms the second scan
    (review finding, #10479). One scan, both answers; the arithmetic lives HERE
    only, so the two callers cannot drift apart.
    """
    orphans = _orphan_paths(root)
    # Bytes prune may reclaim WITHOUT spending an undelivered entry: the orphan
    # class is byte-evictable only (see the docstring above). Every orphan that
    # EXISTS is reclaimable credit — the one this write is ABOUT to create is
    # `pending_orphan_bytes`, which is added to the total and NOT to the credit
    # below, and which the write's own prune keeps by exact path. That is the
    # agreement: this predicate never credits bytes the prune refuses (#14374).
    orphan_total_bytes = sum(_file_size(p) for p in orphans)
    reclaimable_orphan_bytes = orphan_total_bytes
    total = sum(_entry_bytes(root, m["session_id"]) for m in metas)
    # #12483: a RETAINED-UNREADABLE entry occupies bytes and can never be
    # evicted, so it is added to the total and NOT to the reclaimable credit
    # (`unreadable_bytes`). Without this the byte ceiling stopped enforcing the
    # moment an entry became unreadable — measured 5,228 bytes in `entries/`
    # against `max_total_bytes=1000` with the predicate answering False.
    total += unreadable_bytes
    # Every orphan counts toward the total; only the reclaimable subset is
    # credited (subtracted at every comparison below).
    total += orphan_total_bytes
    # …and the SAME argument holds for the COUNT ceiling (#12483 said "both
    # ceilings"; only the byte axis was fixed first). An unreadable entry is not
    # in `len(metas)`, so counting only parsed metas let writes be admitted past
    # `max_entries` without limit — measured: 6 unreadable metas with
    # `Bounds(max_entries=3)` answered not-saturated. They are permanent (no meta
    # to rank, never evicted) so they belong in the FLOOR as well as the total,
    # exactly like the byte term.
    total += pending_orphan_bytes
    parsed_count = len(metas) + unreadable_count
    # `adds_entry` is the COUNT answer and `replaces_session_id` is the BYTE
    # answer, and they are NOT the same question (#14347 review, cycle 2,
    # finding 4). The caller's answer is the POST-WRITE entry count:
    # `adds_entry=True` only when the session is not on disk at all — the write
    # path passes `not entry_on_disk` (#14347 review, cycle 5, finding 1), so an
    # unreadable, corrupt or meta-less-log REPLACEMENT adds nothing. It is NOT
    # `prior is None`: that operand was written when `parsed_count` was
    # `len(metas)` alone, and it now double-counts the unreadable class, which
    # `unreadable_count` above already carries. The default keeps every other
    # caller's behaviour.
    if adds_entry is None:
        adds_entry = replaces_session_id is None
    if projected_bytes is None and replaces_session_id is None:
        # STRICT: the question is whether ADDING an entry would cross the ceiling,
        # so a spool exactly AT the count ceiling is already saturated.
        over_count = parsed_count >= bounds.max_entries
        over_bytes = total - reclaimable_orphan_bytes >= bounds.max_total_bytes
        strict = True
        count = parsed_count
        if not over_count and not over_bytes:
            return False
    else:
        count = parsed_count + (1 if adds_entry else 0)
        if replaces_session_id is not None:
            # A GROWTH replaces this entry's bytes instead of adding a second
            # copy of them, and adds no count.
            total -= _entry_bytes(root, replaces_session_id)
        total += projected_bytes or 0
        over_count = count > bounds.max_entries
        over_bytes = total - reclaimable_orphan_bytes > bounds.max_total_bytes
        strict = False
        if not over_count and not over_bytes:
            return False
    # Over a ceiling that the ORPHAN credit could not absorb. Only a FILED entry
    # may make room now: its content is already on the wire, so dropping it costs
    # nothing a reader cannot re-fetch, while an UNDELIVERED entry is the only
    # copy of a conversation that never reached the graph and `_discard_entry`
    # UNLINKS it. The entry being written can never reclaim ITSELF: `prune_spool`
    # is told to keep it (`keep_session_id`), so counting it would admit a write
    # nothing can make room for.
    #
    # ⛔ BUT "A FILED ENTRY EXISTS" IS NOT "ROOM CAN BE MADE" (#12483). Two
    # classes are permanent by design: an UNDELIVERED entry (never evicted) and a
    # retained-UNREADABLE one (no meta to rank, and the state is reversible).
    # Once those two alone carry the spool over a ceiling, evicting the filed
    # class cannot bring it back under — so admitting the write spends FILED
    # entries for room that does not exist, one write at a time, while the spool
    # keeps reporting "not saturated". The FLOOR below is the spool's size AFTER
    # evicting everything it is allowed to evict; if the floor is still over, the
    # answer is REFUSED (the #10175 rule: refuse new work, never destroy the
    # queue to admit it).
    filed = [m for m in metas
             if _entry_is_filed(m) and m.get("session_id") != replaces_session_id]
    floor_bytes = total - sum(_entry_bytes(root, m["session_id"]) for m in filed) \
        - reclaimable_orphan_bytes
    # ⛔ THE STRICT ARM'S FLOOR MUST CARRY THE `+1` THE WRITER WILL ADD (#14347
    # review, cycle 6, finding 1). `strict` means "no projection was offered",
    # and every caller of that arm is asking the question about a NEW capture —
    # `capture_health_line` above all — so the post-write count is
    # `parsed_count + 1`, exactly as `_admission_saturated` computes it for a
    # fresh session. Without the `+1` the floor is one short of the writer's, and
    # the two disagree whenever `parsed_count - len(filed) == max_entries` with at
    # least one filed entry: measured, three readable undelivered + one FILED at
    # `max_entries=3` gave health `DRAINING (3 queued)` while the writer refused
    # every NEW capture with `spool_saturated`. The writer is right (after prune
    # evicts the filed entry the count is 4, still over a ceiling of 3, so room
    # cannot be made and #10175 requires the refusal) — the health line was the
    # false PASS, the #2100 class this whole predicate exists to prevent.
    # The byte axis is deliberately NOT given the same `+1`: a new capture's
    # bytes are unknown to a caller that offered no projection, and the `>=`
    # comparison against the ceiling is the conservative stand-in for them.
    floor_count = count + (1 if strict else 0) - len(filed)
    if over_bytes and (floor_bytes >= bounds.max_total_bytes if strict
                       else floor_bytes > bounds.max_total_bytes):
        return True
    if over_count and floor_count > bounds.max_entries:
        return True
    return not filed


def _admission_saturated(
    root: Path,
    bounds: Bounds = DEFAULT_BOUNDS,
    *,
    session_id: str,
    projected_bytes: int | None = None,
    replaces_session_id: str | None = None,
    adds_entry: bool | None = None,
    pending_orphan_bytes: int = 0,
) -> bool:
    """Is THIS write refused? The write path's entry point to ``spool_saturated``.

    Same answer, up to two scans cheaper — which matters because this runs
    synchronously on every ``turn_end`` (the Pi hook's write path, "synchronous
    by design") against a population this PR raises 1000 -> 20 000. Measured at
    20 000 entries before these two exits: **1.4 s per refused turn** on a
    saturated box, every turn, for the session's whole life.

    1. **The same refusal, again** — a refused session has no ``prior``, so it
       re-snapshots into the identical spool state every turn and the same
       verdict is re-derived from scratch each time. The refusal stamp already
       records that verdict's own inputs; when they are unchanged the verdict is
       returned without looking (`_refused_at_current_state`). This is asked
       FIRST: it is one name-only directory listing plus a small read, and on the
       box this PR is about — a saturated one — it is the answer every turn.
    2. **Nowhere near a ceiling** — one ``scandir`` of ``entries/`` with no file
       PARSED answers it (``_cheap_spool_scan``): the common case pays a directory
       listing and a stat per dirent instead of ``json.loads`` for every meta.

    Both exits can only answer the two HARD cases (provably still saturated,
    definitely not saturated). Everything else — a spool genuinely at a ceiling,
    a changed state, a shrunken projection, different ceilings — falls through
    to the real scan, so neither exit can invent or outlive a refusal.

    The Pi leg's ``admissionSaturated`` is the twin and answers identically.
    """
    if _refused_at_current_state(
            root, session_id, DISCARD_SPOOL_SATURATED, bounds,
            projected_bytes, replaces_session_id):
        return True
    cheap = _cheap_spool_scan(root)
    if cheap is not None:
        names, total = cheap
        added = 0 if (adds_entry is False or
                      (adds_entry is None and replaces_session_id is not None)) else 1
        if (names + added <= bounds.max_entries
                and total + (projected_bytes or 0)
                + pending_orphan_bytes <= bounds.max_total_bytes):
            return False
    # ⛔ THE PROBE MUST NOT REPAIR (#14347 review, cycle 2, finding 2). This used
    # to fall through to `spool_saturated`'s DEFAULT `repair=True`, so the write
    # path called the repairing scanner directly — and on a spool near a ceiling a
    # write that was then REFUSED had ALREADY had this session's meta unlinked and
    # its turn log renamed to `.orphan`, which the next `prune_spool` evicts. The
    # refusal text said "the turns the spool already holds are kept" about turns
    # the probe had just moved. `spool_saturated`'s own docstring states the rule
    # this call site broke: "A refused write therefore repairs nothing itself".
    # A read-only probe is also why the corrupt-meta class now comes back from
    # `_scan_spool` regardless of `repair` — with the repair off, an uncounted
    # class is an unenforced ceiling.
    #
    # ⚠️ STATED CONSEQUENCE: with `repair=False` a CORRUPT meta counts as
    # permanent (its `.orphan`-able log is not yet an orphan), so admission is
    # more conservative than the post-repair state. That refusal loses nothing —
    # the entry is intact, the conversation is still in the harness session log,
    # and the DRAIN (`flush_spool`) still repairs and prunes, which unblocks it.
    # Conservative-and-intact beats admitted-and-destroyed.
    return spool_saturated(
        root, bounds,
        projected_bytes=projected_bytes,
        replaces_session_id=replaces_session_id,
        adds_entry=adds_entry,
        pending_orphan_bytes=pending_orphan_bytes,
        repair=False)


def prune_spool(root: Path, keep_session_id: str | None, bounds: Bounds = DEFAULT_BOUNDS,
                keep_orphan: Path | None = None) -> list[dict]:
    """Enforce COUNT and BYTE ceilings, evicting the SAFEST loss first.

    Never evicts ``keep_session_id`` (the entry just written) or ``keep_orphan``
    (the orphan this write just linked, by exact path). One discard
    record per eviction, naming the ceiling and which CLASS of loss it was.

    #6388: the spool is a DELIVERY QUEUE, not an age-ordered cache, so the two
    classes are ranked BEFORE age. A **filed** entry's content is already on the
    wire (and the harness's own session log still holds it locally), while an
    **unfiled** entry is the only copy of a conversation the user never got into
    the graph. Ranking by age alone inverts that priority whenever a MIXED spool
    holds a backlog older than its successes, which is the shape any partial
    drain leaves behind: a drain that files the newer sessions while older ones
    stay deferred (saturated backoff; a keyless window whose entries are only
    retried once a key appears) appends the successes ABOVE the backlog, and the
    cap then reaps the very backlog it exists to deliver. Within a class the
    order is UNCHANGED (oldest first). WHEN EVERY CANDIDATE IS UNDELIVERED THE
    CAP REAPS NOTHING (capture-loss, 2026-11-01): an undelivered entry is the only
    copy of a conversation that never reached the graph, and evicting it UNLINKS
    it. The spool is SATURATED instead (`spool_saturated`), which refuses NEW
    work and records `spool_saturated` — bounded disk without destroying the
    backlog.

    A quarantined turn log (``_quarantine_log``) has no meta, so it is absent
    from the meta scan and from ``_entry_bytes``: its bytes are counted HERE and
    it is evicted (oldest first, by mtime) AFTER the filed-entry pass and before
    any UNFILED live entry. Without this, the byte ceiling stopped applying the
    moment a meta was quarantined and the spool could grow past it without bound
    — one full transcript per corrupt meta, each up to ``max_entry_bytes``
    (#8531 review). A quarantined log goes LAST of the evictable classes, not
    first: a FILED entry's content is already on the wire, so reclaiming it is a
    CERTAIN zero-cost choice, while an orphan's delivered-ness is unknowable
    (``_quarantine_log`` removes the corrupt meta, which was the only copy of
    ``filed_key``) — the certain option must be spent before the possible loss.
    The eviction is still a real loss, and its record names that class in the
    same ``loss`` vocabulary the live entries use (#6388).
    """
    discards: list[dict] = []
    metas, _, unreadable = _scan_spool(root)
    orphans = _orphan_paths(root)
    # The orphan THIS WRITE just linked (`keep_orphan`, by exact path) is kept:
    # the prune on the same call must not reap the bytes it just preserved
    # (#14374). Every OLDER orphan stays evictable — including another orphan
    # of the same session — so a session can clear its own old orphans on its
    # next write and the health line (which credits every existing orphan)
    # agrees with the writer (#14374 review P2).
    evictable_orphans = [p for p in orphans if keep_orphan is None or p != keep_orphan]
    ranked = sorted(
        (m for m in metas if m.get("session_id") != keep_session_id),
        key=lambda m: (0 if _entry_is_filed(m) else 1, *_age_key(m)),
    )
    # #14347 review, cycle 6, finding 2: this scan REPAIRS, so a CORRUPT meta is
    # already unlinked and its log already renamed to `.orphan` by the time we get
    # here — that stem is in the third element but is NO LONGER AN ENTRY. Counting
    # it made prune evict one filed entry per corrupt meta for a count overage that
    # ceased to exist inside the same call (measured: ceiling 2, two filed + one
    # corrupt → one filed evicted, post-count 1; the readable-undelivered control
    # landed at 2). Its bytes are already correct (`_unreadable_entry_bytes` reads
    # 0 for it) and its log is credited as an orphan; only the COUNT was stale.
    # A stem that still has its meta OR its live turn log is still an entry —
    # one definition, shared with `spool_saturated` (`_live_unreadable_stems`).
    count = len(metas) + len(_live_unreadable_stems(root, unreadable))
    total = sum(_entry_bytes(root, m["session_id"]) for m in metas)
    # #12483: the retained-unreadable class is on disk and can never be evicted
    # (see `_unreadable_entry_bytes`), so it counts here too — otherwise the
    # eviction loop spends the filed class trying to reach a ceiling it cannot.
    total += _unreadable_entry_bytes(root, unreadable)
    # ⛔ THE COUNT TERM MUST NAME THE SAME POPULATION AS THE PREDICATE THAT SET
    # THE CEILING (#14347 review, cycle 5, finding 2). `_saturated_for_metas`
    # counts `len(metas) + unreadable_count`; `count` here was `len(metas)`
    # alone, so with K retained-unreadable/stray entries the spool settled at
    # `max_entries + K` — every admitted write spent one filed entry and the
    # predicate's own ceiling was never reached. Measured: 3 filed + 1
    # chmod-000 entry at `max_entries=3` → `prune_spool` returned `[]`, the
    # predicate said not-saturated, and the write was admitted with
    # `spool_count_exceeded` while the post-write count was STILL 4. The
    # unreadable class is not evictable (the loop only ever spends filed
    # entries), so it belongs in the ceiling test and never in the decrement.
    total += sum(_file_size(path) for path in orphans)
    # ⛔ DO NOT SPEND THE FILED CLASS FOR ROOM THAT CAN NEVER BE MADE (#12483).
    # The PERMANENT classes — an undelivered entry (never evicted) and a
    # retained-unreadable one (no meta to rank) — cannot shrink, so if their
    # bytes ALONE carry the spool over `max_total_bytes`, evicting filed entries
    # and orphans cannot bring it back under and destroying them buys nothing.
    # The floor is constant while this loop runs (each eviction subtracts the
    # same bytes it removes from the evictable pool), so one check up front is
    # the whole test: below the floor, the loop reaches the ceiling; above it,
    # there is nothing to do and the spool reports SATURATED.
    #
    # ⛔ THE LOOP BELOW HONOURS THE SAME FLOOR (#14347 review, cycle 3, finding
    # 1). The COUNT axis is rightly not folded into the early return — a count
    # overage IS relievable by a filed entry even when the byte ceiling is not —
    # but the loop's own break must then stop on the COUNT alone once the byte
    # term is unreachable. Without that, a spool breaching BOTH ceilings evicted
    # EVERY filed entry to relieve one count slot (measured: 5 filed 100-byte
    # entries + one 2,000-byte undelivered entry at max_entries=3,
    # max_total_bytes=1000 lost all 5) and was still over the byte ceiling
    # afterwards — the same #10175 violation this floor exists to prevent.
    evictable_bytes = sum(_entry_bytes(root, m["session_id"]) for m in ranked
                          if _entry_is_filed(m))
    evictable_bytes += sum(_file_size(path) for path in evictable_orphans)
    bytes_reachable = (total > bounds.max_total_bytes
                       and total - evictable_bytes <= bounds.max_total_bytes)
    if count <= bounds.max_entries and not bytes_reachable:
        # Nothing to relieve, or nothing that could relieve it. The count axis is
        # NOT folded in here: a count overage IS relievable by a filed entry even
        # when the byte ceiling is not.
        return discards
    # The quarantined-log pass runs AFTER the filed-entry pass below, never
    # before it: a FILED entry is a CERTAIN zero-cost reclaim (its content is on
    # the wire), while an orphan's delivered-ness is unknowable — so the certain
    # option is spent FIRST. An orphan is, however, still preferable to an
    # UNFILED live entry: it is unreachable to every surface (a corrupt meta
    # moved it aside, so no drain can file it and no reader can list it), while
    # an unfiled entry still has a surface that can deliver it — and an unfiled
    # entry is never evicted at all (capture-loss). The record names the class in
    # the same `loss` vocabulary the live entries use (#6388).
    for meta in ranked:
        # #14347 review, cycle 3, finding 1: `bytes_reachable` False means no
        # eviction can bring the byte term under the ceiling (the permanent
        # classes alone are over it), so a loop still testing
        # `total <= max_total_bytes` never stops on that axis and spends the
        # whole filed class for a count overage that needed one eviction.
        if count <= bounds.max_entries and (total <= bounds.max_total_bytes
                                            or not bytes_reachable):
            break
        # ⛔ ONLY a FILED entry is evictable. Its content is already on the wire,
        # so dropping it costs nothing a reader cannot re-fetch; an UNDELIVERED
        # entry is the only copy of a conversation that never reached the graph,
        # and ``_discard_entry`` UNLINKS it. The cap therefore stops here and the
        # spool reports SATURATED instead (``spool_saturated``), which refuses
        # NEW work rather than destroying old work. Filed-first was already the
        # #6388 ranking; this makes it the whole candidate set.
        if not _entry_is_filed(meta):
            continue
        size = _entry_bytes(root, meta["session_id"])
        # #6388: name the CLASS of loss. The discard line is the only surface a
        # cap eviction has, and "spool has 1001 entries" alone read (fairly, from
        # that text) as "something was dropped", with no way to tell the safe
        # eviction from the irreversible one.
        # Only a FILED entry reaches this line (the loop above skips unfiled
        # candidates), so the class term is constant — keeping an unreachable
        # "UNDELIVERED" arm made the code read as if the forbidden eviction
        # still existed (capture-loss review).
        loss = "; evicted an already filed entry (its content is on the wire)"
        if total > bounds.max_total_bytes:
            reason = DISCARD_BYTES_EXCEEDED
            detail = (
                f"spool is {total} bytes > max_total_bytes={bounds.max_total_bytes}"
                f"{loss}"
            )
        else:
            reason = DISCARD_COUNT_EXCEEDED
            detail = (
                f"spool has {count} entries > max_entries={bounds.max_entries}{loss}"
            )
        discards.append(_discard_entry(root, meta, reason, detail))
        count -= 1
        total -= size
    for orphan in evictable_orphans:
        if total <= bounds.max_total_bytes or not bytes_reachable:
            break
        size = _file_size(orphan)
        discards.append(record_discard(root, {
            "session_id": f"orphan:{orphan.name}",
            "reason": DISCARD_BYTES_EXCEEDED,
            "detail": (
                f"spool is {total} bytes > max_total_bytes={bounds.max_total_bytes}"
                "; evicted a quarantined log (UNREACHABLE: its meta is gone,"
                " so whether it was ever filed is unknown)"
            ),
        }))
        with contextlib.suppress(OSError):
            orphan.unlink()
        total -= size
    return discards


# ── Per-box capture health (agent-infra#2100) ────────────────────────────────────────


def _entry_is_filed(meta: dict) -> bool:
    """Whether this entry's CURRENT content and lane are already on the wire.

    ONE predicate: the skip path and the health count must agree about what
    "queued" means, or the health line reports captures that the drain would
    already skip (or omits ones it will retry). Both sides go through the SAME
    normalisers the payload uses, so a stored falsy/foreign value can never
    disagree with the wire (see #7708 and #4714 amplification).
    """
    return bool(
        meta.get("filed_key")
        and not meta.get("pending_digest")
        and meta.get("filed_key") == meta.get("capture_key")
        and _normalise_lane(meta.get("filed_lane"))
        == _normalise_lane(meta.get("capture_lane"))
        and meta.get("filed_stamp") == _finite_instant(meta.get("client_captured_at"))
    )


def capture_status_path(root: Path) -> Path:
    """The durable per-box capture status record, in the spool ROOT.

    In the root (never in ``entries/``) so it is neither an entry nor counted
    against the byte ceiling — the same placement the Pi leg uses, because both
    legs share one directory and one file.
    """
    return root / CAPTURE_STATUS_FILE


def read_capture_status(root: Path) -> dict | None:
    """The last recorded per-box status, or ``None`` when there is no usable one.

    A TOTAL read: absent, unreadable, or malformed is "nothing recorded", never
    a crash — health checks must be able to answer "no record" rather than
    failing on a torn file. A record we cannot UNDERSTAND is not a marker
    either; :func:`capture_health_line` re-validates every field it trusts.

    ⛔ ``lstat`` FIRST, AND ONLY A REGULAR FILE IS READ. This read sits on the
    DRAIN path — ``_record_capture_status`` calls it at the tail of
    ``_flush_claimed``, i.e. while the one-drainer claim is HELD — so a FIFO (or
    a socket) at ``status.json`` used to block ``open(2)`` FOREVER *inside the
    claimed section*. ``claim.release()`` runs in ``flush_spool``'s ``finally``
    after ``_flush_claimed`` returns, so the spool stayed CLAIMED until the lease
    was judged stale, and ``capture_health_line`` blocked on the same path —
    ``tortoise session health`` hung instead of reporting the box. The
    ``contextlib.suppress(Exception)`` at the call site cannot help: a block is
    not an exception. It is the same object class ``drain_claim._read_raw``
    already gates on the CLAIM file (cycle-5 P1), applied to the status file this
    diff is what put on the drain path (#14480 review, P1 — measured: a FIFO here
    never returned).

    ⚠️ STATED RESIDUAL: the ``lstat`` → ``read_text`` sequence has a REPLACE WINDOW,
    and CERT C ``FIO32`` ("Prevent Blocking on Special Files") names it — the check
    and the open are two syscalls, so an object swapped for a FIFO between them still
    blocks. The race-free form is ``open(O_RDONLY|O_NONBLOCK)`` then ``fstat`` the
    FD, which is what ``xz``'s ``file_io.c`` does for exactly this reason. It is left
    unadopted HERE deliberately, not by omission: ``drain_claim._read_raw`` gates the
    CLAIM file the same way and the two legs of this feature must be one mechanism (a
    second, stronger gate on one path is a divergence a later reader would have to
    re-derive); the exposure is a local writer replacing the box's own ``status.json``
    with a FIFO, which is already a box-takeover primitive. Filed as a stated residual
    rather than silently widened — ``fifo(7)`` and CERT ``FIO32`` are the sources.
    """
    path = capture_status_path(root)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def write_capture_status(root: Path, record: dict) -> None:
    """Best-effort durable write: a health write must never break a flush."""
    with contextlib.suppress(OSError, TypeError, ValueError):
        _atomic_write(capture_status_path(root),
                      json.dumps(record, ensure_ascii=False, indent=2) + "\n")


def count_pending_captures(root: Path) -> int | None:
    """Pending captures on this box — what a drain would still try, or ``None``.

    "Pending" is what the drain would still attempt: an entry that is neither
    TERMINAL (kept forever, never retried — #7708) nor FILED (the server already
    accepted exactly this content; the entry is kept, not unlinked). Counting
    raw metas counts OCCUPANCY: on a normal box every filed session stays in
    ``entries/`` until the ceiling evicts it, so an occupancy count reads
    ``DRAINING (n)`` on a perfectly healthy box and can never self-clear a stale
    ``blocked`` marker.

    ``None`` means the spool could not be LISTED — ``EACCES``, ``ENOTDIR``,
    ``EMFILE``. An unreadable directory is NOT an empty one: folding the two
    together is how a box that could file nothing came to report
    ``capture: OK``, the false PASS agent-infra#2100 removes (and it is the same
    rule the drain's own ``DISCARD_SPOOL_UNREADABLE`` follows).

    Deliberately NOT :func:`list_spool_metas`: that one is the drain's scanner
    and REPAIRS as it reads (recording discards, quarantining what it cannot
    parse). A health line printed on every drain must not mutate the spool it
    describes.
    """
    try:
        names = os.listdir(_entries_dir(root))
    except FileNotFoundError:
        # A fresh install: nothing has been captured, which IS empty.
        return 0
    except OSError:
        return None
    pending = 0
    for name in names:
        if not name.endswith(".meta.json"):
            continue
        try:
            meta = json.loads((_entries_dir(root) / name).read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            # A meta we cannot read is UNKNOWABLE, not absent: count it
            # conservatively (it may be waiting) and leave the repair to the
            # drain's own scan.
            pending += 1
            continue
        if not isinstance(meta, dict):
            pending += 1
            continue
        sid = meta.get("session_id")
        if not isinstance(sid, str) or not sid \
                or name != f"{entry_key(sid)}.meta.json":
            # A meta whose file name disagrees with its `session_id` is the same
            # unknowable/corrupt class `_scan_spool` collects as pending (#14359).
            pending += 1
            continue
        if _terminal_marker(meta) is not None:
            continue
        if _entry_is_filed(meta):
            continue
        pending += 1
    return pending


def unrecorded_captures(root: Path) -> list[str] | None:
    """Session ids of captures whose extraction outcome the server never recorded.

    The DURABLE half of #12379's trace. A drain's counter lives in one run's
    console line, and the hook that produces most captures throws that stderr
    away (``claude-hooks/session-end.sh`` → ``2>/dev/null``), so the state is
    also stamped onto the spool entry — when a filing's body says so
    (:func:`_flush_one`), and, on the Pi leg, when a RETRYABLE refusal's
    confirm-on-refusal read does (``tortoise-capture.ts``
    ``refusalOutcomeVerdict``, #12603; that entry is still DEFERRED, so an
    unfiled entry can carry the marker too) — and listed here by the surface that
    survives the redirect, ``session health``.

    Ids, not a bare count: a number a user cannot resolve to a session is a
    fact they cannot act on, and the entry is the only thing left that names it.

    Read through the SAME read-only scanner the health line uses
    (``list_spool_metas(repair=False)``), so this cannot disagree with the
    ``queued``/``saturated`` reading about an unparseable meta, and a probe id is
    skipped exactly as the ledger writer skips it (``session view`` cannot resolve
    a synthetic probe). ``None`` means the spool could not be LISTED — an
    unreadable directory is not an empty one.

    Includes an entry that was stamped by an earlier pass and left unfiled since
    (a replayed snapshot, or a later filing that did not carry it): that
    session's outcome is just as unrecorded, and the next pass re-posts it. A
    pass whose own compare-and-swap MISSES stamps nothing — see
    :func:`_flush_one`, which states that rule where it is decided.
    """
    try:
        metas, discards = list_spool_metas(root, repair=False)
    except OSError:
        return None
    if any(d.get("reason") == DISCARD_SPOOL_UNREADABLE for d in discards):
        return None
    return _unrecorded_from_metas(metas)


def _unrecorded_from_metas(metas: list[dict]) -> list[str]:
    """The #12379 ids among already-parsed metas — one reading, no second walk."""
    found: list[str] = []
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        if meta.get(UNRECORDED_OUTCOME_KEY) != UNRECORDED_OUTCOME_VALUE:
            continue
        sid = str(meta.get("session_id") or "")
        if not sid or is_probe_session_id(sid):
            # A synthetic `session verify` probe is never filed by a drain and
            # `session view` cannot resolve it, so naming it would be a dead end
            # (`_record_backlog_deferral` skips it for the same reason).
            continue
        found.append(sid)
    return found


def _health_scan(root: Path) -> tuple[int, list[dict], int, int] | None:
    """ONE read-only pass over `entries/`: the pending count AND the metas.

    A health line needs two answers from the same directory — "how many captures
    would a drain still try?" (:func:`count_pending_captures`) and "is the spool
    at a ceiling with nothing evictable?" (:func:`spool_saturated`) — and asking
    each with its own walk meant parsing every meta TWICE, at the population the
    cap raise took 1000 → 20 000 (measured: 2221 ms per line at the ceiling, of
    which ~802 ms was the count and ~1539 ms the second scan). One scan, both
    answers.

    ``None`` means the spool could not be LISTED (the same contract as
    :func:`count_pending_captures`): an unreadable directory is not an empty one.

    A meta this leg cannot parse is still counted as PENDING — it may be waiting,
    and folding it into "nothing to do" is how a box that could file nothing came
    to report ``capture: OK``. It is EXCLUDED from the saturation metas because
    it is not in the parsed set; that is the same asymmetry the two separate
    walks had, preserved on purpose.

    ⛔ THE THIRD ELEMENT IS WHY THAT EXCLUSION IS NO LONGER A HOLE (#12483). A
    meta this leg cannot READ is retained and never evicted, so its BYTES still
    count against the byte ceiling — returned here so the health line reaches the
    same SATURATED verdict the write path reaches, without a second walk. A meta
    it can read but not USE (invalid JSON, no ``session_id``) is COUNTED as well
    (#14347 review F3): :func:`_scan_spool` collects those stems BEFORE its
    ``repair`` gate, so a read-only probe still sees the class it would otherwise
    drop — and this scan passes ``repair=False``, so it quarantines nothing; the
    repairing scan (the drain) is what moves such an entry, and its log then
    counts as an orphan. The test that pins it is
    ``test_the_ONE_health_scan_answers_both_questions_the_same_way``
    (``unreadable_count == 3``: read-refused + corrupt + no-``session_id``).

    It also carries a byte-bearing turn log whose META is ABSENT (#14347 review,
    cycle 3, finding 3): the writer stores the log first, so an ENOSPC leaves
    exactly that shape, and its bytes belong to no other class.

    ⛔ THE FOURTH ELEMENT IS THE COUNT HALF OF THE SAME ARGUMENT (#12483 said
    "both ceilings"). `len(metas)` cannot see either unreadable class, so a health
    line that counted only parsed metas described a spool of THREE entries as
    having none — and the write path, which now counts them, disagreed with it
    about one directory. The stems are returned rather than their count because
    the fourth element is also their identity, and one number derived from one
    list cannot drift.
    """
    metas, discards, unreadable = _scan_spool(root, repair=False)
    if any(d.get("reason") == DISCARD_SPOOL_UNREADABLE for d in discards):
        return None
    try:
        on_disk = sum(1 for name in os.listdir(_entries_dir(root))
                      if name.endswith(".meta.json"))
    except FileNotFoundError:
        on_disk = 0
    except OSError:
        return None
    pending = max(0, on_disk - len(metas)) + sum(
        1 for m in metas
        if _terminal_marker(m) is None and not _entry_is_filed(m))
    return (pending, metas, _unreadable_entry_bytes(root, unreadable),
            len(unreadable))


class CaptureHealth(NamedTuple):
    """The per-box answer: the state, the count, the refusal, and the LINE.

    ``unrecorded`` is the #12379 half, carried as DATA rather than re-derived by
    the caller: every meta in the spool has already been parsed to answer
    ``queued``/``saturated`` (:func:`_health_scan` exists because two walks over
    this directory cost 2221 ms per line at the 20 000-entry ceiling), so a
    second scan for the marker would re-introduce exactly the cost that one-scan
    consolidation removed. It never appears on ``line`` — that spelling is
    byte-identical to the Pi leg's and pinned by a cross-leg parity test.
    """

    state: str
    queued: int
    status: int | None
    line: str
    unrecorded: tuple[str, ...] = ()


def _refusal_label(reason: object) -> str:
    """The cause word in the ``BLOCKED`` line.

    ``quota`` is the plain-plan-allowance reading and the string operator docs
    and agent-infra#2100's acceptance name, so an unlabelled 402 stays exactly that. A
    DIFFERENT recorded category is named as itself: the server's 402 has two
    categories and reading the org's SPEND CAP as "out of plan allowance" sends
    the owner to buy a plan that cannot lift it (``tortoise/cohort_cost.py``).
    """
    # ⛔ `not reason` is SHARED WITH THE PI LEG ON PURPOSE (`refusalLabel`,
    # `tortoise/pi-hooks/tortoise-capture.ts`): the two legs grade the same
    # `status.json`, so a word that differs renders one box two ways, and the
    # sameness is pinned by RUNTIME cross-leg rows in
    # `tests/test_capture_spool.py::test_the_health_line_is_the_SAME_STRING_on_both_legs`.
    # ⚠️ It DOES grade a falsy non-string as "no reason": in Python every one of
    # `0`, `false`, `0.0`, `[]`, `{}` renders the plan-allowance story
    # `409 quota` — a "buy a plan" reading that cannot lift the refusal. The Pi leg
    # shares the `0` / `false` / `0.0` half (JS falsiness), but `[]` and `{}` are
    # TRUTHY in JS, so they fall through to `return reason` and render a blank /
    # `[object Object]` label — the two legs therefore ALREADY disagree on those
    # two inputs, and a Python-only relabel would split the scalars as well. Filed
    # as **#15815** (both legs + a runtime cross-leg row), not half-fixed here.
    if not reason or reason in (QUOTA_EXCEEDED_CODE, "402"):
        return "quota"
    if reason == CAPTURE_CAPACITY_CODE:
        # #14350: the BOX is at its capture ceiling — a different sentence from
        # every quota cause, and the right one: nothing about the org's allowance
        # is involved, and the operator's action is "wait / reduce concurrency",
        # not "buy a plan".
        return "capture capacity"
    if reason == CAPTURE_IN_FLIGHT_CODE:
        # #14700: TWO producers filed the same session at once and this one lost the
        # race. Named as itself — the action is "they serialise on the next pass"
        # (#14342), not "wait for a slot" (capacity) and not "buy a plan" (quota).
        return "capture in flight"
    if reason == CAPTURE_RECORDING_DISABLED_CODE:
        # #14700: an ORG POLICY, not a quota story — "buy a plan" cannot lift it,
        # the owner switches recording on. The Pi leg renders the same words
        # (`refusalLabel`), because both legs read the SAME `status.json`.
        return "recording disabled"
    if reason == CAPTURE_STATE_CONFLICT_CODE:
        # #14700: a 409 the server did not TYPE. ⛔ The class is all this leg knows:
        # on this route the untyped case is usually the org's "recording is
        # disabled" policy (no retry clears it), but a pre-#14704 server's in-flight
        # duplicate and an upstream proxy's 409 are untyped too — and prose-matching
        # the body is forbidden (#4614), so the label names the CLASS and the
        # operator reads `detail` for the cause. Same rule as
        # `conflict_refusal`'s docstring; the word must not send them to reverse a
        # policy that was never involved, nor to wait for a slot.
        return "capture state conflict"
    return str(reason)


def _store_sync_dir(root: Path) -> Path:
    """The store-sync backstop's bookkeeping, BESIDE the spool (#3515 piece 11).

    Derived from the spool root's PARENT rather than from ``HOME``, because the
    Pi leg derives it the same way (``join(dirname(spoolDir), "store-sync")``):
    a caller that hands in a temp spool — every test does — must not read the
    machine's real cursor store (#3721), and the two legs must derive the SAME
    directory from the same spool or the parity contract is unenforceable.
    """
    return root.parent / "store-sync"


def _count_store_sync_dead_letters(store: Path) -> int:
    """Rows in the backstop's dead-letter substrate. Absent/unreadable = 0.

    A missing bookkeeping file means "no drops", never an error: the health
    line must not fail because a substrate has not been created yet.
    """
    try:
        text = (store / "dead-letter.jsonl").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0
    return sum(1 for line in text.split("\n") if line.strip())


def _read_sweep_status(store: Path) -> tuple[bool, str | None] | None:
    """The last sweep's outcome as ``store_sync.write_sweep_status`` persisted it.

    ``None`` means "no sweep has reported yet", which is NOT a failure and must
    never be rendered as one. A file we cannot read or parse is also ``None``:
    an unreadable status is not evidence that the backstop failed.
    """
    try:
        parsed = json.loads((store / "sweep-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    reason = parsed.get("reason")
    return (parsed.get("ok") is True, reason if isinstance(reason, str) and reason else None)


def capture_health_line(
    root: Path,
    *,
    api_key: str | None = None,
    bounds: Bounds = DEFAULT_BOUNDS,
) -> CaptureHealth:
    """The ONE per-box health line (agent-infra#2100), byte-identical to the Pi leg's.

    An operator (or `tortoise doctor`, or whoever reads the lane log after it
    produced 259 B) must be able to tell a BLOCKED box from an idle one, and the
    two legs must not disagree about the box they share — a checker may run
    either, so the spelling is pinned by a cross-leg parity test that executes
    the real TypeScript against this same directory.

    ``OK`` / ``DRAINING`` / ``BLOCKED`` / ``SATURATED`` / ``INACTIVE`` /
    ``UNREADABLE`` are six DIFFERENT answers on purpose: "nothing to file",
    "waiting", "refused", "full and refusing new work", "capture is off", and
    "could not look" must never read alike.

    ``bounds`` are the ceilings the box actually runs with: ``SATURATED`` is a
    statement ABOUT them, so a caller (a test, a fleet surface) that knows the
    real pair passes it rather than inheriting the module default.

    The SPOOL state is the base; two STORE-SYNC terms are appended to it when
    the backstop that shares this directory has something to report — a
    dead-lettered drop (a permanent refusal crossed a per-file cursor, so those
    turns can never re-ship) and a sweep that RAN and FAILED (the crash/kill
    recovery is inert). Both are counts a receipt carries and the production
    caller throws away (``stdio: "ignore"``), so the one line a user sees is
    where they have to appear — on BOTH legs, since a checker may run either.
    Absence of either substrate adds nothing.

    ``api_key`` is a TRI-state: ``None`` (the caller cannot know — do not claim
    INACTIVE), ``""`` (this box has no credential, so nothing can ever file:
    the backlog is reported WITH that cause), or a non-empty placeholder.

    ``queued`` is recomputed from the spool on every call, and the recorded
    marker is trusted only while entries are still waiting — so a marker left
    behind by a quota that has since lifted, or by the Pi leg draining the same
    directory, cannot keep claiming a block. Nothing pending is always ``ok``,
    and the marker is CLEARED when that is observed: a one-way latch that
    reported ``BLOCKED`` forever on a box that was filing perfectly is how an
    operator learns to ignore the line.
    """
    return _with_store_sync_terms(
        _spool_health_line(root, api_key=api_key, bounds=bounds), root)


#: The operator-line term for the one claim arm that blocks PERMANENTLY. One
#: constant, because the two legs render the same sentence about the same spool
#: (`withClaimTerm`'s `UNREADABLE_CLAIM_TEXT` on the Pi leg) and the cross-leg
#: parity test compares the FULL line byte for byte.
_UNREADABLE_CLAIM_TEXT = "a regular file exists but could not be read"


def _with_claim_term(health: CaptureHealth, recorded: dict | None,
                     root: Path) -> CaptureHealth:
    """Append the claim-axis facts to WHICHEVER verdict was chosen.

    ⛔ IT IS A TERM ON EVERY LINE, NOT A SIXTH PRECEDENCE STATE (#14480 review,
    F1). The claim axis is a fact about the SPOOL ROOT — it stays true whatever the
    queue is doing — so a `SATURATED` box whose claim path is broken must read
    BOTH, exactly as a quota-blocked one must. Applying it only to the final
    `DRAINING`/`OK` verdict dropped it on the four early returns, and the case the
    durable fact was introduced for (a capacity 429 with a backlog: `state: blocked`
    AND a broken claim path) is one of those early returns — so the fact was
    invisible for the whole duration of the block, which for quota may be forever.
    The PIPELINE is still the only place it is decided: this function adds terms,
    it does not reorder `UNREADABLE > BLOCKED > SATURATED > INACTIVE > DRAINING`.

    ⛔ TWO TERMS, TWO DIFFERENT KINDS OF FACT, and they must not be merged:

    * ``NO drain exclusion`` — DURABLE and about a PAST pass: a pass ran without the
      one-drainer claim, and the reason reaches no one unless it is recorded
      (the firing hook discards stderr).
    * ``drain claim UNREADABLE`` — LIVE and about the PRESENT state: a regular claim
      file exists that this process cannot read, so every pass honours a holder it
      cannot name, attempts nothing, and the spool stops moving until a human
      looks. That residual had no surface AT ALL — the box read
      ``capture: DRAINING (n queued)``, which describes a working drain (#14480
      review, P2). It is probed, never recorded: see
      :func:`drain_claim.claim_path_unreadable` for why durability would be the
      WRONG answer here (it can go stale, and the probe cannot).

    Order is fixed so the rendered line is byte-identical on both legs.
    """
    # Imported HERE, like every other `drain_claim` use in this module (`flush_spool`
    # imports it inside the function for the same reason): the health surface is not
    # on the capture path, so a module-level import would make every capture pay for
    # it. The module is already in `sys.modules` by the time a health line runs.
    from tortoise import drain_claim

    terms: list[str] = []
    if recorded is not None and recorded.get("claim_unavailable"):
        reason = recorded.get("claim_unavailable_reason")
        # ⛔ A NON-STRING REASON RENDERS NO REASON ON *BOTH* LEGS. The shared
        # `status.json` can be hand-edited or written by a foreign producer, and the
        # Pi leg's truthiness test against this leg's `isinstance(…, str)` rendered
        # `…, NO drain exclusion (5)` / `([object Object])` there and
        # `…, NO drain exclusion` here — two different sentences about ONE spool
        # (#14480 review, P3).
        suffix = f" ({reason})" if isinstance(reason, str) and reason else ""
        terms.append(f"NO drain exclusion{suffix}")
    if drain_claim.claim_path_unreadable(root):
        terms.append(f"drain claim UNREADABLE ({_UNREADABLE_CLAIM_TEXT})")
    if not terms:
        return health
    return health._replace(line=f"{health.line}, {', '.join(terms)}")


def _spool_health_line(
    root: Path,
    *,
    api_key: str | None = None,
    bounds: Bounds = DEFAULT_BOUNDS,
) -> CaptureHealth:
    """The SPOOL half of the health line — every state, no store-sync terms.

    ``SATURATED`` is the sixth state and it exists because the other five could
    not say it: a box at a ceiling with nothing evictable REFUSES every new
    capture, while ``DRAINING`` describes a working backlog and — when the
    ceiling is filled by TERMINAL entries, which are never retried and never
    counted — ``OK (0 queued)`` describes a healthy box byte-for-byte. That is
    the silent-failure class this spool's rules exist to remove, and the standard
    is explicit that a refusal must reach the producer ("the publisher will be
    informed of the reject via a ``basic.nack``") and that queue depth is an
    observable, not an inference.

    Precedence: ``UNREADABLE`` > ``BLOCKED`` (a recorded refusal with a STATUS
    names a cause the operator can act on) > ``SATURATED`` > ``INACTIVE`` >
    ``DRAINING`` > ``OK``. ``SATURATED`` outranks ``INACTIVE`` deliberately: a
    keyless box is precisely the one that saturates, and the keyless fact is
    kept in the SATURATED line rather than replacing it.

    ⛔ ONE TERM IS ADDED AND IT OUTRANKS THE PRECEDENCE, because it is not a
    verdict: the durable claim fact (``claim_unavailable`` in ``status.json``)
    is appended to WHATEVER verdict was chosen — see :func:`_with_claim_term`.
    """
    # ⛔ THE RECORD IS READ BEFORE THE SCAN, so the durable claim fact can reach
    # the `UNREADABLE` return too: `status.json` sits in the spool ROOT, not in
    # `entries/`, so a spool whose entries cannot be listed still has a readable
    # record — and dropping the fact on the one verdict that says "I cannot even
    # look" is precisely the wrong way round (#14480 review, F1).
    recorded = read_capture_status(root)
    previous = recorded
    # ONE scan for both answers (see `_health_scan`): the pending count and the
    # metas the SATURATED verdict is computed from.
    scan = _health_scan(root)
    if scan is None:
        return _with_claim_term(
            CaptureHealth(
                "unreadable", 0, None,
                f"capture: UNREADABLE (cannot list {_entries_dir(root)})"),
            recorded, root)
    queued, scan_metas, unreadable_bytes, unreadable_count = scan
    # #12379: the unrecorded-outcome ids are taken from THIS scan's metas (see
    # `CaptureHealth.unrecorded`) — the caller prints them, the pinned line never
    # carries them, and no second walk over `entries/` is needed.
    unrecorded = tuple(_unrecorded_from_metas(scan_metas))
    if (queued == 0 and recorded is not None and recorded.get("state") != "ok"
            and not _is_standing_refusal(recorded.get("reason"))):
        # Self-healing: the block is over (or the other leg filed everything).
        # Never keep a stale verdict on disk that no evidence supports.
        #
        # ⛔ EXCEPT a STANDING refusal (`_STANDING_REFUSAL_REASONS`, #14700): the
        # policy `409` made its entry TERMINAL, so an empty queue is the
        # CONSEQUENCE of the refusal — not evidence it lifted. Clearing it here is
        # how a never-retried capture came to read `capture: OK` (measured in
        # review: the record went `blocked`/409 and the very next health read
        # overwrote it with `ok`).
        recorded = {"version": 1, "state": "ok", "queued": 0,
                    "updated_at": _now_iso()}
        # ⛔ EXCEPT the claim axis: it is a fact about the SPOOL ROOT, not about the
        # queue, so an empty spool does not make it untrue — and erasing it here
        # would make the next capture on a broken box report a healthy drain.
        keep = {k: v for k, v in (previous or {}).items()
                if k in ("claim_unavailable", "claim_unavailable_reason")}
        if keep:
            recorded.update(keep)
        write_capture_status(root, recorded)
    # The verdict over the metas this call ALREADY read — no second scan, and the
    # same arithmetic (`_saturated_for_metas`) the write path runs. READ-ONLY by
    # construction: a health line must not quarantine, record or unlink the spool
    # it is describing.
    saturated = _saturated_for_metas(root, scan_metas, bounds,
                                     unreadable_bytes=unreadable_bytes,
                                     unreadable_count=unreadable_count)
    status = recorded.get("status") if recorded is not None else None
    blocked_status = (
        status
        if (recorded is not None and recorded.get("state") == "blocked"
            and isinstance(status, int) and not isinstance(status, bool)
            and status > 0)
        else None
    )
    # ⛔ THE ORDER OF THESE BRANCHES IS THE DOCSTRING'S PRECEDENCE:
    # `UNREADABLE` > `BLOCKED` > `SATURATED` > `INACTIVE` > `DRAINING` > `OK`.
    # A recorded refusal outranks INACTIVE because it names a CAUSE the operator
    # can act on; the INACTIVE branch used to run first, so a keyless box with a
    # recorded 402 printed INACTIVE and never BLOCKED — the docstring above
    # stated an order the code did not implement (capture-loss review, #10479).
    # ⛔ THE `_is_standing_refusal` CALL HERE IS DEFENCE IN DEPTH, NOT A HAZARD
    # FIXED (#14700 review). With a NON-STRING `reason` this arm is unreachable:
    # at `queued == 0` the self-heal above has already rewritten the record (and a
    # rewritten record carries no `status`, so `blocked_status` is `None`), and at
    # `queued > 0` the first operand short-circuits. Measured: reverting THIS site
    # to a bare membership leaves the row green, while reverting the self-heal site
    # reds it — the subject's "both call sites" was a claim, not an observation.
    # Kept total anyway so a future reordering of the two arms cannot reintroduce
    # the `TypeError` in the health line.
    if blocked_status is not None and (queued > 0
                                       or _is_standing_refusal(recorded.get("reason"))):
        # #14700: `queued > 0` is the ordinary condition (there is a backlog the
        # refusal is holding). A STANDING refusal renders at ZERO queued too,
        # because that zero is what the refusal produced — the entry is TERMINAL and
        # KEPT, so the line has to say `BLOCKED (0 queued, 409 recording disabled)`
        # instead of `OK`.
        return _with_claim_term(CaptureHealth(
            "blocked", queued, blocked_status,
            f"capture: BLOCKED ({queued} queued, {blocked_status} "
            f"{_refusal_label(recorded.get('reason'))})",
            unrecorded), recorded, root)
    if saturated:
        # `queued` is the PENDING count, so a ceiling filled by terminal entries
        # reads `SATURATED (0 queued, …)` — true on both counts: nothing will be
        # retried, and nothing new will be admitted. `session drain` names the
        # terminal count and `--retry-terminal` re-arms them. The keyless fact
        # is KEPT in the line rather than replacing it: a keyless box is exactly
        # the one that saturates.
        if api_key == "":
            return _with_claim_term(CaptureHealth(
                "saturated", queued, None,
                "capture: SATURATED (no TORTOISE_API_KEY, "
                f"{queued} queued, refusing new captures)",
                unrecorded), recorded, root)
        return _with_claim_term(CaptureHealth(
            "saturated", queued, None,
            f"capture: SATURATED ({queued} queued, refusing new captures)",
            unrecorded), recorded, root)
    if api_key == "":
        # The count is NOT dropped here: a keyless box is exactly the box whose
        # spool grows forever (nothing can file it), so the backlog stays on the
        # line that explains why.
        return _with_claim_term(CaptureHealth(
            "inactive", queued, None,
            f"capture: INACTIVE (no TORTOISE_API_KEY, {queued} queued)",
            unrecorded), recorded, root)
    verdict = (
        CaptureHealth("draining", queued, None, f"capture: DRAINING ({queued} queued)", unrecorded)
        if queued > 0
        else CaptureHealth("ok", 0, None, "capture: OK (0 queued)", unrecorded))
    # ⛔ AND THE LINE CARRIES IT, on both legs (`spoolHealthLine` in the Pi leg):
    # the record is where a pass that filed nothing can still be heard, so the line
    # every operator reads is where it must land. Wording pinned by the cross-leg
    # parity test — a divergence here is invisible to everyone except a human who
    # ran the other leg. It goes through `_with_claim_term` like every earlier
    # verdict: the term is an ADDED FACT, not a precedence state.
    return _with_claim_term(verdict, recorded, root)


def _with_store_sync_terms(base: CaptureHealth, root: Path) -> CaptureHealth:
    """Append the store-sync terms to a spool verdict — the Pi leg's exact shape.

    Order and wording are pinned by the cross-leg parity test: the dead-letter
    count first, then the failed sweep, joined by ``, ``. The STATE and the
    queued count are the SPOOL's and never move because the backstop has news.
    """
    store = _store_sync_dir(root)
    parts: list[str] = []
    dead_lettered = _count_store_sync_dead_letters(store)
    if dead_lettered > 0:
        parts.append(f"{dead_lettered} store-sync dead-lettered")
    sweep = _read_sweep_status(store)
    if sweep is not None and not sweep[0]:
        reason = f" ({sweep[1]})" if sweep[1] else ""
        parts.append(f"store-sync FAILED{reason}")
    if not parts:
        return base
    return base._replace(line=f"{base.line}, {', '.join(parts)}")


#: #14700: the refusal reasons that describe a STANDING state rather than a moment,
#: so `queued == 0` must not erase them.
#:
#: ⛔ The policy `409` terminalises the entry it refused — so the SAME act that
#: records this cause is what takes the entry out of `count_pending`
#: (`_terminal_marker` is skipped there). A health line that treats `queued == 0` as
#: "the block is over" therefore DELETES the only durable trace of a capture that
#: will never be retried, and renders `capture: OK (0 queued)` — byte-identical to a
#: healthy box, which is the false PASS the whole arm exists to remove.
#: ⛔ NOT every reason belongs here: a capacity/quota record IS a moment (a free slot
#: or a plan change clears it) and self-healing it on an empty queue is correct. The
#: Pi leg keeps the same set (`STANDING_REFUSAL_REASONS`) — one shared `status.json`.
_STANDING_REFUSAL_REASONS = frozenset({CAPTURE_RECORDING_DISABLED_CODE})


def _is_standing_refusal(reason: object) -> bool:
    """Is this recorded `reason` a standing state? TOTAL over any JSON value.

    ⛔ `status.json` is SHARED and unvalidated, so `reason` can be anything a
    hand-edit or a future writer puts there. A bare set membership on it raises
    `TypeError: unhashable type: 'dict'` — measured, and out of
    :func:`capture_health_line` it printed nothing and degraded `doctor` to "check
    unavailable" on one record, so the surface #14700 makes truthful went blind.
    Under the `contextlib.suppress(Exception)` at the durable-write site the same
    raise is worse than loud: it made the write a NO-OP that nothing reports.

    The Pi twin cannot raise on the same file
    (`STANDING_REFUSAL_REASONS.has(recorded.reason ?? "")` — `Set.has` is total and
    answers false for a non-string), so this leg was the ONLY one that could fail,
    and the two legs must read ONE shared file the same way.
    """
    return isinstance(reason, str) and reason in _STANDING_REFUSAL_REASONS


#: How much of a refusal body reaches the SHARED ``status.json``.
#:
#: ⛔ THE TRANSPORT HAS ALREADY BOUNDED IT (#14700 review, P2-5).
#: ``__main__._bounded_error_body`` keeps a machine-readable body up to 8192 chars
#: precisely so its ``code`` survives; a SECOND, SMALLER slice here re-cut exactly
#: what that bound exists to keep whole — the durable record then carried a mid-JSON
#: fragment while the queue's own copy was intact, and the one reader that parses it
#: (``_parsed_refusal_code``) had to recover from a cut this layer made. So the
#: record's ceiling is the transport's WIDEST arm: it bounds a caller that bypasses
#: the transport, and it cannot shorten a body the transport deliberately kept.
_STATUS_DETAIL_CHARS = 8192


def _conflict_status_record(conflict: dict) -> dict:
    """The `status.json` record for a recordable conflict refusal.

    One builder for BOTH the recording-disabled arm (a STANDING refusal, which
    outranks the momentary quota/capacity refusals met in the same pass) and the
    ordinary recordable-conflict arm below, so the two cannot drift (#16006).
    """
    status = conflict.get("status")
    record = {
        "version": 1,
        "state": "blocked",
        "reason": conflict.get("code")
        or (str(status) if status is not None else None),
        "updated_at": _now_iso(),
    }
    if status is not None:
        record["status"] = status
    detail = conflict.get("detail")
    if isinstance(detail, str) and detail:
        record["detail"] = detail[:_STATUS_DETAIL_CHARS]
    return record


def _record_capture_status(root: Path, summary: FlushSummary, *,
                           held_claim: bool = False) -> None:
    """Persist what this flush OBSERVED (agent-infra#2100).

    The record is the refusal that defines the box's END state, never a permanent
    verdict — for quota and capacity that is the LAST one seen, and for a ``409``
    it is the first RECORDABLE one (``summary.conflict`` is last-wins, and a
    record that depended on queue order would name the wrong cause: see
    ``_is_recordable_conflict``). Only three things are written:

    * a QUOTA refusal turns the box ``blocked`` (durable, so the NEXT process —
      every lane is one — does not have to re-POST to learn why),
    * so does a refusal about the BOX ITSELF — the CAPACITY 429 (#14350) — and a
      STATE-CONFLICT 409 whose class no client-side wait is known to clear
      (``_is_recordable_conflict``), carrying the server's own ``status``,
      ``code`` and ``detail``, and
    * any pass that ATTEMPTED a POST and was refused for none of those
      SUPERSEDES it: without that, a box that was quota-blocked yesterday and is
      now ``ECONNREFUSED``/500ing keeps telling its operator to buy points — the
      same misdiagnosis as agent-infra#2100 in mirror image.

    ⛔ TWO ORTHOGONAL AXES, and this docstring is their ONE home — the CAPACITY
    constant and the ``_flush_one`` arms REFERENCE this rule rather than restate
    it, because three restatements had already drifted into two different
    placements for quota (a review finding):

    The two axes are DEFINED here, and every row below is labelled with these two
    words and no others:

    * ``attempts`` — WHO advances the entry's own ``attempts`` and arms its
      ``next_attempt_at_ms``, the clock that gates the next POST. ``deferral`` is
      the ordinary retry write at the bottom of ``_flush_one``; ``quarantine`` is
      ``_quarantine_entry`` — the same write, on a TERMINAL and KEPT entry;
      ``none`` is no write to the entry's meta at all. It is the ENTRY's clock,
      not the ``summary.deferred`` tally — see the ``429`` row.
    * ``recorded`` — whether the class writes the box's durable ``status.json``
      cause (``_record_capture_status``), i.e. what the operator is told.

    The rows, one per class (a grid table here was rejected by docutils because a
    first-column cell wrapped):

    * ``402 quota`` — attempts: deferral; recorded: YES (the org's state).
    * ``429 capacity`` — attempts: none (box-level, #14350: this entry's meta is
      not written at all — the PASS counter ``summary.deferred`` does move, but
      that is a tally of the pass, not a window on the entry); recorded: YES.
    * ``409`` in-flight, or a body advertising a wait — attempts: deferral;
      recorded: NO (it clears itself, so it is the entry's own retry clock's
      business).
    * ``409`` untyped with no wait — attempts: deferral; recorded: YES (a policy no
      retry clears).
    * ``409`` typed ``capture_recording_disabled`` — the POLICY arm — attempts:
      quarantine; recorded: YES, and TERMINAL: ``_flush_one`` QUARANTINES it
      (``_quarantine_entry``: a ledger record FIRST, then ``terminal_failure`` on
      the entry, kept and re-armable by ``--retry-terminal``). No PASS deferral is
      counted — the arm returns before ``summary.deferred`` and before the ordinary
      retry write, so the only charge is the one ``_quarantine_entry`` makes —
      because no wait clears it. The pre-#14700 cost was the ORDINARY deferral:
      one charge per ATTEMPT, each arming a doubling window (30 s, 60 s, …,
      saturating at ``RETRY_MAX_SECONDS``) that gates the next POST — so it was
      re-charged on any later pass that found it past that window, and the series
      never ENDED, because nothing terminalised the entry. QUARANTINING collapses
      that to the single window above. This row is the one #14700 added, so it is
      named here rather than left to be inferred from the two ``409`` rows above.
    * ``5xx`` / transport / ``408`` / ``3xx`` — attempts: deferral; recorded: NO.
    * a PERMANENT refusal (``422``/``400``/…) — attempts: quarantine; recorded: NO:
      ``_flush_one`` QUARANTINES it before any of the arms above
      (``_quarantine_entry``, terminal, kept — #7708), so it contributes no cause
      of the box's own — which is why the class is named here rather than omitted.

    ⚠️ ``attempts: quarantine`` IS STILL A WINDOW SPENT, and it is the class a reader
    goes wrong on: nothing re-POSTs the entry on its own — no pass deferral is
    counted and the entry is terminal — while ``_quarantine_entry`` still advances
    ``attempts`` and ``next_attempt_at_ms`` ON PURPOSE, so a content change that
    rebuilds the meta starts from a fresh, backoff-gated attempt instead of
    re-POSTing a still-refused payload at turn cadence.

    ⚠️ WHO KEEPS THAT WINDOW DEPENDS ON THE ROW — the two must not be merged. For
    the POLICY row (``409`` typed ``capture_recording_disabled``) it is kept by the
    AUTOMATIC re-arm (``rearm_policy_parked_entries`` →
    ``clear_terminal_failure(reset_backoff=False)``). A PERMANENT refusal
    (``422``/``400``/…) has NO automatic re-arm at all: ``_quarantine_entry``
    stamps no ``code`` for it, and ``rearm_policy_parked_entries`` narrows to
    ``code == CAPTURE_RECORDING_DISABLED_CODE`` and skips every other terminal
    marker (a 2xx for a DIFFERENT entry proves nothing about a content-shaped
    refusal). So nothing keeps its window, and ``--retry-terminal`` — its only
    re-arm — ZEROES it (``reset_terminal_entries`` takes the default
    ``reset_backoff=True``, so the same drain retries now).

    So "attempts: deferral" does NOT imply "not recorded", and "recorded" does
    not imply "box-level": the two questions are answered separately, by
    ``_flush_one`` and by ``_is_recordable_conflict`` respectively.

    A pass that attempted nothing earns no REFUSAL state of its own: it may still
    COPY A STANDING REFUSAL FORWARD (the carry — when the parked evidence is still
    there, or when the scan could not read it and therefore proves nothing), it may
    CLEAR one whose parked entries are positively gone, and it may RECORD A CLAIM
    EXCLUSION it hit (``claim_unavailable`` — a different fact, decorated onto
    whatever state it earned or carried). What it cannot do is name a fresh
    ``reason``: every refusal arm needs an attempt. An entry inside its backoff
    window was not retried, so the earlier refusal is still the last thing known
    about it.
    ``draining``/``inactive``/``unreadable`` are DERIVED from the
    spool and the credential on each line, never stored.
    """
    quota = summary.quota
    # ⛔ `capacity_stopped`, NOT `capacity is not None`: the dict remembers that a
    # refusal HAPPENED during the pass, and a pass that yielded once and then filed
    # everything was recorded as `blocked`/429 anyway — a cause the box no longer
    # had (found in review). The record states the box's state at the END of the
    # pass; the console line below tells the same story from the same flag.
    capacity = summary.capacity if summary.capacity_stopped else None
    # ⛔ BUILT, THEN WRITTEN ONCE AT THE TAIL. Every arm below used to write the file
    # immediately, which made "the durable claim fact survives" depend on which arm
    # had run — and one arm wrote a record with no claim field at all, deleting the
    # fact (#14480 review, F1). A single write point is what lets the claim policy
    # below be ONE rule instead of a property of four call sites.
    record: dict | None = None
    # ⛔ ONE read, and A STANDING REFUSAL IS DECIDED BEFORE THE CHAIN (#15773
    # review of this fix). The P1 fix was applied INSIDE the `attempted` arm, and
    # that left the same false PASS reachable through the three arms ABOVE it: the
    # standing fact and a momentary one share the single-valued `reason` slot, so a
    # pass whose only attempt was a 402 (or a 429, or a recordable untyped 409) —
    # nothing filed — REPLACED `capture_recording_disabled` with its own cause, and
    # the next pass that attempted anything and filed nothing then saw a
    # non-standing `reason` and wrote `ok` while the capture the policy parked was
    # still terminal and never retried. Three passes, no human, `capture: OK`. So
    # the standing record is CARRIED VERBATIM until a pass PROVES it lifted.
    # ⛔ AND THE PROOF IS A FILING (`filed > 0`) — the server accepting a capture —
    # which is the same evidence `rearm_policy_parked_entries` re-arms on, so the
    # record and the queue cannot disagree. A quota/capacity refusal met in the same
    # window is not lost: it is this PASS's observation, which is what the drain's
    # own line (`deferred N (code=…)`) and `FlushSummary.quota`/`capacity` are for;
    # the record is the box's END state and it is blocked either way.
    # ⛔ AND THE CARRY IS GATED ON THE PARKED SET STILL BEING ON DISK — via the
    # RECORD-TIME scan (`policy_parked_ids(root)`, below), never this pass-start
    # `summary.policy_parked` (that is the RE-ARM's view; see its field doc).
    # Unconditional, a standing record could never be released by anything but a
    # filing, so a human `--retry-terminal` followed by a genuine 402 left the box
    # reading `409 recording disabled` indefinitely and printed the wrong remedy.
    # With the evidence gone, this pass's own cause may speak.
    prior = read_capture_status(root)
    prior_reason = (prior or {}).get("reason")
    # ONE name for the predicate, because the TAIL below needs it too (a pass that
    # earns no record at all) and re-deriving it there is how a stale verdict
    # survives — the tail clear read an undefined name inside
    # `contextlib.suppress(Exception)` on the first draft of this fix, i.e. it
    # silently did nothing.
    # ⛔ AND IT GOES THROUGH `_is_standing_refusal`, never the bare set (#14700
    # review, P1-3): `prior` is the SHARED, unvalidated `status.json`, so `reason`
    # may be any JSON value and a bare membership raises `TypeError: unhashable
    # type: 'dict'` — and this writer's only caller wraps it in
    # `contextlib.suppress(Exception)`, so the raise SKIPPED the durable record
    # write silently. This is the third membership site; all three must read the
    # shared file the same way.
    prior_is_standing = (prior is not None
                         and _is_standing_refusal(prior_reason))
    # ⛔ AND THE EVIDENCE IS ASKED FOR AT RECORD TIME, not taken from the pass
    # summary (review finding, P1). `summary.policy_parked` is the PASS-START view
    # the RE-ARM needs (a pass must not re-arm the entries it just parked); the
    # record is written at pass END. Sharing the snapshot made the gate compare two
    # different moments, so with the record standing and nothing parked at pass
    # start — exactly what a human `--retry-terminal` leaves — a peer that parked
    # an entry DURING our pass (a targeted pass takes no claim, so this needs no
    # contention) left our pass publishing 0, the carry was skipped, and the record
    # was overwritten with `ok`. The parked entry is terminal and re-observable by
    # nothing: the capture is stranded behind `capture: OK`, permanently.
    # `parked_now is None` is UNKNOWN (a scan that could not run), and unknown must
    # hold the carry — see `policy_parked_ids`. Only a POSITIVE zero releases it,
    # which is also what the tail clear below requires.
    parked_now = policy_parked_ids(root) if prior_is_standing else []
    # ⛔ A STANDING REFUSAL OBSERVED IN THIS PASS OUTRANKS A MOMENTARY ONE
    # (#16006, the reply-ordering fix). `capture_recording_disabled` parks
    # entries TERMINALLY (quarantine, re-armable only by `--retry-terminal`),
    # while a quota/capacity refusal is TRANSIENT (retried on its own backoff
    # clock). A pass that sees BOTH must name the standing cause: recording the
    # later quota instead hides the "recording is off" state the operator can
    # actually reverse, and the parked entries stay parked behind a wrong
    # `402 quota` diagnosis. The standing CARRY above handles a refusal seen in a
    # PREVIOUS pass; this handles one seen NOW.
    recording_disabled_now = (
        summary.conflict_record is not None
        and summary.conflict_record.get("code") == CAPTURE_RECORDING_DISABLED_CODE
    )
    if (prior_is_standing and not _recording_accepted(summary)
            and (parked_now is None or parked_now)):
        record = dict(prior)
        record["updated_at"] = _now_iso()
    elif recording_disabled_now:
        record = _conflict_status_record(summary.conflict_record)
    elif quota is not None:
        status = quota.get("status")
        record = {
            "version": 1,
            "state": "blocked",
            "reason": quota.get("code") or (str(status) if status is not None else None),
            "updated_at": _now_iso(),
        }
        if status is not None:
            record["status"] = status
        detail = quota.get("detail")
        if isinstance(detail, str) and detail:
            record["detail"] = detail[:_STATUS_DETAIL_CHARS]
    elif capacity is not None:
        # #14350: the box is at its capture ceiling. Recorded as BLOCKED with the
        # server's own 429 so `capture: BLOCKED (n queued, 429 capture capacity
        # saturated)` names the cause — the same durable half the quota arm gets,
        # for the same reason: the hook that fired this drain throws its stderr
        # away, so a console line alone leaves the next process to re-POST to find
        # out why nothing moved. Self-healing on both ends: a later pass with a
        # free slot writes `ok`, and `capture_health` clears it when the queue
        # empties.
        status = capacity.get("status")
        record = {
            "version": 1,
            "state": "blocked",
            "reason": capacity.get("code") or (str(status) if status is not None else None),
            "updated_at": _now_iso(),
        }
        if status is not None:
            record["status"] = status
        detail = capacity.get("detail")
        if isinstance(detail, str) and detail:
            record["detail"] = detail[:_STATUS_DETAIL_CHARS]
    elif summary.conflict_record is not None:
        # #14700: a STATE CONFLICT whose class no client-side wait clears is named
        # with the server's `status` and its `code`, exactly like the two arms
        # above — before this, a 409 wrote NOTHING here (it fell through to the
        # `ok` arm below), so the only durable trace of a session the server kept
        # refusing as conflicting was `deferred: 1` in a console line the firing
        # hook throws away.
        #
        # ⛔ WHICH conflicts belong here is decided ONCE, in
        # `_is_recordable_conflict` (the class: no wait is known to clear it); WHEN
        # they belong here is decided in `_flush_one` (only on an entry the pass
        # left PENDING — the CONFLICT twin of `capacity_stopped`, because a
        # conflict a concurrent flush resolved inside the pass is not the box's END
        # state: the defect `test_a_pass_that_RECOVERS_from_a_capacity_refusal_is_
        # not_recorded_BLOCKED` pins for the capacity arm, #14350 D1/#14423).
        #
        # This arm reads `conflict_record`, a SEPARATE slot rather than last-wins
        # `conflict`, so the record cannot depend on queue order (review finding: a
        # pass that saw a policy 409 and THEN an in-flight one used to record the
        # in-flight code and write nothing at all).
        record = _conflict_status_record(summary.conflict_record)

    elif summary.attempted > 0:
        # ⛔ A CONFLICT BLOCK IS NOT ERASED BY A PASS THAT FILED NOTHING. This arm
        # is broader than "the next pass that files anything": a pass that merely
        # ATTEMPTED an unrelated entry and was refused (a 503, a transport error)
        # also lands here, and clearing a standing policy block on that evidence
        # made `tortoise doctor` pass while the recording policy was still off —
        # newly reachable because a 409 can now write `blocked` at all (review
        # finding). Any other stale cause IS superseded here, unchanged.
        #
        # ⛔ The STANDING refusals are handled ABOVE the chain, not here: this arm
        # only sees one when `filed > 0`, which is precisely the evidence that
        # supersedes it legitimately.
        prior_is_conflict = prior_reason in (CAPTURE_STATE_CONFLICT_CODE,
                                             CAPTURE_IN_FLIGHT_CODE)
        if prior_is_conflict and summary.filed == 0:
            record = dict(prior)
            record["updated_at"] = _now_iso()
        else:
            record = {"version": 1, "state": "ok", "updated_at": _now_iso()}

    # ⛔ A STANDING REFUSAL WITH NO EVIDENCE LEFT IS CLEARED, not carried (review
    # finding). The carry above is refused when the RECORD-TIME scan
    # (`policy_parked_ids(root)`) found ZERO policy-parked entries — they are gone
    # (evicted by the count/byte ceiling, or re-armed and since refused for a
    # DIFFERENT, content-shaped reason). ⛔ Not the pass-start `summary.policy_parked`
    # (that is the re-arm's view) and not an UNREADABLE scan (`None`, which holds the
    # carry). If this pass then
    # earned NO record of its own (`attempted == 0`: nothing was pending), nothing
    # was written and the stale cause simply STAYED, so `capture: BLOCKED (0 queued,
    # 409 recording disabled)` outlived the entries it described for ever — measured
    # on the post-eviction shape: pass 2 attempts nothing, the scan positively finds
    # nothing parked, and the record is byte-identical to before. Same argument as the claim-axis
    # self-heal below: never keep a verdict on disk that no evidence supports.
    #
    # ⛔ AND IT SITS **BEFORE** THE CLAIM POLICY, not after it (review finding): the
    # record it writes is this pass's END state, so the carry rules below must still
    # get their say. Written after them, a TARGETED pass — which takes no claim by
    # design — replaced a record carrying `claim_unavailable` with a fresh bare
    # `ok`, deleting the fact (#14480 F1) that the very next block exists to
    # preserve, and diverging from the Pi leg, which clears before
    # `applyClaimPolicy`. Measured: `BLOCKED (…) + NO drain exclusion` became
    # `capture: OK (0 queued)`.
    if record is None and prior_is_standing and parked_now == []:
        record = {"version": 1, "state": "ok", "updated_at": _now_iso()}

    # ⛔ ONLY A PASS THAT **HELD** THE CLAIM MAY CLEAR THE FACT — every other write
    # CARRIES IT FORWARD. The rule was written as "a pass that holds the claim
    # self-heals it", but the code cleared it on any `attempted > 0` write, and the
    # most frequent such pass never asks for the claim at all: a TARGETED pass
    # (`only_session_id` set — the SessionEnd path and the store-sync replay) takes
    # no claim by design, so it reported neither `claim_unavailable` nor
    # `held_claim`, wrote a record with no claim field, and ERASED the fact. On an
    # obstructed box one successful `tortoise session capture` then wiped the
    # warning until the next general pass re-recorded it, which is the false-PASS
    # direction this whole field exists to remove — through the writer that runs
    # most often, and cross-leg, because `status.json` is shared (#14480 review, F1).
    if summary.claim_unavailable:
        # ⛔ THE EXCLUSION BEING OFF IS A DURABLE FACT, not a console line. A pass that
        # ran WITHOUT the one-drainer claim may have filed nothing at all, so every rule
        # above can write nothing — and the reason reached only stderr, which the primary
        # firing path DISCARDS (`session-start.sh`: `nohup … session drain … >/dev/null
        # 2>&1 &`). The result was the worst shape this file knows: N drainers POSTing
        # into the same 8-slot ceiling while `capture: OK`/`DRAINING` reported a healthy
        # box (#14423 cycle-7 review, P1 — the same argument the CAPACITY arm above makes
        # for its own cause, which is why it is one field and not a new mechanism).
        #
        # It is DECORATED onto whatever state this pass earned rather than replacing it:
        # a quota-blocked box with a broken claim path is both, and dropping the 402 to
        # report the obstruction would trade one misdiagnosis for another.
        record = dict(record if record is not None else (prior or {"version": 1, "state": "ok"}))
        record["claim_unavailable"] = True
        record["claim_unavailable_reason"] = (
            summary.claim_unavailable_reason or "the spool root cannot hold a claim")[:300]
        record["updated_at"] = _now_iso()
    elif held_claim:
        # ⛔ AND A PASS THAT HELD THE CLAIM CLEARS IT EVEN IF IT ATTEMPTED NOTHING.
        # `attempted > 0` gates the `ok` write above (an empty spool must not erase a
        # recorded refusal), which left the claim fields stranded: a pass holding the
        # claim over an empty/backoff-only spool wrote nothing, so the operator kept
        # reading `NO drain exclusion (<path>)` for an obstruction they had already
        # removed (#14423 cycle-8 review, P2 — reproduced). One write, and only when
        # there is something to clear; `state`/`reason`/`status` are untouched, so the
        # quota-survives-an-empty-pass rule still holds.
        has_fact = prior is not None and (prior.get("claim_unavailable")
                                          or prior.get("claim_unavailable_reason"))
        if record is None and has_fact:
            record = dict(prior)
        if has_fact:
            record.pop("claim_unavailable", None)
            record.pop("claim_unavailable_reason", None)
            record["updated_at"] = _now_iso()
    elif record is not None and prior is not None and (prior.get("claim_unavailable")
                                                       or prior.get("claim_unavailable_reason")):
        # The pass did not ask for the claim (a targeted pass) and did not report the
        # exclusion as unavailable, so it has NO standing to clear the fact: carry it
        # onto the record it earned. `updated_at` stays this pass's, because the state
        # half of the record IS this pass's observation.
        record["claim_unavailable"] = True
        if prior.get("claim_unavailable_reason") is not None:
            record["claim_unavailable_reason"] = prior["claim_unavailable_reason"]

    if record is not None:
        write_capture_status(root, record)


# ── Replay ─────────────────────────────────────────────────────────────────

PostFn = Callable[[dict], PostOutcome]


#: Per-harness minimum idle window enforced across ALL untargeted drains so
#: another harness's SessionStart drain cannot prematurely file a still-active
#: session (e.g. Claude draining the shared spool while Antigravity is live).
HARNESS_DEFAULT_MIN_IDLE_SECONDS: dict[str, float] = {
    "antigravity": 900.0,
}


def _normalise_min_idle_seconds(value: float) -> float:
    """Return a finite positive idle threshold in seconds, else 0.0 (disabled)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return float(value)


def _is_idle_held(meta: dict, *, now_ms: float,
                  only_session_id: str | None,
                  min_idle_seconds: float | None,
                  bypass_idle: bool = False) -> bool:
    """True when an untargeted drain should wait for a session to settle.

    ``min_idle_seconds is None`` means the caller named no explicit window, so
    the per-harness default applies (Antigravity = 900s). An explicit number
    overrides it, including an explicit ``0`` which disables the floor so an
    operator can file immediately (e.g. ``--retry-terminal``).

    Uses ``meta["updated_at"]`` (advanced only on new/changed turns and frozen
    across identical re-spools and retry/backoff writes). Fail-open on missing,
    unparseable, or far-future (>60s skew) timestamps so corrupt metadata can
    never strand an entry.
    """
    if only_session_id or bypass_idle:
        return False
    if min_idle_seconds is None:
        threshold_s = HARNESS_DEFAULT_MIN_IDLE_SECONDS.get(
            _normalise_harness(meta.get("harness")), 0.0
        )
    else:
        threshold_s = _normalise_min_idle_seconds(min_idle_seconds)
    if threshold_s <= 0.0:
        return False
    raw = meta.get("updated_at")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        updated_ms = parsed.timestamp() * 1000.0
    except (ValueError, TypeError, OverflowError):
        return False
    if not math.isfinite(updated_ms) or updated_ms > now_ms + 60_000.0:
        return False
    return (now_ms - updated_ms) < threshold_s * 1000.0


def flush_spool(
    root: Path,
    post: PostFn,
    *,
    now: float | None = None,
    only_session_id: str | None = None,
    exclude_session_id: str | None = None,
    min_idle_seconds: float | None = None,
    bypass_idle_session_ids: set[str] | None = None,
    bounds: Bounds = DEFAULT_BOUNDS,
    claim_ttl_s: float | None = None,
    sleep: Callable[[float], None] | None = None,
    destination_resolver: Callable[[dict], PostFn | None] | None = None,
) -> FlushSummary:
    """One replay opportunity — SERIALIZED against every other drainer (#14350).

    For every spooled session whose content has not been filed, attempt one
    POST. Transient failures back off; a permanent 4xx is recorded and the
    entry is marked terminal and KEPT (never unlinked — #7708); entries inside a
    backoff window are skipped (not lost).

    ``only_session_id`` files just that session; ``exclude_session_id`` drains
    OTHER sessions while a live one is still being captured.

    ``now`` is epoch MILLISECONDS (the same unit as the Pi leg — the two legs
    share one spool directory, so a seconds value written by one would read as
    "in backoff until the year 57000" to the other).

    ── #14350 (D1): WHY THIS PASS IS SERIALIZED AND WHAT ITS CEILING IS ────

    **One drainer per spool.** An UNTARGETED pass takes the spool's claim
    (:mod:`tortoise.drain_claim`, honoured by both legs) and returns immediately —
    ``held_by_claim``, zero POSTs — when another process holds it. Every
    ``SessionStart`` backgrounds a drain, ``SessionEnd`` takes a final flush and
    ``agent_end`` another, so on a busy box N drains used to run at once against ONE
    server ceiling of 8 captures; that is the self-feeding shape #14342 §7.3
    measured (908 entries, ``attempts`` 10–17). A TARGETED pass does not, and
    ``""`` counts as untargeted on BOTH sides of that split — the claim here and
    the ``_flush_one`` filter (`if only_session_id and …`) — so an empty id can
    never mean "drain the whole spool, unclaimed" (review finding: it did).

    ⛔ **A TARGETED pass does NOT take the claim, deliberately.**
    ``session capture`` and the SessionEnd flush file ONE named session, and
    ``session-start.sh`` already excludes the live session from the drain for
    the same reason: delaying a session's own filing behind a whole-spool drain
    is a product regression, not contention control. One POST is the most a
    targeted pass can hold, so the ceiling is respected without the claim.

    **The ceiling is ``DRAIN_MAX_IN_FLIGHT`` = 1 POST at a time** — a cap on how
    much of the BOX's shared capture budget this process may hold (8 − 1 = 7
    slots stay available to the user's live captures), enforced by construction:
    the loop below is sequential. It is not a throughput knob and it cannot be
    raised by configuration.

    **A capacity refusal ends the pass and charges nobody.** ``_flush_one``
    returns with ``summary.capacity_stopped`` when the server answers
    ``capture_capacity_saturated``: no ``attempts`` increment, no backoff. This
    pass then yields (honouring the server's own ``retry_after``, at most
    ``DRAIN_CAPACITY_YIELDS`` times) and retries THE SAME entry, because the
    refusal is about the box and the entry's turn has not come. When the yields
    are spent the pass ends cleanly: the head has not risen, nothing was charged,
    and the next opportunity resumes from the same oldest entry.

    **Monotone by construction.** Entries are attempted oldest-first, a pass
    never re-orders them, and the only thing that can end a pass early leaves
    every entry's state untouched — so the pending head can only fall or hold.
    What made it OSCILLATE before was capacity charges inflating ``attempts``,
    exponential backoff pushing most of the spool out of the window, and the
    next pass therefore starting on a different (younger) subset.
    """
    now_ms = time.time() * 1000.0 if now is None else now
    summary = FlushSummary()
    claim = None
    if not only_session_id:
        from tortoise.drain_claim import DEFAULT_TTL_S as _CLAIM_TTL_S
        from tortoise.drain_claim import (
            DrainClaimUnavailable,
            _unresolved_quarantine_present,
            acquire,
            claim_path,
            holder,
        )
        try:
            claim = acquire(
                root, leg="python",
                ttl_s=_CLAIM_TTL_S if claim_ttl_s is None else claim_ttl_s)
        except DrainClaimUnavailable:
            # ⛔ NOT NECESSARILY "nobody", AND NOT NECESSARILY "unwritable root" EITHER.
            # `DrainClaimUnavailable` covers three causes and they want DIFFERENT
            # answers; collapsing them was the review finding here:
            #   * a REGULAR file at the claim path that we could not read — a
            #     transient local error (EMFILE, EIO, EACCES after a mode drift) on
            #     something that COULD be a live holder. Honour it: `held_by_claim`,
            #     nothing attempted. This is the fail-closed direction.
            #   * something that CANNOT be a claim record — a non-empty directory, a
            #     FIFO, a device. `acquire` clears the clearable obstructions and
            #     refuses to delete unknown content, so what lands here is the
            #     unclearable rest. Running unclaimed cannot create a second drainer
            #     (there is no claim to violate) while reporting contention names a
            #     holder that does not exist and wedges the spool FOREVER — which
            #     #14350's own rule forbids ("a stale claim is re-verifiable, not a
            #     permanent block").
            #   * NOTHING at the path — the root cannot hold a 60-byte claim file, so
            #     it cannot hold a spool entry either. Run unclaimed and say so: the
            #     pass can only report the broken spool, and refusing to run would
            #     hide that report (the false-PASS direction this codebase treats as
            #     the worse error).
            try:
                mode = os.lstat(claim_path(root)).st_mode
            except FileNotFoundError:
                # NOTHING at the path: the root cannot hold a 60-byte claim file, so
                # it cannot hold a spool entry either. (A claim that vanished under
                # `acquire` no longer lands here — `_clear_unusable_claim_path`
                # answers `GONE` and `acquire` retries instead of raising.)
                summary.claim_unavailable = True
            except OSError:
                # The path cannot even be STAT'ed, which means the root itself is
                # unusable: this pass can only report the broken spool (nothing in it
                # is listable either), so there is nothing to serialize. That is the
                # false-PASS arm, kept as the documented decision.
                summary.claim_unavailable = True
            else:
                if stat.S_ISREG(mode):
                    summary.held_by_claim = True
                    summary.claim_holder = (
                        "a claim file exists at this spool but could not be read "
                        "(pid unknown) — nothing attempted")
                    return summary
                summary.claim_unavailable = True
                summary.claim_unavailable_reason = (
                    f"{claim_path(root)} exists and is not a claim record "
                    "(not a regular file) and could not be cleared — this pass ran "
                    "WITHOUT the one-drainer exclusion")
        if claim is None and not summary.claim_unavailable:
            # Another drainer owns this box's spool. Every entry this pass would
            # have attempted is still on disk and THAT process is working the
            # same oldest-first list, so doing nothing is the whole fix. The
            # durable status is NOT written either: this pass observed nothing,
            # and overwriting the holder's record with an empty one would erase
            # the last thing actually known about the box.
            summary.held_by_claim = True
            # ONE read: `holder()` re-reads the claim file, so calling it twice
            # meant a holder that released in between made the second call return
            # None and `None.line(root)` raise AttributeError — on the routine
            # contention path, where the hook's stderr is discarded (review finding).
            held = holder(root)
            if held is not None:
                summary.claim_holder = held.line(root)
            elif _unresolved_quarantine_present(claim_path(root)):
                # ⛔ The Pi leg's sentence for the same state (R6): a claim that
                # could not be restored is preserved in the quarantine and there
                # is no readable holder to name — answering the generic "another
                # drainer holds this spool" named a holder nobody observed.
                summary.claim_holder = (
                    "a claim could not be restored and is preserved in the quarantine "
                    "(holder unknown) — nothing attempted")
            else:
                summary.claim_holder = None
            return summary
    try:
        return _flush_claimed(
            root, post, summary, now_ms=now_ms,
            only_session_id=only_session_id,
            exclude_session_id=exclude_session_id,
            min_idle_seconds=min_idle_seconds,
            bypass_idle_session_ids=bypass_idle_session_ids,
            bounds=bounds, claim=claim,
            sleep=time.sleep if sleep is None else sleep,
            destination_resolver=destination_resolver)
    finally:
        if claim is not None:
            with contextlib.suppress(Exception):
                claim.release()


def _claim_lost_outcome(claim) -> str | None:
    """Reclaim a lapsed lease after ``renew`` refused; ``None`` = the pass continues.

    A failed refresh WRITE must be distinguishable from a peer TAKEOVER (review
    follow-up to #14518): the three answers are ``None`` when the lease is ours
    again or still unexpired, otherwise the ``drain_claim`` reason
    (``"takeover"`` / ``"write_failed"``) so the operator line names the cause
    that actually happened instead of blaming a peer nobody observed.
    """
    from tortoise import drain_claim

    reclaim = getattr(claim, "reclaim", None)
    if not callable(reclaim):
        return drain_claim.RECLAIM_TAKEOVER
    outcome = reclaim()
    if drain_claim.reclaim_succeeded(outcome):
        return None
    return outcome if isinstance(outcome, str) else drain_claim.RECLAIM_TAKEOVER


def _flush_claimed(
    root: Path,
    post: PostFn,
    summary: FlushSummary,
    *,
    now_ms: float,
    only_session_id: str | None,
    exclude_session_id: str | None,
    min_idle_seconds: float | None = None,
    bypass_idle_session_ids: set[str] | None = None,
    bounds: Bounds,
    claim,
    sleep: Callable[[float], None],
    destination_resolver: Callable[[dict], PostFn | None] | None = None,
) -> FlushSummary:
    """`flush_spool`'s loop, under the claim (`flush_spool` owns acquire/release)."""
    summary.targeted = bool(only_session_id)
    metas, discards = list_spool_metas(root)
    summary.discarded.extend(discards)
    queue = sorted(metas, key=_age_key)
    work: list[tuple[dict, dict | None, PostFn | None]] = []
    if destination_resolver is not None:
        def _needs_destination(meta: dict) -> bool:
            sid = str(meta.get("session_id") or "")
            if only_session_id and sid != only_session_id:
                return False
            if exclude_session_id and sid == exclude_session_id:
                return False
            if not only_session_id and is_probe_session_id(sid):
                return False
            if _terminal_marker(meta) is not None:
                return False
            if _entry_is_filed(meta):
                return False
            return not _is_idle_held(
                meta, now_ms=now_ms, only_session_id=only_session_id,
                min_idle_seconds=min_idle_seconds,
                bypass_idle=bool(bypass_idle_session_ids and sid in bypass_idle_session_ids))

        # Only entries that would actually be attempted may be counted as held
        # for a missing destination/credential. Already-filed, terminal, probe,
        # excluded or out-of-target entries are passed through to `_flush_one`
        # with no batch destination so their normal counters still advance.
        groups: dict[tuple, list[dict]] = {}
        group_dest: dict[tuple, dict] = {}
        plan: list[tuple[dict, tuple | None]] = []
        for meta in queue:
            if not _needs_destination(meta):
                plan.append((meta, None))
                continue
            dest = _meta_destination(meta)
            if dest is None:
                summary.held_unresolved_destination += 1
                summary.unresolved_destination_sessions.append(
                    str(meta.get("session_id") or ""))
                continue
            key = destination_key(dest)
            assert key is not None
            fp = (meta.get("credential_fingerprint")
                  if isinstance(meta.get("credential_fingerprint"), str)
                  else None)
            asserted = dest.get("org_asserted") is not False
            group_key = (
                key,
                asserted,
                fp if (dest.get("org_id") is None or not asserted) else None,
            )
            if group_key not in groups:
                groups[group_key] = []
                dest_for_resolver = dict(dest)
                if group_key[2]:
                    dest_for_resolver["_credential_fingerprint"] = group_key[2]
                group_dest[group_key] = dest_for_resolver
            groups[group_key].append(meta)
            plan.append((meta, group_key))
        resolved_by_key: dict[tuple, tuple[dict, PostFn] | None] = {}
        for key, group_metas in groups.items():
            dest = group_dest[key]
            try:
                resolved_post = destination_resolver(dest)
            except Exception:
                resolved_post = None
            if resolved_post is None:
                resolved_by_key[key] = None
                for meta in group_metas:
                    summary.held_unresolved_credential += 1
                    summary.unresolved_credential_sessions.append(
                        str(meta.get("session_id") or ""))
            else:
                resolved_by_key[key] = (dest, resolved_post)
        for meta, key in plan:
            if key is None:
                work.append((meta, None, post))
                continue
            resolved = resolved_by_key.get(key)
            if resolved is None:
                continue
            dest, resolved_post = resolved
            work.append((meta, dest, resolved_post))
    else:
        work = [(meta, None, post) for meta in queue]
    # #14700 review (P2): the entries a POLICY `409` parked, counted ONCE over the
    # whole queue BEFORE the loop.
    #
    # ⛔ NOT AS A PREFIX OF THE LOOP (review finding, P1): collected inside it, the
    # count stopped at the first `break` — a capacity stop or a lost claim — so a
    # pass that broke early saw a TRUNCATED parked set while a parked entry was still
    # on disk: the RE-ARM list was a prefix, so a filing pass re-armed only the
    # entries it had walked — the ones past the break were re-armed by no pass
    # until one that both walks them and files something, so their retry waited on
    # however long the break kept landing early. (Before the carry moved to a
    # record-time scan, the same truncation also disabled the carry and let the
    # `attempted` arm write `ok`.)
    # The Pi leg pre-scans all of `ranked` for the same reason
    # (`tortoise-capture.ts` `policyParked`); THIS is what makes the two agree.
    # ⛔ AND IT IS COUNTED BEFORE THE `only_session_id` FILTER, so a TARGETED pass
    # (the SessionEnd flush) sees the parked set it must re-arm too.
    policy_parked = policy_parked_ids(root, queue)
    index = 0
    while index < len(work):
        meta, batch_destination, batch_post = work[index]
        sid = meta.get("session_id", "")
        # The lease is refreshed BEFORE the attempt, amortised to one write per
        # third of the TTL (`renew_if_due`): a live-but-slow pass must never be
        # mistaken for a dead holder, and a killed one must be reclaimable within
        # one TTL. `False` means the claim is no longer ours — a peer took it over
        # after our last refresh, so continuing would make us the second drainer
        # this whole mechanism exists to prevent.
        # ⛔ `renew` refuses an EXPIRED record (a holder that overran must not
        # overwrite the successor that took over), and one step of the pass is
        # unbounded BETWEEN acquisition and the first refresh: the whole-spool scan
        # above. A scan longer than the TTL therefore expired our OWN lease and this
        # pass would attempt nothing, forever — the permanent stall the claim exists
        # to prevent, with a message blaming a peer that does not exist (#14423
        # merge-gate review). `reclaim` re-arms it with the same compare-and-swap, and
        # only while the record on disk is OURS: a real takeover still wins and still
        # stops us. `lost_claim` is set only when NEITHER answers.
        if claim is not None and not claim.renew_if_due():
            lost_reason = _claim_lost_outcome(claim)
            if lost_reason is not None:
                summary.lost_claim = True
                summary.lost_claim_reason = lost_reason
                break
        try:
            _flush_one(root, meta, sid, summary, batch_post or post, now_ms,
                       only_session_id, exclude_session_id, bounds,
                       batch_destination=batch_destination,
                       min_idle_seconds=min_idle_seconds,
                       bypass_idle=bool(bypass_idle_session_ids and sid in bypass_idle_session_ids))
        except Exception as exc:
            # A per-entry bug must never WEDGE the drain — one bad entry used to
            # make `flush_spool` raise for every later opportunity, forever.
            #
            # It must also not DELETE: the failure is UNCLASSIFIED (a bug, not a
            # permanent 4xx), so the entry is recorded in the ledger and left on
            # the spool with a backoff. Removing it here would turn an internal
            # bug into permanent data loss.
            summary.discarded.append(record_discard(root, {
                "session_id": sid or "unknown",
                "capture_key": meta.get("capture_key"),
                "reason": DISCARD_ENTRY_FAILED,
                "detail": f"unexpected failure while filing: {exc!r}",
            }))
            with contextlib.suppress(Exception):
                retry_meta = read_spool_meta(root, sid) or meta
                retry_meta["attempts"] = _attempts(meta) + 1
                retry_meta["next_attempt_at_ms"] = (
                    now_ms + backoff_delay(retry_meta["attempts"]) * 1000)
                _write_meta(root, retry_meta)
            summary.deferred += 1
            # #14700: an unclassified per-entry failure is STILL a deferral, so it
            # needs its `code=` like every other one — without this the operator line
            # renders `deferred 1 (no refusals)`, which is the unlabelled-refusal
            # class the issue is about (and the Pi leg has no such arm, so the same
            # pass would print differently on the two legs).
            _count_refusal(summary, DISCARD_ENTRY_FAILED)
        if summary.capacity_stopped:
            # The refusal is about the BOX, so it refused this entry — the same
            # entry is retried after yielding, never skipped past: skipping it
            # would let a busy box starve the OLDEST capture indefinitely.
            #
            # ⛔ A pass that does NOT hold the claim must never yield. Such a pass
            # is a TARGETED one (`capture --session`, the SessionEnd flush), and it
            # runs inside a hook budget — `session-end.sh` sets `"timeout": 60` —
            # so three 30 s yields outlive the budget and the hook is KILLED
            # mid-pass, which is worse than the refusal it was waiting out, and it
            # does it three times per capture. One POST, one refusal, return: the
            # detached drain is the only component that politeness-waits.
            if claim is None:
                break
            if summary.capacity_yields >= DRAIN_CAPACITY_YIELDS:
                break
            summary.capacity_yields += 1
            sleep(_capacity_yield_seconds(summary.capacity))
            # ⛔ Renew AFTER the wait, not only before the attempt: three yields
            # plus a POST whose transport bound (30 s) expired can approach the
            # lease, and a claim that expires mid-wait could be taken over while
            # this process still considers itself the drainer. `renew()` re-reads
            # the token, so a lost claim is detected HERE rather than at the next
            # loop turn — and the pass then stops instead of becoming the second
            # drainer.
            # Same rule as the top of the loop: a lease that lapsed during OUR own
            # work (here, a bounded run of capacity yields) is re-armed when the record
            # on disk is still ours; a real takeover still stops us.
            if claim is not None and not claim.renew():
                lost_reason = _claim_lost_outcome(claim)
                if lost_reason is not None:
                    summary.lost_claim = True
                    summary.lost_claim_reason = lost_reason
                    break
            summary.capacity_stopped = False
            continue  # same index: retry THIS entry
        index += 1
    # #14700 review (P2): A FILED CAPTURE RE-ARMS WHAT THE POLICY PARKED. `filed > 0`
    # is the server accepting a capture, so the recording policy has provably lifted
    # and these entries are filable — the same self-healing the pre-#14700 arm had for
    # free (the `409` was only charged to `attempts` then). Without this the parked
    # entries waited on a human `--retry-terminal` AND the record flipped to `ok` on
    # this very pass, so the drain line and the health line both read healthy with the
    # turns still unfiled — the false PASS this PR exists to remove.
    # ⛔ AND THE COUNT IS STILL PUBLISHED WHEN NOTHING FILED, because it is this
    # pass's own PASS-START observation (the Pi leg's ``policyParked`` twin, pinned by
    # the tests) — NOT because anything downstream gates on it: the RE-ARM below
    # reads the local list plus ``summary.filed > 0``, and the standing carry asks
    # its own question at RECORD time (``policy_parked_ids(root)``), because the
    # record is written at pass END and a peer may park inside our window.
    summary.policy_parked = len(policy_parked)
    if _recording_accepted(summary) and policy_parked:
        rearm_policy_parked_entries(root, policy_parked)
    # agent-infra#2100: record the box's state durably AFTER the loop, so every reader (the
    # drain line, `tortoise session health`, `pr-doctor`) sees the same answer
    # whether or not it observed the failing POST itself.
    with contextlib.suppress(Exception):
        _record_capture_status(root, summary, held_claim=claim is not None)
    return summary


def _capacity_yield_seconds(capacity: dict | None) -> float:
    """How long to yield after a capacity refusal: the server's own number, bounded.

    The server publishes ``retry_after`` (30 s at ``hosted_api``'s ceiling), and
    honouring it instead of inventing a cadence is the point — but an absent, or
    absurd, value must still yield for something, and the value is capped at
    ``RETRY_BASE_SECONDS`` so a hostile/corrupt body cannot park the drain for
    hours (which would hold the claim that long).
    """
    reported = None
    if isinstance(capacity, dict):
        value = capacity.get("retry_after")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number) and number >= 0:
                reported = number
    if reported is None:
        return float(RETRY_BASE_SECONDS)
    return min(max(reported, 0.0), float(RETRY_BASE_SECONDS))


def _clear_breadcrumb_for(
    harness: str | None,
    session_id: str | None,
    *,
    posted_key: str | None = None,
    transcript_only: bool = False,
) -> None:
    """Drop the capture-failure breadcrumb once THAT session has landed.

    The record is per-HARNESS, so this must be narrow in three directions or it
    destroys evidence about something else (#4714 review):

    * ``kind`` — a LEGACY install (or a foreign file) can still sit at the
      ``capture-failure`` path with ``install-inert`` content, and
      ``session verify`` reaches INERT only from that record (#5838 moved the
      LIVE install-inert slot to ``<harness>-install.json``, which this never
      touches). Unlinking blindly let a drain firing while verify was
      mid-flight erase it and report an inert install as PROVEN. Only a
      ``capture-failure`` record is cleared.
    * ``session_id`` — a failure recorded for a DIFFERENT session must survive.
      This is an IDENTITY check; a timestamp check does NOT work, because the
      spool's ``updated_at`` is frozen by the dedup path and so cannot say when
      this session last failed.
    * a record with NO recorded ``session_id`` holds no identity to match on —
      the shipped codex/cursor seams write that shape today (#4799) — so it is
      KEPT. A stale breadcrumb is a cosmetic wart; wrongly erasing one loses
      evidence of a session that may still be lost.

    Best effort throughout: a breadcrumb is evidence, never a gate on filing.
    """
    if not harness:
        return
    try:
        import json

        from tortoise.hook_install import (
            KIND_CAPTURE_FAILURE,
            breadcrumb_file,
            breadcrumb_lock,
        )

        # The WRITER's derivation, not a second one: under an empty or absent
        # override both resolve under ``$HOME``, so a breadcrumb the writer
        # placed is the one this clears (``local_state_dir`` owns the rule, and
        # ``breadcrumb_file`` owns which of the two slots this kind occupies).
        path = breadcrumb_file(harness, KIND_CAPTURE_FAILURE)
        if not path.exists():
            return
        with breadcrumb_lock(harness):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(record, dict):
                return
            if record.get("kind") != KIND_CAPTURE_FAILURE:
                return
            recorded_id = record.get("session_id")
            if recorded_id and session_id and recorded_id != session_id:
                # A DIFFERENT session's failure — still current, must survive.
                return
            if not recorded_id:
                # The shipped codex/cursor hooks write a `capture-failure` record
                # WITHOUT a session id, and are not a legacy shape — so treating it
                # as clearable lets ANY filing erase a still-current failure for a
                # different session, which is what this function promises not to do.
                # Their records also hold no identity to match on, so the safe
                # direction is to leave them: a stale breadcrumb is a cosmetic
                # wart, a wrongly-erased one is lost evidence.
                return
            if record.get("phase") == "transcript":
                # A transcript-read/parse failure can sit on disk alongside an OLDER
                # valid snapshot for the same session. Only clear it once the exact
                # recovered snapshot stamped by `_spool_transcript` has been posted.
                recovered_key = record.get("recovered_capture_key")
                if not (
                    isinstance(recovered_key, str)
                    and recovered_key
                    and isinstance(posted_key, str)
                    and posted_key
                    and recovered_key == posted_key
                ):
                    return
            elif transcript_only:
                return
            with contextlib.suppress(OSError):
                path.unlink()
    except Exception:
        # Never let breadcrumb housekeeping affect a successful filing.
        return


def _remember_pi_receipt(fresh: dict, body: dict, posted_key: str) -> None:
    """Mirror rememberBacklogReceipt in the same guarded write as filed_key.

    The drain summary also contains responses for snapshots superseded
    during a POST. Only this write can associate a response with its turns.
    """
    mode = body.get("extraction_mode")
    if body.get("errors") or mode in (
            "no-provider", "extraction-disabled", "processing-paused",
            "deferred", "credit-paused", "m2-retry-deferred", "error", "empty"):
        receipt = {}
        if isinstance(mode, str):
            receipt["extraction_mode"] = mode
        if body.get("errors"):
            receipt["errors"] = True
        fresh["backlog_receipt"] = receipt
    elif outcome_recorded(body) and body.get("confirmed") != "unextracted":
        fresh["backlog_receipt"] = {"confirmed": "filed"}
    else:
        warnings = body.get("warnings")
        if isinstance(warnings, list) and warnings:
            prior = fresh.get("backlog_receipt")
            receipt = dict(prior) if isinstance(prior, dict) else {}
            keys = receipt.get("warning_keys")
            keys = dict(keys) if isinstance(keys, dict) else {}
            keys.update({w: posted_key for w in warnings if isinstance(w, str)})
            fresh["backlog_receipt"] = {**receipt, "warning_keys": keys}
        return
    fresh["backlog_key"] = posted_key


def _flush_one(root: Path, meta: dict, sid: str, summary: FlushSummary, post: PostFn,
               now_ms: float, only_session_id: str | None,
               exclude_session_id: str | None, bounds: Bounds,
               *, batch_destination: dict | None = None,
               min_idle_seconds: float | None = None,
               bypass_idle: bool = False) -> None:
    """Attempt ONE spool entry. Extracted so `flush_spool` can guard every entry."""
    if only_session_id and sid != only_session_id:
        return
    if batch_destination is not None:
        current_dest = _meta_destination(meta)
        if current_dest is None or destination_key(current_dest) != destination_key(batch_destination):
            summary.held_unresolved_destination += 1
            summary.unresolved_destination_sessions.append(sid)
            return
    if exclude_session_id and sid == exclude_session_id:
        summary.held_back += 1
        return
    # STRUCTURAL probe guard, not a timing one — but ONLY for an unfiltered
    # flush. `session verify` fires the real seam, and the seam runs
    # `session capture`, which files through THIS function: refusing there would
    # stop the probe landing at all, so `captured` would read FAIL for every
    # harness and verify could never prove the chain it exists to prove (a real
    # regression, caught in CI, not by review).
    #
    # The leak this guards is a probe LINGERING — a detached codex/cursor worker
    # spooling one after verify's cleanup has run — and the next thing that
    # would file it is an automatic `session drain`. So: refuse only when the
    # caller named no session — `not only_session_id`, which is the SAME predicate
    # the claim and the filter above use — and always allow a targeted filing, where
    # the caller knows which session it means. ⛔ The predicate used to be
    # `only_session_id is None`, which made `""` a THIRD case: untargeted for the
    # claim and for the filter, but "targeted" here, so an empty id drained the
    # whole spool INCLUDING probes while the docstring above claimed the split held
    # "on BOTH sides" (review finding). One predicate, three call sites.
    # The refusal is non-destructive: verify's own cleanup removes what it made.
    if not only_session_id and is_probe_session_id(sid):
        summary.held_back += 1
        summary.probe_refusals.append({
            "session_id": sid,
            "detail": "session verify probe — synthetic content is never filed "
                      "by a drain",
        })
        return
    if _terminal_marker(meta) is not None:
        # A previous PERMANENT refusal (#7708). The entry is KEPT — terminal,
        # never destructive — and never retried. Counted separately so a spool
        # whose entries are all terminal still reports on every drain, rather
        # than reaching the silent steady state `held_by_backoff` was added to
        # close (#4714). The read is TOTAL: a junk non-dict marker is read as
        # "not terminal" so a corrupt value can never strand the entry (#8531).
        summary.terminal += 1
        return
    if _entry_is_filed(meta):
        # #3516 §B: `filed_key` is CONTENT-derived, so on its own it says the
        # content was delivered — not that the LANE was. An entry filed
        # lane-less and then upgraded must be re-posted, or the lane is
        # stranded and a working hook reads as not-live. `filed_lane` records
        # the lane the 2xx actually carried; entries filed before this field
        # existed have neither lane nor filed_lane, so they compare equal.
        # #7708: BOTH sides go through ONE normaliser (see `_entry_is_filed`),
        # so a stored falsy lane agrees with the `None` the payload drops
        # rather than re-POSTing the whole transcript on every drain.
        if meta.get("harness") == "antigravity":
            # Pi can file this shared entry before a Python drain visits it.
            _clear_breadcrumb_for(
                "antigravity", sid, posted_key=meta["filed_key"], transcript_only=True,
            )
        summary.skipped += 1
        return
    if _is_idle_held(meta, now_ms=now_ms, only_session_id=only_session_id,
                     min_idle_seconds=min_idle_seconds,
                     bypass_idle=bypass_idle):
        summary.held_back += 1
        summary.idle_held += 1
        return
    window = _backoff_ms(meta)
    if window > now_ms + RETRY_MAX_SECONDS * 1000:
        # No legitimately-written window is further out than now + RETRY_MAX: the
        # write path can only produce `written_at + backoff_delay(n)`, and
        # `backoff_delay` saturates at RETRY_MAX. A value beyond that is corrupt,
        # and the safe reading of an unusable window is "retry now" — honouring
        # it would strand the entry indefinitely while every surface stayed
        # silent, the same failure the non-finite guard closes.
        window = 0.0
    if window > now_ms:
        summary.held_by_backoff += 1
        summary.skipped += 1
        return
    turns = read_spool_turns(root, sid)
    if not turns:
        # TWO outcomes, decided by whether the log still holds bytes (#7708).
        # An ABSENT/zero-byte log is provably empty — recording `transcript_empty`
        # and removing it is not a loss. A log that EXISTS with bytes (a torn
        # UTF-8 append, a path that is not a readable file) may still be the only
        # copy of the conversation: record `transcript_torn` and KEEP it, marked
        # terminal. Deleting it here was the exact data loss this PR exists to
        # close — and the TS twin already tolerated the torn append, so the legs
        # disagreed about the consequence.
        if _turn_log_has_content(root, sid):
            summary.discarded.append(_quarantine_entry(
                root, meta, DISCARD_TRANSCRIPT_TORN,
                "turn log has bytes but no parseable turn — kept", now_ms,
            ))
        else:
            summary.discarded.append(_discard_entry(
                root, meta, DISCARD_TRANSCRIPT_EMPTY, "turn log is empty"))
        return
    # The digest of what will actually be POSTed. The CAS below compares the
    # disk against THIS, never against the stale pre-POST meta: a writer that
    # appended to the log and then died before its meta write leaves the meta
    # digest unchanged, and comparing meta-to-meta would stamp `filed_key`
    # over a turn that was never posted.
    posted_digest = content_digest(turns)
    _posted_dest = _meta_destination(meta)
    posted_key = _key_for_digest(sid, posted_digest, _posted_dest)
    labelled = _has_source_identity(turns)
    origin_sensitive = labelled or meta.get("origin_sensitive") is True
    if not _matches_saved_turns(meta, turns, posted_digest, origin_sensitive):
        summary.discarded.append(_retain_unverified(root, meta, posted_digest))
        return
    summary.attempted += 1
    payload = {
        # #7708 follow-up: the SAME normaliser at the wire as the writer, so a
        # hand-edited/foreign/corrupt meta the other leg left behind cannot put
        # an illegal harness on the wire. The server's 422 for a bad harness is
        # now unreachable from this leg, exactly as the lane's is.
        "harness": _normalise_harness(meta.get("harness")),
        # #9599: the SAME rule the server applies, at the wire — the last line
        # before it. A blank id (`"  "`) is truthy, so a `session_id or
        # _local_session_id(...)` default never replaced it and it went on the
        # wire; the server now refuses it with a 422, a 422 is PERMANENT, and
        # the drain then quarantines the entry, so the capture is never filed.
        # A blank names no session, so normalising it to None (the server mints
        # one) makes that refusal unreachable from this leg — exactly what the
        # harness/lane/machine_id normalisers beside it are here for.
        # The WRITERS stopped producing this shape (`tortoise.ids.
        # session_id_or_absent` at `__main__`'s three resolution points, so a
        # blank takes the path-anchored fallback and KEEPS session continuity),
        # and the Pi leg mirrors that rule — so this line now covers LEGACY
        # entries only. For those, `None` costs continuity (a second filing mints
        # again) and that is the deliberate trade: filing under a minted id beats
        # quarantining the capture forever.
        "session_id": _normalise_session_id(sid),
        "source": meta.get("source"),
        "conversation": turns,
        # #8531 review: length-capped at the WIRE. `machine_id` ≤256 and
        # `model` ≤128 are server bounds, and exceeding either is a 422 —
        # PERMANENT, so a corrupt meta could strand the capture. Both reads are
        # TOTAL (`_normalise_*` guards the type) and both DELEGATE to the
        # writers' own sanitizer, so the writer and the wire cannot disagree.
        "machine_id": _normalise_machine_id(meta.get("machine_id")),
    }
    # #3516 §B: forward the producer lane ONLY when the spool entry carries one
    # (set-only-when-present). A pre-#3516 entry, or a backfill/import entry,
    # has no lane and must POST without the key rather than inventing one.
    # #7708: NORMALISED at the wire. The drain forwards whatever is on disk, and
    # the two legs share one directory — so a meta the OTHER leg (or a human)
    # left with an unrecognised token would otherwise be posted verbatim, and the
    # server's refusal is a 422. A stored falsy lane normalises to the same
    # `None` the skip clause and the CAS below use, so all three agree.
    _drain_lane = _normalise_lane(meta.get("capture_lane"))
    if _drain_lane:
        payload["capture_lane"] = _drain_lane
    # #3516 §B / #3515 piece 12: forward the client stamp ONLY when the entry
    # carries one (set-only-when-present, like the lane above). A pre-#3516
    # entry must POST without the keys rather than inventing an instant — a
    # fabricated floor input would make the floor pass on nothing.
    # Normalise at the DRAIN, the last line before the wire: a meta already
    # carrying a corrupt or hand-edited token (no shipped writer can now produce
    # one) must not reach the server, because the server's refusal is a 422, a
    # 422 is PERMANENT, and the drain then unlinks the entry's turn log — the
    # only copy. Cheap here, unrecoverable there.
    _drain_at = _finite_instant(meta.get("client_captured_at"))
    if _drain_at is not None:
        payload["client_captured_at"] = _drain_at
        _drain_src = meta.get("client_captured_at_source")
        # `is not None`, NOT truthiness — the same predicate the TS leg uses, and
        # the same one `_stamp_pair` uses when it WRITES. A truthy guard here
        # dropped `""`/`0`/`False` that the writer had already normalised to
        # `unknown`, so the two legs produced OPPOSITE verdicts for the same
        # on-disk entry: Python omitted the key (an absent source PASSES) while TS
        # posted `unknown` (which DISABLES).
        if _drain_src is not None:
            payload["client_captured_at_source"] = (
                _drain_src
                if isinstance(_drain_src, str)
                and _drain_src in CLIENT_CAPTURED_AT_SOURCES
                else "unknown")
    _wire_model = _normalise_model(meta.get("model"))
    if _wire_model:
        payload["model"] = _wire_model
    # The lane actually put on the wire — part of the CAS identity below.
    posted_lane = payload.get("capture_lane")
    # #3516 §B: the client stamp is part of the posted identity for the SAME
    # reason the lane is — it is metadata, not content — so an entry whose stamp
    # appears (or is replaced) while a POST is in flight must not be cancelled
    # by the CAS and stranded. `posted_stamp` is the value the 2xx actually
    # carried; `None` means the wire carried no stamp at all.
    posted_stamp = payload.get("client_captured_at")
    if origin_sensitive and not labelled:
        payload = _OriginRemoval(payload)
    outcome = post(payload)
    summary.outcomes[sid] = outcome
    if outcome.ok:
        # #12379: the 2xx may be honest about the turns and silent about the
        # extraction — the server stored them and never recorded whether
        # extraction ran. FILING is right (the spool's contract is turn
        # durability) but the state must leave a trace: #12362 removed the false
        # "no memory points were extracted" claim AND the priced deferral, which
        # is the correct trade, and left nothing anywhere naming the session.
        unrecorded = outcome_unrecorded(outcome.body)
        if unrecorded:
            summary.unrecorded += 1
            summary.unrecorded_sessions.append(sid)
        # COMPARE-AND-SWAP, on the POSTED CONTENT **AND LANE**. A concurrent
        # capture (a resumed session, or the SessionStart drain racing a live
        # turn) can grow this entry while the POST is in flight. Stamp
        # `filed_key`/`filed_lane` only when what is on disk NOW is exactly what
        # was posted; otherwise the entry stays unfiled and the next opportunity
        # re-posts. Comparing meta-to-meta was wrong: a writer killed between
        # its log append and its meta write leaves the meta digest stale, so the
        # check passed while a turn went unfiled forever.
        #
        # The read happens IMMEDIATELY before the write, and the WRITE APPLIES
        # TO THE FRESHLY-READ META — never to a snapshot taken earlier. Writing
        # an earlier snapshot back would clobber any concurrent edit that landed
        # in between, including a lane upgrade, which is precisely the edit that
        # must survive.
        #
        # A RESIDUAL window remains: a lane-upgrading snapshot landing between
        # the read below and the write is still clobbered, and the entry then
        # reads as FILED LANE-LESS until some later snapshot re-triggers the
        # upgrade (permanent only if the session never snapshots again). It is
        # accepted rather than closed — the window is two file reads plus one
        # `content_digest` (sub-millisecond for a typical session, up to ~150 ms
        # at the 16 MB `SPOOL_MAX_ENTRY_BYTES` bound), and the racer must be the FIRST
        # lane-ful snapshot of a previously lane-less entry. Closing it needs
        # mutual exclusion in the capture hot path (every turn_end) in two
        # languages, where a stale lock would BLOCK OR LOSE CAPTURES — a worse
        # failure. If it ever must be closed, the lock-free route is a SIDECAR
        # marker file for these drain-owned fields, so no read-modify-write
        # touches `meta.json`.
        #
        # The LANE is part of that identity: `capture_key` is content-derived
        # and the lane is not part of the content, so without it a lane upgrade
        # landing inside the POST window was cancelled and the lane stranded
        # (reachable in the shipped topology — claude-hooks/session-start.sh
        # backgrounds this drain).
        fresh_turns = read_spool_turns(root, sid)
        fresh = read_spool_meta(root, sid)
        if (fresh is not None
                and content_digest(fresh_turns) == posted_digest
                and _same_spool_route(meta, fresh)
                # #7708: normalised on BOTH sides, like the skip clause — the
                # wire carried the NORMALISED lane (`posted_lane`), so a raw
                # stored falsy/foreign value could never equal it and the CAS
                # would never stamp `filed_key` (the re-POST loop).
                and _normalise_lane(fresh.get("capture_lane")) == posted_lane
                # Normalised on BOTH sides of the CAS, for the same reason as the
                # skip clause above: `posted_stamp` is what the WIRE carried
                # (normalised), so the raw disk value can never equal it.
                and _finite_instant(fresh.get("client_captured_at")) == posted_stamp):
            # #16627: reconcile the meta to the content the CAS just proved is
            # on disk and accepted. A pending marker whose digest is not the
            # one filed is a Phase-1 replacement whose log replace never
            # landed; a STALE digest/key with no marker is a crash-after-append
            # (#7708) whose meta write never landed. In both cases leaving the
            # old digest/key would mis-file the entry under the old identity
            # (keeping a pending marker keeps `_entry_is_filed` false and
            # re-POSTs this content on every drain; a stale key makes the next
            # snapshot re-POST it too).
            fresh["content_digest"] = posted_digest
            fresh["capture_key"] = posted_key
            fresh["turns_count"] = len(fresh_turns)
            fresh.pop("pending_digest", None)
            fresh["filed_key"] = posted_key
            # OMIT the key for a lane-less filing rather than writing `null`: the
            # TS leg's `readSpoolEntry` is a raw `JSON.parse`, so it would see
            # `null` where its own writer leaves `undefined`, and its strict
            # `===` would then bypass the skip and re-POST a Python-filed entry
            # (a cross-leg amplification in a directory the two legs share).
            if posted_lane:
                fresh["filed_lane"] = posted_lane
            else:
                fresh.pop("filed_lane", None)
            # #3516 §B: record the stamp the 2xx actually carried, and OMIT the
            # key (rather than writing `null`) when the wire carried none — the
            # same cross-leg rule as `filed_lane` above, because the TS leg's
            # `readSpoolEntry` is a raw `JSON.parse` whose strict `===` would
            # otherwise see `null` where its own writer leaves `undefined` and
            # re-POST a Python-filed entry.
            if posted_stamp is not None:
                fresh["filed_stamp"] = posted_stamp
            else:
                fresh.pop("filed_stamp", None)
            fresh["filed_at"] = datetime.fromtimestamp(
                now_ms / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            fresh["attempts"] = 0
            fresh["next_attempt_at_ms"] = 0
            if not isinstance(outcome, _ReadConfirmation):
                if _has_source_identity(fresh_turns):
                    fresh["origin_sensitive"] = True
                else:
                    fresh.pop("origin_sensitive", None)
                fresh.pop("terminal_failure", None)
                fresh.pop("policy_stop", None)
                fresh.pop("rejected_key", None)
                fresh.pop("rejected_failure", None)
            # #12379: the DURABLE half of the trace, written in the same CAS as
            # `filed_key` so it describes the content that was actually filed.
            # Set-only-when-present (the same omit-rather-than-write-null rule
            # `filed_lane`/`filed_stamp` follow for the TS leg's strict
            # comparison).
            #
            # ⛔ An UNINFORMATIVE body never clears it. A re-capture of this
            # session cannot resolve the state: the server's re-capture gate
            # requires a RECORDED failure (`prior_capture_ok is False`), so a
            # session whose outcome is NULL replays and answers `replayed` — a
            # body that says "already captured", not "recorded how extraction
            # ended". Treating that as evidence of a recorded outcome deleted the
            # only trace, on the routine resume/clear/compact path, while the
            # condition provably persisted (measured in review: marker set →
            # replay filing → marker gone, `filed_key` set).
            #
            # ⛔ But a body that DOES settle the ending is evidence, and keeping
            # the marker over it is the alert-fatigue failure the health line
            # exists to avoid: `confirmed: filed` means the server imported the
            # turns (so extraction ran), and `confirmed: unextracted` means the
            # confirmation read matched the posted turns and saw no extracted
            # points — ⚠️ NOT positive proof that a recorded outcome exists (an
            # absent `extraction` block reads `None` and opens the same verdict;
            # `_extraction_verdict` does refuse to fire on an explicit `False`
            # since #12374), but
            # enough, on #12379's accepted decision, that the session is no longer
            # reported "unknown". Either way a marker left standing would make
            # `session health` report a permanent false alarm until the entry is
            # evicted. So the marker is CLEARED by a settled verdict and only by
            # one (:func:`outcome_recorded`). What remains after that is the case
            # nothing on the client can resolve — no later filing at all — which
            # is why the health line states it HISTORICALLY ("have NO recorded
            # extraction outcome at the time") rather than as a live claim.
            #
            # A CAS miss leaves the entry unfiled and unstamped: its content was
            # not what this POST carried, so the next pass re-posts it and that
            # attempt's own outcome stamps it.
            if unrecorded:
                fresh[UNRECORDED_OUTCOME_KEY] = UNRECORDED_OUTCOME_VALUE
            elif outcome_recorded(outcome.body):
                fresh.pop(UNRECORDED_OUTCOME_KEY, None)
            if (not unrecorded and fresh.get("harness") == "pi"
                    and fresh.get("transcript_path") and isinstance(outcome.body, dict)):
                _remember_pi_receipt(fresh, outcome.body, posted_key)
            _write_meta(root, fresh)
        elif isinstance(outcome, _ConfirmedWhileDisabled) and fresh is not None and not _entry_is_filed(fresh):
            # The prior chat was confirmed durable by GET, but the POST returned
            # policy 409 and a newer edit landed on disk meanwhile — park the new
            # edit under the standing policy instead of counting it filed.
            policy_conflict = {
                "code": CAPTURE_RECORDING_DISABLED_CODE,
                "status": 409,
                "terminal": True,
                "detail": outcome.detail,
            }
            summary.conflict = policy_conflict
            summary.conflict_refusals += 1
            summary.conflict_record = policy_conflict
            summary.discarded.append(_quarantine_entry(
                root, meta, DISCARD_HTTP_REJECTED,
                f"HTTP 409 code={CAPTURE_RECORDING_DISABLED_CODE}: "
                "changed capture parked while prior chat read-confirmed",
                now_ms,
                code=CAPTURE_RECORDING_DISABLED_CODE,
            ))
            return
        # else: the posted content WAS filed; the entry keeps the newer turns
        # and stays unfiled, so they are re-posted next time.
        #
        # Clear the capture-failure breadcrumb AFTER the CAS `_write_meta` so
        # `_mark_transcript_failure_recovered` (which re-reads spool meta under
        # `breadcrumb_lock`) linearizes with `filed_key`: either recovery sees
        # unfiled meta and stamps `recovered_capture_key` before this clear
        # runs, or recovery sees `filed_key` already persisted and unlinks it.
        _clear_breadcrumb_for(meta.get("harness"), sid, posted_key=posted_key)
        summary.filed += 1
        return
    if not may_keep_entry(outcome.status, outcome.detail):
        # TERMINAL, NEVER DESTRUCTIVE (#7708). A ``permanent`` refusal is a
        # *filing* failure, not a *capture* failure: ``_quarantine_entry``
        # records the refusal and marks the entry terminal while KEEPING the
        # turn log — ``_discard_entry`` here used to unlink the only copy.
        #
        # The question asked here is the CLASS's (#5051), not
        # ``classify_failure``'s: a ``policy`` refusal (401/403/407 — a
        # suspended org, a rotated key) is NOT terminal, so the entry is kept
        # and retried once the caller fixes the credential or the org state
        # (#4895). Only a genuinely unrecoverable refusal (#422, #400, …)
        # terminalises.
        summary.discarded.append(_quarantine_entry(
            root, meta, DISCARD_HTTP_REJECTED,
            f"HTTP {outcome.status if outcome.status is not None else 'none'}: "
            f"{outcome.detail or 'permanent client error'}",
            now_ms,
            posted_key=posted_key,
            posted_digest=posted_digest,
        ))
        return
    quota = quota_refusal(outcome)
    if quota is not None:
        # agent-infra#2100: a QUOTA refusal is NAMED, not merely counted as ``deferred``. A 402
        # is the org's graph allowance (or the server's own 402 category) — a
        # state no amount of retrying clears, so it is what turns the backlog
        # into ``capture: BLOCKED (n queued, 402 quota)``.
        summary.quota = quota
        summary.quota_refusals += 1
    capacity = capacity_refusal(outcome)
    if capacity is not None:
        # #14350 (D1): THE BOX, NOT THE ENTRY. Nothing below runs.
        #
        # This is the whole convergence fix in three lines. Charging a capacity
        # refusal to the entry is what made the backlog feed itself: one
        # saturated pass charged EVERY pending entry, and `backoff_delay` is
        # exponential (30 s → 6 h), so the spool's whole population drifted out
        # of the attempt window and `attempts` reached 10–17 on a 908-entry
        # backlog (#14342 §7.3). The refusal says only that eight captures are
        # in flight on this box right now; the spool's bytes are exactly as
        # fileable as they were one millisecond ago.
        #
        # So: no `attempts` increment, no `next_attempt_at_ms`, no write at all
        # to this entry — and the PASS STOPS (`flush_spool` reads
        # `capacity_stopped` after this returns). Stopping matters as much as
        # not charging: the remaining entries are all refused by the same
        # condition, so attempting them buys nothing and spends one server-side
        # refusal each (which `/health` counts as `capture_capacity_saturated`).
        summary.capacity = capacity
        summary.capacity_stopped = True
        summary.capacity_refusals += 1
        summary.deferred += 1
        _count_refusal(summary, capacity.get("code") or CAPTURE_CAPACITY_CODE)
        return
    conflict = conflict_refusal(outcome)
    if conflict is not None:
        # #14700: A CONFLICT IS NAMED — AND IT DOES NOT STOP THE PASS.
        #
        # ⛔ WHICH 409 IS WHICH, split here so this comment stops contradicting
        # the record arm (a review finding): the IN-FLIGHT duplicate is about THIS
        # entry — two producers filing the same session id (#3713), which the
        # winner clears in ~30 s — so it says nothing about the box and stopping
        # the pass for it would turn one racy session into a stalled backlog. The
        # UNTYPED 409 may be the org's "recording is disabled" policy, which IS
        # box-wide (it refuses the entries behind it too, which is exactly why it
        # is also recorded — `_is_recordable_conflict`) but is still not a reason
        # to stop: a later pass files the queue the moment the policy is lifted.
        # Either way the entry keeps the normal per-entry deferral below
        # (attempts++, backoff armed, bytes kept), which is charged like every
        # refusal that is about an entry and NOT like a capacity refusal (which is
        # charged to nobody).
        #
        # ⛔ WHOSE DECISION IS WHICH, stated because an earlier draft of this
        # comment credited the wrong record. The KEEP-AND-RETRY disposition is
        # #5051/#7708's (`capture_receipts.capture_outcome`: every 409 is
        # `retryable`, and a capture is never destroyed because recording was
        # briefly off — the `classify_failure` docstring carries the reasoning).
        # THIS change's own decision is narrower and worth naming: the 409 gains
        # a class, a label on every line, and — for the one class no wait clears —
        # a durable record; its retry policy is untouched.
        #
        # What the label buys: until this, a 409 landed in the same anonymous
        # `deferred` count as a 429 — the drain's summary said `filed 0, deferred
        # N` for both, `status.json` named neither, and the measured
        # capture-retry line was `HTTP 409 retry_after=30s` with no `code` at all.
        # `conflict['code']` is ALWAYS present, so that shape cannot recur.
        summary.conflict = conflict
        summary.conflict_refusals += 1
    # Re-read before the backoff write-back for the same reason as the CAS
    # above: never clobber newer turns written while the POST was in flight.
    pending = read_spool_meta(root, sid) or meta
    if _entry_is_filed(pending):
        # A CONCURRENT flush already filed this exact content while our POST was
        # in flight. Re-arming the backoff here would attach a window to content
        # that was never refused — and since `write_spool_entry` now CARRIES the
        # window, the next turn's NEW content would inherit it and wait up to
        # RETRY_MAX (6 h) with no attempt behind it (#4714 cycle-7 review).
        summary.skipped += 1
        # #14700: a conflict whose content a peer filed RESOLVED inside this pass.
        # Counted conflict-scoped, so the drain line can say "skipped" instead of
        # promising a retry that will never be attempted.
        if conflict is not None:
            summary.conflict_skipped += 1
        return
    if conflict is not None and conflict["terminal"]:
        # #14700: THE POLICY 409 — the ONE conflict on this route that no client-side
        # wait clears.
        #
        # ⛔ WHY THIS ARM EXISTS AT ALL, given the comment above says the retry is
        # untouched. It still is, for every 409 the CLIENT cannot resolve:
        # `capture_receipts.capture_outcome` keeps every 409 `retryable`, and it
        # must, because an untyped 409 may be #3129's in-flight race. What changed
        # is that the server now TYPES both arms
        # (`hosted_api._capture_recording_disabled_body`), so "recording is off for
        # this org" stopped being an inference from a missing field and became a
        # code this leg can read.
        #
        # ⛔ AND THE BRANCH IS THE CODE, not "any 409 that is not the in-flight one":
        # the ONE typed policy code terminates, while EVERY other 409 — the typed
        # in-flight race, and an UNTYPED 409 (`capture_state_conflict`: a server older
        # than the typed body, a proxy, or a future arm this client has never seen) —
        # keeps the ordinary retry. Stating it as "not the in-flight one" would
        # terminalise the untyped race that #3129 protects, which is the capture
        # stranded behind a false "not retried" this arm must never create. Taken
        # ABOVE the shared status table, so the table's parity across both legs and
        # over the whole status space is not disturbed by it.
        #
        # ⛔ TERMINAL IS NOT DESTRUCTIVE: `_quarantine_entry` writes the ledger
        # record FIRST, then marks the entry `terminal_failure` and KEEPS the turn
        # log (#7708 — the bytes on disk may be the only copy).
        # `--retry-terminal` re-arms it the moment recording is switched back on,
        # so nothing is lost; what is dropped is a PER-ATTEMPT charge on a condition
        # no wait can lift — the entry used to be re-charged on every later drain that
        # found it past its own (doubling, saturating) window, with nothing to
        # terminalise it, and is now charged once, by `_quarantine_entry`. That one
        # window is kept by the AUTOMATIC re-arm (`reset_backoff=False`) and ZEROED
        # by `--retry-terminal`, which is what makes it retry now — and the
        # mislabelling that made an operator read an org policy as a quota story.
        #
        # ⛔ AND IT SITS **BELOW** THE `_entry_is_filed` RE-READ, not above it
        # (review finding): a conflict whose content a concurrent flush filed
        # inside our POST window RESOLVED, and the box is not "blocked" — the same
        # rule the deferred conflict states for `conflict_record`. Deciding here
        # also means a peer-filed entry gets no spurious ledger record and no
        # `terminal_failure` marker for content that is already on the server.
        summary.conflict_record = conflict
        message = _parsed_refusal_message(conflict.get("detail") or "")
        summary.discarded.append(_quarantine_entry(
            root, meta, DISCARD_HTTP_REJECTED,
            f"HTTP 409 code={conflict['code']}: "
            f"{message or 'session recording is disabled for this org'}"
            " — not retried; recording-off is an org policy no wait clears"
            " (re-arm with 'tortoise session drain --retry-terminal')",
            now_ms,
            # The CLASS beside the marker, so a later pass can re-arm exactly these
            # entries once a capture files — see `rearm_policy_parked_entries`.
            # `reason` cannot carry it: it stays the ledger's discard class
            # (`http_rejected`), which is what `read_discards` and the rehearsal
            # grade on.
            code=conflict["code"],
            posted_key=posted_key,
            posted_digest=posted_digest,
        ))
        return
    pending["attempts"] = _attempts(meta) + 1
    pending["next_attempt_at_ms"] = now_ms + backoff_delay(pending["attempts"]) * 1000
    _write_meta(root, pending)
    summary.deferred += 1
    # #14700: the RECORDABLE conflict is decided HERE, not in the arm above, and
    # the position is the point (review findings on this change): a conflict whose
    # content a concurrent flush filed took the `skipped` branch and RESOLVED
    # inside the pass, so it must not become the box's durable state — the same
    # rule `capacity_stopped` states for its own arm.
    #
    # ⛔ AND THE CLASS IS DECIDED STRUCTURALLY, never by prose (#4614). Two members
    # of this route are indistinguishable by status alone, and only one of them is
    # the box's problem:
    #   * the IN-FLIGHT race — always advertises a wait, in the body (`retry_after:
    #     30`, #14704's typed body) or in the `Retry-After` header (the pre-#14704
    #     shape, which `PostOutcome.retry_after_s` carries for exactly this);
    #   * an UNTYPED `409` with NO wait anywhere — on this route that is the org's
    #     "recording is disabled" policy, which no retry clears.
    # So: record a conflict only when the code is not the in-flight class AND
    # neither body nor header advertised a wait. The residual (a `409` with neither
    # a code nor a wait anywhere) is stated in `_is_recordable_conflict`'s docstring,
    # with the reason it is the fail-closed direction.
    if conflict is not None:
        summary.conflict_deferred += 1
        if summary.conflict_record is None and _is_recordable_conflict(conflict):
            summary.conflict_record = conflict
    # #14700: NAME the deferral on the pass summary — total by construction
    # (`refusal_code` has no `None` arm), so a deferral can never be counted
    # without a label.
    _count_refusal(
        summary,
        conflict["code"] if conflict is not None
        else refusal_code(outcome.status, outcome.detail),
    )
    return


def _write_meta(root: Path, meta: dict) -> None:
    with contextlib.suppress(OSError):
        _atomic_write(_meta_path(root, meta["session_id"]),
                      json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
