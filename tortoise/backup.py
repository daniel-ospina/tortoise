"""P1-10 #6982: Backup/restore — JSONL archiver + FalkorDB BGSAVE.

Backup: copies events.jsonl to timestamped dir, triggers BGSAVE on FalkorDB.
Restore: replays backup JSONL into a fresh projection.
"""
from __future__ import annotations

import contextlib
import inspect
import logging
import os
import shutil
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from tortoise.config import is_db_uri
from tortoise.cypher_guard import tolerates_altered_numbers

logger = logging.getLogger(__name__)


class NonEmptyDestinationError(RuntimeError):
    """#7928 — a snapshot-less restore refuses a non-empty destination.

    ``restore(..., into_falkor=True)`` replays the backup journal INTO
    ``db_path`` when the backup carries NO snapshot (the JSONL fallback folds
    ON TOP of the destination graph). The refusal
    (``NonFoldedEventsError``) is decidable only by replaying, so it lands
    AFTER the earlier records have been folded — a destination graph that
    already held nodes keeps the partially-folded ones, and a rename cannot
    un-apply an in-place fold. Such a restore therefore requires a FRESH
    destination and refuses BEFORE it folds anything (see the scope note
    below: the probe itself reads the destination by opening it).

    The refusal is taken before the journal copy, so no backup record is
    folded into the destination and the destination's JOURNAL is left
    byte-identical. The remedy is therefore exact: restore into a fresh
    destination, or restore a backup that carries a snapshot (the snapshot
    path REPLACES the destination, so a populated one is not a hazard there).

    SCOPE OF "UNTOUCHED" (stated, not claimed away — review of #7928): the
    pre-flight reads the destination by OPENING it, and an open auto-recovers
    the destination's OWN journal, so the probe can persist the destination's
    own state before the refusal — on an AOF-only destination it may create an
    empty RDB beside the AOF dir. No backup data is involved, and the hazard
    this refusal exists for (a partial fold of the BACKUP journal, which a
    rename cannot un-apply) cannot occur because the fold never starts. The
    guarantee is "no fold and no journal replacement", not "not one byte on
    disk changes".
    """

    def __init__(self, node_count: int, db_path: str):
        self.node_count = node_count
        self.db_path = db_path
        super().__init__(
            f"restore: refused — the destination store at {db_path!r} already "
            f"holds {node_count} node(s) and the backup carries NO snapshot, "
            f"so the journal would be folded INTO it. A refusal mid-replay "
            f"cannot be rolled back (the fold is in-place), so the destination "
            f"would keep a partial fold (#7928). Restore into a fresh "
            f"destination, or restore a backup that carries a snapshot."
        )


def _count_journal_events(events_file: Path) -> int:
    """Count the journal's events the way the READER counts them, unparsed.

    ``len(read_all()) + torn_trailing_count`` — records PLUS the torn
    fragments the reader tolerates, minus the seal annotations ``append``
    writes, complete or TORN (#5917) — without json-parsing every record.
    Parsing to produce a REPORTED number measured 20 s on a 300,000-record
    journal against 0.07 s for this pass; both are pinned to agree in
    ``tests/test_5917_torn_tail_seal.py``.

    Byte-safe by construction (``errors="replace"``) and universal-newline
    aware (the text mode's default), so a multi-byte tear or a bare-CR journal
    counts without raising.
    """
    from tortoise.log import SEAL_SENTINEL, is_seal_annotation
    count = 0
    with open(events_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            text = line.strip()
            if not text or is_seal_annotation(text):
                continue
            if SEAL_SENTINEL.startswith(text):
                continue          # a TORN annotation is not an event
            count += 1
    return count


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017


@contextmanager
def _destination_rollback(events_path: str, db_path: str | None, *,
                          replace_db: bool):
    """#7767 — a refused restore must not leave the destination destroyed.

    ``restore`` REPLACES the destination journal, and — when the backup
    carries a snapshot — the destination DB *and* its AOF dir, BEFORE the
    replay loop that can refuse (``assert_no_non_folded``) or fail (a torn
    backend, a malformed mid-file journal line, an ``OSError`` mid-copy). The
    torn-tail verdict is taken earlier still (#3316), but every OTHER refusal
    shape is only decidable by replaying, so a refusal used to land on a store
    that had already been destroyed, with no rollback: the caller got the
    exception AND a mutated destination.

    Each destination the copy is about to overwrite is renamed ASIDE — an
    O(1) same-filesystem rename, NOT a copy of the whole DB, so the guarantee
    costs ~nothing on a large store — and moved back verbatim when the block
    raises. Any partial artifact left at the destination is discarded first,
    so a destination that did not exist before is not left behind either; on
    success the aside copies are dropped.

    ``db_path`` is overwritten by the copy ONLY when the backup carries a
    snapshot, so it is staged aside only then. When it does NOT, the
    destination DB is deliberately left IN PLACE — the JSONL fallback folds
    ON TOP of it, so moving it aside would silently replay onto an empty
    graph. It is still TRACKED, so a destination DB the replay newly created
    is removed rather than left half-populated.

    Deliberately NOT a pre-flight classification of the journal (the rejected
    option (a) on #7767). The non-folded set depends on the graph the replay
    LANDS on — the JSONL fallback folds into the existing destination graph
    when the backup carries no snapshot — so a journal-only pre-flight could
    not decide it, and every future refusal shape would re-open the window.
    Renaming aside is correct for every failure mode instead, including ones
    the code cannot attribute to a known refusal.

    A destination DB the replay newly CREATED is removed, so the common shape
    is covered here. The OTHER shape — an in-place fold into a destination
    graph that already had nodes, which a rename cannot un-apply — is closed
    higher up: ``restore`` refuses a non-empty destination BEFORE this context
    is entered whenever the backup carries no snapshot (``#7928``,
    ``NonEmptyDestinationError``), so the fold only ever lands on a fresh
    store. The adjacent `_recover_or_raise` leg of the issue is #7929.

    CONCURRENCY: this protocol assumes exclusive ownership of the destination,
    and since #7935 it IS owned rather than assumed — the only caller is
    `_destination_exclusive`, which holds the destination STORE's lock AND the
    destination JOURNAL's lock for the whole span below (the staging renames,
    the copy, the replay, and this function's own success-path aside-drop). Two
    restores into one destination therefore serialise instead of interleaving:
    the store lock covers two restores into the SAME store, and the journal lock
    (`_journal_lock`) covers two restores that share this journal while naming
    DIFFERENT stores — the cwd-relative `--events` default makes that reachable.
    Before #7935 no wider lock existed to lean on: the per-RDB construction
    flock is released when the constructor returns, and the lifetime owner/reaper
    lock is SHARED, so two restores hold it together.

    What the lock does NOT cover, stated because an embedded store is a
    single-writer store (docs/durability-posture.md): a process that already
    holds the store OPEN — its construction finished, so its lock is released —
    can still write while a restore runs. The lock excludes peer restores and
    peer CONSTRUCTIONS of that store; it cannot exclude a live writer that took
    the store before the restore began.
    """
    token = uuid.uuid4().hex[:12]
    staged: list[tuple[Path, Path]] = []
    created: list[Path] = []

    def _stage(original: Path, *, overwrite: bool) -> None:
        if not original.exists():
            created.append(original)
            return
        if not overwrite:
            return          # stays in place; the replay folds INTO it
        side = original.with_name(f"{original.name}.restore-aside-{token}")
        os.replace(original, side)
        staged.append((original, side))

    def _discard(path: Path) -> None:
        """Best-effort removal that never raises, but never hides a failure.

        Cleanup is the last thing standing between a failed restore and a lost
        destination, so a removal that does not happen must be VISIBLE: the
        caller's original exception says nothing about it, and the bytes it
        failed to remove can shadow the restored destination. `FileNotFoundError`
        is the expected no-op; every other `OSError` is logged.
        """
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                os.remove(path)
        except FileNotFoundError:
            return
        except OSError:
            logger.warning(
                "restore: could not remove %s — what remains there may shadow "
                "the restored destination", path, exc_info=True)

    # The staging renames live INSIDE the guarded region. `os.replace` is not
    # infallible (a read-only parent dir, ENOSPC, or the exists()->replace
    # race), and a raise from a LATER stage used to escape before any handler
    # ran: the journal was already renamed aside and was never put back, so a
    # failed restore destroyed the destination — the exact #7767 shape, in the
    # staging phase. events_path and db_path are frequently different
    # directories, so a failure on one must not strand the other.
    try:
        _stage(Path(events_path), overwrite=True)
        if (db_path is not None and str(db_path) != ":memory:"
                and not is_db_uri(str(db_path))):
            from tortoise.projection import stale_aof_dirs
            _stage(Path(db_path), overwrite=replace_db)
            # The AOF dirs go with the DB: `remove_stale_aof` deletes them, so
            # a refused restore must not take the destination's unflushed data
            # too.
            for aof in stale_aof_dirs(db_path):
                _stage(aof, overwrite=replace_db)
        yield
    except BaseException:
        for original, _side in staged:
            _discard(original)
        for path in created:
            _discard(path)
        for original, side in reversed(staged):
            # The unwind must not itself raise: an un-restorable entry would
            # otherwise abandon every remaining one AND replace the caller's
            # original exception with the rollback's. Each restore is attempted
            # independently — but a failure is LOGGED, never silent, because the
            # caller's exception does not say the destination was left at `side`.
            try:
                os.replace(side, original)
            except OSError:
                logger.error(
                    "restore rollback FAILED to put %s back from %s — the "
                    "destination was NOT restored; the original bytes survive "
                    "at that aside path", original, side, exc_info=True)
        raise
    else:
        for _original, side in staged:
            _discard(side)


def _destination_lock_key(db_path: str | None) -> str | None:
    """#7935 — the store lock key this destination names, or None when none does.

    Delegated to ``embedded_lifecycle._construction_key`` rather than re-derived
    here on purpose: the whole point is that a restore shares the ONE key the
    store's own constructions serialise on, so a second derivation would be a
    second chance to disagree (#4921's ``_requested_db_filename`` docstring makes
    the same argument for the two callers it already has). That is also what
    canonicalises through ``realpath`` — two spellings of one store take one lock
    — and what resolves the ``:memory:`` sentinel to its relocated sidecar.

    None for a connection URI: ``docker://`` names a SERVER store, not a
    ``<dbdir>/<dbfilename>`` there is a local lock file for. Stated residual: a
    URI destination is not serialised by this lock (see
    `_destination_exclusive`).
    """
    if db_path is None or is_db_uri(str(db_path)):
        return None
    from tortoise.embedded_lifecycle import _construction_key
    return _construction_key((str(db_path),), {})


@contextmanager
def _destination_lock(db_path: str | None, events_path: str | None = None):
    """#7935 — hold the destination STORE's and the destination JOURNAL's locks.

    The STORE lock is the store's construction lock
    (``tortoise/embedded_lifecycle.py``): an exclusive ``flock`` on
    ``<realpath(db)>.tortoise-construct.lock``, the one every
    ``RedisMixin.__init__`` for that store takes and releases when the
    constructor returns. Reusing it — rather than a private sidecar — is what
    makes a restore exclude a peer restore AND a peer construction of the same
    store, which is the "exclusive ownership of the destination"
    ``_destination_rollback`` documents, and it cannot litter a second lock file
    beside the store.

    Reentrant by construction: the restore's own projections are constructed
    inside this block on the same key, and ``_construction_lock`` is
    depth-counted per (thread, key), so the nested constructors re-enter instead
    of self-deadlocking. A lock that cannot be taken at all (a vanished db dir, a
    planted non-regular file) is reported by ``_open_construct_lock`` and leaves
    the in-process ``RLock`` in place, exactly as for a construction.

    The JOURNAL lock (`_journal_lock`) is taken too, because the store lock is
    keyed on ``db_path`` alone and cannot exclude a peer restoring into a
    DIFFERENT store that shares this journal. Order is fixed — store first, then
    journal — in every process, which is what makes holding two locks safe.
    """
    store_key = _destination_lock_key(db_path)
    journal_key = _journal_lock_key(events_path)
    from tortoise.embedded_lifecycle import _construct_lock_path, _construction_lock
    store_lock_file = (_construct_lock_path(store_key)
                       if store_key is not None else None)
    with contextlib.ExitStack() as stack:
        if store_key is not None:
            stack.enter_context(_construction_lock(store_key))
        # Compare the LOCK FILES, never the resource paths. The store lock opens
        # `<store>.tortoise-construct.lock` (or the relocated `:memory:` sidecar)
        # and the journal lock opens `<journal>.restore.lock`, so the two files
        # are distinct BY CONSTRUCTION even when `events_path` and `db_path` name
        # one resource — the only condition under which taking both self-
        # deadlocks is the same lock FILE twice, which the differing suffixes
        # make impossible. An earlier revision skipped on `journal_key !=
        # store_key` (a RESOURCE comparison) and justified it with a shared-lock-
        # file self-deadlock the suffixes cannot produce, which silently dropped
        # the journal lock in the one case it fires: `events_path == db_path`,
        # where a peer restoring into a DIFFERENT store that names that path as
        # its journal is no longer excluded (#7935's journal axis).
        if (journal_key is not None
                and _journal_lock_file(events_path) != store_lock_file):
            stack.enter_context(_journal_lock(events_path))
        yield


#: The sidecar suffix `_journal_lock` takes beside the destination journal.
#: Deliberately distinct from `embedded_lifecycle`'s `.tortoise-construct.lock`
#: so the store lock and the journal lock can never be one file — which is what
#: makes `_destination_lock`'s same-file skip a real, checkable condition.
_JOURNAL_LOCK_SUFFIX = ".restore.lock"


def _journal_lock_file(events_path: str) -> str:
    """The lock FILE `_journal_lock` opens for ``events_path``.

    One derivation, shared by the opener and by `_destination_lock`'s same-file
    comparison, so the two cannot drift into disagreeing about which file is
    held.
    """
    return os.path.realpath(str(events_path)) + _JOURNAL_LOCK_SUFFIX


def _journal_lock_key(events_path: str | None) -> str | None:
    """#7935 — the canonical path whose sidecar owns ``events_path``, or None.

    ``events_path`` is the destination JOURNAL: a plain append log with no store
    whose construction lock it could share, so a restore owns it through a
    private sidecar beside it. ``realpath`` for the same reason the store key
    uses it — two spellings of one journal must take ONE lock, or the
    shared-journal variant of #7935 reopens (see `_journal_lock`).
    """
    if not events_path:
        return None
    return os.path.realpath(str(events_path))


@contextmanager
def _journal_lock(events_path: str | None):
    """#7935 — hold the destination JOURNAL's exclusive lock for the block.

    The store lock (`_destination_lock_key`) is keyed on ``db_path`` alone, so
    two restores that SHARE ``events_path`` but name different stores used to
    take different locks and interleave on the journal. That is reachable
    without exotic configuration: ``tortoise restore`` defaults ``--events`` to
    a cwd-relative ``"events.jsonl"``, so two concurrent restores in one cwd
    into two different stores share one journal. `_destination_rollback` mutates
    the journal unconditionally — it stages it aside, copies the backup's
    journal over it, and on a rollback discards whatever is at that path now —
    so a peer's committed journal could be discarded by a sibling restore that
    never took its store lock: the #7935 shape on the journal axis.

    The lock is a flock on ``<realpath(events)>.restore.lock``, taken through
    the same ``_construction_lock`` discipline as the store lock — so it
    inherits the O_NOFOLLOW / regular-file / announced-wait handling rather than
    growing a second lock implementation. Ordering is FIXED: the store lock is
    always taken BEFORE this one (see `_destination_lock`), so two restores
    cannot deadlock — the only lock a pair contending on different stores shares
    is this one, and it is the second both take.

    A process that already WRITES the journal (an SDK writer appending to the
    live ``events.jsonl``) does not take this lock, so it is not excluded — the
    same single-writer residual the store lock states.
    """
    key = _journal_lock_key(events_path)
    if key is None:
        yield
        return
    from tortoise.embedded_lifecycle import _construction_lock
    with _construction_lock(key, sidecar=_journal_lock_file(events_path)):
        yield


@contextmanager
def _destination_exclusive(events_path: str, db_path: str | None, *,
                           replace_db: bool,
                           pre_flight: Callable[[], None] | None = None):
    """#7935 — own the destination for the WHOLE restore, then run the asides.

    ``restore`` mutates the destination across its whole span: the #7928
    non-empty pre-flight read, the staging renames, the journal/snapshot copy,
    the replay, and the success-path aside-drop. Two restores that interleave
    anywhere in that span can destroy each other's result — a peer that finds the
    destination absent (its sibling has it staged aside) records it as
    ``created``, and the sibling's rollback then ``_discard``s whatever is at
    that path, including a result committed there in between (#7935).

    So the span is entered under the destination store's lock AND the journal's
    (`_destination_lock`), and ``pre_flight`` — the #7928 non-empty probe — runs
    INSIDE those locks and BEFORE any staging. The ordering is load-bearing
    three ways: the verdict must precede the destructive half (#3316/#7928), it
    must be taken under the SAME lock as the fold below, or a peer's committed
    restore could land between the read and the fold and a snapshot-less restore
    would fold onto a populated graph without ever taking the refusal, and the
    lock must cover the JOURNAL as well as the store, or a peer restoring into a
    DIFFERENT store that shares this journal could still commit inside the span
    (`_journal_lock`).

    Not covered (see `_destination_lock`): a live writer that already holds the
    store open or appends to the journal, and a URI destination, which names a
    server store with no local lock file — the embedded store remains
    single-writer (docs/durability-posture.md).
    """
    with _destination_lock(db_path, events_path):
        if pre_flight is not None:
            pre_flight()
        with _destination_rollback(events_path, db_path, replace_db=replace_db):
            yield


def backup(db_path: str, events_path: str = "events.jsonl",
           target_dir: str | None = None) -> Path:
    """Copy database + event log to a timestamped backup directory.

    Returns the backup directory path.
    """
    if target_dir is None:
        target_dir = f"backups/{_timestamp()}"

    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)

    # Copy FalkorDB
    db = Path(db_path)
    if db.exists():
        shutil.copy2(db, target / db.name)

    # Copy event log
    ev = Path(events_path)
    if ev.exists():
        shutil.copy2(ev, target / ev.name)

    # Trigger FalkorDB BGSAVE if available. Best-effort — a snapshot failure
    # never aborts the file backup — but the outcome is logged AND recorded in
    # the manifest so a silent no-op is impossible (#2974). If the CLI target
    # is itself a URI, snapshot THAT instance; otherwise the configured
    # TORTOISE_DB_URI is used (never a hardcoded localhost).
    bgsave = _bgsave(db_path if is_db_uri(db_path) else None)

    # Write manifest
    manifest = target / "manifest.json"
    import json
    manifest.write_text(json.dumps({
        "backed_up_at": _timestamp(),
        "db": db.name,
        "events": ev.name,
        "bgsave": bgsave,
    }, indent=2))

    return target


@tolerates_altered_numbers
def restore(backup_dir: str, db_path: str,
            events_path: str = "events.jsonl", into_falkor: bool = False) -> dict:
    """Restore from backup directory. Replays events into a fresh projection.

    Returns {events, status}.

    #7174/#5011: this is a whole-journal REPLAY engine (the fourth, beside
    ``rebuild``/``rebuild_all``/``recover_from_log``), and its JSONL fallback
    calls ``proj.apply_journal_point_restamp`` — which writes the journaled
    ``valid_to`` VERBATIM as a param. A record whose number the store cannot hold
    must DIVERGE for ``check_consistency``, never crash the restore, so the
    numeric-domain refusal is suspended here like the other three engines.

    Event-sourcing contract (#114): when the backup contains a FalkorDB
    snapshot (tortoise.db — BGSAVE RDB), into_falkor mode opens that
    snapshot directly. The RDB is the complete graph state INCLUDING
    SDK-created points (which never appear in events.jsonl, since the SDK
    writes via Cypher). Replaying only events.jsonl would silently drop
    every SDK-created point. RDB-first restore preserves the full graph;
    JSONL replay is the fallback when no snapshot exists.

    #7928: the JSONL fallback FOLDS the journal INTO ``db_path``, so a
    refusal it can only take mid-replay would leave a partial fold in a
    pre-existing destination graph (a rename cannot un-apply an in-place
    fold). A snapshot-less ``into_falkor`` restore therefore requires a fresh
    destination and raises :class:`NonEmptyDestinationError` BEFORE it folds
    anything when the destination already holds nodes (see `SCOPE OF
    "UNTOUCHED"` on that class: the probe reads the destination by opening it,
    so the guarantee is "no fold and no journal replacement", not "not a byte
    changes"). The snapshot path is
    exempt: the snapshot is copied OVER the destination, so the replay starts
    from the backup's own DB.

    #7935: the destination is owned for the WHOLE restore — the locks are the
    destination store's own construction ``flock`` and a ``<events>.restore.lock``
    sidecar for the journal, held across the #7928 pre-flight, the staging
    renames, the copy, the replay, and the success-path aside-drop (see
    `_destination_exclusive`). Two restores into one destination therefore
    serialise instead of destroying each other's committed result — including
    two restores that share one journal while naming different stores. A
    process that already holds the store OPEN, or already appends to the
    journal, is not excluded (its construction finished and released that
    lock): the embedded store stays single-writer (docs/durability-posture.md),
    and so does a URI destination, which names a server store with no local
    lock file.
    """
    source = Path(backup_dir)
    if not source.exists():
        return {"events": 0, "status": "error: backup dir not found"}

    manifest_file = source / "manifest.json"
    events_file = source / "events.jsonl"
    # Read DB filename from manifest (issue #176, plan Task 11): pre-migration
    # backups may have embedded.db in their manifest — never hardcode.
    import json as _json
    _db_name = "tortoise.db"
    if manifest_file.exists():
        try:  # noqa: SIM105
            _db_name = _json.loads(manifest_file.read_text()).get("db", "tortoise.db")
        except Exception:
            pass
    db_file = source / _db_name
    # Graceful fallback for pre-migration backups that lack the manifest 'db'
    # key (embedded.db was the legacy filename). Also try scanning for any
    # *.db file if the manifest-derived name doesn't exist.
    if not db_file.exists():
        fallback = source / "embedded.db"
        if fallback.exists():
            logger.warning(
                "manifest db %r not found — falling back to embedded.db in %s",
                _db_name, source)
            db_file = fallback
            _db_name = "embedded.db"
        else:
            # Last resort: scan for any *.db file in the backup dir
            db_candidates = sorted(source.glob("*.db"))
            if db_candidates:
                logger.warning(
                    "manifest db %r not found, embedded.db not found — "
                    "falling back to %s", _db_name, db_candidates[0].name)
                db_file = db_candidates[0]
                _db_name = db_file.name

    if not events_file.exists():
        return {"events": 0, "status": "error: no events.jsonl in backup"}

    # #3316: the refusal guards the REPLAY, so it applies ONLY to an
    # invocation that can replay (``into_falkor=True``). The default
    # ``into_falkor=False`` path replays NOTHING — it only copies the backup
    # files — so it cannot resurrect removed state and must still copy a
    # crash-backup. (The CLI's ``tortoise restore`` uses that default; see the
    # matching note at ``tortoise/__main__.py``.)
    #
    # It is taken HERE rather than inside the JSONL fallback below because the
    # fallback runs AFTER the block that REPLACES the destination store: a
    # refusal there would leave the caller's DB emptied and its AOF removed
    # (``remove_stale_aof`` rmtree's it) while claiming the graph was left
    # alone. So the verdict is bound to the replay-capable invocation, before
    # the destructive copy. The RDB path is deliberately NOT consulted first —
    # consulting it needs the snapshot copied over the destination, which is
    # the very mutation being guarded. The cost is bounded: a torn DESTRUCTIVE
    # tail also refuses a ``into_falkor=True`` restore whose snapshot could
    # have carried the graph, and the remedy (repair or truncate the journal in
    # the backup) is the one every other engine names.
    _source_records: list[dict] | None = None
    if into_falkor:
        from tortoise.log import EventLog, refuse_torn_tail_revival
        _source_log = EventLog(events_file)
        try:
            _source_records = _source_log.read_all()
            refuse_torn_tail_revival(_source_log.torn_tail_revival_records())
        except ValueError:
            # Mid-file corruption is NOT this refusal (it is a parse error, not
            # a torn tail) and the RDB path does not read the journal at all:
            # let the JSONL fallback below raise it, as it did before #3316.
            _source_records = None

    # #7928: on the snapshot-less path the JSONL fallback folds the journal
    # ON TOP of the destination graph, so a mid-replay refusal leaves a
    # partial fold that no rename can un-apply. The destination DB is left in
    # place below (moving it aside would replay onto an empty graph), so the
    # only way to keep the caller's graph intact is to refuse a NON-EMPTY
    # destination BEFORE the journal copy — the #3316 precedent (take the
    # verdict before the destructive half). Skipped when a snapshot exists:
    # the snapshot is copied OVER the destination, so no fold into the
    # caller's graph happens. The probe is the same RDB read the snapshot path
    # uses; a store that cannot be opened raises here, before the fold starts.
    #
    # #7935: the verdict is taken by `_destination_exclusive`'s `pre_flight` —
    # INSIDE the destination lock and BEFORE any staging — not in line below.
    # Taken outside the lock, a peer's committed restore could land between the
    # read and the fold, and a snapshot-less restore would then fold onto a
    # populated graph without ever taking the refusal (#7928's hazard, one
    # interleaving later).
    def _refuse_non_empty_destination() -> None:
        if not (into_falkor and not db_file.exists()
                and db_path is not None and str(db_path) != ":memory:"
                and not is_db_uri(str(db_path))):
            return
        _dest_path = Path(db_path)
        # #7928 review (P1): probe on the RDB alone and an AOF-only destination
        # reads as EMPTY. Under `TORTOISE_EMBEDDED_AOF=1` (the #915 durability
        # posture) the live graph can live entirely in `<db>-appendonlydir/`
        # with no RDB beside it, so the snapshot-less fold would land on a
        # populated graph and a mid-replay refusal would leave the partial
        # fold — the exact #7928 hazard, on the posture where durability is
        # most relied on. `stale_aof_dirs` already enumerates both the
        # `<db>-appendonlydir` suffix and the legacy literal `appendonlydir`,
        # so reuse it rather than re-deriving the path here.
        from tortoise.projection import FalkorProjection, stale_aof_dirs
        _aof_populated = any(
            d.is_dir() and any(d.iterdir()) for d in stale_aof_dirs(db_path))
        if _dest_path.exists() or _aof_populated:
            _dest_probe = FalkorProjection(str(db_path))
            try:
                _dest_rows = _dest_probe.g.query(
                    "MATCH (n) RETURN count(n)").result_set
                _dest_nodes = _dest_rows[0][0] if _dest_rows else 0
            finally:
                _dest_probe.close()
            if _dest_nodes:
                raise NonEmptyDestinationError(_dest_nodes, str(db_path))

    # #7767: everything below REPLACES the destination — the journal always,
    # and (when the backup carries a snapshot) the DB and its AOF dir — while
    # the replay that can REFUSE runs LAST, so a refusal used to land on a
    # store that had already been destroyed, with no rollback. Each
    # destination is renamed aside first and put back verbatim if anything
    # below raises; see `_destination_rollback`. #7935: the whole span below is
    # entered under the destination store's lock, so a peer restore cannot
    # commit inside it and have its result discarded by this one's rollback;
    # see `_destination_exclusive`.
    with _destination_exclusive(
            events_path, db_path, replace_db=db_file.exists(),
            pre_flight=_refuse_non_empty_destination):
        # Copy files to target
        shutil.copy2(events_file, events_path)
        if db_file.exists():
            # #915 — with AOF enabled, Redis loads the AOF in preference to the
            # RDB. A stale appendonlydir/ at the target path would make this
            # restore silently serve the OLD live graph instead of the snapshot.
            # Restore semantics = "the restored snapshot wins". (The stale dirs
            # were already staged aside by `_destination_rollback`, so this is
            # a no-op today — kept because it is the #915 wiring, and because a
            # caller of `remove_stale_aof` must never be able to see the old
            # AOF survive a completed restore.)
            from tortoise.projection import remove_stale_aof
            remove_stale_aof(db_path)
            shutil.copy2(db_file, db_path)

        # Count events: records AND torn fragments, which is the number this
        # surface has always reported (`test_backup_restore_default_copies_a_torn_
        # tail_backup` pins a torn journal at 2) — minus the seal annotations
        # `append` writes, which annotate a fragment rather than being one (#5917).
        # Counted WITHOUT parsing: the reader-derived count parsed every record a
        # second time (twice on the ``into_falkor`` path, which already parsed the
        # journal above) to produce a number this surface only reports — measured
        # 20.4 s vs 0.07 s on a 300,000-record journal.
        count = _count_journal_events(events_file)

        # Restore into FalkorDB if requested
        if into_falkor:
            from tortoise.projection import (  # noqa: I001
                FalkorProjection,
                _object_hard_deleted_ids,
                hard_deleted_pairs,
                journal_epistemic_existence,
                journal_first_materialization,
                journal_hard_delete_seqs,
                journal_object_surviving_keys,
                journal_object_established,
                plan_point_restamp_folds,
            )
            # #7951 §17.1: a replay's records came FROM the journal, so the
            # fold is authorized by the replay scope (and must NOT re-journal).
            from tortoise.projection import _replay_write_scope
            from tortoise.projection.nonfolded import (
                assert_no_non_folded,
                collect_non_folded,
            )
            from tortoise.log import EventLog
            # RDB-first: open the snapshot directly — it holds the full graph
            # incl. SDK-created points that never made it into events.jsonl.
            if db_file.exists():
                proj = FalkorProjection(db_path)
                try:
                    # Verify the snapshot actually has data; if the RDB is a
                    # stub/empty, fall through to JSONL replay below.
                    rows = proj.g.query("MATCH (n) RETURN count(n)").result_set
                    if rows and rows[0][0]:
                        return {"events": count, "status": "ok", "restored_via": "rdb"}
                finally:
                    proj.close()
            # JSONL replay fallback (no RDB, or RDB was empty)
            proj = FalkorProjection(db_path)
            try:
                # #3664: ``apply()`` is a one-record API, so an ``EntityLinked``
                # whose endpoint is created LATER in the journal folds to nothing
                # inline. This engine buffers the records and folds them AFTER the
                # pass, the same trailing sweep ``rebuild`` / ``rebuild_all`` /
                # ``recover_from_log`` give the type. The records carry their
                # journal seq so the sweep can suppress a link whose endpoint was
                # HARD-DELETED afterwards (#3722 review P2). A fold failure is
                # logged, never raised: restore must not abort on one unreplayable
                # link.
                # #3316: the torn-tail verdict was already taken on the SOURCE
                # journal above, BEFORE this engine replaced the destination store
                # — the refusal cannot be re-taken here, after the mutation, and
                # the copy made above is byte-identical to the source. ``None``
                # means the source parse hit mid-file corruption; re-reading the
                # copy raises the same actionable error from the same reader.
                log = EventLog(events_path)
                records = (_source_records if _source_records is not None
                           else log.read_all())
                hard_delete_seqs = journal_hard_delete_seqs(records)
                # #7719: the anchor-gated hard-delete MEMBERSHIP map, hoisted ONCE
                # over the SAME ``records`` iterable the replay loop walks.
                hard_deleted = hard_deleted_pairs(records)
                deferred_links: list[tuple[int, dict]] = []
                # #3305: the Point lifecycle terminalizers fold through the SHARED
                # whole-journal plan (the same selection ``rebuild_all`` uses),
                # not through ``apply()``'s inline branch — that branch folds every
                # terminalizer, including the pre-recreation ones ``rebuild_all``
                # drops and the non-canonical supersedes it collapses.
                restamp_plan, _ = plan_point_restamp_folds(records)
                # #3305: their CORRECTS edges name a SUCCESSOR this pass may create
                # later, so defer the edges and re-apply them after the pass (the
                # inline MERGE no-ops for a forward reference, while
                # ``rebuild_all``'s after-creations sweep resolves it).
                deferred_corrects: list[tuple[int, str, str]] = []
                # #5285 cycle-3 (FIX 3): this is the FOURTH whole-journal replay
                # engine, and it replayed one record at a time with NO journal
                # context — so `apply()`'s ObjectSuperseded refusal gate (keyed on
                # `journal_object_surviving is not None`) was SKIPPED and an
                # unaddressable supersede restored silently, while `rebuild_all`
                # refuses the identical journal. Supply the same whole-journal
                # keys `rebuild`/`recover_from_log` supply, and feature-detect the
                # kwargs (an `apply(ev)`-only injected backend must not be handed
                # a kwarg it does not accept).
                #
                # ⚠️ #10204: the shape this wiring protects is now
                # `object-superseded-no-address` (and every established-address
                # miss). An ID-ONLY record whose id nothing established is EXEMPT
                # since the address-keyed amendment, but it is exempt only
                # because `object_established` reaches the classifier — without
                # this line the SAME record refuses as a plain miss, so it pins
                # the wiring just as well as the no-address shape does.
                journal_object_surviving = journal_object_surviving_keys(records)
                # #3590 D2: the journal's own addressability oracle, so this
                # engine's supersede gate agrees with `rebuild_all`'s sweep.
                object_established = journal_object_established(records)
                # #7719: derived from the GATED map via `_hard_deleted_any`, so an
                # anchor-suppressed delete no longer exempts the supersede.
                journal_object_deleted = _object_hard_deleted_ids(hard_deleted)
                # #3585 (P1-1): the whole-journal EXISTENCE map, so a
                # retract/state-op that precedes its own creation (folded by
                # `rebuild_all`'s hoist) is not refused on this chronological path.
                first_materialized = journal_first_materialization(records)
                # #7936 review: the ORDERED creation/hard-delete boundary for
                # the belief gate — label-agnostic and delete-aware.
                epistemic_existence = journal_epistemic_existence(records)
                apply_kwargs: dict = {}
                _pass_seq = False
                try:
                    _apply_params = inspect.signature(proj.apply).parameters
                except (TypeError, ValueError):
                    _apply_params = {}
                if "journal_object_surviving" in _apply_params:
                    apply_kwargs["journal_object_surviving"] = journal_object_surviving
                    apply_kwargs["journal_object_deleted"] = journal_object_deleted
                if "journal_first_materialized" in _apply_params:
                    apply_kwargs["journal_first_materialized"] = first_materialized
                    _pass_seq = "journal_seq" in _apply_params
                if "journal_existence" in _apply_params:
                    apply_kwargs["journal_existence"] = epistemic_existence
                if "journal_object_established" in _apply_params:
                    apply_kwargs["journal_object_established"] = object_established
                # The refusal is a RUN BOUNDARY, exactly as on the other three
                # engines: without the collector `record_non_folded` is a no-op
                # and the context would change nothing. `assert_no_non_folded`
                # raises `NonFoldedEventsError` AFTER the close, so a miss fails
                # the restore loudly instead of returning `{"status": "ok"}`.
                with collect_non_folded() as _nf_entries:
                    for seq, ev in enumerate(records):
                        if (isinstance(ev, dict) and ev.get("type") == "EntityLinked"
                                and ev.get("edge_type") != "CONTAINS"):
                            deferred_links.append((seq, ev))
                            continue
                        # Keyed on the PLAN, not the raw envelope type — the plan
                        # selects by the NORMALIZED type (``_norm`` splices a nested
                        # payload), so a raw-type guard would let a ``type``-in-``point``
                        # terminalizer fall through to ``apply()``'s inline branch and
                        # its unshared selection (#325/#3722's raw-vs-normalized class).
                        if seq in restamp_plan:
                            edge = proj.apply_journal_point_restamp(
                                ev, seq, restamp_plan, hard_deleted=hard_deleted)
                            if edge is not None:
                                deferred_corrects.append(edge)
                            continue
                        if _pass_seq:
                            with _replay_write_scope():
                                proj.apply(ev, journal_seq=seq, **apply_kwargs)
                        else:
                            with _replay_write_scope():
                                proj.apply(ev, **apply_kwargs)
                    if deferred_corrects:
                        try:
                            proj.fold_deferred_corrects_edges(
                                deferred_corrects, hard_delete_seqs)
                        except Exception:
                            logger.exception(
                                "restore: deferred CORRECTS fold failed; %d "
                                "edge(s) not replayed", len(deferred_corrects))
                    if deferred_links:
                        try:
                            proj.fold_deferred_entity_links(
                                deferred_links, hard_delete_seqs)
                        except Exception:
                            logger.exception(
                                "restore: deferred EntityLinked fold failed; %d "
                                "link(s) not replayed", len(deferred_links))
                    # #4125: re-derive the migrated session-Source identity from
                    # the journal just replayed (this JSONL fallback is the
                    # fourth whole-journal engine). The pre-#4005 basename node
                    # is re-materialised by the replay and the canonical
                    # `session:<id>` node is recreated beside it; only a
                    # trailing sweep can converge them. Never raises
                    # (post-restore: #2943).
                    from tortoise.session_source_migration import reconcile_after_replay
                    reconcile_after_replay(proj, engine="backup.restore")
                    # #11070: rebuild-DETECTED, not repaired (see
                    # `projection.rebuild`): plan-only, writes nothing. The
                    # pre-#10852 `SourceCreated` record carries the utterance,
                    # so this replay re-mints the prose pair. PLAN-ONLY here (no
                    # record handle) — the clear arm is destructive and not
                    # self-correcting. Never raises (post-restore: #2943).
                    from tortoise import session_source_prose_migration as sspm

                    sspm.reconcile_after_replay(proj, engine="backup.restore")
                assert_no_non_folded(_nf_entries, engine="restore")
            finally:
                proj.close()

        return {"events": count, "status": "ok"}


def _bgsave(uri: str | None = None) -> str:
    """Trigger a FalkorDB BGSAVE on the CONFIGURED database (#2974).

    The endpoint is resolved through the same canonical resolver the product
    uses — ``TORTOISE_DB_URI`` parsed by ``tortoise.projection.
    resolve_db_endpoint`` (the derivation ``FalkorProjection.from_uri`` also
    uses). The previous implementation dialed a hardcoded
    ``localhost:16379`` from the embedded-mode ``FALKORDB_HOST``/``FALKORDB_
    PORT`` defaults, which hosted production never sets, so the BGSAVE never
    reached the real instance and the swallowed exception hid it.

    Best-effort semantics are preserved — a snapshot failure must NOT abort
    the file backup — but it is never silent (#2820): every failure is logged
    at ERROR and returned so ``backup()`` records it in the manifest.

    Args:
        uri: explicit database URI (the CLI ``--db`` target when it is a
            ``docker://``/``redis://``/``rediss://`` URI). When None, the
            configured ``TORTOISE_DB_URI`` is used.

    Returns:
        ``"ok"``, ``"skipped: <why>"`` (embedded — no server endpoint to
        snapshot), or ``"failed: <why>"``.
    """
    target = (uri or os.environ.get("TORTOISE_DB_URI", "") or "").strip()
    if not target:
        # Embedded mode: redislite owns the on-disk RDB and the file copy in
        # backup() is the durable artifact — nothing to BGSAVE. Not an error.
        logger.info(
            "BGSAVE skipped — no server URI configured (embedded mode); "
            "the copied DB file is the durable artifact")
        return "skipped: no server URI configured (embedded mode)"
    if "://" in target and not is_db_uri(target):
        # A URI was configured but its scheme is unsupported — the endpoint is
        # UNRESOLVABLE. This is a misconfiguration, never a silent skip.
        scheme = target.split("://", 1)[0]
        reason = (
            f"unsupported DB URI scheme {scheme!r} (expected docker://, "
            f"redis://, or rediss://) — snapshot endpoint unresolvable")
        logger.error("BGSAVE failed — %s", reason)
        return f"failed: {reason}"
    if not is_db_uri(target):
        # TORTOISE_DB_URI is a file path (backward-compat embedded mode).
        logger.info("BGSAVE skipped — configured DB is an embedded file path")
        return "skipped: embedded DB path"
    try:
        from tortoise.projection import resolve_db_endpoint
        endpoint = resolve_db_endpoint(target)
    except Exception as e:
        reason = f"could not resolve the DB endpoint: {e}"
        logger.error("BGSAVE failed — %s", reason, exc_info=True)
        return f"failed: {reason}"
    try:
        from falkordb import FalkorDB

        from tortoise.cypher_guard import guarded_client  # #3595: guard seam
        from tortoise.projection import _bounded_server_socket_kwargs
        # #3065: the socket bounds come from the product's ONE resolution
        # point, not from a pair of literals. The literals this replaces (5s
        # connect / 10s read) were the pre-#2850 hardcoded values, so an
        # operator's TORTOISE_DB_SOCKET_TIMEOUT / TORTOISE_DB_SOCKET_CONNECT_
        # TIMEOUT never reached the snapshot path — the same knob-blindness
        # #3065 was filed for, one symptom less severe (bounded, but not
        # tunable). The connect default is now the product's 2s, which is the
        # deliberate bound #2850 chose to beat a 5s health-check budget.
        db = guarded_client(FalkorDB, host=endpoint.host, port=endpoint.port,
                            username=endpoint.username, password=endpoint.password,
                            ssl=endpoint.ssl,
                            **_bounded_server_socket_kwargs())
        db.connection.execute_command("BGSAVE")
    except Exception as e:
        reason = f"BGSAVE against {endpoint.host}:{endpoint.port} failed: {e}"
        logger.error("%s", reason, exc_info=True)
        return f"failed: {reason}"
    logger.info("BGSAVE triggered at %s:%s", endpoint.host, endpoint.port)
    return "ok"
