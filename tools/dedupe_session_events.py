#!/usr/bin/env python3
"""#3713 — PURGE ONLY THE PROVABLY REDUNDANT from the ``session-events`` substrate.

The measured situation (#3713, 2026-12-01, on the box that filed it)::

    ~/.tortoise/session-events/   117 day-files, 978 MB
                                  124,190 records
                                   74,351 distinct session_ids
                                   47,209 records that repeat a session already present

Two capture producers wrote that substrate (the ``reflect-hook`` substrate and
the pi extension's spool).  The producers are converged elsewhere — #14695
retires ``reflect-hook.ts`` at install time, and this repo's own seam keys a
capture on a content-derived ``capture_spool.capture_key`` so a second POST of
one session is a benign upsert rather than a second record.  What survives that
convergence is the **already-written** substrate, and this tool is the half that
cannot be done in code: an explicit, measured, reversible reclaim of the copies
that carry no information.

⛔ THE SUBSTRATE IS NOT DISPOSABLE AND THIS IS NOT A BLANKET ``rm``.
Only **1,093** of that box's 74,351 sessions exist in a local
``~/.pi/agent/sessions/`` file; ~73,500 exist nowhere else.  A blanket delete
destroys the largest dogfood corpus we hold.  Three rules follow, and each one
is a constraint on the code rather than a note:

**A record is redundant only if the SAME session with the SAME turns is kept
elsewhere.**  The key is ``(session_id, content_digest(conversation))`` —
content equality, deliberately STRICTER than the issue's "same ``session_id`` +
same turn count".  Two records can agree on the turn COUNT and disagree on the
turns (a resumed session, a truncated retry); dropping those would be a silent
loss dressed as a dedupe.  ``--check`` reports both measures so the 47,209
figure is checkable rather than taken on faith.

**Nothing is destroyed.**  The redundant copies are moved, not unlinked: a
gzip'd quarantine under ``<root>/.dedupe/<stamp>/`` plus a manifest carrying
each dropped line's sha256, and ``--restore`` puts them back byte-for-byte.  The
#3870 owner ruling — the local capture substrate is type-2 user data, kept until
the user deletes it — is satisfied twice over: the record survives in the kept
copy, AND the dropped bytes survive in the quarantine.  ``--reclaim`` reports
what deleting the quarantine would free, so the operator makes that second call
deliberately rather than discovering it later.

**A rewrite may not cause a SKIP.**  This is the one non-obvious hazard and it
shapes the write, not the policy.  The drain (:mod:`tortoise.session_events_drain`)
keeps a per-FILE cursor whose position is a **consumed-record COUNT**, so
dropping a record from a file it has partly consumed would shift that index and
skip records that were never filed (#3870: a skip is a lost capture).  The
rewrite therefore publishes with ``os.replace`` onto a NEW INODE and relies on
the drain's own identity binding (``_Cursor.note_identity``: ``(device, inode)``
plus a recorded ``total`` larger than the file's) to RESET that day's index
space.  The consequence is a re-read of that day — a re-POST of records the
server already upserts on ``session_id``, at-least-once by design — which is the
safe direction.  ⛔ An in-place truncate-and-rewrite (same inode) would keep the
stale index and skip exactly the records behind the dropped ones.

**What it refuses.**  ``reflect-hook`` is appending to today's file right now, so
a file modified within :data:`SETTLE_GRACE_SECONDS` is never touched — the same
rule (and the same VALUE) ``tools/seal_session_events.py`` uses, because a torn
append unlinked mid-write is the one loss that is unrecoverable.  The constant is
IMPORTED from :mod:`tortoise.session_events_drain` here rather than declared a
third time; the seal tool holds its own copy (a pre-existing second declaration,
not one this module adds).  A line
that does not parse is never a candidate and is always preserved
byte-identically; a file whose rewrite cannot be proven to preserve every
non-dropped line is left alone rather than published.

Usage::

    python tools/dedupe_session_events.py --check            # measure; see exit codes
    python tools/dedupe_session_events.py --apply            # move redundant copies
    python tools/dedupe_session_events.py --verify           # both sides, measured
    python tools/dedupe_session_events.py --restore <stamp>  # put a quarantine back

``--check`` is the ALARM half: it is also the only executable detector of the
defect #3713 was filed for, because a session recorded twice in this substrate
IS the signature of more than one producer having written it.

**Its exit code answers TWO different questions, and collapsing them is how the
alarm stops alarming:**

| exit | meaning | "is there work left?" | "was a session written twice?" |
|---|---|---|---|
| ``0`` | no repeat at all | no | no |
| ``1`` | reclaimable redundancy | **yes** — run ``--apply`` | **yes** |
| ``4`` | repeats exist, none reclaimable YET: every later copy is inside the sealed archive, or inside a DEFERRED file (today, or modified inside the settle grace) | no, not right now | **yes** |
| ``2`` | the substrate could not be read | — (an error, never a verdict) | — |

A repeat whose later copy is sealed is real evidence of the duplication and is
NOT something ``--apply`` may touch (the seal tool owns that file's round-trip
contract), so it is neither green nor actionable — hence its own code.  ⛔ A
DEFERRED repeat lands on the same code for a different reason: it becomes
reclaimable once its file settles, so a caller treating ``{0, 4}`` as "converged"
stops ONE RUN EARLY and leaves that duplicate unreclaimed.  Re-run ``--check``
an hour after the file's last write to tell the two apart.  A caller that only
wants to know whether the defect was ever present accepts ``{1, 4}``.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below.  This module uses
# `datetime.UTC` at module level, which is 3.11+, so the ambient `python3`
# (Apple CLT 3.9.6) would die with an unattributed ImportError instead of the
# documented diagnostic.  The gate that enforces this shape is
# tests/test_entry_point_python_guard.py (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/dedupe_session_events.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/dedupe_session_events.py`"
    )

import argparse
import contextlib
import errno
import gzip
import hashlib
import json
import os
import re
import stat
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

#: The settle grace, IMPORTED from the drain rather than re-spelled.  `reflect-hook`
#: names its day file from `toISOString()` (UTC) while this tool reads the clock,
#: so "today" on one clock can be "yesterday" on the other; the grace is the
#: timezone-INDEPENDENT answer to "is a writer still on this file".  A third
#: declaration of the number is how the answers drift apart — the seal tool's own
#: copy predates this module and is why the value is imported here, not restated.
from tortoise.session_events_drain import (
    SETTLE_GRACE_SECONDS,
    default_session_events_dir,
)

__all__ = [
    "EXIT_ERROR",
    "EXIT_OK",
    "EXIT_REDUNDANT",
    "EXIT_VERIFY_FAILED",
    "Report",
    "apply",
    "main",
    "measure",
    "plan",
    "restore",
    "verify",
]

#: The archive directory `tools/seal_session_events.py` writes into.  Measured
#: for the COUNTS (a duplicate can be one plain copy and one sealed copy), never
#: rewritten: a sealed day is already compressed and the round-trip check that
#: governs it belongs to the seal tool.
ARCHIVE_DIRNAME = "archive"
#: Where dropped copies go.  Dot-prefixed so a ``*.jsonl`` glob (the drain, the
#: seal tool, ``build_window_transcript``) cannot mistake it for a day file.
QUARANTINE_DIRNAME = ".dedupe"
MANIFEST_NAME = "manifest.json"
#: What every artifact this tool CREATES is chmod-ed to: the quarantine (which
#: holds the same transcripts as the day files) and its index.  Never wider than
#: the day file it came from, so a 0755-umask box cannot widen private data.
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
#: The suffix of one quarantined day file.  ⛔ ONE derivation, used by the writer
#: (`_write_quarantine` site) and by `quarantine_problems`' no-stamp sweep — the
#: sweep decides whether a manifest-less stamp dir holds BYTES, so a second
#: spelling of this suffix would silently make that check look at nothing.
QUARANTINE_SUFFIX = ".dropped.gz"

_DAY_FILE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\.jsonl\Z")

EXIT_OK = 0
#: Redundancy a run can RECLAIM — `--apply` has work to do.
EXIT_REDUNDANT = 1
EXIT_ERROR = 2
#: `--verify` could not prove the capture set survived.
EXIT_VERIFY_FAILED = 3
#: ⛔ Repeats EXIST but none is reclaimable YET.  TWO arms land here, and the
#: difference matters: (a) every later copy sits inside a sealed
#: archive, which this tool never rewrites (the seal tool owns that file's
#: round-trip contract); (b) a later copy sits in a DEFERRED file — today's, a
#: symlinked day file, or one modified inside the settle grace — which becomes
#: reclaimable once it settles, so a caller treating `{0, 4}` as "converged"
#: stops ONE RUN EARLY.  It is neither the green "nothing to see" nor the
#: actionable "redundancy found" — and collapsing it into either is how a detector
#: stops detecting: exit 0 hides the very signature of the two-producer defect
#: this tool exists to catch, and exit 1 makes `--check` → `--apply` →
#: `--check` a loop that can never clear.  A caller asking "was one session
#: written twice?" accepts {1, 4}.
EXIT_UNRECLAIMABLE = 4


# ── the redundancy rule ──────────────────────────────────────────────────


def content_digest(turns: object) -> str:
    """The digest of a record's TURNS, canonically encoded.

    ``sort_keys`` so a producer that reorders object keys does not read as a
    different conversation; ``ensure_ascii=False`` so two spellings of one
    string cannot hash apart.  Deliberately over the CONVERSATION only: the
    siblings (``metadata``, ``machine_id``, ``model``) are recorded per attempt
    and dropping a copy for differing metadata is the loss this rule exists to
    avoid (the issue's own sample shows ``metadata`` carrying per-attempt
    fields).
    """
    if not isinstance(turns, list):
        turns = []
    body = json.dumps(turns, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    # ⛔ `surrogatepass`, not a bare `encode("utf-8")` (review P1, cycle 9).  A
    # lone surrogate is accepted by `json.loads` and is REALISTIC on this
    # substrate rather than contrived: the producer this change retires is a
    # TypeScript hook, and `node -e 'JSON.stringify("\u{1F600}".slice(0,1))'`
    # emits `"\ud83d"` — a JS producer truncating content mid-surrogate-pair.
    # A bare encode raised UnicodeEncodeError, which is NOT in `main`'s handler,
    # so `--check`/`--apply` (and a half-completed `--restore`) exited 1, which is
    # EXIT_REDUNDANT: a crash reported as "a session was written twice".
    #
    # `surrogatepass` is chosen over `ensure_ascii=True` deliberately: it emits
    # the SAME bytes as before for every input without a lone surrogate, so
    # existing fingerprints and every manifest already on disk keep verifying. A
    # switch to `ensure_ascii=True` would re-digest all non-ASCII content and
    # orphan the `dropped_fingerprints` of every prior quarantine.
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()


def _session_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    value = record.get("session_id")
    return value if isinstance(value, str) and value else None


def _turns(record: object) -> list:
    if not isinstance(record, dict):
        return []
    value = record.get("conversation")
    return value if isinstance(value, list) else []


def fingerprint(record: object) -> tuple[str, str] | None:
    """``(session_id, content_digest)`` — the identity a duplicate shares.

    ``None`` — i.e. NEVER a candidate — in two cases, and the second one is a
    real loss vector rather than a formality:

    * **no usable session id.** The drain dead-letters those; this tool must not
      eat them.
    * **``conversation`` is not a list.** :func:`content_digest` has to map a
      non-list to *something*, and mapping it to the digest of ``[]`` makes every
      malformed record collide with every other malformed record AND with an
      empty conversation — so a record whose turns are stored as, say, a JSON
      string would be "proven redundant" against an unrelated one and dropped.
      ⛔ The falsifiers cannot see that: ``_assert_nothing_lost`` and ``--verify``
      recompute the invariant with the SAME collapsed key, so both would report
      success over the loss. Refusing the record is the only fail-closed answer.
    """
    sid = _session_id(record)
    if sid is None or not isinstance(record, dict):
        return None
    if not isinstance(record.get("conversation"), list):
        return None
    return (sid, content_digest(_turns(record)))


# ── reading the substrate ────────────────────────────────────────────────


def day_of(path: Path) -> date | None:
    """The day a substrate file name declares, or ``None`` for a foreign file.

    ⛔ THIS IS A NAME PREDICATE FOR THIS TOOL, NOT A DESCRIPTION OF THE CONSUMER'S
    POPULATION (corrected cycle 16 — it read "the name IS the contract the consumer
    reads", which is false). `session_events_drain._candidate_files` walks
    `(root/"archive", root)` and accepts ANY name ending `.jsonl` or `.jsonl.gz`,
    so a foreign-named file IS read and re-POSTed by the drain. The tool still
    refuses to REWRITE a foreign name — only `YYYY-MM-DD.jsonl` is ours to
    publish — but the population is no longer read as invisible: those files are
    MEASURED as `KIND_DEFERRED` in `classified_day_files`, so a duplicate found in
    one is reported (exit 4) instead of being read as "no repeat at all".
    """
    m = _DAY_FILE_RE.match(path.name)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


@dataclass(frozen=True)
class Line:
    """One physical line of a day file: its bytes, and what it says.

    ``record`` is ``None`` for a torn/unparsable line.  Keeping the raw bytes is
    what makes byte-identical preservation provable rather than asserted.
    """

    raw: bytes
    record: dict | None

    @property
    def fingerprint(self) -> tuple[str, str] | None:
        return fingerprint(self.record)


def read_lines(path: Path) -> list[Line]:
    """Every line of one file (plain or gzip), in order, with blanks kept.

    A blank line is kept as a ``raw``-only Line: it is a real byte of the file
    and a rewrite that silently ate trailing newlines would be exactly the kind
    of quiet edit this tool must not make.

    ⛔ THE READ IS BOUNDED (`open_regular(follow_symlinks=True)`): a FIFO here
    raises instead of blocking, and a link to a device raises instead of reading
    without a bound — while a symlinked day file is still MEASURED, which is this
    tool's cycle-8 P1 decision. Cycle 3, P2: this read was the destination axis of
    the cycle-2 member fix — `restore` reads the day file through here BEFORE its
    `O_NOFOLLOW` write, so a FIFO day file made `--restore` hang (rc 124) while
    `--verify --stamp` returned 0.
    """
    with open_regular(path, follow_symlinks=True) as raw:
        if path.suffix == ".gz":
            with gzip.GzipFile(fileobj=raw, mode="rb") as gz:
                data = gz.read()
        else:
            data = raw.read()
    out: list[Line] = []
    for raw in data.splitlines(keepends=True):
        if not raw.strip():
            out.append(Line(raw=raw, record=None))
            continue
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            out.append(Line(raw=raw, record=None))
            continue
        out.append(Line(raw=raw, record=parsed if isinstance(parsed, dict) else None))
    return out


def _stat_or_none(path: Path) -> os.stat_result | None:
    """The file's stat, or ``None`` when it cannot be read.

    ``None`` is a first-class answer: ``_unchanged_stat`` treats it as CHANGED
    (fail closed), so an unverifiable day file is never published over.
    """
    try:
        return path.stat()
    except OSError:
        return None


def _unchanged_stat(path: Path, before: os.stat_result | None,
                    size: int) -> os.stat_result | None:
    """The CURRENT stat when the file is provably unchanged since it was read.

    ⛔ WHY THIS EXISTS (review P1).  ``plan`` decides which lines to drop from
    ONE read, and ``apply`` then REPLACES the file with the kept bytes of that
    read.  The settle-grace gate is evaluated once, in ``plan`` — it says "no
    writer was on this file a moment ago", not "no writer is on it now".  A
    writer that appends between the two (a backfill, a peer ``--restore``, a
    second lane on the same box) therefore lost that append OUTRIGHT: it was
    never read, so it is in neither ``keep`` nor ``drop``, it is not in the
    quarantine, and ``_assert_nothing_lost`` cannot see it because both of its
    reads postdate the loss.  Observed: a unique record appended mid-apply, a
    day file left empty, the record absent from the quarantine, and a run that
    reported success.

    The shape is ``tools/seal_session_events.py``'s ``_changed_since`` (the
    sibling destructive tool on this same substrate, which guards BOTH before
    its publish and before its unlink): identity + size + mtime cover the
    stat→replace window, and ``size != before.st_size`` covers the
    stat→read window.  FAIL CLOSED — an unverifiable source counts as changed.

    Returns the stat so ONE syscall answers validation, the mode to preserve and
    the timestamps to restore; ``None`` means REFUSE.
    """
    if before is None:
        return None
    now = _stat_or_none(path)
    if now is None:
        return None
    unchanged = (now.st_ino == before.st_ino
                 and now.st_size == before.st_size
                 and now.st_mtime_ns == before.st_mtime_ns
                 and size == before.st_size)
    return now if unchanged else None


#: ``plain`` = settled and rewritable; ``deferred`` = today, or modified inside
#: the settle grace, so a writer may still be on it — MEASURED but never
#: rewritten; ``sealed`` = the gzip archive.
KIND_PLAIN = "plain"
KIND_DEFERRED = "deferred"
KIND_SEALED = "sealed"


def classified_day_files(root: Path, *, today: date | None = None,
                         now: float | None = None) -> list[tuple[Path, str]]:
    """Every plain day file with its CLASS, oldest first, then the deferred ones.

    ⛔ DEFERRED FILES ARE MEASURED, NOT SKIPPED.  A file this tool may not rewrite
    (today's, or one modified inside the settle grace) used to drop out of
    `measure` entirely — so a duplicate sitting in the newest day file made
    `--check` print "the substrate holds no redundant copy" and exit 0, over a
    session that WAS written twice. That is the detector going green on the exact
    defect it exists to find, and it was measured (today's file held the only
    copy of the repeat; exit 0).

    ⛔ A SYMLINKED DAY FILE IS DEFERRED, NOT INVISIBLE.  `is_file()` defaults to
    following links, and this walk used `follow_symlinks=False`, so a
    `YYYY-MM-DD.jsonl` symlink dropped out with no counter and no message — while
    the drain (``session_events_drain``) READS symlinked day files and the seal
    tool handles them explicitly.  Measured: a substrate whose only duplicate
    lived in a symlinked day file answered "VERDICT: the substrate holds no
    redundant copy" and exited 0, i.e. the flagship detector of the #3713 defect
    read green over bytes it never opened; `--verify` then reported a kept copy
    living there as MISSING.  It is classified DEFERRED because this tool must
    never publish over a path that is not the file it measured — the repeat is
    counted and reported (exit 4), never "reclaimed" through a link.
    """
    clock = time.time() if now is None else now
    cutoff = datetime.now(UTC).date() if today is None else today
    settled: list[tuple[Path, str]] = []
    deferred: list[tuple[Path, str]] = []
    for entry in os.scandir(root):
        if not entry.name.endswith(".jsonl"):
            continue
        # FOLLOW links for MEASUREMENT; a dangling link has no bytes to measure.
        if not entry.is_file(follow_symlinks=True):
            continue
        path = Path(entry.path)
        day = day_of(path)
        if day is None:
            # ⛔ A FOREIGN NAME IS DEFERRED, NOT INVISIBLE (review P1, cycle 16).
            # This used to `continue`, so a duplicate in `backfill.jsonl` was in
            # NO population: `--check` printed "VERDICT: the substrate holds no
            # redundant copy" and exited 0, the `EXIT_OK` state whose own table
            # entry says "no repeat at all".  The CONSUMER has no day-name
            # contract — `session_events_drain._candidate_files` walks
            # `(root/"archive", root)` and accepts ANY name ending `.jsonl` or
            # `.jsonl.gz` — so "only `YYYY-MM-DD.jsonl` is ours" was a claim about
            # the tool, not about the substrate it is asked to judge.  Measured:
            # `2026-11-25.jsonl` beside `backfill.jsonl` holding one record gave
            # `redundant=0`, `records=1`, rc 0.
            #
            # DEFERRED, never plain: `plain_day_files` is the writable set and is
            # deliberately narrower, so nothing here can be rewritten. The repeat
            # is COUNTED and lands on exit 4, which is the honest verdict — a
            # repeat exists and this tool will not reclaim it.
            deferred.append((path, KIND_DEFERRED))
            continue
        if (entry.is_symlink()
                or day >= cutoff
                or clock - path.stat().st_mtime < SETTLE_GRACE_SECONDS):
            deferred.append((path, KIND_DEFERRED))
        else:
            settled.append((path, KIND_PLAIN))
    # ⛔ THE ARCHIVE IS THE CONSUMER'S TOO, AND IN TWO SHAPES THE WALKS ABOVE MISS.
    # `archive_day_files` matches only `*.jsonl.gz` UNDER `archive/`, so it sees
    # neither a `.jsonl.gz` placed in the substrate ROOT nor an uncompressed
    # `.jsonl` in `archive/` — while the drain reads both (`root/"archive"` and
    # `root`, each accepting either suffix). Measured: `2026-11-25.jsonl` beside
    # `2026-11-20.jsonl.gz` in root gave `redundant=0`, `records=1`, rc 0; the same
    # pair with the `.gz` moved into `archive/` was seen and returned rc 1, so the
    # miss is the LOCATION, not the shape. Counted as deferred for the same reason
    # as above — measured, never rewritten.
    for entry in os.scandir(root):
        if not entry.name.endswith(".jsonl.gz"):
            continue
        if entry.is_file(follow_symlinks=True):
            deferred.append((Path(entry.path), KIND_DEFERRED))
    try:
        archive_entries = list(os.scandir(root / "archive"))
    except OSError:
        archive_entries = []
    for entry in archive_entries:
        if not entry.name.endswith(".jsonl"):
            continue
        if entry.is_file(follow_symlinks=True):
            deferred.append((Path(entry.path), KIND_DEFERRED))
    return (sorted(settled, key=lambda pair: pair[0].name)
            + sorted(deferred, key=lambda pair: pair[0].name))


def plain_day_files(root: Path, *, today: date | None = None,
                    now: float | None = None) -> list[Path]:
    """The writable substrate: settled plain day files, oldest first.

    Every exclusion is a refusal, not an optimisation:

    * **today** is never ours — ``reflect-hook`` is appending to it, and a
      rewrite of a partially-written file loses the appended bytes with the
      replaced inode;
    * a file modified within :data:`SETTLE_GRACE_SECONDS` is skipped whatever
      its name says (the producer names from UTC, this tool from the local
      clock);
    * a foreign name is not a day file.
    """
    clock = time.time() if now is None else now
    cutoff = datetime.now(UTC).date() if today is None else today
    out: list[Path] = []
    for entry in os.scandir(root):
        if not entry.name.endswith(".jsonl") or not entry.is_file(follow_symlinks=False):
            continue
        path = Path(entry.path)
        day = day_of(path)
        if day is None or day >= cutoff:
            continue
        if clock - path.stat().st_mtime < SETTLE_GRACE_SECONDS:
            continue
        out.append(path)
    return sorted(out, key=lambda p: p.name)


def archive_day_files(root: Path) -> list[Path]:
    """Sealed day files — MEASURED, never rewritten.

    ⛔ AN UNREADABLE ARCHIVE IS NOT AN EMPTY ONE.  Swallowing the ``OSError``
    would make ``measure`` report zero redundancy and ``--check`` print "the
    substrate holds no redundant copy" with exit 0 over a directory it could not
    read — the same false-clean this tool already refuses for a corrupt gzip
    member, one function over.  And it would empty ``verify``'s sealed set, so a
    capture the archive holds would read as MISSING.  Only ``ENOENT`` (no archive
    at all — the normal state of a young substrate) is "nothing sealed".
    """
    directory = root / ARCHIVE_DIRNAME
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise OSError(f"cannot list {directory}: {exc}") from exc
    return sorted(Path(e.path) for e in entries
                  if e.name.endswith(".jsonl.gz") and e.is_file())


# ── measurement ──────────────────────────────────────────────────────────


@dataclass
class Report:
    """Both sides of the operation, in one object.

    ``before`` and ``after`` are filled from a real read of the substrate — the
    arithmetic "records minus repeats = distinct sessions" is NOT evidence, and
    an earlier draft of the issue used exactly that arithmetic as if it were.
    """

    files: int = 0
    records: int = 0
    unparsable: int = 0
    bytes: int = 0
    distinct_sessions: int = 0
    distinct_keys: int = 0
    #: Records sharing a (sid, turns) identity with an EARLIER record.
    redundant_records: int = 0
    redundant_bytes: int = 0
    #: Bytes belonging to records whose LATER copy is in a rewritable plain file —
    #: the population the VERDICT line's reclaimable COUNT describes.  Kept
    #: separate from ``redundant_bytes`` (which covers every repeat) so the two
    #: figures on one line cannot describe different sets.
    redundant_bytes_in_plain: int = 0
    #: The issue's own (weaker) measure, so the 47,209 figure is checkable.
    same_session_same_turn_count_repeats: int = 0
    #: Records with no session id — never candidates, always reported.
    idless: int = 0
    #: Records whose ``conversation`` is not a list — never candidates (see
    #: :func:`fingerprint`), always reported.  Separate from ``idless`` because
    #: the two need different remedies: one is a producer bug, the other is a
    #: malformed payload.
    malformed_turns: int = 0
    #: Duplicates whose FIRST copy is inside a sealed archive: the plain copy is
    #: still dropped (the archive copy is kept), but the archive is not rewritten,
    #: so the byte saving is real while the count of sealed copies is unchanged.
    across_archive: int = 0
    #: Redundancy that a run can actually reclaim — i.e. whose LATER copy is in a
    #: plain (rewritable) file.  ``--verify`` reads THIS rather than
    #: ``redundant_records``, because a duplicate entirely inside the sealed
    #: archive is not something `--apply` can fix (the seal tool owns that file's
    #: round-trip contract) and a verify that demanded it would never pass.
    redundant_in_plain: int = 0
    #: The BYTES of those same ``redundant_in_plain`` records. ``redundant_bytes``
    #: covers EVERY redundant record (sealed and deferred included), so quoting it
    #: beside the word "reclaimable" overstates the saving on a box whose repeats
    #: are mostly sealed — the figure and its promise have to be the same set.
    redundant_bytes_in_plain: int = 0
    #: Repeats whose later copy sits in a DEFERRED file — today's, or one modified
    #: inside the settle grace. Not reclaimable NOW (a writer may be on it) and
    #: therefore not exit 1; not invisible either (see `classified_day_files`).
    redundant_deferred: int = 0
    #: Day files present but deferred — reported so the counts cannot look more
    #: complete than the measurement was.
    deferred_files: int = 0
    #: Records this run actually MOVED into the quarantine, and their bytes.
    #: Taken from the plans, never from `before - after`: a live producer
    #: appending mid-run makes that subtraction negative.
    moved_records: int = 0
    moved_bytes: int = 0
    #: The distinct (session_id, turns) identities THEMSELVES, not just their
    #: count. The falsifier compares this SET: a count cannot distinguish a lost
    #: identity from one that merely arrived late, and a live producer appending
    #: to today's (deferred) file changes the count mid-run.
    keys: set[tuple[str, str]] = field(default_factory=set)

    def render(self, label: str) -> str:
        return "\n".join([
            # `files` is the SETTLED PLAIN set the run may rewrite; `records`
            # and `bytes` cover everything measured (the sealed archive
            # included), so the two counts are labelled rather than assumed.
            f"{label}: settled plain files={self.files} "
            f"records={self.records} bytes={self.bytes}",
            f"  distinct session_ids = {self.distinct_sessions}",
            f"  distinct (session_id, turns) = {self.distinct_keys}",
            f"  redundant records = {self.redundant_records} "
            f"({self.redundant_bytes} bytes)",
            f"  same session_id + same TURN COUNT = "
            f"{self.same_session_same_turn_count_repeats} "
            f"(the issue's weaker measure — not what this tool drops)",
            f"  unparsable (preserved verbatim) = {self.unparsable}",
            f"  no session id (never a candidate) = {self.idless}",
            f"  conversation is not a list (never a candidate) = "
            f"{self.malformed_turns}",
            f"  first copy sealed in {ARCHIVE_DIRNAME}/ = {self.across_archive}",
            f"  reclaimable (later copy in a settled file) = "
            f"{self.redundant_in_plain} ({self.redundant_bytes_in_plain} bytes)",
            f"  deferred ({self.deferred_files} file(s): today or a live append) "
            f"= {self.redundant_deferred}",
        ])


def measure(root: Path, *, include_archive: bool = True,
            today: date | None = None, now: float | None = None) -> Report:
    """Read the substrate and answer, per record, whether an EARLIER copy exists.

    "Earlier" is (day, line) order across the plain files, with the sealed
    archive read FIRST (it is strictly older than anything still plain).  First
    occurrence wins, which is the copy the drain's in-order cursor filed first.

    ⛔ EXCEPT THAT SETTLED FILES ARE READ BEFORE DEFERRED ONES
    (`classified_day_files` returns `sorted(settled) + sorted(deferred)`), so a
    DEFERRED file carrying an EARLIER day is visited LAST.  Measured: `2026-11-20`
    fresh (deferred) beside `2026-11-25` aged (settled) holding one identical
    record reports the LATER copy as the first occurrence and calls the earlier
    one the repeat.  No drop follows from it — `plan` is name-ordered over SETTLED
    files only, and a deferred file is never rewritten — so this is an attribution
    in the report, not in the destroy path; the exit-4 verdict still matches what
    `--apply` can actually do.  Stated rather than smoothed over, because the two
    orderings differing is invisible unless it is written down.
    """
    report = Report()
    #: fingerprint → was its FIRST (kept) copy inside a sealed archive?  The
    #: distinction is only needed to report a reclaim whose evidence is a sealed
    #: day, which the operator should know about when reading the byte saving.
    seen: dict[tuple[str, str], bool] = {}
    seen_sessions: set[str] = set()
    turn_counts: dict[tuple[str, int], int] = {}

    classified = classified_day_files(root, today=today, now=now)
    ordered: list[tuple[Path, str]] = (
        [(p, KIND_SEALED) for p in archive_day_files(root)] if include_archive
        else [])
    ordered += classified
    for path, kind in ordered:
        try:
            lines = read_lines(path)
        except (OSError, EOFError, zlib.error) as exc:  # pragma: no cover - IO
            raise OSError(f"cannot read {path}: {exc}") from exc
        sealed = kind == KIND_SEALED
        for line in lines:
            if not line.raw.strip():
                continue
            report.records += 1
            report.bytes += len(line.raw)
            if line.record is None:
                report.unparsable += 1
                continue
            sid = _session_id(line.record)
            if sid is None:
                report.idless += 1
                continue
            if not isinstance(line.record.get("conversation"), list):
                report.malformed_turns += 1
                continue
            fp = line.fingerprint
            assert fp is not None  # sid is not None
            seen_sessions.add(sid)
            turns_n = len(_turns(line.record))
            key = (sid, turns_n)
            # The weaker measure, counted INDEPENDENTLY of the strict one so a
            # disagreement between them surfaces instead of being averaged away.
            if turn_counts.get(key, 0) > 0:
                report.same_session_same_turn_count_repeats += 1
            turn_counts[key] = turn_counts.get(key, 0) + 1
            if fp in seen:
                report.redundant_records += 1
                report.redundant_bytes += len(line.raw)
                if seen[fp]:
                    report.across_archive += 1
                # A duplicate whose LATER copy sits in a settled plain file is the
                # one a run can reclaim. One inside the archive is not (the seal
                # tool owns that file's round-trip contract), and one inside a
                # DEFERRED file is not YET (a writer may be on it) — both are
                # reported and neither is green.
                if kind == KIND_PLAIN:
                    report.redundant_in_plain += 1
                    report.redundant_bytes_in_plain += len(line.raw)
                elif kind == KIND_DEFERRED:
                    report.redundant_deferred += 1
            else:
                seen[fp] = sealed
    report.files = sum(1 for _p, kind in classified if kind == KIND_PLAIN)
    report.deferred_files = sum(1 for _p, kind in classified
                               if kind == KIND_DEFERRED)
    report.distinct_sessions = len(seen_sessions)
    report.distinct_keys = len(seen)
    report.keys = set(seen)
    return report


# ── planning and applying ────────────────────────────────────────────────


@dataclass
class FilePlan:
    path: Path
    keep: list[Line] = field(default_factory=list)
    drop: list[Line] = field(default_factory=list)
    #: The file's stat taken immediately BEFORE it was read, and the number of
    #: bytes that read actually produced.  Together they are the ONLY evidence
    #: that the bytes this plan decided on are still the bytes on disk when
    #: ``apply`` publishes over them — see ``_unchanged_stat``.
    before: os.stat_result | None = None
    size: int = 0
    #: Every line read from the file, in order. The rewrite proves its partition
    #: against THIS (keep+drop must cover it exactly once), because proving it
    #: against a re-split of ``kept_bytes`` is a left inverse and can never fail.
    original: list[Line] = field(default_factory=list)

    @property
    def touches(self) -> bool:
        return bool(self.drop)


def plan(root: Path, *, today: date | None = None,
         now: float | None = None) -> list[FilePlan]:
    """Decide, per plain file, which lines to keep and which to move out.

    The seen-set is seeded from the sealed archive FIRST, so a plain copy whose
    content already exists in an archive is redundant (the archive keeps it).
    """
    seen: set[tuple[str, str]] = set()
    for path in archive_day_files(root):
        for line in read_lines(path):
            fp = line.fingerprint
            if fp is not None:
                seen.add(fp)
    plans: list[FilePlan] = []
    for path in plain_day_files(root, today=today, now=now):
        before = _stat_or_none(path)
        lines = read_lines(path)
        entry = FilePlan(path=path, before=before,
                         size=sum(len(line.raw) for line in lines))
        entry.original = lines
        for line in lines:
            fp = line.fingerprint
            # An unparsable / id-less line is never dropped: it cannot be proven
            # redundant, and the substrate is the only copy of it.
            if fp is None:
                entry.keep.append(line)
                continue
            if fp in seen:
                entry.drop.append(line)
                continue
            seen.add(fp)
            entry.keep.append(line)
        plans.append(entry)
    return plans


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _walk_files(directory: Path) -> Iterator[Path]:
    """Every NON-DIRECTORY entry under ``directory``, recursively, RAISING on an
    unreadable dir.

    ⛔ "NON-DIRECTORY", NOT "regular file" — the walk deliberately yields FIFOs,
    sockets, symlinks and device nodes too (see the `else:` branch and why below).
    A reader who "tidies" this into `is_file()` re-opens the false green this
    function was changed to close.

    ⛔ `Path.rglob` / `Path.glob` SILENTLY SWALLOW `PermissionError` (pathlib's
    `_RecursiveWildcardSelector` catches it and skips the subtree), so an
    unreadable directory contributed ZERO bytes and ZERO problems. Measured at
    this head: `.dedupe/S` chmod 000 holding three `.dropped.gz` files read as
    `S: 0 bytes retained (deleting it frees these)` + `quarantines hold no
    bytes` + exit 0, and `--verify` returned PASS — a false clean over the exact
    bytes an operator is deciding whether to delete, and a false PASS on the
    verifier that exists to prove a purge reversible. That is the same
    false-clean the `chmod 000` fix closed on the FILE axis, surviving on the
    DIRECTORY axis. `os.scandir` raises, so this walk fails closed.

    Symlinked directories are NOT followed (they are not day files this tool
    publishes over), matching `_publish`'s no-follow stance.

    ⛔ EVERYTHING THAT IS NOT A DIRECTORY IS YIELDED — not just regular files.
    This walk replaced a NAME-based sweep, and yielding only `is_file()` entries
    silently dropped every member whose `stat` could not confirm a regular file:
    a DANGLING SYMLINK, a FIFO, a socket, a device node. Measured on the parent
    head: a loose `.dedupe/2026-11-30.jsonl.dropped.gz -> /nonexistent/target`
    went from `quarantine_problems = ["… under NO stamp directory …"]`, `--verify`
    rc 3, to `quarantine_problems = []`, `--verify` rc 0 — a NEW false green over
    a member sitting exactly where the bytes should be, which is reachable without
    malice (move `.dedupe/` to another volume and leave symlinks behind, or a
    mount goes away) and is precisely the state where the bytes are UNREACHABLE.
    The intent of the no-follow rule is "do not descend through a symlinked
    directory", not "ignore a symlink that IS a member".
    """
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _walk_files(Path(entry.path))
            else:
                yield Path(entry.path)


def _quarantine_rel_ok(rel: str) -> bool:
    """Is ``rel`` a plain path under the quarantine directory?

    ⛔ A manifest row's `quarantine` was used as a path after only an
    `isinstance(rel, str)` check, so a row could name ANY path under the root —
    and a NUL byte in it raised `ValueError: embedded null byte` out of
    `gzip.open`, which is not in `restore`'s or `main`'s handler, so the
    interpreter exited **1** — the value this tool documents as
    `EXIT_REDUNDANT`, i.e. "a session was written twice", for a crash. Same class
    as the `TypeError`/`AttributeError`/`UnicodeEncodeError`/`zlib.error` arms
    already fixed here, one input type over.

    Rejecting it at the LOADER means `restore`, `verify` and
    `quarantine_problems` cannot disagree about it, and a row can never point
    outside `.dedupe/`. ⚠️ Scope, stated exactly: it does NOT pin the row to its
    OWN stamp — `.dedupe/B/…` from stamp `A`'s manifest passes this guard (measured).
    That is not a hole: `restore`'s stranded arm catches the shape and
    `verify`/`quarantine_problems` sha256-check the bytes, so the member cannot be
    substituted or mis-restored — but "inside the quarantine it claims to index"
    was a wider claim than the code makes, and this comment now says so.
    """
    if not rel or "\x00" in rel:
        return False
    parts = Path(rel).parts
    return (not Path(rel).is_absolute()
            and ".." not in parts
            and len(parts) >= 2
            and parts[0] == QUARANTINE_DIRNAME)


@contextlib.contextmanager
def open_regular(path: Path, *, follow_symlinks: bool = False):
    """Open ``path`` for binary reading, refusing anything that is not a REGULAR
    FILE — and, by default, refusing a symlink too.

    ⛔ A BOUNDED OPEN IS THE WHOLE FIX, AND IT HAS THREE PARTS.

    * `O_NONBLOCK` — NOT OPTIONAL, and `O_NOFOLLOW` does not substitute for it.
      Opening a FIFO read-only BLOCKS until a writer arrives whatever the other
      flags are (`man 7 fifo`: "Normally, opening the FIFO blocks until the other
      end is opened also"). Measured: a first cut with `O_RDONLY|O_NOFOLLOW`
      still hung, rc 124 on all three commands. On a regular file `O_NONBLOCK`
      has no effect, so the guard stays one unconditional path.
    * `S_ISREG` on the OPEN DESCRIPTOR — the test that cannot race the open, and
      the one that catches a FIFO, a socket, a device node or a directory. It
      also covers a SYMLINK whose target is one of those, which is what makes
      `follow_symlinks=True` safe: a link to `/dev/zero` is refused by the same
      test, so following it can never read without a bound.
    * `O_NOFOLLOW` — only where the LINK ITSELF must be refused, because there a
      symlink is a REFUSAL (`ELOOP`), never a read THROUGH the link.

    ⛔ THE TWO CALLER CLASSES DIFFER ON PURPOSE, AND IT IS A MEASUREMENT DECISION,
    not an oversight:

    * READERS OF THE SUBSTRATE (`read_lines` → `measure`/`plan`) pass
      `follow_symlinks=True`. A symlinked day file MUST be measured — the drain
      reads those, the seal tool handles them explicitly, and this tool's own
      cycle-8 P1 was the flagship detector reading green over bytes in a link it
      never opened. Such a file is DEFERRED: counted and reported, never
      reclaimed through the link.
    * READERS OF A RESTORE DESTINATION use the default and refuse the link,
      because there the tool would WRITE: `restore` appends into that path, and
      appending through a link publishes captured records to a file the
      substrate does not own.

    ⛔ ONE OPEN FOR EVERY READER, because the same defect kept reappearing on one
    axis at a time: cycle 2 found a row-named quarantine member that was a FIFO
    (`--verify`/`--restore` produced NO verdict in 20 s), and cycle 3 found the
    mirror shape on the DESTINATION — `restore` read the day file through
    `read_lines` BEFORE its `O_NOFOLLOW` write, so a FIFO day file blocked
    (`--restore` rc 124 while `--verify --stamp` said 0, a verifier/undo
    disagreement) and a day file symlinked to `/dev/zero` raised `MemoryError`
    out as exit **1**, the value this tool documents as `EXIT_REDUNDANT`. Any
    reader that reaches the filesystem through here gets the answer, not a hang.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(
                errno.ELOOP,
                f"{path} is a symlink — refusing to read through it: the "
                f"substrate owns regular files only, and following it could "
                f"publish or consume bytes outside that substrate") from exc
        raise
    raw = os.fdopen(fd, "rb")          # owns the descriptor from here on
    with raw:
        if not stat.S_ISREG(os.fstat(raw.fileno()).st_mode):
            raise OSError(errno.EINVAL,
                          "not a regular file", str(path))
        yield raw


def probe_restore_destination(destination: Path) -> str | None:
    """Refuse, or return ``None`` when ``restore`` could append into ``destination``.

    ⛔ READABILITY IS NOT WRITABILITY (review cycle 5, P2), and the difference is
    an operator-facing false green: `--verify` rc 0 is the signal that authorises
    deleting the quarantine — the tool's documented only copy of the dropped
    records — so a green over a destination the undo cannot write is a licence to
    destroy them. The probe this replaces opened `O_RDONLY` (the same
    `open_regular` the readers use), so a REGULAR but unwritable day file passed
    both arms while the append failed. Measured: `chmod 0400` on the purged day
    file -> `--verify --stamp S` rc 0 printing "all 1 dropped capture(s) still
    resolve", `--restore S` rc 2 `[Errno 13] Permission denied`.

    This asks the question the APPEND asks, without writing a byte: `O_WRONLY |
    O_APPEND` opens for writing and `O_APPEND` alone writes nothing, so the fd is
    opened and closed unused. `O_NOFOLLOW` keeps the symlink refusal (`ELOOP`) and
    `O_NONBLOCK` is what stops a FIFO destination from BLOCKING here — with no
    reader it fails `ENXIO` at once instead of waiting, which is why the flag is
    not optional (the same lesson as `open_regular`). A MISSING destination is not
    a refusal — `restore` CREATES it — but that is not the same as "fine": the
    creation can still fail, so the absent case falls through to
    `_refuse_if_parent_unwritable` rather than answering None outright.
    """
    try:
        fd = os.open(destination,
                     os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return _refuse_if_parent_unwritable(destination)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return (f"{destination} is a symlink — refusing to append through it; "
                    f"a restore must not publish captured records to a path this "
                    f"substrate does not own")
        return f"cannot write into {destination}: {exc}"
    os.close(fd)
    return None


def _refuse_if_parent_unwritable(destination: Path) -> str | None:
    """Refuse when a MISSING destination could not be created, else ``None``.

    ⛔ THE CREATION AXIS IS A SEPARATE QUESTION (review cycle 6, P3). The probe
    above answers "can I append into this existing file"; an absent day file is
    created by the append through `O_CREAT`, and the one component that can fail
    there is the PARENT directory. Answering "fine" for every absent destination
    left the same restore/verify disagreement this module keeps closing, one arm
    over: measured on a real stamp with the purged day file removed,

      root 0755  --verify --stamp S rc 0   --restore S rc 0
      root 0500  --verify --stamp S rc 0   --restore S rc 2  EACCES

    — and that rc 0 is still the operator's licence to delete the quarantine.

    The question is asked the way the creation asks it: `O_TMPFILE` creates an
    UNNAMED inode in the parent and nothing else, so a writable directory answers
    yes and no name is ever left behind. A filesystem that cannot do `O_TMPFILE`
    (`EOPNOTSUPP`/`EINVAL`) is asked the weaker question instead —
    `os.access(parent, W_OK|X_OK)` — rather than being passed silently; the
    residual is stated rather than hidden: `os.access` does not detect a
    read-only MOUNT (`EROFS`), which `O_TMPFILE` does.
    """
    parent = destination.parent
    # ⛔ `os.O_TMPFILE` IS LINUX-ONLY (review cycle 2, P2), and an unguarded
    # attribute lookup is a CRASH, not a fallback: on darwin it raises
    # `AttributeError` BEFORE `os.open` is called, so the `except OSError` below
    # cannot see it, it escapes `main`'s handler tuple, and the interpreter leaves
    # at exit **1** — this tool's `EXIT_REDUNDANT`, "a session was written twice".
    # Measured on the head that introduced it (CPython on darwin has no
    # `os.O_TMPFILE`): a stamp whose day file was removed reported a machine crash
    # as a data finding, on the platforms this repo's main box actually runs.
    tmpfile = getattr(os, "O_TMPFILE", 0)
    if not tmpfile:
        return _parent_unwritable_or_none(destination, parent)
    try:
        fd = os.open(parent, tmpfile | os.O_WRONLY, PRIVATE_FILE_MODE)
    except OSError as exc:
        if exc.errno in (errno.EOPNOTSUPP, errno.EINVAL):
            return _parent_unwritable_or_none(destination, parent)
        return (f"cannot create {destination}: {exc}")
    os.close(fd)
    return None


def _parent_unwritable_or_none(destination: Path, parent: Path) -> str | None:
    """The fallback the two "cannot answer" paths share: ask `os.access`.

    Weaker than `O_TMPFILE` — it does not detect a read-only MOUNT (`EROFS`),
    which `O_TMPFILE` does — but it is the answer the platform can give, and on
    this head it agreed with real `O_CREAT` on both arms (`0500` refuse, `0700`
    allow). Stated as a residual rather than passed silently.
    """
    if os.access(parent, os.W_OK | os.X_OK, effective_ids=True):
        return None
    return (f"cannot create {destination}: {parent} is not writable, so "
            f"a restore could not put this row's records back")


@contextlib.contextmanager
def open_quarantine_member(path: Path):
    """Open a quarantined ``.dropped.gz`` for reading — through `open_regular`,
    so a FIFO member cannot block and a symlink member cannot be followed.

    ⛔ A NAME GUARD IS NOT A READ GUARD (review cycle 2, P2). `_quarantine_rel_ok`
    validates a row's `quarantine` STRING and nothing else, so a member that is a
    FIFO passed it and `gzip.open` → `open(2)` blocked: measured `--verify
    --stamp`, `--restore` and `--verify` all past a 20 s bound (rc 124) with NO
    verdict at all. The member class is `_walk_files`' own docstring (
    "a DANGLING SYMLINK, a FIFO, a socket, a device node"): closed on the sweep,
    left open on the paths that OPEN the member.
    """
    with open_regular(path) as raw, gzip.GzipFile(fileobj=raw, mode="rb") as gz:
        yield gz


_STAMP_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _quarantine_dir(root: Path, stamp: str) -> Path:
    # ⛔ A STAMP BECOMES A PATH SEGMENT, so it is validated before it is joined.
    # Unvalidated, one flag produced three failures (all measured, #14986 cycle
    # 8): a NESTED stamp (`run/2026-12-02`) wrote a quarantine the no-stamp
    # `--verify` cannot even enumerate (it reads direct children of `.dedupe/`),
    # so `--verify` exited 0 over bytes it never opened; the recovery hint printed
    # `target.name`, which is only the LAST segment, so the documented `--restore`
    # failed on its first try; and an ABSOLUTE stamp escaped the substrate
    # (`Path('/x')` semantics), left a stray directory outside it, and raised an
    # uncaught `ValueError` from `relative_to` — a traceback with interpreter exit
    # 1, i.e. `EXIT_REDUNDANT`, so a crash read as "a session was written twice".
    if not _STAMP_RE.fullmatch(stamp):
        raise RuntimeError(
            f"stamp {stamp!r} is not a quarantine name — use letters, digits, "
            f"'.', '_' or '-' with no path separator (a nested or absolute "
            f"stamp writes a quarantine outside {QUARANTINE_DIRNAME}/, which "
            f"`--verify` cannot enumerate and the printed `--restore` hint "
            f"cannot resolve)")
    return root / QUARANTINE_DIRNAME / stamp


def apply(root: Path, *, stamp: str | None = None, today: date | None = None,
          now: float | None = None) -> tuple[Report, Report, Path | None, list[str]]:
    """Move the redundant copies into a quarantine.  NOTHING is unlinked.

    Returns ``(before, after, quarantine_dir, notes)``.  ``quarantine_dir`` is
    ``None`` when there was nothing to do — a run that moved nothing must not
    leave an empty directory that reads like a purge happened.
    """
    before = measure(root, today=today, now=now)
    plans = [p for p in plan(root, today=today, now=now) if p.touches]
    if not plans:
        return before, measure(root, today=today, now=now), None, []

    stamp = stamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = _quarantine_dir(root, stamp)
    # ⛔ REUSING A STAMP IS NOT A NO-OP, IT IS AN ORPHANING.  The manifest is the
    # only index `--restore` reads, so a second run writing it over an existing
    # one leaves the first run's quarantined records on disk with nothing that
    # names them — and `--restore` would report success while that run's records
    # stayed missing. Refusing is the only reversible answer.
    try:
        # ⛔ PRIVATE, at CREATION.  `mkdir(parents=True)` would create `.dedupe`
        # and the stamp directory 0755, exposing the file NAMES (day + stamp) of
        # a private corpus; and a directory created 0755 cannot be narrowed by a
        # later fchmod on the files alone.
        (root / QUARANTINE_DIRNAME).mkdir(mode=PRIVATE_DIR_MODE, exist_ok=True)
        target.mkdir(mode=PRIVATE_DIR_MODE, exist_ok=False)
    except FileExistsError:
        raise RuntimeError(
            f"the quarantine stamp {stamp!r} is already in use at {target} — "
            "re-running it would overwrite the manifest that is the ONLY index "
            "`--restore` reads, orphaning that run's records. Pick a new stamp "
            "(or `--restore`/remove the existing one first).") from None
    # ⛔ THE WHOLE CREATED CHAIN MUST BE DURABLE, not just the leaf.  `_publish`
    # fsyncs the day file's directory and `_write_manifest` fsyncs the STAMP
    # directory — but the stamp directory's own dirent lives in `.dedupe/`, and
    # `.dedupe`'s lives in the substrate root.  Sync only the leaf and a crash
    # after the day file is replaced can leave the day file's destruction durable
    # while `root/.dedupe/<stamp>/` is reachable only through unsynced dirents, so
    # `--restore` cannot resolve the stamp at all (measured: `root/.dedupe`
    # fsynced? False).  Same class as the manifest-rename fix, one level up.
    _fsync_dir_chain(target, root)
    notes: list[str] = []
    manifest: dict = {
        "issue": 3713,
        "created": datetime.now(UTC).isoformat(),
        "rule": "kept copy of (session_id, content_digest(conversation)) elsewhere",
        "files": [],
    }

    for entry in plans:
        kept_bytes = b"".join(line.raw for line in entry.keep)
        dropped_bytes = b"".join(line.raw for line in entry.drop)

        # ⛔ PROVE the bytes we are about to publish over are the bytes we read and
        # decided on. This check CAN fire (a file rewritten between `plan` and
        # here, a read that did not cover the whole file), and it is the one that
        # catches a vendored encoding slip that would silently edit a record we
        # promised to preserve byte-for-byte.
        #
        # NOTE (review P2, cycle 8): an earlier draft in this series proved the
        # keep/drop PARTITION here (`sorted(pos) == range(len(original))`). That
        # is true by CONSTRUCTION — `plan` appends each line to exactly one list —
        # so it could never fail and was removed rather than shipped as a gate
        # that reads like protection and provides none.
        if b"".join(line.raw for line in entry.original) != entry.path.read_bytes():
            raise RuntimeError(
                f"{entry.path.name}: the lines read do not reproduce the file "
                f"byte-for-byte — refusing to rewrite it")

        quarantine_file = target / f"{entry.path.name}{QUARANTINE_SUFFIX}"
        _write_quarantine(quarantine_file, dropped_bytes)
        _fsync_dir(target)

        # The quarantine must reproduce the dropped bytes exactly, or the move is
        # a destruction with extra steps.
        with gzip.open(quarantine_file, "rb") as fh:
            if fh.read() != dropped_bytes:
                raise RuntimeError(
                    f"{quarantine_file}: quarantine round-trip differs — refusing")

        # ⛔ THE INDEX LEADS THE DESTRUCTION, AND THE ROW LEADS THE INDEX.
        # The manifest is the ONLY thing `--restore` reads, so both halves have
        # to be on disk before any day file is replaced:
        #
        #   1. the quarantined BYTES, fsynced (a crash cannot leave the day
        #      file's loss durable while the copy is not);
        #   2. the ROW naming them, appended to the in-memory manifest;
        #   3. the manifest itself, atomically replaced and fsynced;
        #   4. only then `_publish` the day file.
        #
        # Order 1→2→3 matters and was got wrong twice: writing the manifest
        # before appending the row publishes an EMPTY index (measured — a raise
        # between the two left `files: []`, one day emptied, its quarantine
        # unreachable by `--restore`, and both documented recovery paths printing
        # success). The worst case of this order is a row whose day file was never
        # replaced, so `--restore` re-appends records that are still there — a
        # harmless duplicate. The opposite order is a silent loss.
        manifest["files"].append({
            "day": entry.path.name,
            "kept": len(entry.keep),
            "dropped": len(entry.drop),
            # ⛔ FORENSIC BREADCRUMB, DELIBERATELY UNREAD (review cycle 12, P3).
            # An offline inspection can hash a day file against the kept set this
            # row describes. It must NOT become a `verify` verdict: a legitimate
            # append after the purge makes the hash differ, so a mismatch proves
            # nothing — only a MATCH would, and a check that can only ever answer
            # "fine" is a no-op gate. `grep -rn kept_sha256` finding only this
            # line is the intended state; do not delete it to make the grep
            # cleaner, and do not build a gate on it.
            "kept_sha256": _sha256(kept_bytes),
            "dropped_sha256": _sha256(dropped_bytes),
            "quarantine": str(quarantine_file.relative_to(root)),
            "dropped_fingerprints": sorted(
                {f"{fp[0]}:{fp[1]}" for fp in
                 (line.fingerprint for line in entry.drop) if fp is not None}),
            "dropped_line_sha256": [_sha256(line.raw) for line in entry.drop],
        })
        _write_manifest(target, manifest)
        # ⛔ THE CHANGE TEST RUNS BEFORE THE PUBLISH.  Everything above was
        # decided from a read that happened in `plan`; publishing `kept_bytes`
        # over a file that grew since then destroys the appended records without
        # quarantining them, and no later counter can notice.  `unchanged` is
        # also the stat whose mode and timestamps the publish must carry over.
        unchanged = _unchanged_stat(entry.path, entry.before, entry.size)
        if unchanged is None:
            raise RuntimeError(
                f"{entry.path.name}: changed while the purge was reading it — "
                f"refusing. Anything appended after the read is not in the "
                f"quarantine, so replacing the file would destroy it "
                f"unrecoverably (#3870). Re-run the purge; the appended records "
                f"will be measured and this file will be settled again."
            )
        # ⛔ OPEN THE DESCRIPTOR BEFORE THE REPLACE.  `rename(2)` swaps the
        # DIRECTORY ENTRY: a descriptor opened afterwards sees the NEW inode, so
        # the concurrent writer's bytes would be invisible.  Opened BEFORE it, the
        # descriptor keeps referring to the inode being superseded — which is
        # exactly where those bytes land.  See `_reconcile_appended_tail`.
        try:
            src_fd = os.open(entry.path, os.O_RDONLY)
        except OSError as exc:
            raise RuntimeError(
                f"{entry.path.name}: cannot hold the file open across the "
                f"publish, so a concurrent append could not be recovered — "
                f"refusing: {exc}") from exc
        try:
            st0 = os.fstat(src_fd)
            if st0.st_ino != unchanged.st_ino or st0.st_size < entry.size:
                raise RuntimeError(
                    f"{entry.path.name}: replaced or truncated after the change "
                    f"test — refusing, because what would be published is not "
                    f"the file this run measured")
            _publish(entry.path, kept_bytes, mode=stat.S_IMODE(unchanged.st_mode))
            # Preserve the ORIGINAL mtime: a rewritten settled day must not read
            # as freshly written to `tools/seal_session_events.py`, whose settle
            # gate would then refuse to seal it for another grace window.  And
            # preserve the MODE: a 0600 day file that becomes 0644 turns captured
            # conversations world-readable, which is the one metadata change a
            # dedupe must not make.
            os.utime(entry.path, (unchanged.st_atime, unchanged.st_mtime))
            # ⛔ THE WINDOW AFTER THE CHANGE TEST IS CLOSED BY RECOVERY, NOT BY
            # DETECTION.  `_unchanged_stat` runs once, and between it and
            # `os.replace` sits the whole of `_publish` (temp write, fsync,
            # rename), so an append landing there was still destroyed by the
            # replace — and invisible to every counter, including
            # `_assert_nothing_lost`, whose reads both postdate the loss
            # (measured: the unique record gone, absent from the quarantine, the
            # manifest asserting the day was fully accounted for, and the run
            # reporting success).  Holding the descriptor is the only complete
            # answer; the records it takes back legitimately make the post-run
            # set GROW, which the set-based falsifier already allows.
            recovered = _reconcile_appended_tail(entry.path, src_fd, entry.size)
        finally:
            os.close(src_fd)
        if recovered:
            notes.append(
                f"{entry.path.name}: recovered {recovered} byte(s) a concurrent "
                f"writer appended during the purge — they are back on disk and "
                f"were not part of what this run measured")
        notes.append(f"{entry.path.name}: kept {len(entry.keep)} "
                     f"dropped {len(entry.drop)}")

    _write_manifest(target, manifest)
    after = measure(root, today=today, now=now)
    # ⛔ The moved totals come from the PLANS, never from `before - after`. Since
    # the falsifier tolerates a live producer appending mid-run, that subtraction
    # can go NEGATIVE, and did: with 5 records appended to today's file before the
    # `after` read, `--apply` printed `records moved: -3` while its true outcome
    # was "kept 0 dropped 2". A destruction tool's headline number must be the
    # work it actually did.
    after.moved_records = sum(len(entry.drop) for entry in plans)
    after.moved_bytes = sum(len(line.raw) for entry in plans
                            for line in entry.drop)
    _assert_nothing_lost(before, after)
    return before, after, target, notes


def _write_quarantine(path: Path, data: bytes) -> None:
    """Write the dropped bytes, and FSYNC them before anything else happens.

    The destructive side is fsynced (``_publish`` syncs its temp file and the
    directory; ``_write_manifest`` syncs its temp file), so a quarantine that is
    only ``close()``d can lose its tail in a crash AFTER the day file's loss is
    durable — `--restore` would then refuse on a sha mismatch and the records
    would be unrecoverable. Measured with `strace`: the gz fd carried no fsync at
    all, and the stamp directory was never synced.
    """
    with open(path, "wb") as raw_fh:
        # ⛔ THE QUARANTINE HOLDS THE SAME CONVERSATIONS AS THE DAY FILE IT CAME
        # FROM.  `open` created it `\0666 & ~umask` (0644 in practice), so
        # purging a 0600 day file copied its transcripts into a world-readable
        # `.dropped.gz` one directory over — the tool preserved the day file's
        # mode and published the very same bytes to every local user (measured:
        # 0o644 for the gz, and its content verified as the transcripts).  The
        # substrate is type-2 user data (#3870); the copies are never WIDER than
        # the original, so 0600 is applied at creation, before a byte is written.
        os.fchmod(raw_fh.fileno(), PRIVATE_FILE_MODE)
        with gzip.GzipFile(fileobj=raw_fh, mode="wb") as fh:
            fh.write(data)
        # ⛔ THE FSYNC MUST FOLLOW THE `with`, NOT SIT INSIDE IT.  `GzipFile`
        # writes the final deflate block, the CRC32 and the ISIZE on CLOSE, so an
        # fsync taken inside the `with` covers everything EXCEPT the last bytes —
        # and the day file's destruction that follows is durable.  A crash then
        # leaves a `.dropped.gz` with no trailer: `--restore` refuses on the sha
        # mismatch, which is exactly the failure this docstring says it prevents.
        # Measured before the fix: 52 bytes at the fsync point, 62 after close.
        # (`seal_session_events.py` sidesteps this by `gzip.compress`-ing a whole
        # member first; either shape is correct, this one keeps one pass.)
        raw_fh.flush()
        os.fsync(raw_fh.fileno())


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir_chain(directory: Path, stop: Path) -> None:
    """fsync ``directory`` and every parent up to (and including) ``stop``.

    A newly created directory's dirent lives in its PARENT, so persisting the leaf
    alone leaves the chain that names it unproven.  ``stop`` bounds the walk so a
    tool run never fsyncs above the substrate it was pointed at.
    """
    stop = stop.resolve()
    current = directory.resolve()
    while True:
        _fsync_dir(current)
        if current == stop or current.parent == current:
            return
        current = current.parent


def _write_manifest(target: Path, manifest: dict) -> None:
    """Atomically (re)write the quarantine's index, and make the RENAME durable.

    Called BEFORE each day file is replaced, so the index never lags the
    destruction it describes (see the write-ahead note in :func:`apply`).

    ⛔ FSYNCING THE TEMP FILE IS NOT FSYNCING THE RENAME.  `os.replace` changes a
    directory entry, and a directory entry is only durable once the DIRECTORY is
    fsynced — so a manifest written this way could survive as bytes with no dirent
    pointing at them, leaving the day file's destruction durable and its
    quarantine unreachable.  Measured with an os.fsync/os.replace trace: the stamp
    directory was synced only BEFORE each manifest write (by the previous
    iteration), so the LAST row — the only row of a single-file run — rode a
    rename that was never directory-synced.  `_publish` already does this for the
    day file; the index gets the same treatment.
    """
    body = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    tmp = target / f".{MANIFEST_NAME}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        # The index names session ids and content digests — private too.
        os.fchmod(fh.fileno(), PRIVATE_FILE_MODE)
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target / MANIFEST_NAME)
    _fsync_dir(target)


def _publish(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Atomically replace ``path`` with ``data`` on a NEW INODE.

    ⛔ The new inode is a SAFETY property, not an implementation detail: the
    drain's cursor is a consumed-record count bound to ``(device, inode)``, and
    its ``note_identity`` RESETS the index space when that identity changes.
    Keeping the inode (truncate + write) would leave the stale index in place and
    skip every record behind a dropped one — a silent capture loss.  The price is
    a re-read of the day, which is a re-POST the server upserts on
    ``session_id``.

    ⛔ ``mode`` is the ORIGINAL file's mode and it is applied BEFORE the bytes are
    written: `open(tmp, "wb")` would otherwise create the replacement `0666 &
    ~umask` (0644 in practice), so a 0600 day file — captured conversations —
    became world-readable after a "non-destructive" purge.  Observed: 0o600 in,
    0o644 out.  ``os.replace`` carries the temp's mode onto the day file, so
    fixing it here is what makes the purge metadata-preserving.
    """
    tmp = path.with_name(f".{path.name}.dedupe-{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        if mode is not None:
            os.fchmod(fh.fileno(), mode)
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _reconcile_appended_tail(path: Path, src_fd: int, offset: int) -> int:
    """Put back whatever a concurrent writer appended to the inode we replaced.

    ⛔ WHY A DESCRIPTOR AND NOT A SECOND `stat`.  `rename(2)` swaps the directory
    entry and leaves open descriptors referring to the OLD inode (man2: *"Open
    file descriptors for oldpath are also unaffected"*).  So `src_fd`, opened
    before ``_publish``, is the only handle on the bytes a backfill / peer
    `--restore` / second lane wrote between this run's read and the replace.
    `stat`ing the PATH after the replace can never see them — the path now names
    the rewrite.

    Every byte after ``offset`` (the exact number of bytes this run read) is
    appended verbatim: a torn half-line must stay a torn half-line, which is the
    same rule the rest of this tool applies to unparsable bytes — interpreting it
    is what dropped such records in the first place.

    The mtime is deliberately NOT restored after a recovery: the file DID change
    now, so it must read as live and wait out another settle-grace window before
    any future run rewrites it.

    Returns the number of bytes recovered (0 when nothing was appended).
    """
    try:
        st = os.fstat(src_fd)
    except OSError:                                        # pragma: no cover
        return 0
    if st.st_size <= offset:
        return 0
    tail = os.pread(src_fd, st.st_size - offset, offset)
    if not tail:
        return 0
    with open(path, "ab") as fh:
        fh.write(tail)
        fh.flush()
        os.fsync(fh.fileno())
    return len(tail)


def _assert_nothing_lost(before: Report, after: Report) -> None:
    """The falsifier, run on every apply.

    The invariant is one-directional: the set of distinct (session_id, turns)
    identities may GROW but must never SHRINK, and each non-record counter may
    grow but never shrink.

    Comparing COUNTS (the previous draft) was wrong in both directions, and it
    failed loudly in the harmless one: ``measure`` includes the DEFERRED files —
    today's, which a live ``reflect-hook`` producer is still appending to — so a
    correct, fully-completed ``--apply`` raised "a unique record was lost or
    duplicated" whenever a session was captured mid-run, and ``main`` then
    reported a failed purge that had actually succeeded. Measured by appending
    one record between the two reads. In the other direction, arithmetic cannot
    see a loss masked by a simultaneous arrival; a set difference can.
    """
    lost = before.keys - after.keys
    if lost:
        sample = sorted(lost)[:3]
        raise RuntimeError(
            f"{len(lost)} distinct capture(s) vanished: "
            f"{before.distinct_keys} -> {after.distinct_keys} — a unique record "
            f"was lost; e.g. {sample}")
    for name, was, now_is in (
            ("unparsable", before.unparsable, after.unparsable),
            ("id-less", before.idless, after.idless),
            ("malformed-turn", before.malformed_turns, after.malformed_turns)):
        if now_is < was:
            raise RuntimeError(
                f"{name} records were destroyed: {was} -> {now_is} — a record "
                f"that could not be proven redundant was not preserved")


# ── restore / verify ─────────────────────────────────────────────────────


def restore(root: Path, stamp: str) -> str | None:
    """Put a quarantine's records back, appended to their day file.

    Restore APPENDS rather than rewrites: a restore that replaced a day file
    would discard anything captured since the purge, and the substrate only ever
    grows by appending.  Re-appending a record the file already holds would be a
    NEW duplicate, so a record whose fingerprint is already present is skipped
    and reported by count — the restore's job is to make nothing missing, not to
    re-create the redundancy.
    """
    target = _quarantine_dir(root, stamp)
    manifest_path = target / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return f"cannot read {manifest_path}: {exc}"
    # ⛔ A manifest that PARSES but is not an object (`[]`, `"x"`, `3`) crashed
    # both `--verify` and `--restore` with an AttributeError — which is not in
    # `main`'s handler, so it escaped as a traceback with interpreter exit 1, and
    # 1 is `EXIT_REDUNDANT`: a caller reading the documented {1, 4} contract saw
    # "a session was written twice" for a crash. The files-list check below was
    # already here; the is-a-dict check it needs was not.
    if not isinstance(manifest, dict):
        return (f"{manifest_path} is not a manifest object "
                f"(got {type(manifest).__name__}) — its rows cannot be read")
    files = manifest.get("files")
    if not isinstance(files, list):
        return f"{manifest_path} has no 'files' list — nothing to restore"
    if not files:
        # ⛔ PRESENT-BUT-ROWLESS IS NOT CLEAN. The manifest is the only thing that
        # says which day a `.dropped.gz` belongs to, so rows lost to a truncated
        # or damaged manifest leave the quarantined bytes unreachable — and
        # reporting `restored 0 record(s)` with exit 0 over that is the same
        # false-clean the no-INDEX arm already refuses one branch up. An EMPTY
        # stamp dir (crash before any work) stays a legitimate no-op.
        orphans = sorted(
            entry.name for entry in os.scandir(target)
            if entry.name.endswith(QUARANTINE_SUFFIX))
        if orphans:
            return (f"{manifest_path} lists no rows, but {len(orphans)} "
                    f"quarantine file(s) sit beside it ({', '.join(orphans[:3])})")
        return None

    # ⛔ SHAPE FIRST, THEN STRANDED, THEN MUTATE. Both refusals must land before a
    # single record is re-appended: a restore that half-runs and then reports a
    # problem has already re-created part of the duplication the purge removed,
    # against an index it then declares unusable.
    for row in files:
        if not isinstance(row, dict):
            # ⛔ A NON-OBJECT ROW IS NOT "NOTHING TO DO". The rowless arm above
            # refuses a manifest that names no rows while quarantined bytes sit
            # beside it, because the manifest is the ONLY thing that says which
            # day a `.dropped.gz` belongs to. A list whose every entry is a
            # non-object is the SAME state one shape over: `restore` skipped
            # each one, `restored` stayed 0, and `main` printed "restore S
            # complete" with exit 0 over a quarantine holding the only copy of a
            # dropped record — while `verify`/`quarantine_problems` refuse that
            # on-disk shape, so the undo path and the verifier disagreed about a
            # state. Measured: {"files": [5]} beside a live `.dropped.gz` ->
            # restore rc 0, verify rc 3. A damaged index cannot be undone by
            # guessing which day each member belongs to, so refuse it.
            return (f"{manifest_path}: a row is not an object "
                    f"(got {type(row).__name__}) — its records cannot be "
                    f"restored, so this manifest cannot be undone")

    # ⛔ A MEMBER BESIDE A VALID, NON-EMPTY MANIFEST CAN STILL BE UNINDEXED, and
    # `restore` reported "complete" over it. The rowless and non-object arms cover
    # a damaged INDEX; this is a damaged-or-truncated WRITE SEQUENCE, reachable
    # from `apply`'s own crash window (the member is written, then its row is
    # published by `_write_manifest`). Reproduced: `_write_manifest` raising
    # ENOSPC on the second day left both `.dropped.gz` files on disk with a
    # manifest naming only the first — `--restore` exited 0 and said "complete",
    # while `--verify` exited 3 with "has no manifest row — its records can be
    # neither checked nor restored". Restoring what IS indexed and reporting
    # success tells the operator the purge is undone when part of it is not.
    stranded = _unindexed_members(target, files)
    if stranded:
        # ⛔ NAME THE REMEDY, NOT JUST THE PROBLEM. Refusing before mutating is
        # right, but in the exact state this arm cites (a mid-run abort: the day
        # file that WAS replaced stays unrestored, and BOTH `--verify` branches
        # also refuse) a bare refusal leaves the operator wedged with no in-tool
        # path. The remedy below was verified end to end: with the unindexed
        # member moved out, the indexed rows restore cleanly (rc 0), so the purge
        # is undoable by hand and the tool says how.
        #
        # ⛔ THE DESTINATION IS PER-SUBSTRATE **AND** PER-STAMP, and BOTH keys are
        # load-bearing. Member names are date-derived (`2026-11-30.jsonl.dropped.gz`),
        # so the same day basename recurs — and the DEFAULT stamp is
        # `datetime.now(UTC)` at SECOND resolution, so two different `--root`
        # substrates swept in the same second produce the SAME stamp too. Keying on
        # the stamp alone therefore re-creates the collision it was added to close,
        # through the documented default rather than a mistyped flag: measured, two
        # substrates swept with no `--stamp` both printed
        # `~/session-events-stranded/20261202T195154Z`, and applying each remedy
        # verbatim left ONE 129-byte file — the second silently replacing the first,
        # no warning. The path therefore carries BOTH `root.name` AND the stamp, and
        # ⛔ `root.parent` ALONE IS NOT PER-SUBSTRATE: it is per-parent-DIRECTORY. The
        # default substrate is `~/.tortoise/session-events`, and the documented
        # `TORTOISE_SESSION_EVENTS_DIR` override invites a second substrate BESIDE it
        # (a sibling under `~/.tortoise`), which shares `root.parent` — measured: two
        # sibling roots swept with `--stamp 2026-12-02` printed the SAME destination
        # and the second `mv` silently replaced the first (one 138-byte file left).
        # The vault sits OUTSIDE the substrate, so `--verify`/`measure` never see it.
        #
        # ⛔ AND THE PATHS ARE SINGLE-QUOTED in the rendered command. `root.parent`
        # is arbitrary filesystem text: unquoted, a substrate under a directory with
        # a space made `mkdir -p` treat the tail as a second ARGUMENT — it "succeeded"
        # while creating a stray tree in the operator's CWD — and the `mv` then failed
        # (`cannot stat '/…/My'`), a half-executed remedy the sentence calls
        # "verified".
        return (f"{manifest_path}: {len(stranded)} quarantine member(s) are not "
                f"named by any row, so they cannot be restored: "
                f"{'; '.join(stranded[:3])}. "
                f"Remedy (verified): move the unindexed member(s) OUT OF THE "
                f"SUBSTRATE, INTO A PER-SUBSTRATE, PER-STAMP DIRECTORY — "
                f"`mkdir -p '{root.parent}/session-events-stranded/{root.name}/"
                f"{target.name}' && mv '<the path shown before \"has no "
                f"manifest row\">' '{root.parent}/session-events-stranded/"
                f"{root.name}/{target.name}/'` — then re-run "
                f"`--restore {target.name}`; the rows that ARE indexed restore, "
                f"and the moved member keeps the bytes it holds. "
                f"⛔ Do NOT move it to {target.parent}/: a member sitting "
                f"directly in the quarantine root is reported by `--verify` as "
                f"\"under NO stamp directory\" and keeps that check red until "
                f"it is moved outside the substrate")

    restored = 0
    for row in files:
        if not isinstance(row, dict):
            # ⛔ A NON-OBJECT ROW IS NOT "NOTHING TO DO". The rowless arm above
            # refuses a manifest that names no rows while quarantined bytes sit
            # beside it, because the manifest is the ONLY thing that says which
            # day a `.dropped.gz` belongs to. A list whose every entry is a
            # non-object is the SAME state one shape over: `restore` skipped
            # each one, `restored` stayed 0, and `main` printed "restore S
            # complete" with exit 0 over a quarantine holding the only copy of a
            # dropped record — while `verify`/`quarantine_problems` refuse that
            # on-disk shape, so the undo path and the verifier disagreed about a
            # state. Measured: {"files": [5]} beside a live `.dropped.gz` ->
            # restore rc 0, verify rc 3. A damaged index cannot be undone by
            # guessing which day each member belongs to, so refuse it.
            return (f"{manifest_path}: a row is not an object "
                    f"(got {type(row).__name__}) — its records cannot be "
                    f"restored, so this manifest cannot be undone; "
                    f"{restored} record(s) from earlier rows were restored")
        day = row.get("day")
        rel = row.get("quarantine")
        if not isinstance(day, str) or not isinstance(rel, str):
            return f"{manifest_path}: a row is missing day/quarantine"
        if not _quarantine_rel_ok(rel):
            return (f"{manifest_path}: a row's quarantine path is not a plain "
                    f"path under {QUARANTINE_DIRNAME}/ ({rel!r})")
        destination = root / day
        # ⛔ BOTH CHECKS, AND THE ORDER MATTERS (review P2, cycle 15).  The regex is
        # applied to the FULL string so a `../` cannot escape `root`; `day_of`
        # supplies the CALENDAR check the regex cannot (`\d{2}` accepts `13` and
        # `45`).  ⛔ `day_of` ALONE IS NOT A SUBSTITUTE — it reads `Path(name)`,
        # which strips a leading `../`, so `../2026-11-30.jsonl` is regex-REJECTED
        # but day_of-ACCEPTED (measured); using it alone would open the traversal
        # hole the regex closes.  Trusting the regex alone accepted
        # `2026-13-45.jsonl`: `restore` then wrote the record into a name
        # `classified_day_files` skips (`day_of` → None), printed "restore …
        # complete", and `--check` counted that file in NO figure at all — a
        # restore that misses plus a false clean, on the recovery path.
        if not _DAY_FILE_RE.match(day) or day_of(Path(day)) is None:
            return f"{manifest_path}: {day!r} is not a day file name"
        quarantine_file = root / rel
        try:
            with open_quarantine_member(quarantine_file) as fh:
                body = fh.read()
        except (OSError, EOFError, zlib.error) as exc:
            # `zlib.error` is NEITHER an OSError NOR a RuntimeError, so it escaped
            # both this handler and `main`'s and surfaced as a traceback with exit
            # 1 — not the documented EXIT_ERROR, and with the rows already
            # restored unreported. `measure` already treats a corrupt member this
            # way one function over.
            return (f"cannot read {quarantine_file} after restoring {restored} "
                    f"record(s) from earlier rows: {exc}")
        if _sha256(body) != row.get("dropped_sha256"):
            return (f"{quarantine_file}: sha256 does not match the manifest — "
                    "refusing to restore evidence that is not the evidence")
        # ⚠️ DELIBERATELY `destination`-only.  A reviewer proposed widening this
        # to the whole substrate so a restore cannot re-create a cross-day
        # duplicate; that would make `--restore` a NO-OP in the normal case (the
        # kept copy of a dropped record always exists somewhere by construction),
        # and it reds three rows whose documented intent is the opposite:
        # `--restore` is the UNDO of `--apply`, so re-appending what the purge
        # removed is the job, and the `--check` alarm it re-raises is then
        # CORRECT (the cleanup was undone).  What is skipped here is only a copy
        # the TARGET file already holds, which would be a duplicate the file did
        # not have before.  The open question is the CLI's wording ("a restore
        # must not re-create the duplication it removed"), which reads wider than
        # this rule — reported to the next lane rather than silently re-scoped.
        present: set[tuple[str, str]] = set()
        # ⛔ THE READ IS A REFUSAL OR IT IS NOTHING (review cycle 3, P2). This
        # read runs BEFORE the `O_NOFOLLOW` write below, so on its own it put the
        # whole recovery command outside that guard: a FIFO at the day path BLOCKED
        # (`--restore` rc 124 with no verdict, while `--verify --stamp` answered 0 —
        # a verifier/undo disagreement over one tree), and a day file symlinked to
        # `/dev/zero` raised `MemoryError` out as interpreter exit 1, the value
        # this tool documents as `EXIT_REDUNDANT` ("a session was written twice").
        # `read_lines` now refuses both through `open_regular`; what is added here
        # is the CONVERSION into a refusal RETURN rather than an exception, so the
        # undo path still answers instead of exiting with a traceback.
        try:
            existing = read_lines(destination) if destination.exists() else []
        except OSError as exc:
            return (f"cannot read {destination} before restoring into it: {exc} "
                    f"— {restored} record(s) from earlier rows were restored")
        for line in existing:
            fp = line.fingerprint
            if fp is not None:
                present.add(fp)
        pending = []
        for line in body.splitlines(keepends=True):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                pending.append(line)
                continue
            fp = fingerprint(record)
            if fp is not None and fp in present:
                continue
            pending.append(line)
        # ⛔ THE DESTINATION IS PROBED BEFORE THE SHORT-CIRCUIT (review cycle 4,
        # P3). `if not pending: continue` skipped every destination check, so on a
        # tree where each record was already present `restore` printed
        # "restore S complete" with exit 0 while `--verify --stamp` refused the
        # SAME tree (rc 3) — the "one shape cannot be both clean and unrestorable"
        # contradiction the destination arm exists to prevent, reintroduced by
        # this commit's own short-circuit. `os.lstat` (not `.exists()`) so a
        # DANGLING symlink is probed too — `.exists()` follows the link, answers
        # False, and would skip the very case `open_regular` refuses.
        try:
            os.lstat(destination)
            destination_present = True
        except FileNotFoundError:
            destination_present = False
        except OSError as exc:
            return (f"cannot stat {destination} before restoring into it: {exc} "
                    f"— {restored} record(s) from earlier rows were restored")
        if destination_present:
            try:
                with open_regular(destination):
                    pass
            except OSError as exc:
                return (f"cannot write into {destination}: {exc} — "
                        f"{restored} record(s) from earlier rows were restored")
            # ⛔ AND THE WRITE ITSELF (review cycle 5, P2): the read above proves
            # the destination is readable, never that it is writable, and a
            # regular-but-unwritable day file passed it while the append below
            # failed `EACCES`. Same probe the verifier uses, so the two answer the
            # same question and cannot disagree again.
            refusal = probe_restore_destination(destination)
            if refusal is not None:
                return (f"{refusal} — {restored} record(s) from earlier rows "
                        f"were restored")
        if not pending:
            continue
        # ⛔ AN UNTERMINATED TAIL IS A MERGE HAZARD, and it is the common case
        # here: the substrate's last line can be a torn append (this box's real
        # corpus carries 13 across 36 days), which `read_lines` preserves
        # byte-for-byte BECAUSE the tool must not edit a line it cannot read.
        # Appending straight onto it concatenates the restored record into the
        # fragment — both become unreadable, and the record the restore exists to
        # bring back is destroyed. A separator, and a terminator on every
        # restored line, is the difference between appending and splicing.
        needs_separator = False
        try:
            if destination.exists():
                # Same bounded open as the read above, so the last-byte probe
                # cannot follow a link either (the second site cycle 3 named).
                # SEEK to the last byte rather than reading the file a second time.
                with open_regular(destination) as fh:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell():
                        fh.seek(-1, os.SEEK_END)
                        needs_separator = fh.read(1) != b"\n"
        except OSError as exc:
            return (f"cannot read {destination} before restoring into it: {exc} "
                    f"— {restored} record(s) from earlier rows were restored")
        body = b"".join(
            chunk if chunk.endswith(b"\n") else chunk + b"\n"
            for chunk in pending)
        # ⛔ A day file this run has to CREATE must be as private as the copies it
        # is restoring: `open(..., "ab")` created it 0644 beside its 0600
        # siblings (measured: a restored 118-byte day file at 0o644).
        #
        # ⛔ `O_NOFOLLOW`, because `--restore` is the tool's documented RECOVERY
        # command and it was the one write path that still followed a link
        # (review P1, cycle 11). `apply` refuses a symlinked day file before it
        # ever enters a plan, and `_publish` uses `os.replace`, which replaces the
        # NAME and never writes through the target — so restore was the remaining
        # hole: on a substrate whose day file is a symlink it APPENDED captured
        # conversations to wherever the link pointed and reported
        # `restore ... complete`, exit 0. Measured against a link to a file
        # outside the substrate (the outside file gained a record) and against a
        # DANGLING link (the tool CREATED the outside file).
        #
        # `O_NOFOLLOW` is atomic with the open, so unlike an `lstat` before it
        # there is no window to swap the link in afterwards; the refusal is the
        # same fail-closed shape `apply` already uses.
        try:
            fd = os.open(destination,
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                         PRIVATE_FILE_MODE)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return (f"{destination} is a symlink — refusing to append "
                        f"through it, which would publish captured records to a "
                        f"path this substrate does not own")
            return f"cannot open {destination}: {exc}"
        with os.fdopen(fd, "ab") as fh:
            if needs_separator:
                fh.write(b"\n")
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        restored += len(pending)
    print(f"restored {restored} record(s) from {target}")
    return None


def _manifest_rows(stamp_dir: Path, manifest_path: Path,
                   manifest: object) -> tuple[list[dict], list[str]]:
    """The manifest's rows, plus every problem with its SHAPE.

    ⛔ ONE loader for `quarantine_problems` and `verify` (the two branches that
    read drops and therefore drifted — review P1/P2).  `restore` carries its own
    inline copy and does NOT call this: it restores from the quarantined BYTES
    rather than from the fingerprints, so a damaged fingerprint list cannot make
    it restore the wrong records.  That divergence is a recorded residual, not a
    claim that the three agree.

    A `files` that is absent, empty or not a list is a PROBLEM, never "nothing
    to check":

      1. `{}` (or a manifest rewritten without its rows) made
         `manifest.get("files") or []` iterate an empty list, so `verify`
         returned `True, "all 0 dropped capture(s) still resolve"` — a FALSE
         PASS over a quarantine that holds the only copy of a dropped record.
         `restore` on the same state correctly refuses ("nothing to restore"),
         so the two disagreed about one on-disk shape.
      2. `{"files": 5}` made `for row in 5` raise `TypeError`, which is not in
         `main`'s handler, so it escaped as a traceback with interpreter exit
         **1** — the documented `EXIT_REDUNDANT`, i.e. "a session was written
         twice", for a crash.

    The absence of a rows list is only benign when the stamp directory holds no
    quarantine member at all; `_unindexed_members` decides that, using the rows
    this function returns.
    """
    if not isinstance(manifest, dict):
        return [], [f"{manifest_path} is not a manifest object "
                    f"(got {type(manifest).__name__})"]
    raw = manifest.get("files")
    if not isinstance(raw, list):
        # ⛔ A structural defect on its own: a `files` that is not a list is a
        # damaged index even when nothing is on disk, and reading it as "zero
        # rows" made `--verify` return PASS over a quarantine whose bytes may be
        # gone (`all 0 dropped capture(s) still resolve`, exit 0).  Stricter than
        # the empty-list arm below on purpose: an empty list is a legitimate
        # crash-before-any-work shape, a non-list never is.
        return [], [f"{manifest_path} has no 'files' list "
                    f"(got {type(raw).__name__})"]
    if not raw:
        # ⛔ "lists no rows" is the phrase the rowless-manifest row asserts, and it
        # is the right one: a manifest that EXISTS but names no day is the
        # damaged-index shape, not the empty one — the `.dropped.gz` bytes are on
        # disk and nothing says which day they belong to, so `restore` cannot
        # reach them.  Reading row-absence as clean is the same false-PASS the
        # manifest-ABSENCE arm refuses.  (No rows AND no bytes = crash before any
        # work, still legitimately clean.)
        orphans = _unindexed_members(stamp_dir, [])
        if not orphans:
            return [], []
        return [], [f"{manifest_path} lists no rows", *orphans]
    rows = [row for row in raw if isinstance(row, dict)]
    problems: list[str] = []
    if len(rows) != len(raw):
        problems.append(f"{manifest_path}: {len(raw) - len(rows)} of {len(raw)} "
                        f"row(s) are not objects")
    # ⛔ A `dropped_fingerprints` that is PRESENT and not a list is a shape problem,
    # checked HERE because this is the one loader `verify` and
    # `quarantine_problems` share — and the split between them about one on-disk
    # state is the drift this function exists to end (review P1).  ⛔ `restore` is
    # NOT one of its callers and deliberately so; see the docstring above.  This
    # sentence said "`verify`, `restore` and `quarantine_problems`" until a review
    # caught that the correction had been applied to the docstring and not here.
    #
    # Reachable and misreported before this: `{"dropped_fingerprints": 5}` made
    # `for item in row.get(...) or []` raise `TypeError`, which is NOT in `main`'s
    # handler, so `--verify --stamp` exited **1** — the documented
    # `EXIT_REDUNDANT`, i.e. "a session was written twice", for a damaged index.
    # The no-stamp `--verify` never reads the field and passed the same shape, so
    # the two branches also disagreed about it.
    #
    # `None`/absent/EMPTY is NOT benign when the same row says it dropped
    # something (review P2, cycle 11 — the first cut of this comment got it
    # backwards and asserted the opposite).  `plan` only drops a line whose
    # `fingerprint is not None`, and `apply` only visits a plan with
    # `touches` (`bool(self.drop)`), so a row this tool WRITES always carries
    # `dropped >= 1` and a NON-EMPTY list.  Reading an empty/absent one as legal
    # let `verify` iterate zero entries, count `checked == 0`, and certify the
    # purge "all 0 dropped capture(s) still resolve" over a capture that resolves
    # nowhere — the same false-PASS class this loader refuses for `files`, for a
    # non-list `dropped_fingerprints`, and for an unparsable entry.  The
    # quarantined bytes survive, but nothing tells the operator to restore them,
    # which is the whole job of `--verify`.  A row with `dropped == 0` naming no
    # fingerprints stays legitimate (nothing to name).
    for row in rows:
        # ⛔ `day` AND `quarantine` ARE SHAPE, and this loader did not check them,
        # so the undo path and the verifier still disagreed about one on-disk
        # state — the exact sentence the non-object arm was graded on ("one shape
        # cannot be both clean and unrestorable"). `restore` validates `day`
        # itself and refuses; `verify`/`quarantine_problems` never looked, so a
        # row whose day is `"not-a-day-file"` gave `--verify --stamp` exit 0
        # (`all 1 dropped capture(s) still resolve`) over a quarantine `--restore`
        # refuses. Same damage class as `{"files": 5}`: a half-written or
        # hand-edited index. Checking it HERE is what keeps the three paths from
        # drifting a fourth time.
        day = row.get("day")
        rel = row.get("quarantine")
        # ⛔ BOTH CHECKS — see the sibling arm in `restore` for why `day_of` alone
        # would readmit `../` traversal: the regex is the SEPARATOR guard (full
        # string, `^`-anchored) and `day_of` is the CALENDAR guard.  A row naming
        # `2026-13-45.jsonl` passes the regex and is refused here.
        if (not isinstance(day, str) or not _DAY_FILE_RE.match(day)
                or day_of(Path(day)) is None):
            problems.append(
                f"{manifest_path}: a row's day is not a day file name "
                f"({day!r}) — its records cannot be restored")
        if not isinstance(rel, str) or not _quarantine_rel_ok(rel):
            problems.append(
                f"{manifest_path}: a row's quarantine path is not a plain path "
                f"under {QUARANTINE_DIRNAME}/ ({rel!r}) — its records cannot be "
                f"read")
        dropped = row.get("dropped_fingerprints")
        claimed = row.get("dropped")
        line_hashes = row.get("dropped_line_sha256")
        if dropped is not None and not isinstance(dropped, list):
            problems.append(
                f"{manifest_path}: a row's dropped_fingerprints is not a list "
                f"(got {type(dropped).__name__})")
            continue
        # ⛔ THE COUNT IS WITNESSED TWICE, AND THE TWO WITNESSES DIFFER IN KIND
        # (review P2, cycle 12 — the first cut graded only emptiness, so a row
        # whose drop information was gone entirely still certified a purge over
        # ZERO examined captures).  `dropped_line_sha256` is a LIST comprehension
        # — one entry per dropped line — so its length EQUALS `dropped` and can be
        # compared exactly.  `dropped_fingerprints` is a SET comprehension, so
        # duplicate lines (one record written three times: the first kept, the
        # rest dropped) COLLAPSE into one entry and `len(...) <= dropped`.  That
        # is MEASURED on a healthy manifest (dropped=2, len(fingerprints)=1), so
        # comparing the set's length to `dropped` would REFUSE a legitimate index
        # — the one failure this loader must not produce.  The per-line witness is
        # therefore graded exactly, and the fingerprint set only for whether it
        # exists when something WAS dropped, and for naming more than the count
        # (which no healthy manifest can do).
        if isinstance(line_hashes, list):
            if isinstance(claimed, int) and len(line_hashes) != claimed:
                problems.append(
                    f"{manifest_path}: a row states dropped={claimed} but its "
                    f"dropped_line_sha256 names {len(line_hashes)} line(s) — the "
                    f"per-line witness disagrees with the count")
            elif not isinstance(claimed, int) and line_hashes:
                # The count is gone but the per-line witness survives, so recover
                # the count from it rather than reading the row as "dropped none".
                claimed = len(line_hashes)
        # ⛔ A ROW THAT NAMES A QUARANTINE MEMBER DID DROP SOMETHING: `apply` only
        # visits a plan with `touches` (`bool(self.drop)`) and writes the member
        # first, so the member's presence is a witness that survives the removal
        # of BOTH count fields.  This is what closes the "drop information gone
        # entirely" arm; the positive `dropped` count is kept as a second witness.
        wants_names = bool(row.get("quarantine")) or (
            isinstance(claimed, int) and claimed > 0)
        if wants_names and not dropped:
            problems.append(
                f"{manifest_path}: a row dropped record(s) but names no "
                f"dropped_fingerprints, so `--verify` would examine ZERO "
                f"captures and still certify the purge reversible")
        if isinstance(claimed, int) and isinstance(dropped, list) and len(dropped) > claimed:
            problems.append(
                f"{manifest_path}: a row names {len(dropped)} dropped "
                f"fingerprint(s) but states dropped={claimed} — more names than "
                f"the count allows")
    problems.extend(_unindexed_members(stamp_dir, rows))
    return rows, problems


def _unindexed_members(stamp_dir: Path, rows: list[dict]) -> list[str]:
    """Quarantine members in ``stamp_dir`` that NO row names.

    ⛔ REACHABLE FROM THIS TOOL'S OWN CRASH WINDOW, with no external damage
    (review P1b): `apply` writes the member and *then* appends its row, so a
    crash between the two leaves an orphaned `.dropped.gz`.  It is the only
    copy of the records it holds, `restore` will never put it back (no row says
    which day), and the stamp-level sweep below only noticed the case where the
    manifest was absent ENTIRELY.  Reported per member, so the operator is told
    which file is stranded rather than that "the quarantine" is suspect.
    """
    try:
        members = sorted(e.name for e in os.scandir(stamp_dir)
                         if e.name.endswith(QUARANTINE_SUFFIX))
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"cannot list {stamp_dir}: {exc}"]
    if not members:
        return []
    indexed = {Path(rel).name for rel in
               (row.get("quarantine") for row in rows)
               if isinstance(rel, str)}
    return [f"{stamp_dir / name} has no manifest row — its records can be "
            f"neither checked nor restored"
            for name in members if name not in indexed]


def quarantine_problems(root: Path, stamp: str | None = None) -> list[str]:
    """Every manifest row's quarantined bytes must still be there and INTACT.

    ⛔ A VERIFY THAT NEVER READS THE QUARANTINE IS A FALSE PASS OVER AN UNREAD
    STATE (measured: overwriting a `.dropped.gz` with garbage left `--verify`
    exiting 0 in both branches, because the stamp branch only mapped
    `dropped_fingerprints` against the substrate and never compared
    `dropped_sha256` to the file).  It is also the claim `verify`'s own docstring
    makes, so a reader would trust an assurance nothing executed.
    """
    base = root / QUARANTINE_DIRNAME
    try:
        stamps = ([stamp] if stamp is not None
                  else sorted(e.name for e in os.scandir(base) if e.is_dir()))
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"cannot list {base}: {exc}"]
    problems: list[str] = []
    if stamp is None:
        # ⛔ A QUARANTINE ONE LEVEL DEEPER IS INVISIBLE TO THE WALK ABOVE, and
        # "invisible" read as "clean": a `--stamp run/2026-12-02` written before
        # the stamp guard existed still makes `--verify` exit 0 over bytes it
        # never opened.  The guard stops new ones; only this sweep can report the
        # existing ones — and reporting it is what makes the state recoverable
        # (the operator moves the directory to a valid stamp name, preserving
        # every byte, and `--restore` accepts it again).
        # ⛔ A MEMBER SITTING DIRECTLY IN `.dedupe/` IS UNDER NO STAMP, and the
        # old exemption here (`nested.parent == base: continue`) skipped it on
        # the premise that the stamp loop above covers it. That loop enumerates
        # DIRECTORIES only, so nothing covered it: `--verify` read green and
        # `quarantine_problems` returned [] over bytes no code had opened.
        # Measured: a 72-byte `.dedupe/2026-11-30.jsonl.dropped.gz` -> verify ok
        # True. `apply` cannot produce this shape, but "not producible by us" is
        # not "readable as clean", and this tool's whole job is that distinction.
        #
        # ⛔ THE `else:` BRANCH OF `_walk_files` IS LOAD-BEARING, not defensive —
        # and it is NOT an `is_file()` filter (an earlier cut used one, and that is
        # the regression 5fe65302 fixed). `--stamp` accepts any
        # `[A-Za-z0-9][A-Za-z0-9._-]*`, so a LEGAL stamp can itself end in
        # `.dropped.gz` — `apply --stamp 2026-11-30.jsonl.dropped.gz` then creates
        # `.dedupe/2026-11-30.jsonl.dropped.gz/` as a DIRECTORY. A name-only match
        # reported that fully-indexed, fully-restorable quarantine as a loose,
        # unreadable member, so one legal stamp made the documented
        # `--check -> --apply -> --verify` loop red forever (measured: apply rc 0,
        # restore rc 0, verify rc 3). A DIRECTORY is never a loose member.
        try:
            members = list(_walk_files(base))
        except OSError as exc:
            # rglob swallowed this and answered "clean" over a subtree it never
            # entered (review cycle 12, P2) — the directory axis of the same
            # false-clean the file axis already refuses.
            problems.append(
                f"cannot read a directory under {base}: {exc} — quarantine "
                f"bytes below it were NOT read, so neither their presence nor "
                f"their state is known")
            members = []
        for member in members:
            if member.name.endswith(QUARANTINE_SUFFIX):
                if member.parent == base:
                    problems.append(
                        f"{member} sits directly in {base}/, under NO stamp "
                        f"directory — no manifest indexes it and its bytes were "
                        f"NOT read. It cannot be restored to a day file; if it "
                        f"holds data you need, inspect it before deleting it "
                        f"(`--reclaim` counts these bytes)")
                elif member.parent.parent != base:
                    problems.append(
                        f"{member} sits in a nested quarantine ({member.parent}) "
                        f"that this walk does not enumerate — its bytes were NOT "
                        f"read. Move that directory to a plain name under {base}/ "
                        f"(e.g. `mv '{member.parent}' "
                        f"'{base}/recovered-{member.parent.name}'`) and re-run "
                        f"`--verify`")
                # else: a well-formed stamp dir's member — the row loop reads it.
            elif (member.name == MANIFEST_NAME
                  and member.parent != base
                  and member.parent.parent != base):
                problems.append(
                    f"{member} belongs to a nested quarantine "
                    f"({member.parent}) that this walk does not enumerate")
    for name in stamps:
        manifest_path = base / name / MANIFEST_NAME
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if stamp is not None:
                problems.append(f"{manifest_path} is missing")
            else:
                # ⛔ The no-stamp sweep is a self-check, and a stamp directory
                # with quarantined BYTES and no INDEX cannot be checked at all:
                # `restore` refuses it (the manifest is the only thing that says
                # which day each `.dropped.gz` belongs to), so reading
                # manifest-absence as clean reports an UNREAD quarantine as a
                # passing one — the exact false-clean class this loop closed
                # repeatedly (review P2-2).  An EMPTY stamp dir is the
                # crash-before-any-work shape: nothing was moved, so it stays
                # clean and the honest abort window is not a false refusal.
                leftovers: list[str] = []
                try:
                    leftovers = sorted(
                        entry.name
                        for entry in os.scandir(base / name)
                        if entry.name.endswith(QUARANTINE_SUFFIX))
                except OSError as exc:
                    problems.append(f"cannot list {base / name}: {exc}")
                else:
                    if leftovers:
                        problems.append(
                            f"{manifest_path} is missing — "
                            f"{len(leftovers)} quarantine file(s) in "
                            f"{base / name} have no index, so they can be "
                            f"neither checked nor restored")
            continue
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            problems.append(f"cannot read {manifest_path}: {exc}")
            continue
        rows, shape_problems = _manifest_rows(base / name, manifest_path,
                                             manifest)
        problems.extend(shape_problems)
        for row in rows:
            rel = row.get("quarantine")
            if not isinstance(rel, str) or not _quarantine_rel_ok(rel):
                problems.append(
                    f"{manifest_path}: a row's quarantine path is not a plain "
                    f"path under {QUARANTINE_DIRNAME}/ ({rel!r})")
                continue
            path = root / rel
            # ⛔ "PROVEN REVERSIBLE" MUST MEAN `--restore` CAN DO IT (review cycle 3,
            # P2). `verify` answered 0 over a tree whose day file was a FIFO, while
            # `--restore` refused the same tree — a false green on the ONE claim
            # this subcommand makes. The day file is not read here (its content is
            # not this check's question); what is asked is whether the restore
            # DESTINATION is a path the undo can write into. A missing day file is
            # fine (restore creates it); a symlink or a non-regular file is not.
            # ⛔ THE ROW'S `day` IS READ WITH `.get()`, NEVER SUBSCRIPTED (review
            # cycle 4, P2). This arm is the ONLY place in the module that
            # subscripted it; `restore` and `_manifest_rows` both guard the shape,
            # and `_manifest_rows` deliberately KEEPS such a row so its shape
            # problem can be reported. Subscripting here pre-empted that guard and
            # crashed `--verify` with `KeyError: 'day'` / `TypeError` on a row whose
            # day was absent or `null`, which `main` does not catch — so a damaged
            # index left the interpreter at exit **1**, the value this tool
            # documents as `EXIT_REDUNDANT` ("a session was written twice"), while
            # `--restore` answered `rc 2 "a row is missing day/quarantine"` on the
            # same tree. Measured at the head that introduced it: rc 1 with a
            # traceback, against rc 3 + the shape problem at its parent.
            day = row.get("day")
            if not isinstance(day, str):
                # Left to `_manifest_rows`' shape problem, which already names it.
                pass
            else:
                destination = root / day
                try:
                    dst = os.lstat(destination)
                except FileNotFoundError:
                    dst = None
                except OSError as exc:
                    problems.append(f"cannot stat {destination}: {exc}")
                    dst = None
                if dst is not None and not stat.S_ISREG(dst.st_mode):
                    problems.append(
                        f"{destination} is not a regular file, so `--restore` "
                        f"cannot put this row's records back into it — the purge "
                        f"is not proven reversible")
                else:
                    # ⛔ AND IT MUST BE WRITABLE (review cycle 5, P2). The arm
                    # above closes the NON-REGULAR axis; a regular destination
                    # with no write permission on it stayed green here while the
                    # undo failed `EACCES`, which is the same restore/verify
                    # disagreement one axis over — and the worse half of it,
                    # because this rc 0 is what authorises discarding the
                    # quarantine those records can no longer be restored from.
                    # ⛔ NOT GATED ON `dst is not None` (review cycle 6, P3): an
                    # ABSENT destination is created by the append, and creation
                    # can fail on an unwritable parent, so the missing case is
                    # asked too — the probe answers both.
                    refusal = probe_restore_destination(destination)
                    if refusal is not None:
                        problems.append(
                            f"{refusal} — the purge is not proven reversible")
            try:
                with open_quarantine_member(path) as fh:
                    body = fh.read()
            except FileNotFoundError:
                problems.append(f"{path} is missing — its records are not "
                                f"recoverable from this quarantine")
                continue
            except (OSError, EOFError, zlib.error) as exc:
                problems.append(f"{path} is unreadable: {exc}")
                continue
            if _sha256(body) != row.get("dropped_sha256"):
                problems.append(
                    f"{path} does not match the sha256 its manifest records — "
                    f"the quarantined bytes are not the bytes that were moved")
    return problems


def verify(root: Path, stamp: str | None = None, *,
           today: date | None = None,
           now: float | None = None) -> tuple[bool, str]:
    """Measure BOTH sides and decide whether the set of captures is intact.

    With no ``stamp``, this is a self-check: the substrate must be free of
    reclaimable redundancy, and EVERY quarantine on disk must still match the
    sha256 its manifest records.  With a ``stamp``, that same integrity check runs
    for the named quarantine, and every dropped fingerprint it lists must still be
    present in the substrate (the kept copy, a day file, or a sealed archive).

    Returns ``(ok, message)``; a failure is a REFUSAL to call the purge done.
    """
    report = measure(root, today=today, now=now)
    # The quarantines are read in BOTH branches: they hold the only copy of the
    # records a purge moved out, so an intact substrate whose quarantine rotted
    # is not a passing purge.
    broken = quarantine_problems(root, stamp)
    if broken:
        return False, ("the quarantine is not intact, so the purge is not "
                       "proven reversible:\n  " + "\n  ".join(broken[:20]))
    if stamp is None:
        if report.redundant_in_plain:
            return False, (f"{report.redundant_in_plain} redundant record(s) "
                           f"remain in a rewritable day file "
                           f"({report.redundant_bytes} bytes total redundant):\n"
                           + report.render("still-redundant"))
        return True, "no reclaimable redundant record remains\n" + report.render(
            "substrate")

    manifest_path = _quarantine_dir(root, stamp) / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return False, f"cannot read {manifest_path}: {exc}"
    rows, shape_problems = _manifest_rows(_quarantine_dir(root, stamp),
                                          manifest_path, manifest)
    if shape_problems:
        return False, ("the quarantine index is not intact, so the purge cannot "
                       "be proven reversible:\n  "
                       + "\n  ".join(shape_problems[:20]))
    present: set[tuple[str, str]] = set()
    sealed: set[tuple[str, str]] = set()
    # ⛔ EVERY day file, deferred ones included.  A kept copy can legitimately sit
    # in a file this tool would not REWRITE (today's, or one a restore just
    # appended to, which re-dates its mtime) — and reading only the settled set
    # reported such a capture as LOST on a healthy substrate: a false refusal,
    # which is how an operator learns to ignore the check (measured: `verify S2`
    # -> ok=False while the same run printed `is X still in the substrate? True`).
    for path, _kind in classified_day_files(root, today=today, now=now):
        for line in read_lines(path):
            fp = line.fingerprint
            if fp is not None:
                present.add(fp)
    for path in archive_day_files(root):
        for line in read_lines(path):
            fp = line.fingerprint
            if fp is not None:
                sealed.add(fp)
    missing: list[str] = []
    # ⛔ A fingerprint that cannot be PARSED is reported, not skipped (review
    # P1c).  `continue` plus a `total_dropped` that counted every entry meant a
    # row whose `dropped_fingerprints` held `[123]` produced `True, "all 1
    # dropped capture(s) still resolve"` from zero examined captures — the count
    # claimed a check nobody ran.  Only examined entries are counted now, and an
    # unparsable one refuses the verdict.
    checked = 0
    malformed: list[str] = []
    for row in rows:
        for item in row.get("dropped_fingerprints") or []:
            if not isinstance(item, str) or ":" not in item:
                malformed.append(repr(item))
                continue
            # ⛔ `rsplit`, not `partition`: a `session_id` is a caller string and
            # MAY contain a colon (measured with `pi:cell-7:01a0b3`), while the
            # digest is fixed-length hex with none.  Splitting on the FIRST colon
            # made such a record unmatchable, so `--verify` reported a capture
            # MISSING that was sitting in the kept file — a false refusal on a
            # healthy purge, which is how an operator learns to ignore the check.
            sid, _, digest = item.rpartition(":")
            checked += 1
            if (sid, digest) not in present and (sid, digest) not in sealed:
                missing.append(item)
    if malformed:
        return False, (f"{len(malformed)} dropped-capture reference(s) in the "
                       f"manifest are not 'session_id:digest', so they cannot "
                       f"be checked and the purge cannot be proven reversible:\n  "
                       + "\n  ".join(malformed[:20]))
    if missing:
        return False, (f"{len(missing)} capture(s) the purge dropped are present "
                       f"NEITHER in a day file NOR in the archive:\n  "
                       + "\n  ".join(missing[:20]))
    return True, (f"all {checked} dropped capture(s) still resolve\n"
                  + report.render("substrate"))


# ── CLI ──────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Purge only the PROVABLY redundant records from the "
                    "session-events substrate — measured, reversible, and "
                    "refusing anything it cannot prove (#3713).")
    parser.add_argument("--root", type=Path, default=None,
                        help="substrate directory (default: the one the drain "
                             "files from — TORTOISE_SESSION_EVENTS_DIR or "
                             "<spool-parent>/session-events)")
    parser.add_argument("--today", metavar="YYYY-MM-DD",
                        help="override the clock (tests / backfills)")
    parser.add_argument("--stamp", help="quarantine stamp (default: now, UTC)")
    parser.add_argument("--reclaim", action="store_true",
                        help="with --check: also report what deleting the "
                             "quarantines would free")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true",
                      help="measure only; exit 1 when redundancy is RECLAIMABLE "
                           "(4 when repeats exist but are sealed in "
                           f"{ARCHIVE_DIRNAME}/ or sit in a DEFERRED file)")
    mode.add_argument("--apply", action="store_true",
                      help="move redundant copies into a quarantine")
    mode.add_argument("--verify", action="store_true",
                      help="assert the distinct capture set was preserved")
    mode.add_argument("--restore", metavar="STAMP",
                      help="append a quarantine's records back to their day files")
    args = parser.parse_args(argv)

    day: date | None = None
    if args.today:
        try:
            day = date.fromisoformat(args.today)
        except ValueError as e:
            print(f"--today: {e}", file=sys.stderr)
            return EXIT_ERROR

    root: Path = args.root or default_session_events_dir()
    # ⛔ VALIDATE THE STAMP HERE, BEFORE DISPATCH.  Each subcommand reaches
    # `_quarantine_dir` at a different point — and `apply` returns EARLY (exit 0)
    # when there is nothing to purge, so a mistyped `--stamp /etc/x` earned a
    # SUCCESS exit on a clean substrate, while `--verify` reported
    # EXIT_VERIFY_FAILED ("could not prove the capture set survived") over a
    # usage error. Both name a different problem than the one that occurred.
    for label, value in (("--stamp", args.stamp), ("--restore", args.restore)):
        if value is not None and not _STAMP_RE.fullmatch(value):
            print(f"{label} {value!r} is not a quarantine name — use letters, "
                  f"digits, '.', '_' or '-' with no path separator",
                  file=sys.stderr)
            return EXIT_ERROR
    if not root.is_dir():
        # "could not look" is NOT "nothing to purge": an alarm that answers ok
        # on a missing or mistyped substrate is the inert gate this repo forbids.
        print(f"cannot inspect {root} — it is not a directory", file=sys.stderr)
        return EXIT_ERROR

    try:
        if args.check:
            report = measure(root, today=day)
            print(report.render(str(root)))
            # ⛔ The EXIT CODE keys on what a run can actually RECLAIM, not on
            # every repeat it can see.  A repeat whose later copy is inside a
            # sealed archive is not something `--apply` rewrites (the seal tool
            # owns that file's round-trip contract), so exiting 1 on it would
            # make the documented `--check` → `--apply` → `--verify` loop
            # non-convergent on such a box — an alarm that can never clear is a
            # gate nobody trusts.
            not_reclaimable = (report.redundant_records
                               - report.redundant_in_plain)
            if report.redundant_in_plain:
                # The bytes quoted must be the bytes of THESE records. Quoting
                # `redundant_bytes` (which also counts sealed and deferred
                # repeats) overstated the reclaim while promising it was
                # "renewable without losing a capture".
                print(f"\nVERDICT: {report.redundant_in_plain} reclaimable "
                      f"redundant record(s) — "
                      f"{report.redundant_bytes_in_plain} bytes "
                      f"renewable without losing a capture", file=sys.stderr)
                if args.reclaim:
                    _print_reclaim(root)
                return EXIT_REDUNDANT
            if not_reclaimable:
                print(f"VERDICT: {not_reclaimable} repeat(s) exist but NONE is "
                      f"reclaimable — every later copy sits inside "
                      f"{ARCHIVE_DIRNAME}/ (which this tool never rewrites: the "
                      f"seal tool owns that file) or in a DEFERRED file (today, "
                      f"or one modified inside the settle grace, where a writer "
                      f"may still be). A session WAS written more than once; "
                      f"there is nothing for `--apply` to do right now.",
                      file=sys.stderr)
                if args.reclaim:
                    _print_reclaim(root)
                return EXIT_UNRECLAIMABLE
            if args.reclaim:
                _print_reclaim(root)
            print("\nVERDICT: the substrate holds no redundant copy")
            return EXIT_OK

        if args.apply:
            before, after, target, notes = apply(root, stamp=args.stamp, today=day)
            print(before.render("before"))
            for note in notes:
                print(f"  {note}")
            print(after.render("after"))
            if target is None:
                # ⛔ The verdict may not read cleaner than the report directly
                # above it.  Repeats can exist and be unreclaimable (sealed, or in
                # a file a writer may still be on); saying "no redundant record"
                # there is the same false-clean cycle 3 removed from `--check`.
                if before.redundant_records:
                    print(f"\nnothing reclaimable — {before.redundant_records} "
                          f"repeat(s) remain, all in "
                          f"{ARCHIVE_DIRNAME}/ or in DEFERRED file(s) "
                          f"({before.deferred_files}) which this tool does not "
                          f"rewrite")
                else:
                    print("\nnothing to do — no redundant record")
                return EXIT_OK
            print(f"\nquarantine: {target}")
            print(f"records moved: {after.moved_records} "
                  f"({after.moved_bytes} bytes)")
            print("the quarantine is the restore path — `--restore "
                  f"{target.name}` puts these records back")
            return EXIT_OK

        if args.verify:
            ok, message = verify(root, args.stamp, today=day)
            print(message, file=sys.stderr if not ok else sys.stdout)
            return EXIT_OK if ok else EXIT_VERIFY_FAILED

        assert args.restore is not None
        problem = restore(root, args.restore)
        if problem:
            print(problem, file=sys.stderr)
            return EXIT_ERROR
        print(f"restore {args.restore} complete (records already present were "
              f"skipped — a restore must not re-create the duplication it "
              f"removed)")
        return EXIT_OK
    # ⛔ `ValueError` IS IN THIS TUPLE ON PURPOSE. `gzip.open`/`Path` raise
    # `ValueError: embedded null byte` for a path a manifest row can name, and it
    # was in NO handler — so a damaged index exited **1**, the documented
    # `EXIT_REDUNDANT` ("a session was written twice"), as a traceback. The
    # `_quarantine_rel_ok` loader guard refuses that path before it reaches here;
    # this keeps any FUTURE `ValueError` (a closed file, a bad int, a bad mode)
    # from escaping as a data finding.
    except (OSError, RuntimeError, EOFError, zlib.error, UnicodeError,
            ValueError) as exc:
        # ⛔ Say what may already have changed.  A mid-run abort is NOT "nothing
        # happened": day files are replaced one at a time, so an abort part-way
        # leaves the earlier ones rewritten (and indexed — the manifest is
        # written before each replace).  Reporting only the exception reads as a
        # no-op, and the operator's next move depends on which it was.
        if args.apply:
            print(f"refused: {exc}", file=sys.stderr)
            # ⛔ NAME THE TWO REAL CASES. The single reassuring sentence here
            # ("every dropped record is in the quarantine and indexed by its
            # manifest, so `--restore` tells you where you are") is FALSE in the
            # window it is most likely to print in: the row is appended in memory
            # and published by `_write_manifest`, so if THAT write is what failed
            # (the ENOSPC case this module's own suite injects) the `.dropped.gz`
            # is on disk with NO manifest — and the recommended `--restore`
            # refuses with "No such file or directory". Measured: `_write_manifest`
            # raising OSError(28) -> stamp dir holds ['…dropped.gz'],
            # manifest present False, `--restore` fails, while the day file was
            # still untouched (2 records preserved). Nothing is lost either way;
            # what must not be wrong is which state the operator is in.
            print("⚠️  an apply that aborted mid-run may already have rewritten "
                  "earlier day files. Which state you are in:\n"
                  "  • a day file whose row WAS published is quarantined and "
                  "indexed — `--restore <stamp>` puts its records back;\n"
                  "  • a day file whose row was NEVER published is still intact "
                  "on disk — nothing to undo for it;\n"
                  "  • a `.dropped.gz` beside a missing or rowless manifest is "
                  "NOT restorable (nothing names its day): re-run `--check`, "
                  "inspect that stamp dir, and keep it until you have.\n"
                  "`--verify --stamp <stamp>` settles the third: it names a "
                  "missing or rowless manifest, or a member no row indexes. It "
                  "CANNOT tell (1) from (2) — both read ok, because `verify` maps "
                  "fingerprints against the substrate and never compares a day "
                  "file to the row's `kept_sha256` — so re-run `--check`, which "
                  "settles them: a day file whose publish never happened still "
                  "holds its duplicates, and `--check` reports them again.",
                  file=sys.stderr)
        else:
            print(f"refused: {exc}", file=sys.stderr)
        return EXIT_ERROR


def _print_reclaim(root: Path) -> None:
    directory = root / QUARANTINE_DIRNAME
    total = 0
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        print("  no quarantine directory — nothing retained")
        return
    except OSError as exc:
        # ⛔ Swallowing every OSError here printed "nothing retained" over a
        # directory it could not read — the same false-clean removed from
        # `archive_day_files` one function over, on the number an operator uses to
        # decide whether deleting the quarantine loses anything. Measured: a
        # `chmod 000` .dedupe/ reported 0 bytes over 836 retained.
        raise OSError(f"cannot list {directory}: {exc}") from exc
    for entry in entries:
        # ⛔ NO-FOLLOW, and `lstat()` — the docstring this helper relies on says
        # symlinks are not followed, but `entry.is_dir()` FOLLOWS: a symlinked
        # stamp dir was walked and its bytes (outside the substrate) were counted,
        # and a symlink to a sibling member was counted TWICE for one inode
        # (measured: `link -> real.dropped.gz` of 10 bytes reported 10 + 10, so
        # "deleting these frees 20" over 10 real bytes). `lstat()` also stops a
        # DANGLING member from raising ENOENT here — it is counted as the link it
        # is, which is exactly what deleting it frees.
        if not entry.is_dir(follow_symlinks=False):
            # ⛔ A MEMBER DIRECTLY IN `.dedupe/` IS STILL RETAINED BYTES. Skipping
            # every non-directory here is the same false-clean as the one-level
            # walk below, on the other axis: `--reclaim` reported nothing while a
            # `.dropped.gz` sat in the directory it had just listed. Count it
            # under its own name so the figure the operator uses to decide
            # "may I delete this?" covers everything physically there.
            size = entry.stat(follow_symlinks=False).st_size
            total += size
            print(f"  {entry.name}: {size} bytes retained "
                  f"(deleting it frees these)")
            continue
        size = 0
        # ⛔ RECURSIVE, not one level. Counting only direct-child files reported
        # a stamp directory holding a NESTED quarantine — the shape this module
        # itself says exists on boxes that ran a pre-guard version — as
        # `0 bytes retained (deleting it frees these)`, and with nothing else
        # retained the tool then printed "quarantines hold no bytes". Meanwhile
        # `quarantine_problems` DOES see that directory and refuses it. So the
        # figure an operator uses to decide "may I delete the quarantine?" said
        # "nothing there" over the only copy of dropped records. Measured: a
        # 303-byte nested `.dropped.gz` -> "0 bytes retained", while
        # `verify()` returned False on the same tree. Same false-clean the
        # `chmod 000` fix closed, surviving one shape over (a directory, not a
        # permission error).
        for inner in _walk_files(Path(entry.path)):
            size += inner.lstat().st_size
        total += size
        print(f"  {entry.name}: {size} bytes retained (deleting it frees these)")
    if not total:
        print("  quarantines hold no bytes")


if __name__ == "__main__":
    raise SystemExit(main())
