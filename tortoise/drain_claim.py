"""#14350 (D1 of #14342) — ONE drainer per spool: the drain's cross-process claim.

The defect this closes: **every `SessionStart` backgrounds a drain**, `SessionEnd`
takes a final flush, `agent_end` takes another, `store_sync`'s sweep drains the
spool as one of its legs, and `tortoise session drain` can be run by hand — so on
a busy box N drains run at once, and each one POSTs into the SAME server-side
capture ceiling (``hosted_api._CAPTURE_MAX_IN_FLIGHT`` = 8). The measured shape
(#14342, handoff §7.3): a 908-entry spool, retry ``attempts`` clustering 10–17,
and a live refusal ``{"code":"capture_capacity_saturated","in_flight":8,
"limit":8,"retry_after":30}``. Every entry retries against one ceiling, so the
backlog feeds itself.

Raising the ceiling is explicitly NOT the fix (it moves the contention). The fix
is that **only one process drains a given spool at a time**, which is what this
module provides: an exclusive claim on ``<spool>/drain.claim``.

## Why a lease, and not a bare lockfile

Both alternatives were rejected on their known failure modes — the same two the
issue names ("a stale claim vs an operator running two"):

* **flock(2)** (``fcntl.flock``) is the strongest primitive on POSIX and the
  kernel releases it when the holder dies — but the spool is shared by TWO legs
  and one of them is **TypeScript**, which has no ``flock`` in its stdlib. A lock
  the Pi leg cannot take is a lock the Pi leg ignores, and a shared lock one leg
  ignores is not a lock. (It would also need an extra open fd per pass, and
  ``flock`` is advisory across NFS in ways this spool does not need to reason
  about.)
* **a configuration promise** ("run exactly one drainer service") has no
  mechanical enforcement at all, and the hook that fires the drain is installed
  per harness by ``hook_install`` — there is no single place to configure.

So the claim is a **lease**: an atomically-created record carrying the holder's
identity, refreshed by the holder, and **stale the moment its holder is provably
gone OR its lease expires** — which is precisely the issue's requirement that "a
stale claim is re-verifiable, not a permanent block".

## The three staleness rules (all fail-closed toward NOT stealing)

1. **Unattributable** — unreadable, not an object, no usable ``expires_at``: the
   claim cannot be honoured (nothing says when it ends) and cannot be trusted
   either. Treated as stale. A claim file is written complete before it is
   visible (see below), so this only ever describes corruption or a foreign file.
2. **Expired** — ``now >= expires_at`` (``expires_at`` is MILLISECONDS on disk,
   ``now`` is seconds — the predicate does the conversion). This is the ONLY rule that applies to a
   claim written on another host (a copied spool): this box cannot check that
   host's pids.
3. **Dead holder** — same ``host`` AND same ``boot_id`` (a rebooted box can
   reuse a pid, and a reused pid is not the holder): ``os.kill(pid, 0)`` says the
   process is gone. ``EPERM`` means "exists, not ours" — alive. Any other
   ``OSError`` is *unprovable*, which is read as ALIVE: the cost of honouring a
   dead claim is one skipped pass (the next one takes it), while the cost of
   stealing a live one is two drainers — the exact defect this module exists to
   remove.

## Atomicity (why ``os.link`` and not ``rename``)

``rename`` REPLACES an existing target, so two processes both "create" the claim
and both think they own it. ``link`` fails with ``EEXIST`` when the target is
there and is atomic when it is not, and — unlike plain ``O_CREAT|O_EXCL`` — the
target becomes visible **with its full content**, because the content is written
to a temp file first. That closes the window where a reader sees a zero-length
claim and reads it as corrupt (rule 1) while the holder is mid-write.

## Renewal, release, and ownership

The holder refreshes ``expires_at`` before each attempt (a cheap write, amortised
by ``renew_if_due``) so a live-but-slow pass is never mistaken for a dead one.
``release`` and the staleness takeover both compare-and-delete: a claim whose
content no longer matches what was judged stale (or no longer carries OUR
``token``) is left alone, so a slow holder can never delete its SUCCESSOR's
claim — only the release of a claim it still owns is a release.

The TTL is derived, not chosen for comfort (see :data:`DEFAULT_TTL_S`).

One spool, two legs, ONE protocol: ``tortoise/pi-hooks/tortoise-capture.ts``
implements the same file with the same fields and the same three rules. Anything
that changes here must change there — a divergence between the legs on this file
would be invisible (each leg would take its own claim) and would restore the
defect silently.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import secrets
import socket
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

#: The claim file, in the spool ROOT — never ``entries/``, so it is invisible to
#: the spool's own accounting (`_entry_bytes`, `prune_spool`, `_scan_spool`),
#: exactly like ``status.json``. A file inside ``entries/`` would be counted as
#: spool occupancy forever and could push a box over a ceiling.
CLAIM_NAME = "drain.claim"

#: Bumped only if a field's MEANING changes. A record whose version is unknown
#: is unattributable (staleness rule 1), never assumed compatible.
#:
#: ⛔ v2 = the timestamps are MILLISECONDS (see `TIMESTAMP_UNIT_MS`). v1 wrote
#: SECONDS here while the Pi leg wrote milliseconds, so each leg read the other's
#: live claim as long expired and STOLE it — two drainers, which is the defect
#: this whole module removes (found in review, measured across processes: a live
#: Python claim read `stale` to the real TypeScript predicate). Bumping the
#: version is what makes a surviving v1 record SAFE: rule 1 treats it as
#: unattributable, so it is reclaimed by lease rather than misevaluated by 1000x.
#: Generation 33 has not shipped, so both legs move together.
CLAIM_VERSION = 2

#: The claim's on-disk timestamps are milliseconds since the epoch. Both legs must
#: agree — `Date.now()` is ms in the Pi leg, `time.time()` is SECONDS in Python,
#: and the mismatch is silent — so the unit lives in ONE named constant that both
#: write through and a cross-leg test pins.
TIMESTAMP_UNIT_MS = 1000.0

#: How long a claim stays valid without a refresh — DERIVED from the transport,
#: not chosen for comfort. The longest single step a live drain can spend between
#: refreshes is ONE POST, whose transport bound is 30 s
#: (``__main__._session_post`` → ``urlopen(req, timeout=30)``), plus the local
#: read/digest/CAS work on the entry being filed (sub-millisecond typical, ~150 ms
#: at the 16 MB ``SPOOL_MAX_ENTRY_BYTES`` bound). 4x that bound (120 s) leaves a
#: full order of magnitude of slack for a pre-empted process, while still making a
#: SIGKILLed drainer's claim reclaimable inside two minutes — the failure mode a
#: lease exists to bound.
DEFAULT_TTL_S = 120.0

#: Refresh when this fraction of the TTL has elapsed. A third: two refresh
#: opportunities remain before expiry if one write is lost, so a single failed
#: write cannot cost the claim.
RENEW_FRACTION = 3.0

#: A second acquisition attempt is allowed after a successful takedown, because
#: the takedown-and-create pair is not atomic (it is a compare-and-delete
#: followed by a link). Two ticks, then give up: the caller's pass is
#: best-effort, and the next hook fire retries.
ACQUIRE_ATTEMPTS = 2

#: An unresolved-takedown marker older than this has outlived every lease it was
#: honouring; mirrors `capture_spool._sweep_stale_temp_files`'s default bound so
#: the acquire-path block cannot outlive the sweeper that would collect it.
_UNRESOLVED_MARKER_MAX_AGE_S = 300.0

#: The JS Date range (ms) and JS safe-integer bound — the holder line formats the
#: SAME sentence on both legs, so both apply the same numeric bounds before
#: formatting a pid or a lease clock (#14508 follow-up).
_MAX_JS_DATE_MS = 8.64e15
_MAX_SAFE_PID = (1 << 53) - 1

#: The four answers a :meth:`DrainClaim.reclaim` can give. A BOOLEAN could not:
#: a failed refresh WRITE and a real peer takeover both stop the pass, and
#: collapsing them told the operator "a peer took it over" for a cause nothing
#: observed (#14518 follow-up), while answering "still ours" let the pass
#: RESUME draining on an EXPIRED on-disk lease a contender may already take.
RECLAIM_REARMED = "rearmed"       # a fresh lease was published
RECLAIM_HELD = "held"             # write failed, restored lease still OURS + unexpired
RECLAIM_TAKEOVER = "takeover"     # the record is not ours (a peer owns it)
RECLAIM_WRITE_FAILED = "write_failed"  # ours, but expired and could not be refreshed


def reclaim_succeeded(outcome: str) -> bool:
    """Whether a :meth:`DrainClaim.reclaim` answer lets the pass continue."""
    return outcome in (RECLAIM_REARMED, RECLAIM_HELD)


def claim_path(root: Path) -> Path:
    """``<spool>/drain.claim`` — the ONE definition of the path."""
    return Path(root) / CLAIM_NAME


def _boot_id() -> str | None:
    """This boot's identifier, or ``None`` where the platform has none.

    ``/proc/sys/kernel/random/boot_id`` is Linux-only. Absent (macOS, a
    container without /proc), the pid-liveness rule is skipped and only the
    lease governs — which is the SAFE degradation: rule 2 still bounds a dead
    holder's claim, and rule 3 can never fire on a reused pid it cannot
    disambiguate.
    """
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _host() -> str:
    try:
        return socket.gethostname() or "unknown"
    except OSError:  # pragma: no cover — a host with no hostname
        return "unknown"


def pid_alive(pid: object) -> bool:
    """Is ``pid`` a live process on THIS box? Unprovable reads as alive.

    ``PermissionError`` (EPERM) means the process EXISTS and belongs to someone
    else. Every other ``OSError`` — and ``OverflowError`` (review: a corrupt
    record's enormous numeric pid made `os.kill` raise out of `acquire` /
    `claim_is_stale` while the Pi leg answered "alive") — leaves the question
    unanswered, and the answer that cannot create a second drainer is "alive".
    """
    value = _pid_value(pid)
    if value is None or value <= 0:
        return True
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError, OverflowError):
        return True
    return True


def _pid_value(value: object) -> int | None:
    """``value`` as an integer pid, or ``None``.

    JSON ``4242.0`` decodes to a float in Python but to the number 4242 in JS, so
    both legs must read the SAME holder and apply the SAME dead-holder rule to an
    integral float (#14508 follow-up): an integral finite float counts as that
    integer.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _finite(value: object) -> float | None:
    """``value`` as a finite float, or ``None`` (total over junk/NaN/bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        # A JSON integer outside float range (10**400) is not a usable timestamp:
        # return None (omit the lease / unattributable) instead of raising, matching
        # JS `JSON.parse` -> Infinity | non-finite (#14508 follow-up).
        return None
    return number if math.isfinite(number) else None


def claim_is_stale(
    record: object,
    *,
    now_s: float,
    host: str | None = None,
    boot_id: str | None = None,
    alive: Callable[[object], bool] = pid_alive,
) -> bool:
    """The three staleness rules, as one TOTAL predicate.

    ``record`` is the PARSED claim (``None`` when the file could not be read as
    a JSON object). ``host``/``boot_id`` are THIS box's; passing ``None``
    disables the pid rule (the caller cannot check it). Nothing here mutates the
    spool, so it is the seam every staleness test pins, and the reader the
    takeover path uses to decide whether it may delete.
    """
    if not isinstance(record, dict):
        return True  # rule 1: unattributable
    # Rule 1 also covers a record whose VERSION this build does not know: a
    # future format must never be interpreted by today's semantics (the trait a
    # version field exists for) — it is re-verifiable by expiry instead.
    if record.get("version") != CLAIM_VERSION:
        return True
    expires = _finite(record.get("expires_at"))
    if expires is None:
        return True  # rule 1: nothing says when it ends
    if now_s * TIMESTAMP_UNIT_MS >= expires:
        return True  # rule 2: expired (the only rule for a foreign host)
    if host is None:
        return False
    if record.get("host") != host:
        return False  # rule 2 only — this box cannot check that host's pids
    recorded_boot = record.get("boot_id")
    if recorded_boot and boot_id and recorded_boot != boot_id:
        return True  # rule 3, rebooted: the recorded pid is not the holder
    pid = _pid_value(record.get("pid"))
    # rule 3: the holder is gone (an unusable `pid` is not a holder fact — fall through)
    return pid is not None and pid > 0 and not alive(pid)


def read_claim(root: Path) -> dict | None:
    """The parsed claim, or ``None``. The SURFACE (`session drain`, health, tests).

    ⛔ READS GO THROUGH :func:`_read_raw`, which is ``lstat``-gated, and that is the
    same gate the Pi leg's ``readDrainClaim`` carries. This function used to call
    ``Path.read_text()`` directly — so it BLOCKED FOREVER on a FIFO or a socket at
    the claim path (measured: killed at 8 s, no return) while the TypeScript twin
    answered in ~0 s, and it is what ``renew``, :func:`_claim_still_ours` and
    :func:`holder` actually call, i.e. the drain, the health line and every
    ``session drain`` on the box (#14423 review, P1: the earlier FIFO fix landed
    only on `acquire`'s path).
    """
    raw = _read_raw(claim_path(root))
    if raw is None:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _read_raw(path: Path) -> bytes | None:
    """The claim file's bytes, or ``None`` when they cannot be had.

    ⛔ ``lstat`` FIRST: reading a FIFO or a socket BLOCKS until a writer appears, so
    a corrupt object at the claim path used to hang the drain, ``renew``, ``holder``
    and every health surface FOREVER (measured: a FIFO never returned; review
    finding). Only a REGULAR file is ever read, and a non-regular object answers
    ``None`` immediately — which the caller then handles as "unreadable", never as
    "read these bytes".
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        return path.read_bytes()
    except OSError:
        return None


def _object_is_regular(path: Path) -> bool | None:
    """Whether ``path`` is a REGULAR file: ``True``, ``False``, or ``None``.

    :func:`_read_raw` answers ``None`` for a non-regular object AND for a regular
    file whose read failed, and those two facts must not be collapsed when the
    question is "may I delete this?" (#14480 review, F3). ``lstat`` still succeeds
    for a regular file this process cannot read (it needs search permission on the
    directory, not read permission on the file), so this is the discriminator.

    ⛔ THREE ANSWERS, NOT A BOOLEAN (review follow-up to #14508): an ``lstat`` that
    fails with a metadata error (``EIO``/``EMFILE``/``EACCES``) is **not evidence
    of the object's type**, and the boolean version answered ``False`` for it — so
    a read error followed by a transient metadata error read as "not a claim
    record" and `unlink`ed the only copy of a regular claim. ``False`` is returned
    ONLY for a positive ``lstat`` answer that the object is not regular, or for
    ``ENOENT`` (nothing left to preserve); ``None`` means UNKNOWN and is handled
    like a possible regular claim (honour it, never unlink).
    """
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return None


class _TakedownUnresolved:
    """``_takedown``'s THIRD answer: a possible live claim it could NOT put back.

    When the read-back fails and :func:`_restore_quarantine` answers ``False``,
    the object is preserved in the quarantine and the claim path may be VACANT.
    The caller must FAIL CLOSED: a ``None`` here would read as "a peer moved it
    first", and ``acquire``'s retry would immediately win the vacant name with
    create-if-absent — a successor beside the unresolved claim, the interleaving
    #14508 tracks (review follow-up).
    """
    __slots__ = ("quarantine",)

    def __init__(self, quarantine: Path) -> None:
        self.quarantine = quarantine


class _TakedownRestored:
    """``_takedown``'s answer when an unreadable possible-live claim was RESTORED.

    Distinct from ``None`` (already gone, or a positively non-regular object was
    removed) so `reclaim` can classify the RESTORED record — ours? unexpired? —
    instead of blaming a peer takeover for a read-back failure whose restore
    SUCCEEDED (#14508 follow-up).
    """
    __slots__ = ()


_TAKEDOWN_RESTORED = _TakedownRestored()


class _TakedownUnmoved:
    """``_takedown``'s answer when the claim could not be MOVED aside (a rename
    error other than ENOENT). The record is still at ``path`` untouched, so callers
    that classify ownership (``reclaim``) must read it rather than report a peer
    takeover (#14508 follow-up)."""
    __slots__ = ()


_TAKEDOWN_UNMOVED = _TakedownUnmoved()


def _owned_quarantine(path: Path, raw: str) -> Path | None:
    """The protocol-owned quarantine entry a marker payload names, or ``None``.

    ⛔ A MARKER'S PAYLOAD IS UNTRUSTED INPUT (review): age-cleanup must never
    unlink a path it merely READ from a corrupt marker (an unrelated file the drain
    process can write, or a path outside the spool). Only a DIRECT child of the
    spool root carrying one of this module's own quarantine prefixes is accepted;
    anything else is ignored — never deleted — and the marker itself stays bounded
    by its own age.
    """
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.parent != path.parent:
        return None
    name = candidate.name
    if not (name.startswith(f"{path.name}.tmp-take-")
            or name.startswith(f"{path.name}.tmp-clear-")):
        return None
    return candidate


def _unresolved_quarantine_present(path: Path) -> bool:
    """Whether an ACTIVE unresolved-takedown marker sits in the spool root.

    :func:`_mark_unresolved` writes one when a takedown moved a possible live
    claim aside and could not put it back while the claim path was vacant
    (#14508 follow-up). While it exists, ``acquire`` fails CLOSED: a contender
    must not win the vacant name beside a claim whose bytes are preserved in the
    quarantine. A normal in-flight takedown (``*.tmp-take-*``) does NOT write a
    marker — the CAS window it opens is one a peer is meant to win.

    An unlistable root answers ``False`` here deliberately: the write path that
    follows reports it as :class:`DrainClaimUnavailable` (run UNCLAIMED and say
    so), which is the documented behaviour for a root that cannot hold a claim.

    ⛔ BOUNDED, NOT PERMANENT (review): a marker whose quarantine file is gone
    proves nothing is preserved any more, and one older than
    :data:`_UNRESOLVED_MARKER_MAX_AGE_S` (the scratch sweeper's own bound) has
    outlived every lease it was honouring — the sweeper runs only on the capture
    WRITE path, so a box with a backlog and no new captures would otherwise be
    blocked forever by a marker nothing collects. At that point the marker (and
    its quarantine) are dropped and the block ends.
    """
    try:
        entries = list(path.parent.iterdir())
    except OSError:
        return False
    now = time.time()
    for entry in entries:
        if not entry.name.startswith(f"{path.name}.tmp-unresolved-"):
            continue
        try:
            lst = entry.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True  # cannot even lstat it: keep honouring it (fail closed)
        # ⛔ A MARKER MUST BE A REGULAR FILE (review): a FIFO at a marker name would
        # block any read forever and a dangling symlink would otherwise hold the
        # drain indefinitely on the lstat error below. Non-regular objects in the
        # marker namespace are removed as OBJECTS (unlink, never following a link)
        # and skipped — the same rule the claim path's clear applies.
        if not stat.S_ISREG(lst.st_mode):
            with contextlib.suppress(OSError):
                os.unlink(entry)
            continue
        fresh = now - lst.st_mtime <= _UNRESOLVED_MARKER_MAX_AGE_S
        quarantine: Path | None = None
        try:
            quarantine = _owned_quarantine(path, entry.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            quarantine = None
        gone = quarantine is not None and not os.path.lexists(quarantine)
        if not fresh or gone:
            with contextlib.suppress(OSError):
                entry.unlink()
            if quarantine is not None and not fresh:
                with contextlib.suppress(OSError):
                    os.unlink(quarantine)
            continue
        return True
    return False


def _mark_unresolved(path: Path, quarantine: Path) -> Path | None:
    """Leave the fail-closed marker :func:`_unresolved_quarantine_present` reads.

    Matches the scratch sweeper's ``*.tmp-*`` glob (so nothing outlives the
    process forever) but is NOT a ``.tmp-take-`` name: an ordinary takedown must
    not block the peer that wins its CAS window. Best effort — a filesystem that
    refuses this create will also refuse the next contender's ``link``.

    Returns the marker path when it was created, or ``None``.
    """
    marker = path.with_name(
        f"{path.name}.tmp-unresolved-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        with open(marker, "x", encoding="utf-8") as fh:
            fh.write(f"{quarantine}\n")
    except OSError:
        return None
    return marker


def _clear_marker(marker: Path | None) -> None:
    if marker is not None:
        with contextlib.suppress(OSError):
            marker.unlink()


def claim_path_unreadable(root: Path) -> bool:
    """Whether a REGULAR file sits at the claim path that this process cannot READ.

    This is the one arm that blocks the drain PERMANENTLY. A regular claim file we
    cannot read is HONOURED, never taken over (see :func:`acquire`): a transient local
    error and a mode `000` file are indistinguishable, so "unprovable reads as ALIVE"
    is the fail-closed answer. The consequence is that every pass returns
    ``held_by_claim`` with NO holder identity, ``holder()`` cannot name a pid, nothing
    is attempted, and the spool stops moving until a human looks — and until now
    nothing told the human. The operator line said ``capture: DRAINING (n queued)``,
    which describes a working drain: the residual's justification ("blocks the drain
    until a human looks") had no surface to be looked AT (#14480 review, P2).

    ⛔ A LIVE PROBE, NOT A DURABLE FACT, and that is deliberate. The other claim-axis
    fact (`claim_unavailable`) is a statement about a PAST pass, so it has to be
    recorded; this one is a property of the spool root at READ time, so the health
    line can simply ask. Probing cannot go stale: the line stops saying it the moment
    the file is cleaned up or its mode is fixed, with no clearing arm, no carry-forward
    arm, and no way for a dead lock (pid recycled, lease long expired) to keep the
    warning alive. It also costs nothing on a healthy box — `lstat` says "not a regular
    file" or the `open` succeeds, and no bytes are ever read.

    Only a REGULAR file is opened (`lstat` first — opening a FIFO or a socket is the
    block this module already removed from the claim read), and ``FileNotFoundError``
    is answered ``False``: a claim released between the two syscalls is not a stall.

    ⛔ AND THAT IS A REPLACE WINDOW, NOT AN ABSOLUTE — stated here rather than implied,
    because the sibling status gate (`capture_spool.read_capture_status`) carries the
    identical `lstat` → `open` exposure and states it: an object swapped for a FIFO
    between the two syscalls IS opened, and this call then blocks. CERT C `FIO32`
    names exactly this TOCTOU and prescribes `O_RDONLY|O_NONBLOCK` then `fstat`/
    `S_ISREG` on the FD; that is deliberately NOT adopted here, so that this probe and
    the status gate stay ONE mechanism with one stated residual, and because the box
    owner is by definition the only writer that could perform the swap (the confirmation
    review AT `bcb52e1d` — dated rather than round-cited, because the over-claiming
    sentence did not exist at any head cycle 19 reviewed; the earlier wording promised
    more than the two syscalls can).
    """
    path = claim_path(root)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
    except OSError:
        return False
    try:
        with path.open("rb"):
            pass
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _restore_quarantine(quarantine: Path, path: Path,
                        marker: Path | None = None) -> bool:
    """Put a quarantined object BACK, never replacing a newer one.

    ``link`` is the create-if-absent arbiter, so a claim a peer installs while
    this object sits in quarantine SURVIVES at the path and only the quarantined
    copy is dropped; ``rename`` REPLACES, which is the "both processes win"
    hazard :func:`_takedown` exists to avoid.

    This is the disposal for the one object this module cannot judge: a REGULAR
    file at the claim path whose bytes could not be read. It is a possible holder
    (the doctrine is "an unprovable read is ALIVE"), so it is honoured rather
    than deleted — see the call site in :func:`_clear_unusable_claim_path`.

    ⛔ THE FAILURE PATH MUST NOT DELETE THE OBJECT EITHER, and the first cut of this
    function did: on any ``link`` failure other than ``EEXIST`` it warned and then
    ``unlink``ed the quarantine unconditionally. The claim path had already been
    VACATED by the caller's ``rename``, so the peer's record existed NOWHERE while
    the peer still believed it held — and this process won the next ``link``, i.e.
    the two-holder window this module exists to close, with the only copy of the
    evidence destroyed and the warning going to the stderr a session discards.
    ``link(2)`` lists EACCES/EDQUOT/EIO/EMLINK/ENOSPC/EPERM/EROFS/EXDEV beside
    EEXIST, and ENOSPC/EDQUOT on a spool directory is the ordinary case, not the
    exotic one.

    A filesystem that refuses hard links (``EPERM``/``EXDEV``/``EMLINK``/``ENOSYS``)
    is the reachable case, and it has a restore that needs no link: ``rename`` the
    object back **while the claim path is still free** — the fallback
    ``filelock``'s stale break takes for exactly this reason
    (``tox-dev/filelock#843``, ``_util._linked_back``). ``rename`` replaces, so it is
    used ONLY after ``lexists`` says the path is empty; the window between that
    check and the rename is the one every check-then-create protocol carries, and
    it is strictly narrower than the delete it replaces (a peer's newer object
    keeps the path, and only the quarantined copy waits).

    Returns ``True`` when the object is back at ``path`` or a NEWER object holds it,
    and ``False`` when it could not be put back — in which case the quarantined copy
    is LEFT IN PLACE for whoever looks next, NEVER unlinked. That is BOUNDED: the
    ``.tmp-`` infix is what the scratch sweeper collects by mtime.

    ⛔ ``marker`` (review): the unresolved marker is published BEFORE this restore
    is attempted and is REMOVED on every success arm (restored, newer object, or
    rename-back), LEFT in place when the restore fails — so a contender whose
    ``link`` lands after a failed restore always sees it, and one whose ``link``
    precedes the attempt makes the link answer ``EEXIST``.
    """
    try:
        os.link(quarantine, path)
    except FileExistsError:
        # A newer object holds the path; that is a holder either way.
        _clear_marker(marker)
        with contextlib.suppress(OSError):
            os.unlink(quarantine)
        return True
    except OSError as exc:
        # ⛔ THE ONLY OTHER COPY. The rename already vacated `path`, so on a
        # non-`EEXIST` failure this quarantined file is ALL that is left of a live
        # holder's claim — and this used to warn and then unlink it, answering HELD
        # over an EMPTY path so the next `link` won and two holders coexisted for up
        # to `TTL/3`, silently. So it is RECOVERED, not merely spared: while the
        # path is still free, `rename` (which needs no hard link) puts it BACK.
        if not os.path.lexists(path):
            # The path is still free, and `rename` needs no hard link: put the
            # object BACK rather than leave a live holder's record stranded.
            try:
                os.rename(quarantine, path)
                _clear_marker(marker)
                return True
            except OSError as rename_exc:
                print(
                    "tortoise.drain_claim: an unreadable object at "
                    f"{path} could not be restored (link: {exc}; "
                    f"rename: {rename_exc}) and is PRESERVED at {quarantine}; "
                    "it is honoured as a holder, so this pass must not run "
                    "beside it",
                    file=sys.stderr)
                return False
        _clear_marker(marker)
        print(
            f"tortoise.drain_claim: an unreadable object at {path} could not be "
            f"restored ({exc}) — the path is OCCUPIED, so it is not replaced — "
            f"the copy is PRESERVED at {quarantine}; it is honoured as a holder, "
            "so this pass must not run beside it",
            file=sys.stderr)
        return False
    _clear_marker(marker)
    with contextlib.suppress(OSError):
        os.unlink(quarantine)
    return True


def _takedown(path: Path, token: str) -> \
        tuple[Path, bytes] | _TakedownUnresolved | _TakedownRestored | _TakedownUnmoved | None:
    """Atomically MOVE the claim aside, so the comparison can be trusted.

    ⛔ THE READ-COMPARE-UNLINK SEQUENCE THIS REPLACES WAS RACY, and the race
    restored the exact defect this module exists to remove (found in review).
    Two processes that both judged the same claim stale both pass a *compare*,
    then one `link`s its own claim while the other is between its `read` and its
    `unlink` — and the second `unlink` removes the NEW, LIVE claim. Both then
    hold it, and the loser only notices at its next refresh (up to TTL/3 later).
    Reproduced deterministically by delaying one contender between the compare
    and the unlink.

    ``rename`` is the arbiter instead: exactly one contender can move the file
    away, and the CONTENT THAT WAS THERE is what lands in the quarantine — so the
    caller compares bytes it provably owns the moment of, not bytes that could
    have been replaced underneath it.

    Returns ``(quarantine_path, bytes)``, ``None`` when the claim was already
    gone (a peer moved it first, which is not a failure) or when an unreadable
    object was positively identified as non-regular and removed,
    :data:`_TAKEDOWN_RESTORED` when an unreadable possible-live claim was put
    back, or :class:`_TakedownUnresolved` when it could not be put back (the
    caller must fail closed — see that class). The caller MUST dispose of a
    returned quarantine: :func:`_dispose_quarantine`.
    """
    # ⚠️ The `.tmp-` INFIX is load-bearing, not cosmetic: `capture_spool`'s
    # scratch sweeper deletes abandoned `*.tmp-*` files under the spool root by
    # mtime, and a taker killed between the rename and the disposal would
    # otherwise leave a small file in the root that NOTHING ever collects (the
    # root holds only `drain.claim` and `status.json`, so no spool scan walks it).
    # The lifetime here is microseconds, so the sweeper can never race a live
    # quarantine: its bound is minutes.
    quarantine = path.with_name(f"{path.name}.tmp-take-{os.getpid()}-{token}")
    try:
        os.rename(path, quarantine)
    except FileNotFoundError:
        return None  # already gone (a peer moved/released it)
    except OSError:
        # A metadata/IO error while moving is NOT "a peer moved it first": the
        # record is still at `path` untouched, so a caller must not blame a
        # takeover for it (fail closed, classify from the path).
        return _TAKEDOWN_UNMOVED
    data = _read_raw(quarantine)
    if data is None:
        # ⛔ `_read_raw` answers ``None`` for a NON-REGULAR object AND for a
        # REGULAR file whose read failed (`EMFILE`, `EIO`, `EACCES` after a mode
        # drift). The rename already vacated ``path``, so this quarantined object
        # is the ONLY copy of whatever was there: a regular file may be a LIVE
        # holder's claim, and unlinking it destroyed that claim and handed the
        # path to the next contender (two holders for up to ``TTL/3``, silently;
        # #14508). Put a regular back and fail closed; only an object POSITIVELY
        # identified as non-regular (a directory, FIFO, socket, or symlink) is
        # removed. A metadata error is NOT proof of type: `_object_is_regular` is
        # tri-state and answers ``None`` (unknown) for it, which is treated like a
        # regular claim — never unlinked.
        kind = _object_is_regular(quarantine)
        if kind is False:
            with contextlib.suppress(OSError):
                os.unlink(quarantine)
            return None
        # ⛔ PUBLISH THE MARKER BEFORE ATTEMPTING THE RESTORE (review): the rename
        # above already vacated the path, so a marker written only AFTER a failed
        # restore leaves a window in which a contender's `link` lands unseen. The
        # marker is removed on every restore success arm (see `_restore_quarantine`)
        # and kept when the restore fails.
        marker = _mark_unresolved(path, quarantine) if not os.path.lexists(path) else None
        if _restore_quarantine(quarantine, path, marker):
            return _TAKEDOWN_RESTORED
        # The restore did not happen: the copy is preserved in the quarantine and
        # the claim path may be vacant. Callers must NOT read this as "a peer
        # moved it first" — `acquire` would retry into the vacant name and win it.
        if marker is None and not os.path.lexists(path):
            _mark_unresolved(path, quarantine)
        return _TakedownUnresolved(quarantine)
    return quarantine, data


def _dispose_quarantine(quarantine: Path, data: bytes,
                        path: Path, expected: bytes) -> bool:
    """Drop the quarantined claim, or PUT IT BACK if it was not the one we judged.

    ``True`` means the bytes really were ``expected`` (ours / the stale record) and
    the claim is gone. ``False`` means we displaced somebody else's NEW claim — a
    third process installed it between our rename and our write — so the bytes are
    restored by ``link``, which cannot replace a claim a FOURTH process has since
    installed.

    ⛔ WHAT HAPPENS WHEN EVEN THE RESTORE LOST, stated accurately because the earlier
    version of this sentence was FALSE and a false sentence is worse than no
    sentence — and because the code changed under it: on a non-``EEXIST`` failure the
    object is first put BACK with ``rename`` while the path is free (it is the only
    copy of that holder's claim once the rename has vacated that path), and only when
    that ALSO fails — or the path is occupied — is the copy **left in the
    quarantine**, with the claim at ``path`` absent in that case. The displaced holder does NOT "stop": it keeps
    draining until its next `renew`/`renew_if_due` tells it the claim is not ours, up
    to ``TTL/3`` (≈40 s) away. Two drainers can coexist for that window, and it is
    BOUNDED BY THE LEASE rather than unbounded, which is the only claim this code
    makes. The restore attempt is LOGGED rather than swallowed — and it is no longer
    DELETED: the earlier sentence described an unlink this branch no longer performs
    (review, cycle 17, P3).
    """
    if data != expected:
        marker = _mark_unresolved(path, quarantine) if not os.path.lexists(path) else None
        try:
            os.link(quarantine, path)
        except FileExistsError:
            _clear_marker(marker)
            # A fourth process holds the path now. The displaced record's bytes are
            # gone, and the only honest thing left is to say so.
            print(
                "tortoise.drain_claim: a displaced claim could not be restored "
                f"({path} is held by a newer claim); that holder keeps draining "
                f"until its next refresh (up to {_ttl_third_hint()})",
                file=sys.stderr)
        except OSError as exc:
            # ⛔ THE ONLY OTHER COPY (review, cycle 16, P1). The rename vacated `path`, so on a
            # non-`EEXIST` failure this quarantined file is all that is left of a
            # live holder's claim. Unlinking it turned "restore failed" into "claim
            # destroyed" and freed the path for the next `link` — two holders for up
            # to `TTL/3`, silently. `link(2)` lists
            # EACCES/EDQUOT/EIO/EMLINK/ENOSPC/EPERM/EROFS/EXDEV beside EEXIST.
            # ⛔ AND THE RECOVERY IS THE SAME ONE :func:`_restore_quarantine` USES:
            # while the path is still free, `rename` needs no hard link, so the
            # displaced claim goes BACK instead of being stranded for the sweeper to
            # collect minutes later. Only when that also fails is the copy left in
            # place (BOUNDED — the `.tmp-` infix is what the sweeper collects).
            if not os.path.lexists(path):
                try:
                    os.rename(quarantine, path)
                    _clear_marker(marker)
                    return False
                except OSError as rename_exc:
                    # Both restores failed with the path VACANT: the displaced
                    # (possibly live) claim is only in the quarantine and a later
                    # acquire must not win the vacancy beside it. The marker was
                    # published BEFORE the restore attempt (review), so no
                    # contender can slip into the window unseen.
                    if marker is None:
                        _mark_unresolved(path, quarantine)
                    print(
                        "tortoise.drain_claim: a displaced claim could not be "
                        f"restored ({exc}; rename: {rename_exc}) and is PRESERVED "
                        f"at {quarantine}; it will be re-verified at the holder's "
                        "next refresh",
                        file=sys.stderr)
                    return False
            _clear_marker(marker)
            print(
                f"tortoise.drain_claim: a displaced claim could not be restored "
                f"({exc}); the path is OCCUPIED, so the copy is PRESERVED at "
                f"{quarantine} and it will be re-verified at the holder's next "
                "refresh",
                file=sys.stderr)
            return False
        _clear_marker(marker)
        with contextlib.suppress(OSError):
            os.unlink(quarantine)
        return False
    with contextlib.suppress(OSError):
        os.unlink(quarantine)
    return True


def _ttl_third_hint() -> str:
    """The bound the restore-failure message quotes: a third of the default lease.

    A function rather than prose so the sentence and the constant cannot drift apart:
    the earlier comment hard-coded "≤ TTL/3 ≈ 40 s" beside a ``DEFAULT_TTL_S`` of 120
    — the number was RIGHT and nothing tied the two together, which is how a review
    finds a comment that describes a different constant than the one in the file.
    """
    return f"{DEFAULT_TTL_S / RENEW_FRACTION:.0f} s"


def _restored_lease_state(path: Path, token: str, now_s: float) -> str:
    """Classify the record at ``path`` after a FAILED refresh WRITE.

    The refresh restored the record it moved aside, so the question is whether
    that restored lease still entitles THIS pass to keep draining. Three answers
    keep a write failure distinguishable from a peer takeover (both once returned
    ``False`` and the operator was told "a peer took it over"):

    * :data:`RECLAIM_HELD` — the record is OURS and its lease has NOT expired at
      ``now_s``: the un-refreshed lease is still valid, the same rule `renew`
      applies on a failed write;
    * :data:`RECLAIM_WRITE_FAILED` — the record is OURS but its lease HAS expired:
      no fresh lease was published, so a contender at this clock time can take it
      over; the pass must STOP without blaming a peer;
    * :data:`RECLAIM_TAKEOVER` — the path is missing, unreadable, or not ours.
    """
    raw = _read_raw(path)
    if raw is None:
        return RECLAIM_TAKEOVER
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return RECLAIM_TAKEOVER
    if not isinstance(record, dict) or record.get("token") != token:
        return RECLAIM_TAKEOVER
    expires = _finite(record.get("expires_at"))
    if expires is not None and now_s * TIMESTAMP_UNIT_MS < expires:
        return RECLAIM_HELD
    return RECLAIM_WRITE_FAILED


def _claim_still_ours(path: Path, token: str) -> bool:
    """Is the claim at ``path`` still ours? Used when a refresh WRITE failed.

    A failed write is not evidence that a peer took the claim over, and treating
    it as one (a) aborts a pass that still owns the spool and (b) leaves the claim
    parked with a live pid, so every later pass reads ``held_by_claim`` for up to
    the full lease — while the operator is told a peer took it (review finding).
    """
    record = read_claim(path.parent)
    return isinstance(record, dict) and record.get("token") == token


def _write_claim_linked(path: Path, record: dict) -> None:
    """Install ``record`` at ``path`` with ``os.link`` — create-if-absent.

    The RENEW path, and the reason it is ``link`` and not ``os.replace``: renew
    must be a compare-and-swap against the claim it judged stale-aside, so the
    install has to FAIL rather than overwrite when a peer claimed inside the
    window. ``os.replace`` would clobber that peer's fresh record silently — the
    two-drainer defect — while ``link`` raises ``FileExistsError``, which the
    caller reads as "we are no longer the holder". Full content is visible at
    creation (the same property ``acquire`` relies on), so no reader can observe a
    half-written record and mis-judge it as corrupt.

    Raises ``FileExistsError`` when the claim path is occupied, and ``OSError`` on
    any other failure; the caller restores what it moved aside in that case.
    """
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{record['token']}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


@dataclass
class DrainClaim:
    """A claim this process HOLDS. Use :func:`acquire`, never construct one.

    ``renew_if_due`` is the hot-path call (once per entry): it re-reads the
    clock, refreshes only when a third of the TTL has gone, and returns ``False``
    when the claim is no longer ours — at which point the holder MUST stop, or it
    becomes the second drainer it exists to prevent.
    """

    path: Path
    token: str
    leg: str
    ttl_s: float = DEFAULT_TTL_S
    clock: Callable[[], float] = time.time
    _issued_at: float = 0.0
    _renewed_at: float = 0.0

    def record(self, now_s: float) -> dict:
        return {
            "version": CLAIM_VERSION,
            "token": self.token,
            "leg": self.leg,
            "pid": os.getpid(),
            "host": _host(),
            "boot_id": _boot_id(),
            # ON-DISK UNIT IS MILLISECONDS (TIMESTAMP_UNIT_MS): the Pi leg's
            # `Date.now()` is ms, and a unit mismatch between the legs is silent.
            "started_at": self._issued_at * TIMESTAMP_UNIT_MS,
            "expires_at": (now_s + self.ttl_s) * TIMESTAMP_UNIT_MS,
        }

    def renew(self, now_s: float | None = None) -> bool:
        """Refresh the lease. ``False`` means the claim is no longer ours.

        ⛔ THREE GUARDS, all from review findings, all one-directional:

        * a claim that is ALREADY EXPIRED is never resurrected — see the check
          below;
        * a failed WRITE is not "not ours": :func:`_claim_still_ours` says
          whether the record is still ours, and the caller keeps draining on the
          un-refreshed lease rather than aborting a pass it still owns;
        * the refresh is a **COMPARE-AND-SWAP on the inode**, not a read followed
          by an ``os.replace``. This is the one that took a second review cycle,
          and the reason is worth keeping: the earlier version read the record,
          replaced it, and then READ BACK to verify — which reads the bytes this
          process just wrote, so it always matched and the guard was vacuous. The
          race it thought it covered is real (a peer whose takeover lands between
          our read and our replace has its fresh claim clobbered, and both
          processes then hold the spool for up to ``TTL/3``), and the trigger is a
          renewal landing at the deadline — a freeze, or the first write that
          succeeds after a run of failed ones — which is exactly when a stale
          on-disk record exists for the peer to judge. Reusing :func:`_takedown`
          (the same arbiter ``acquire`` uses) and installing the refresh with
          ``os.link`` makes the window a real CAS: ``EEXIST`` means a peer claimed
          in it and THEIR claim stands, which is the safe direction.
        """
        now = self.clock() if now_s is None else now_s
        raw = _read_raw(self.path)
        if raw is None:
            return False
        try:
            current = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(current, dict) or current.get("token") != self.token:
            return False
        expires = _finite(current.get("expires_at"))
        if expires is not None and now * TIMESTAMP_UNIT_MS >= expires:
            return False
        # ── the CAS ──────────────────────────────────────────────────────────
        # 1. move the claim aside atomically, so no other process can judge the
        #    record we are about to compare against (see `_takedown`);
        moved = _takedown(self.path, self.token)
        if moved is None or isinstance(
                moved, (_TakedownUnresolved, _TakedownRestored, _TakedownUnmoved)):
            return False  # gone/peer-moved/unresolved/restored/unmoved: not ours to refresh
        quarantine, data = moved
        if data != raw:
            # We displaced a NEWER record than the one we judged — `_takedown`
            # puts it back; we are not the holder any more.
            _dispose_quarantine(quarantine, data, self.path, raw)
            return False
        # 2. install the refreshed record with `link` (create-if-absent), so a peer
        #    that claimed inside the window is never clobbered.
        try:
            _write_claim_linked(self.path, self.record(now))
        except FileExistsError:
            # A peer holds the claim now. Their record STANDS; ours is obsolete.
            _dispose_quarantine(quarantine, data, self.path, raw)
            return False
        except OSError:
            # The write failed. Put the record we moved aside BACK (never lose a
            # lease to a failed refresh) and report honestly from the path. The
            # marker is published BEFORE the restore attempt (review) and removed
            # on success; a restore that fails with the path vacant keeps it.
            marker = (_mark_unresolved(self.path, quarantine)
                      if not os.path.lexists(self.path) else None)
            if not _restore_quarantine(quarantine, self.path, marker) \
                    and marker is None and not os.path.lexists(self.path):
                _mark_unresolved(self.path, quarantine)
            return _claim_still_ours(self.path, self.token)
        _dispose_quarantine(quarantine, data, self.path, raw)
        # ⛔ `_issued_at` is NOT advanced: it is when this claim was ACQUIRED, and
        # the Pi leg deliberately preserves it across renewals (`started_at:
        # record.started_at`). Advancing it here made the two legs disagree about a
        # field in a file whose contract is field-level agreement (review finding).
        self._renewed_at = now
        return True

    def renew_if_due(self, now_s: float | None = None) -> bool:
        """Renew only when a third of the TTL has gone (the per-entry call)."""
        now = self.clock() if now_s is None else now_s
        if now - self._renewed_at < self.ttl_s / RENEW_FRACTION:
            return True
        return self.renew(now)

    def reclaim(self, now_s: float | None = None) -> str:
        """Re-arm a lease that lapsed while WE were still the holder.

        ⛔ THIS EXISTS BECAUSE :meth:`renew` CANNOT DO IT, AND THE DIFFERENCE IS A
        PERMANENT STALL. ``renew`` refuses an already-expired record on purpose (a
        holder that overran its lease must not overwrite the successor that
        legitimately took over). But ONE step of a pass is unbounded and runs
        BETWEEN the acquisition and the first refresh: the whole-spool scan
        (``list_spool_metas`` / ``listSpoolEntries``). A scan longer than the TTL
        therefore expires OUR OWN lease, every later refresh refuses, the pass
        attempts nothing, and the next opportunity repeats it — measured at the
        production TTL: two passes, ``attempted: 0``, ``lost_claim: True``, zero
        POSTs, forever, with a message that blames a peer that does not exist
        (#14423 merge-gate review, runtime finding). The scan is unbounded on a
        high-latency ``$HOME`` and the #14342 incident started at 908 entries.

        The distinction that makes this safe is OWNERSHIP, not the clock: the record
        on disk still carries OUR token, so the lease was ours and lapsed by our own
        work rather than being taken. The re-arm is the SAME compare-and-swap
        ``renew`` uses — takedown-aside, byte compare, ``os.link`` install — so a
        peer that took over in the meantime wins (its record is restored, we return
        :data:`RECLAIM_TAKEOVER`), and the caller stops exactly as before.

        Returns one of :data:`RECLAIM_REARMED`, :data:`RECLAIM_HELD`,
        :data:`RECLAIM_TAKEOVER`, :data:`RECLAIM_WRITE_FAILED`; only the first two
        let the caller continue (`reclaim_succeeded`).

        ⛔ A FAILED REFRESH WRITE WITH AN EXPIRED LEASE IS ITS OWN ANSWER, not a
        success and not a takeover (review follow-up to #14518). The restore puts
        the OLD record back, which is ours — but when its lease has already
        expired, a contender at the same clock time can take it over while this
        pass drains beside it. The pass may proceed ONLY when it still holds an
        unexpired lease (:data:`RECLAIM_HELD`) or published a fresh one
        (:data:`RECLAIM_REARMED`).
        """
        now = self.clock() if now_s is None else now_s
        raw = _read_raw(self.path)
        if raw is None:
            # A vacant path with an ACTIVE unresolved marker is the failed-restore
            # state, not a peer takeover: keep the cause truthful.
            return (RECLAIM_WRITE_FAILED
                    if _unresolved_quarantine_present(self.path)
                    else RECLAIM_TAKEOVER)
        try:
            current = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return RECLAIM_TAKEOVER
        if not isinstance(current, dict) or current.get("token") != self.token:
            return RECLAIM_TAKEOVER  # a peer's record: their claim stands
        moved = _takedown(self.path, self.token)
        if moved is _TAKEDOWN_RESTORED or moved is _TAKEDOWN_UNMOVED:
            # The unreadable regular claim was PUT BACK, or it could not be moved
            # aside at all: classify the record at the path rather than blaming a
            # peer that does not exist.
            return _restored_lease_state(self.path, self.token, now)
        if isinstance(moved, _TakedownUnresolved):
            # Path vacant -> the unresolved claim is preserved in quarantine; path
            # OCCUPIED -> someone else's record stands there (classify it, don't
            # blanket-blame the write).
            if not os.path.lexists(self.path):
                return RECLAIM_WRITE_FAILED
            return _restored_lease_state(self.path, self.token, now)
        if moved is None:
            return RECLAIM_TAKEOVER  # a peer moved it first
        quarantine, data = moved
        if data != raw:
            _dispose_quarantine(quarantine, data, self.path, raw)
            return RECLAIM_TAKEOVER
        try:
            _write_claim_linked(self.path, self.record(now))
        except FileExistsError:
            _dispose_quarantine(quarantine, data, self.path, raw)
            return RECLAIM_TAKEOVER
        except OSError:
            # The write failed. Put back what we moved aside (through the one
            # restore that never deletes the only copy) and classify the result:
            # only an unexpired restored lease of OURS may continue the pass.
            marker = (_mark_unresolved(self.path, quarantine)
                      if not os.path.lexists(self.path) else None)
            restored_ok = _restore_quarantine(quarantine, self.path, marker)
            if not restored_ok and not os.path.lexists(self.path):
                if marker is None:
                    _mark_unresolved(self.path, quarantine)
                return RECLAIM_WRITE_FAILED
            return _restored_lease_state(self.path, self.token, now)
        _dispose_quarantine(quarantine, data, self.path, raw)
        self._issued_at = self._issued_at or now
        self._renewed_at = now
        return RECLAIM_REARMED

    def release(self) -> bool:
        """Give the claim up. ``False`` means we no longer held it.

        The takedown is atomic (see :func:`_takedown`): this used to read the
        record, compare and then `unlink` — a sequence in which a successor
        installed between the compare and the unlink was deleted by the previous
        holder.

        ⛔ AND A RELEASE FIRST CHECKS THAT THE CLAIM IS OURS, WITHOUT MOVING IT.
        The takedown-then-compare version made the docstring's promise ("a release
        can only ever dispose of a claim it actually owned") false in a THREE-process
        interleaving: the not-ours release still `rename`d the successor's claim
        aside, and if a third process installed into the now-empty path the restore
        `link` failed `EEXIST` and the successor's bytes were unlinked — reproduced,
        `release()` returned ``False`` and the successor's claim was GONE
        (#14423 review, P2). Reading our token first has no window at all in the
        not-ours direction, which is the direction that destroyed a live claim; the
        ours direction keeps the takedown, whose quarantine compare is what makes
        the disposal safe against a peer that replaces it mid-release.
        """
        current = _read_raw(self.path)
        if current is None:
            return False
        try:
            held = json.loads(current.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(held, dict) or held.get("token") != self.token:
            return False  # not ours: leave it exactly where it is
        moved = _takedown(self.path, self.token)
        if moved is None or isinstance(
                moved, (_TakedownUnresolved, _TakedownRestored, _TakedownUnmoved)):
            return False
        quarantine, data = moved
        if data != current:
            # A peer replaced the record between our read and our rename. Its bytes
            # are restored by the sentinel arm and our release declines.
            _dispose_quarantine(quarantine, data, self.path, b"<not-ours>")
            return False
        with contextlib.suppress(OSError):
            os.unlink(quarantine)
        return True


class DrainClaimUnavailable(RuntimeError):
    """The claim could not be created for an ENVIRONMENT reason (not contention).

    Distinct from ``acquire``'s ``None``, which means "another holder has it".
    Two causes, and neither is a statement about who else is draining: the claim
    FILE could not be written at all (an unwritable or missing spool root), or
    something that cannot be a claim record sits at the path and could NOT be
    removed. A claim that APPEARS in that window is contention, not this — see
    ``_CLEAR_HELD``.

    The caller decides; :func:`flush_spool` proceeds UNCLAIMED and says so, because a
    root that cannot hold a 60-byte claim file cannot hold a spool entry either
    (both go through ``os.open`` with ``0600`` in the same directory), so the pass
    about to run can only report the broken spool — and refusing to run would hide
    that report, which is the false-PASS direction this codebase treats as the worse
    error.
    """


#: The answers `_clear_unusable_claim_path` must be able to give. A BOOLEAN could
#: not, and collapsing two of them into `False` was a live two-drainer hole:
#: * ``GONE`` — the object vanished under us (a peer released or replaced it). The
#:   caller must RETRY the loop, not treat the path as unclearable: `git`-less
#:   reasoning aside, the `ENOENT` of a peer's own `unlink` is the COMMON case, and
#:   answering "cannot be cleared" sent `flush_spool` down the unclaimed-pass arm
#:   while the peer's claim sat on disk (#14423 cycle-8 review, P1 — reproduced).
#: * ``REFUSED`` — the CLAIM PATH could not be cleared (a non-empty directory,
#:   a permission wall). THIS — and only this — is what `DrainClaimUnavailable`
#:   means. ⛔ A leftover ASIDE copy is NOT this answer: the rename already
#:   vacated the path, so it is free (#14480 review at `1a0c29c3`, P2).
#: * ``DONE`` — it was removed; retry the loop.
#: * ``HELD`` — the object we moved aside turned out to be a REGULAR file, i.e. a
#:   peer installed its claim in the window. It has been put BACK and there is a
#:   real holder to honour, so the caller answers CONTENTION — never "unavailable":
#:   the spool root is perfectly writable and reporting it otherwise was a false
#:   operator diagnosis (#14480 review, F2). Retrying would not be safe here either:
#:   the object is a claim, not junk, so there is nothing to clear.
_CLEAR_GONE = "gone"
_CLEAR_REFUSED = "refused"
_CLEAR_DONE = "done"
_CLEAR_HELD = "held"


def _clear_unusable_claim_path(path: Path) -> str:
    """Remove something at the claim path that is not a readable claim.

    A DIRECTORY, a socket or a dangling symlink at `<spool>/drain.claim` is
    corruption, not a holder: `link` fails `EEXIST` at it, nothing can read it as a
    claim, and leaving it there blocks every future drain FOREVER — which is the
    "a stale claim is re-verifiable, not a permanent block" rule #14350 states,
    failing in the worst direction. Measured: a directory there made every pass
    report "another drainer holds this spool" with NO identity, and nothing ever
    removed it.

    A symlink is removed WITHOUT following it (`unlink` on the link), so this can
    never reach through to a target outside the spool.

    ⛔ THE OBJECT IS MOVED ASIDE ATOMICALLY, AND THE OBJECT THAT LANDED IN THE
    QUARANTINE IS WHAT THIS CALL JUDGES. The `lstat` → re-read `(st_dev, st_ino)` →
    `unlink` version this replaces NARROWED the check-then-unlink window without
    closing it: between the re-read and the `unlink` a peer can replace the object
    with its own VALID claim, and the `unlink` — which is by NAME, not by inode —
    deletes that claim, after which this process wins the next `link` and two
    holders coexist for up to `TTL/3`, silently (#14423 cycle-9 review, P2). An
    inode compare is not sound evidence on its own either: ext4/xfs hand a freed
    inode straight to the next file, so "same dev+ino" can be a DIFFERENT live
    lockfile — the `filelock` advisory GHSA-fq56-3cx3-fjxp admits two holders exactly
    that way. `rename` has neither problem: exactly one contender can move the file,
    the CONTENT THAT WAS THERE is what lands in the quarantine, and the judgement is
    over bytes this call provably owns the moment of. That is the same arbiter
    :func:`_takedown` uses for every other removal in this module, and the consensus
    outside it (`flufl.lock`, git's lockfile API, and the eviction protocol that
    renames a stale lock to a unique path and reports a race rather than unlinking).
    """
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return _CLEAR_GONE
    except OSError:
        return _CLEAR_REFUSED
    if stat.S_ISREG(before.st_mode):
        # The caller has already decided a REGULAR file is a possible holder; never
        # remove one here (it is the fail-closed direction).
        return _CLEAR_REFUSED
    if stat.S_ISDIR(before.st_mode):
        try:
            path.rmdir()  # an EMPTY directory; refuses `ENOTEMPTY` otherwise
            return _CLEAR_DONE
        except FileNotFoundError:
            return _CLEAR_GONE
        except OSError:
            return _CLEAR_REFUSED
    # Everything else — a symlink, a FIFO, a socket, a device — is MOVED ASIDE
    # first. `rename` is the CAS: after it, whatever this call is about to drop is
    # whatever it can see, and no peer can swap it out from under the decision.
    # ⚠️ The `.tmp-` INFIX is load-bearing: the scratch sweeper collects abandoned
    # `*.tmp-*` files under the spool root by mtime, so a process killed between the
    # rename and the unlink leaves nothing that outlives it.
    quarantine = path.with_name(
        f"{path.name}.tmp-clear-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        os.rename(path, quarantine)
    except FileNotFoundError:
        return _CLEAR_GONE
    except OSError:
        return _CLEAR_REFUSED
    landed = _read_raw(quarantine)  # bytes ONLY for a regular file, else None
    if landed is not None:
        # ⛔ A PEER'S CLAIM LANDED IN THE WINDOW. It was not a claim when we looked
        # and it is one now, so it is put BACK (`link` cannot replace a newer
        # object) and the answer is HELD: there is a holder to honour, which is not
        # the same thing as an unclearable path.
        _dispose_quarantine(quarantine, landed, path, b"<not a claim we judged>")
        return _CLEAR_HELD
    if _object_is_regular(quarantine) is not False:
        # ⛔ A REGULAR FILE WE COULD NOT READ IS A POSSIBLE HOLDER, NOT JUNK — and
        # so is one whose metadata could not be read (``None``/unknown is NOT proof
        # of type). `landed` is `None` for TWO different facts and only one of them
        # says "drop it":
        # "not a regular file" (a symlink/FIFO/socket/device — corruption, safe to
        # remove) and "a regular file whose bytes could not be had" (`EMFILE`, `EIO`,
        # `EACCES` after a mode drift). The second is a peer's claim that arrived in
        # the window, and `unlink`ing it would let this process win the next `link`,
        # so two holders coexist for up to `ttl/3` — silently. That is the class the
        # `filelock` advisory GHSA-fq56-3cx3-fjxp describes, and it inverts the
        # doctrine `acquire` states 40 lines above: a regular file we could not read
        # is HONOURED and never unlinked (#14480 review, F3).
        # ⛔ AND THE ANSWER IS STILL `HELD` WHEN THE RESTORE FAILED (review, cycle 16, P1) —
        # the failure mode was never the answer, it was the DELETION: the restore
        # used to unlink the only copy and then report HELD anyway, emptying `path`
        # so the next `link` won it (the two-drainer window this branch exists to
        # close). `HELD` is the fail-CLOSED answer on this leg: `acquire` returns
        # None, which `flush_spool` reads as `held_by_claim` and attempts NOTHING.
        # ⛔ NOT `_CLEAR_REFUSED`, which the review proposed: that raises
        # `DrainClaimUnavailable`, whose handler stats the path, finds nothing, and
        # runs the pass UNCLAIMED with the false reason "the spool root cannot hold a
        # claim" (`capture_spool.py:4412-4473`; the Pi twin takes the same unclaimed
        # arm at `tortoise-capture.ts:4546`) — strictly worse than a contention
        # answer. And when the path is still FREE the restore does not merely leave
        # the copy aside: `_restore_quarantine` `rename`s it back, so the holder
        # keeps holding instead of being swept up minutes later.
        # ⛔ AND THE MARKER IS PUBLISHED BEFORE THE RESTORE ATTEMPT (review): a
        # marker written only AFTER a failed restore leaves a window in which a
        # contender's `link` lands unseen.
        marker = _mark_unresolved(path, quarantine) if not os.path.lexists(path) else None
        if not _restore_quarantine(quarantine, path, marker):
            if marker is None and not os.path.lexists(path):
                # The copy is the ONLY one and the path is vacant: leave the
                # fail-closed marker so a later acquire cannot win the vacancy.
                _mark_unresolved(path, quarantine)
            print(
                f"tortoise.drain_claim: the unreadable claim at {path} could not be "
                "put back; it is left in the quarantine and this pass must not run "
                "beside it",
                file=sys.stderr)
        return _CLEAR_HELD
    try:
        os.unlink(quarantine)
    except OSError as exc:
        # ⛔ `REFUSED` HERE WOULD BE A LIE, AND AN EXPENSIVE ONE (review at
        # `1a0c29c3`, P2 — reproduced: the answer was `refused` while
        # `os.path.lexists(path)` was already False). The `rename` above VACATED the
        # claim path, so it is FREE right now; the only thing this `unlink` was for
        # is the aside copy of junk nobody could ever hold. Answering "could not be
        # cleared" makes `acquire` raise `DrainClaimUnavailable`, whose handler stats
        # the — now empty — path and runs the WHOLE PASS UNCLAIMED with the false
        # durable reason "the spool root cannot hold a claim": the two-drainer window
        # this module exists to close, plus a recorded fact that is not true.
        # `_CLEAR_DONE` is the measured answer — retry the loop and install the claim
        # on the free path — and the leftover is collected by the same `*.tmp-*`
        # sweep the comment above the rename already names, so it is bounded.
        print(
            f"tortoise.drain_claim: the cleared obstruction at {path} could not be "
            f"deleted from the quarantine ({exc}); the claim path is FREE and the "
            f"leftover is left to the scratch sweeper",
            file=sys.stderr)
    return _CLEAR_DONE


def acquire(
    root: Path,
    *,
    leg: str,
    ttl_s: float = DEFAULT_TTL_S,
    now: float | None = None,
    clock: Callable[[], float] = time.time,
    alive: Callable[[object], bool] = pid_alive,
) -> DrainClaim | None:
    """Take the spool's drain claim, or return ``None`` when another holder has it.

    ``None`` is NOT an error: it is the correct answer for the second of two
    concurrent drains, and the caller must treat it as "do nothing this pass" —
    every entry it would have attempted is still on the spool and the holder is
    working the same list.

    ``leg`` names the caller (``"python"`` / ``"pi"``) for the diagnosis an
    operator reads; it is not part of the ownership test.

    Raises :class:`DrainClaimUnavailable` when the claim cannot be WRITTEN (an
    environment failure, distinct from contention — see that class).
    """
    root = Path(root)
    path = claim_path(root)
    boot_id = _boot_id()
    host = _host()
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise DrainClaimUnavailable(str(exc)) from exc
    # An unresolved takedown quarantine with the path vacant is a claim that may
    # still have a LIVE holder (#14508 follow-up): fail closed so no contender wins
    # the vacant name beside it. ⛔ Re-checked on EVERY attempt (not just once
    # before the loop): a marker written between attempts must not let the next
    # `link` install into the now-vacant path.
    for _ in range(ACQUIRE_ATTEMPTS):
        if _unresolved_quarantine_present(path):
            return None
        now_s = clock() if now is None else now
        token = secrets.token_hex(8)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{token}")
        claim = DrainClaim(path=path, token=token, leg=leg, ttl_s=ttl_s,
                           clock=clock, _issued_at=now_s)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(claim.record(now_s), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            # `link` is the atomic create-if-absent (module docstring): the target
            # never exists without its full content.
            os.link(tmp, path)
        except FileExistsError:
            existing = _read_raw(path)
            try:
                parsed = json.loads(existing.decode("utf-8")) if existing else None
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if not claim_is_stale(parsed, now_s=now_s, host=host,
                                boot_id=boot_id, alive=alive):
                return None
            if existing is None:
                # The read failed. ⛔ WHICH KIND OF FAILURE IT WAS DECIDES WHETHER
                # WE MAY DELETE, and conflating them is how this code once deleted a
                # LIVE claim (review P0): a transient local error (EMFILE, EIO, an
                # NFS hiccup, EACCES after a mode drift) on a perfectly good regular
                # file is NOT evidence that the file is junk. The doctrine everywhere
                # else in this module is "unprovable reads as ALIVE"; here it must be
                # the same, so a regular file we could not read is honoured (return
                # `None` = somebody holds it) and NEVER unlinked.
                try:
                    mode = os.lstat(path).st_mode
                except FileNotFoundError:
                    continue  # it vanished (a peer released); retry the link
                except OSError:
                    return None  # cannot even stat it: honour it
                if stat.S_ISREG(mode):
                    return None
                # A directory, symlink, FIFO, socket or device: corruption, not a
                # holder. Rule 1 already says stale, and leaving it would `EEXIST`
                # every future attempt — a permanent block, which #14350 forbids.
                cleared = _clear_unusable_claim_path(path)
                if cleared == _CLEAR_REFUSED:
                    # `from None`: the `FileExistsError` we are handling is the
                    # EXPECTED contention signal, not this condition's cause —
                    # chaining it would point a reader at the wrong file (B904).
                    # ⛔ THE MESSAGE NAMES WHAT WAS MEASURED. The old one said "the
                    # spool root is not writable by this process", which was a
                    # FALSE diagnosis for the identity change that used to land
                    # here (the root was writable; the object moved) and is wrong
                    # for a non-empty directory too (#14480 review, F2).
                    raise DrainClaimUnavailable(
                        f"{path} is not a claim record and could not be removed, "
                        "so this pass must not run beside it") from None
                if cleared == _CLEAR_HELD:
                    # A peer's claim appeared in the window and was put back: there
                    # IS a holder, so answer CONTENTION. Raising here would report
                    # an unwritable root and run the pass unclaimed beside a live
                    # claim — the two-drainer defect this module removes.
                    return None
                # `GONE` or `DONE`: the path changed, so RETRY — the next tick either
                # installs our claim or judges whatever a peer put there. Answering
                # "cannot be cleared" for `GONE` ran the whole pass UNCLAIMED beside
                # a live peer claim, which is the defect this module removes.
                continue
            # ATOMIC TAKEDOWN, then verify in quarantine: see `_takedown`. The
            # previous read-compare-unlink let two contenders delete each other's
            # fresh claims (review finding).
            moved = _takedown(path, token)
            if isinstance(moved, _TakedownUnresolved):
                # A possible live claim is preserved in the quarantine and could
                # not be restored: fail CLOSED rather than retry into the vacant
                # name (a successor beside it is the interleaving #14508 closes).
                return None
            if moved is None or isinstance(moved, (_TakedownRestored, _TakedownUnmoved)):
                continue  # a peer moved it first / claim restored or unmoved; retry decides
            quarantine, data = moved
            if not _dispose_quarantine(quarantine, data, path, existing):
                # We displaced a NEWER claim than the one we judged stale (a
                # third process installed it). It is restored; give up this tick.
                return None
            continue
        except OSError as exc:
            raise DrainClaimUnavailable(str(exc)) from exc
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        if _unresolved_quarantine_present(path):
            # ⛔ POST-PUBLICATION RE-CHECK (review): the marker scan before `link`
            # and the `link` itself are separate syscalls, so an unresolved
            # publication landing between them must not leave OUR fresh claim
            # standing beside the preserved quarantine. Withdraw OUR OWN claim
            # (token CAS inside `release`) and fail closed.
            claim.release()
            return None
        claim._renewed_at = now_s
        return claim
    return None


class DrainClaimHeld:
    """Read-only description of somebody ELSE's claim (`session drain`, health)."""

    __slots__ = ("record",)

    def __init__(self, record: dict) -> None:
        self.record = record

    @property
    def leg(self) -> str | None:
        value = self.record.get("leg")
        return value if isinstance(value, str) else None

    @property
    def pid(self) -> int | None:
        value = self.record.get("pid")
        return _pid_value(value)

    @property
    def expires_at(self) -> float | None:
        """The lease end, in SECONDS, for human-facing surfaces.

        The record stores milliseconds (TIMESTAMP_UNIT_MS); every consumer that
        formats or compares a time in seconds goes through here, so the unit is
        converted in ONE place.
        """
        value = _finite(self.record.get("expires_at"))
        return None if value is None else value / TIMESTAMP_UNIT_MS

    def line(self, root: Path) -> str:
        """One operator-readable sentence naming WHO holds it and until when."""
        pid = self.pid
        who = (f"pid {pid}"
               if pid is not None and abs(pid) <= _MAX_SAFE_PID
               else "an unnamed process")
        leg = f" ({self.leg} leg)" if self.leg else ""
        expires = self.expires_at
        until = ""
        # ⛔ THE SAME NUMERIC BOUNDS AS THE PI LEG: `Date` is invalid outside
        # |ms| <= 8.64e15 (Python's gmtime happily formats years up to ~1e19), so
        # without the bound the two legs print/omit the lease differently for the
        # same corrupt record (#14508 follow-up).
        if expires is not None and abs(expires) * TIMESTAMP_UNIT_MS <= _MAX_JS_DATE_MS:
            # ⛔ GUARDED: `time.gmtime` raises on an out-of-range instant, and this
            # line is the OPERATOR surface for a face we could not judge. A record
            # with a finite but absurd `expires_at` (1e30) is honoured by rule 2
            # (it is never expired), so `flush_spool` called this on EVERY pass and
            # `OverflowError` escaped OUTSIDE its try/finally — one corrupt claim
            # file blocked the spool permanently, the outcome #14350 forbids
            # (#14423 review, P2, reproduced end-to-end).
            try:
                until = f", lease to {time.strftime('%H:%M:%SZ', time.gmtime(expires))}"
            except (OverflowError, OSError, ValueError):
                until = ""
        return (f"another drainer holds this spool{leg}: {who}{until} — "
                f"nothing attempted ({claim_path(root)})")


def holder(root: Path) -> DrainClaimHeld | None:
    """The current holder, when there is one — for a caller that gave up."""
    record = read_claim(root)
    return DrainClaimHeld(record) if record is not None else None
