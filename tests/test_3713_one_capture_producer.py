"""#3713 — ONE capture producer, and a purge that only takes what is provably redundant.

Two properties, and the rows below are the falsifiers for them:

**ONE WRITER.** The surviving capture path cannot record one session twice, and the
substrate the retiring producer wrote has an executable detector that FAILS when a
session was written more than once.  The second half is the part that makes "only one
path writes" a testable claim rather than a configuration claim: a duplicate in
``~/.tortoise/session-events/`` IS the signature of two writes for one session, so a
run that sees one goes red instead of quietly keeping both (the #3713 measurement —
124,190 records, 47,209 of them repeats — is what nobody was told about for months).

**NOTHING UNIQUE IS TAKEN.** The dedupe drops a record only when the SAME session with
the SAME turns is kept elsewhere, and every row here is a way that rule could be
quietly weakened: the issue's own "same ``session_id`` + same turn count" measure
(which would drop a resumed session), a torn line (which has no identity at all), a
file a live hook is still appending to, and the distinct-set invariant that has to hold
on BOTH sides of the operation.
"""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import re
import stat
import sys
import time
from datetime import date
from pathlib import Path

import pytest

from tortoise.capture_spool import Snapshot, write_spool_entry

_TOOL = Path(__file__).resolve().parent.parent / "tools" / "dedupe_session_events.py"


def _load():
    spec = importlib.util.spec_from_file_location("dedupe_session_events", _TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["dedupe_session_events"] = module
    spec.loader.exec_module(module)
    return module


dedupe = _load()

TODAY = date(2026, 12, 2)
AGED = time.time() - 2 * 86400


def _record(session_id: str, turns: list[dict], **extra) -> dict:
    return {"session_id": session_id, "conversation": turns, "harness": "pi", **extra}


def _turns(n: int, text: str = "hello") -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant",
             "content": f"{text}-{i}"} for i in range(n)]


def _write_day(root: Path, day: date, records: list[dict], *, aged: bool = True,
               extra_bytes: bytes = b"") -> Path:
    """Write one day file of JSONL.  ``aged`` backdates the mtime so the file is
    SETTLED — the tool refuses a file modified inside its grace window, so a
    freshly-written fixture would test the wrong branch."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{day.isoformat()}.jsonl"
    body = b"".join(json.dumps(r).encode() + b"\n" for r in records) + extra_bytes
    path.write_bytes(body)
    if aged:
        os.utime(path, (AGED, AGED))
    return path


def _entries(root: Path) -> list[Path]:
    return sorted((root / "entries").glob("*.meta.json"))


def _fd_path(fd: int) -> str:
    """Resolve an open fd to its path for the fsync-order traces below.

    ⛔ PORTABLE ON PURPOSE (review P2-1).  Linux exposes ``/proc/self/fd``, but
    macOS has no ``/proc`` and needs ``fcntl(F_GETPATH)`` — so a bare
    ``readlink`` made the two fsync-order rows red ON THE UNMUTATED TREE on
    darwin, under a message that names a durability bug which does not exist.
    Reuses the repo's existing fd→path resolver (``tests/_tmpdir_hygiene.py``,
    written for #3752) instead of a second copy, and returns ``"?"`` when neither
    form can name the fd — an unnamed fd must not be mistaken for a mismatched
    one.

    The result is ``realpath``-normalised because macOS resolves the same file
    two ways (``/var/…`` vs ``/private/var/…``), so an un-normalised comparison
    would fail for a second, unrelated reason.
    """
    try:
        from tests._tmpdir_hygiene import _fd_target_path

        resolved = _fd_target_path(fd)
    except Exception:                                      # pragma: no cover
        return "?"
    return os.path.realpath(resolved) if resolved else "?"


# ── ONE WRITER ───────────────────────────────────────────────────────────


def test_the_surviving_path_cannot_record_one_session_twice(tmp_path):
    """The producer that survives (#14342: the extension's spool) is keyed on the
    SESSION, not on the write — so a second snapshot of one session UPDATES its
    single entry instead of appending a second record.  That is what makes the
    one-writer property structural rather than a convention: there is no code
    path that can produce two spool records for one ``session_id``.

    Mutation: key the entry on anything write-scoped (a timestamp, an attempt id,
    ``capture_key`` instead of ``session_id``) and this row goes to 2.
    """
    root = tmp_path / "spool"
    first = Snapshot(session_id="01a0-session", turns=_turns(2), source="pi",
                     machine_id="m1", harness="pi")
    write_spool_entry(root, first)
    # The identical snapshot a retry sends, then a genuinely EXTENDED one.
    write_spool_entry(root, Snapshot(session_id="01a0-session", turns=_turns(2),
                                     source="pi", machine_id="m1", harness="pi"))
    write_spool_entry(root, Snapshot(session_id="01a0-session", turns=_turns(4),
                                     source="pi", machine_id="m1", harness="pi"))

    assert len(_entries(root)) == 1, (
        f"one session produced {len(_entries(root))} spool entries — the "
        "surviving producer is not session-keyed")
    meta = json.loads(_entries(root)[0].read_text())
    assert meta["session_id"] == "01a0-session"


def test_the_substrate_detector_fails_when_a_session_was_written_twice(tmp_path):
    """THE ONE-WRITER PROOF.  Two producers writing one session leaves the same
    session in the substrate more than once, so the detector must exit RED and
    name it.  A single write must exit green — otherwise the alarm is inert and
    proves nothing.

    Mutation: drop the ``fp in seen`` arm (every record reads as new) and the
    duplicate case passes silently; count only ``distinct session_ids`` and the
    duplicate case passes too, because the session id set is unchanged by a
    duplicate.
    """
    root = tmp_path / "session-events"
    twice = _record("dup-session", _turns(2))
    _write_day(root, date(2026, 11, 30), [twice, twice])
    _write_day(root, date(2026, 12, 1), [_record("other", _turns(2))])

    report = dedupe.measure(root, today=TODAY)
    assert report.redundant_records == 1, report.render("fixture")
    assert report.redundant_in_plain == 1
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_REDUNDANT

    clean = tmp_path / "clean"
    _write_day(clean, date(2026, 11, 30), [twice])
    assert dedupe.main(["--root", str(clean), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_OK


def test_a_missing_substrate_is_not_reported_clean(tmp_path):
    """An alarm that answers "nothing to purge" for a directory it could not read
    is the inert gate this repo forbids — a mistyped ``--root`` must be an ERROR,
    never a green."""
    missing = tmp_path / "nope"
    assert dedupe.main(["--root", str(missing), "--check"]) == dedupe.EXIT_ERROR


def test_the_detector_counts_the_issues_weaker_measure_independently(tmp_path):
    """The issue measures a repeat as "same ``session_id`` + same turn COUNT".
    That measure is reported, and it must be counted INDEPENDENTLY of the strict
    one — otherwise the two numbers can never disagree and the 47,209 figure
    could never be checked against what the tool would actually take."""
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30), [
        _record("s", _turns(3, "a")),
        _record("s", _turns(3, "b")),   # same session, same COUNT, other turns
        _record("s", _turns(3, "a")),   # the actual duplicate
    ])
    report = dedupe.measure(root, today=TODAY)
    assert report.same_session_same_turn_count_repeats == 2
    assert report.redundant_records == 1, (
        "the strict rule must see ONE duplicate — the weaker one sees two")


# ── the purge takes nothing that is unique ───────────────────────────────


def test_same_turn_count_with_different_turns_is_never_dropped(tmp_path):
    """The load-bearing correction to the issue's own measure: two records can
    agree on the turn COUNT and disagree on the turns (a resumed session, a
    truncated retry).  Those are DIFFERENT captures and both must survive.

    Mutation: key the duplicate rule on ``(session_id, len(conversation))`` and
    the second record is dropped — a silent loss of a session's later turns.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30), [
        _record("resumed", _turns(3, "first")),
        _record("resumed", _turns(3, "second")),
    ])
    before = dedupe.measure(root, today=TODAY)
    assert before.distinct_keys == 2

    _before_r, after, target, _notes = dedupe.apply(root, today=TODAY)
    assert target is None, "nothing was redundant, so nothing may be quarantined"
    assert after.records == 2
    assert after.distinct_keys == 2


def test_purge_takes_only_later_copies_and_keeps_every_unique(tmp_path):
    """The measured shape of the issue, at fixture scale: one session repeated 63
    times beside uniques.  Counts on BOTH sides, and the kept copy is the FIRST.

    Mutation: keep the LAST copy and the first-occurrence assertion reds; drop
    by session id alone and the unique ``other`` session is taken too.
    """
    root = tmp_path / "session-events"
    repeated = _record("noisy", _turns(2))
    _write_day(root, date(2026, 11, 29), [repeated] * 21)
    _write_day(root, date(2026, 11, 30),
               [repeated] * 21 + [_record("unique-a", _turns(2))])
    _write_day(root, date(2026, 12, 1),
               [repeated] * 21 + [_record("unique-b", _turns(5))])

    before = dedupe.measure(root, today=TODAY)
    assert (before.records, before.redundant_records) == (65, 62)
    assert before.distinct_sessions == 3

    before_r, after, target, _notes = dedupe.apply(root, today=TODAY)
    assert target is not None
    after = dedupe.measure(root, today=TODAY)
    assert (after.records, after.redundant_records) == (3, 0), after.render("after")
    # BOTH SIDES: the distinct set is the invariant, not the arithmetic.
    assert after.distinct_keys == before_r.distinct_keys == 3
    assert after.distinct_sessions == before_r.distinct_sessions == 3

    # The kept copy is the OLDEST one — the record the drain's cursor filed first.
    kept = [json.loads(line) for line in
            (root / "2026-11-29.jsonl").read_text().splitlines()]
    assert [k["session_id"] for k in kept] == ["noisy"]
    last = [json.loads(line) for line in
            (root / "2026-12-01.jsonl").read_text().splitlines()]
    assert [k["session_id"] for k in last] == ["unique-b"], (
        "the uniques behind the repeats must survive in their own day")
    middle = [json.loads(line) for line in
              (root / "2026-11-30.jsonl").read_text().splitlines()]
    assert [k["session_id"] for k in middle] == ["unique-a"], (
        "a day that held 21 repeats beside one unique keeps the unique, "
        "and is rewritten (never deleted)")


def test_a_torn_line_is_preserved_byte_for_byte(tmp_path):
    """A line that does not parse has no identity, so it can never be proven
    redundant — and the substrate is its only copy.  It must come out of a
    rewrite identical, not merely present.

    Mutation: parse-with-skip (drop the unparsable line) reds the byte check and
    the ``_assert_nothing_lost`` arm.
    """
    root = tmp_path / "session-events"
    torn = b'{"session_id": "half-written", "conversation": [\n'
    path = _write_day(root, date(2026, 11, 30),
                      [_record("a", _turns(2)), _record("a", _turns(2))],
                      extra_bytes=torn)
    dedupe.apply(root, today=TODAY)
    after = path.read_bytes()
    assert torn in after, "the torn line was not preserved verbatim"
    assert dedupe.measure(root, today=TODAY).unparsable == 1


def test_an_unparsable_tail_does_not_block_the_reclaim(tmp_path):
    """Preserving a torn line must not turn it into a veto: the same file's
    duplicates are still reclaimable, because the tear is a different record."""
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30),
               [_record("a", _turns(2)), _record("a", _turns(2))],
               extra_bytes=b'{"session_id": "torn"\n')
    _before, after, target, _ = dedupe.apply(root, today=TODAY)
    assert target is not None
    assert after.records == 2  # one kept, one torn
    assert after.unparsable == 1


def test_a_record_without_a_session_id_is_never_a_candidate(tmp_path):
    """No id ⇒ no identity ⇒ never provably redundant.  The drain dead-letters
    these; the purge must not eat them on the way past."""
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30),
               [{"conversation": _turns(2)}, {"conversation": _turns(2)}])
    before = dedupe.measure(root, today=TODAY)
    assert before.idless == 2
    _b, after, target, _ = dedupe.apply(root, today=TODAY)
    assert target is None
    assert after.records == 2


def test_a_live_day_file_is_never_rewritten(tmp_path):
    """``reflect-hook`` appends to today's file right now.  A rewrite of a
    partially-written file loses the appended bytes with the replaced inode —
    the one unrecoverable loss, and the reason the settle rule exists.

    Mutation: drop the mtime gate and the fresh duplicate is reclaimed, taking
    the live writer's tail with it.
    """
    root = tmp_path / "session-events"
    fresh = _write_day(root, date(2026, 12, 1),
                       [_record("a", _turns(2)), _record("a", _turns(2))],
                       aged=False)
    today_file = _write_day(root, TODAY,
                            [_record("b", _turns(2)), _record("b", _turns(2))],
                            aged=False)
    before = fresh.read_bytes()
    _b, _a, target, _ = dedupe.apply(root, today=TODAY)
    assert target is None, "a live file must not be rewritten"
    assert fresh.read_bytes() == before
    assert today_file.exists()


def test_the_rewrite_publishes_a_new_inode(tmp_path):
    """⛔ The skip-safety property.  The drain's cursor is a consumed-record
    COUNT bound to ``(device, inode)``; keeping the inode of a shortened file
    leaves the stale index in place and SKIPS every record behind a dropped one.
    A new inode makes the drain's own ``note_identity`` reset the index space —
    the safe direction (a re-POST the server upserts on ``session_id``).

    Mutation: rewrite in place (open "r+b", truncate) and this row goes to the
    same inode, which is how a dedupe becomes a capture loss.
    """
    root = tmp_path / "session-events"
    path = _write_day(root, date(2026, 11, 30),
                      [_record("a", _turns(2)), _record("a", _turns(2))])
    before = path.stat().st_ino
    dedupe.apply(root, today=TODAY)
    assert path.stat().st_ino != before, (
        "the file was rewritten in place — the drain's cursor index is now stale")


def test_the_rewrite_preserves_the_settled_mtime(tmp_path):
    """A rewritten settled day must not read as freshly written, or
    ``tools/seal_session_events.py``'s settle gate refuses to seal it for another
    grace window and the reclaim trades one unbounded set for another."""
    root = tmp_path / "session-events"
    path = _write_day(root, date(2026, 11, 30),
                      [_record("a", _turns(2)), _record("a", _turns(2))])
    before = path.stat().st_mtime
    dedupe.apply(root, today=TODAY)
    assert abs(path.stat().st_mtime - before) < 1.0


# ── reversible, and provable ─────────────────────────────────────────────


def test_the_quarantine_round_trips_the_dropped_bytes(tmp_path):
    """Nothing is destroyed: the dropped lines are in a quarantine whose sha256
    the manifest records, and ``--restore`` puts them back."""
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30),
               [_record("a", _turns(2)), _record("b", _turns(4))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="s1")
    assert target is not None
    manifest = json.loads((target / "manifest.json").read_text())
    row = manifest["files"][0]
    with gzip.open(root / row["quarantine"], "rb") as fh:
        dropped = fh.read()
    assert dedupe._sha256(dropped) == row["dropped_sha256"]

    assert dedupe.main(["--root", str(root), "--restore", "s1"]) == dedupe.EXIT_OK
    # The restore APPENDS, so the day it touched is now "live" for one grace
    # window — the tool would (correctly) skip it.  Re-age so this measures the
    # restore's content rather than the settle gate.
    for path in root.glob("*.jsonl"):
        os.utime(path, (AGED, AGED))
    restored = dedupe.measure(root, today=TODAY)
    assert restored.records == 3, (
        "restore skipped a record that was not already present")
    # A restore that re-adds a copy the kept file still holds would re-create
    # the duplication it just removed; it appends only what is missing.
    assert restored.distinct_keys == 2


def test_verify_proves_the_capture_set_survived(tmp_path):
    """The "measure both sides" requirement: after a purge, every dropped
    fingerprint must still resolve to a kept copy (or an archive)."""
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, _target, _ = dedupe.apply(root, today=TODAY, stamp="s2")
    ok, message = dedupe.verify(root, "s2", today=TODAY)
    assert ok, message
    ok, message = dedupe.verify(root, today=TODAY)
    assert ok, message
    assert dedupe.main(["--root", str(root), "--verify", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_OK


def test_verify_refuses_a_quarantine_that_has_bytes_but_no_index(tmp_path):
    """Review P2-2.  A stamp directory whose manifest is gone holds the ONLY
    copy of the records a purge moved out, and `restore` refuses it (the manifest
    is what names each `.dropped.gz`'s day).  So the no-stamp self-check must not
    read manifest-absence as clean: a quarantine that cannot be checked at all is
    UNREAD, not passing — the same false-clean class cycles 2, 3 and 5 closed.

    Mutation: skip every manifest-less stamp dir unconditionally in the no-stamp
    sweep (`continue` on `FileNotFoundError`) and this row reports `ok` over
    quarantined bytes whose index is gone.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="orphan")
    assert target is not None
    assert any(target.glob("*.dropped.gz")), "fixture produced no quarantine"
    (target / "manifest.json").unlink()          # the only index is gone

    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok, (
        "verify reported the purge intact over a quarantine that holds bytes "
        "and no manifest — an unread state read as a clean one")
    assert "index" in message or "manifest.json" in message
    # `restore` already agrees this stamp is unusable; verify must not disagree
    # with it about the same on-disk shape.
    assert dedupe.main(["--root", str(root), "--verify", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_VERIFY_FAILED


def test_a_rowless_manifest_over_quarantined_bytes_is_refused(tmp_path):
    """Review P2, cycle 6.  The manifest-ABSENT arm above was closed, but a
    manifest that EXISTS with ``files: []`` over real ``.dropped.gz`` bytes read
    as clean: `quarantine_problems` iterated `manifest.get("files") or []` (no
    rows, no problems) and `restore` returned success printing
    `restored 0 record(s)` — both documented recovery paths reporting a passing
    verdict over a quarantine neither can reach.  Reachable by a truncated or
    damaged manifest, which is exactly the crash this index exists to survive.

    Mutation: drop the `not files` arm in `quarantine_problems` (or the empty-list
    return in `restore`) and this row goes green over unreachable bytes.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="rowless")
    assert target is not None
    assert any(target.glob("*.dropped.gz")), "fixture produced no quarantine"

    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"], "fixture manifest has no rows to lose"
    manifest["files"] = []                       # rows lost, bytes remain
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    problems = dedupe.quarantine_problems(root)
    assert any("lists no rows" in p for p in problems), (
        f"a manifest with no rows over quarantined bytes read as clean: {problems}")
    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok, f"verify passed a rowless manifest: {message}"

    refusal = dedupe.restore(root, "rowless")
    assert refusal is not None, (
        "restore reported success restoring 0 records from quarantined bytes no "
        "row names")
    assert "lists no rows" in refusal


def test_an_empty_stamp_directory_is_not_a_verify_failure(tmp_path):
    """The companion half of review P2-2.  `apply` creates the stamp directory
    BEFORE it moves anything, so a crash in that window leaves an EMPTY stamp dir
    with no manifest — and nothing has been lost yet.  Turning that honest abort
    window into a refusal would make the tool cry wolf over a state it is
    designed to survive, so only a dir that actually holds `.dropped.gz` bytes is
    a problem.

    Mutation: report EVERY manifest-less stamp dir (drop the leftovers test) and
    this row goes red on a tree where nothing was touched.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    (root / ".dedupe" / "aborted").mkdir(parents=True)

    ok, message = dedupe.verify(root, today=TODAY)
    assert ok, f"an EMPTY stamp dir was reported as a failed verify: {message}"


def test_verify_refuses_when_a_dropped_capture_resolves_nowhere(tmp_path):
    """The falsifier for the falsifier: if the kept copy is gone, verify must
    NOT report success.  A verifier that passes on a lost capture is the
    false-PASS this tool exists to avoid.

    Mutation: compare counts instead of fingerprints and this row still passes —
    which is exactly the arithmetic the issue offers as evidence.
    """
    root = tmp_path / "session-events"
    kept = _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, _target, _ = dedupe.apply(root, today=TODAY, stamp="s3")
    kept.unlink()  # the only copy of the unique is destroyed
    ok, message = dedupe.verify(root, "s3", today=TODAY)
    assert not ok, "verify reported success over a captured session that is gone"
    assert "resolve" in message or "NEITHER" in message


def test_apply_refuses_to_publish_when_the_distinct_set_would_change(
        tmp_path, monkeypatch):
    """``_assert_nothing_lost`` runs on every apply, so a bug that dropped a
    unique cannot publish quietly — the run raises instead of reporting green.

    Mutation: drop the set difference (compare counts instead) and this row still
    reds, but only because the fixture shrinks the count too; the LIVE-APPEND row
    below is the one that pins the count comparison as WRONG.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    real = dedupe.measure
    calls = {"n": 0}

    def shrinking(path, **kwargs):
        report = real(path, **kwargs)
        calls["n"] += 1
        if calls["n"] > 1:          # the "after" read only
            # A LOST IDENTITY, expressed as it is actually detected: remove a
            # key from the set. Decrementing the count alone would no longer be
            # a loss the falsifier can see, which is the point.
            report.keys.pop()
            report.distinct_keys = len(report.keys)
        return report

    monkeypatch.setattr(dedupe, "measure", shrinking)
    with pytest.raises(RuntimeError, match="distinct capture\\(s\\) vanished"):
        dedupe.apply(root, today=TODAY)


def test_apply_does_not_call_a_live_append_a_lost_capture(tmp_path, monkeypatch):
    """Review P1, cycle 6.  ``measure`` includes the DEFERRED (today's) file that a
    live ``reflect-hook`` producer is still appending to, so a correct, completed
    ``--apply`` raised "a unique record was lost or duplicated" whenever a session
    was captured mid-run — and ``main`` then reported a purge that had actually
    succeeded as a failure, with the wrong recovery advice.

    Mutation: compare ``distinct_keys`` for EQUALITY (the previous draft) and this
    row reds with the false loss.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    real = dedupe.measure
    calls = {"n": 0}

    def growing(path, **kwargs):
        report = real(path, **kwargs)
        calls["n"] += 1
        if calls["n"] > 1:          # the "after" read only
            # A capture arrived while the purge ran. Growth is legitimate.
            report.keys.add(("freshly-captured", "0" * 64))
            report.distinct_keys = len(report.keys)
        return report

    monkeypatch.setattr(dedupe, "measure", growing)
    before, after, target, _notes = dedupe.apply(root, today=TODAY, stamp="grow")
    assert target is not None, "a live append must not fail a completed apply"
    assert after.distinct_keys == before.distinct_keys + 1


def test_a_sealed_first_copy_still_reclaims_the_plain_one(tmp_path):
    """A day can be sealed while a later day repeats it.  The archive copy is the
    kept one; the plain copy is still reclaimable, and the archive is NOT
    rewritten (the seal tool owns that file's round-trip contract)."""
    root = tmp_path / "session-events"
    (root / "archive").mkdir(parents=True)
    sealed = _record("a", _turns(2))
    with gzip.open(root / "archive" / "2026-11-01.jsonl.gz", "wb") as fh:
        fh.write(json.dumps(sealed).encode() + b"\n")
    _write_day(root, date(2026, 11, 30), [sealed, _record("b", _turns(2))])

    before = dedupe.measure(root, today=TODAY)
    assert before.across_archive == 1
    _b, after, target, _ = dedupe.apply(root, today=TODAY)
    assert target is not None
    assert after.redundant_in_plain == 0
    ok, message = dedupe.verify(root, today=TODAY)
    assert ok, message


def test_the_drain_re_files_the_day_a_dedupe_rewrote(tmp_path):
    """The end-to-end form of the skip-safety claim, driven through the DRAIN's own
    binding rather than asserted from this tool's docstring.

    A drain pass that consumed 2 records of a day has its position bound to that
    file's `(device, inode)`.  After a dedupe rewrite the day is SHORTER, and
    applying the old position to it would skip the records behind the dropped one
    — records that were never filed, reported green (#3870's lost capture).  The
    drain must therefore RESET that day's index space, which is what the new inode
    buys.

    ⛔ And the inode is load-bearing on its own, not merely a second opinion on
    the length: a rewrite that drops a record from a day which ALSO received a new
    capture can land on the same record COUNT, and then the length arm
    (`recorded_total > total`) sees nothing.  The second half below pins that case
    by re-binding with the OLD total, which only the identity arm can catch.
    """
    from tortoise import session_events_drain as drain

    root = tmp_path / "session-events"
    path = _write_day(root, date(2026, 11, 30), [
        _record("keep", _turns(2)),
        _record("dup", _turns(4)),    # dropped: kept on 11-29 below
        _record("dup", _turns(4)),
        _record("keep-2", _turns(3)),
    ])
    _write_day(root, date(2026, 11, 29), [_record("dup", _turns(4))])

    cursor = drain._Cursor(str(root), {})
    key = drain._queue_key(path)
    total_before = len(dedupe.read_lines(path))
    assert total_before == 4
    assert drain._bind_day(cursor, key, path, total_before) is None
    cursor.day(key)["consumed"] = 2          # a pass crossed 2 of the 4 records

    dedupe.apply(root, today=TODAY)

    total_after = len(dedupe.read_lines(path))
    assert total_after == 2, "the fixture must actually shrink the day"
    detail = drain._bind_day(cursor, key, path, total_after)
    assert detail and "re-filing" in detail, (
        "the drain did not notice the file changed — it will skip records")
    assert cursor.consumed(key) == 0, (
        "the stale consumed position survived the rewrite: records behind the "
        "dropped one would never be filed")

    # The length arm alone is not enough: same count, new inode.
    other = drain._Cursor(str(root), {})
    identity_before_rewrite = drain._identity_of(path)
    assert identity_before_rewrite is not None
    other.day(key)["consumed"] = 2
    other.note_identity(key, identity_before_rewrite, total_after)
    # A second rewrite of the same file changes the inode while the COUNT lands
    # back where it was — so rebind with the SAME total and isolate the identity
    # arm, which is the only one that can see this shape.
    with open(path, "ab") as fh:
        fh.write(path.read_bytes().splitlines(keepends=True)[0])   # a new duplicate
    os.utime(path, (AGED, AGED))
    dedupe.apply(root, today=TODAY, stamp="again")
    assert len(dedupe.read_lines(path)) == total_after
    detail = other.note_identity(key, drain._identity_of(path), total_after)
    assert detail is not None, (
        "a same-length rewrite went unnoticed — the identity arm is not armed")
    assert other.consumed(key) == 0


def test_a_corrupt_archive_is_an_error_not_a_clean_verdict(tmp_path):
    """The archive is read for the COUNTS, so a member that will not decompress
    means the counts are unknown — file-open-failed, not "no redundancy". A tool
    that answered green here would be the inert gate this repo forbids, and it
    would green precisely on the substrate it can no longer see."""
    root = tmp_path / "session-events"
    (root / "archive").mkdir(parents=True)
    (root / "archive" / "2026-11-01.jsonl.gz").write_bytes(b"not a gzip member")
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    with pytest.raises(OSError):
        dedupe.measure(root, today=TODAY)
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_ERROR


# ── regressions found in review (a finding is a CLAIM; each row cites the repro) ──


def test_a_non_list_conversation_is_never_a_candidate(tmp_path):
    """Review F1.  `content_digest` must map a non-list `conversation` to
    SOMETHING, and mapping it to `[]` makes every malformed payload collide with
    every other — so a record whose turns are stored as a JSON string would be
    "proven redundant" against an unrelated one and DROPPED.  Both falsifiers
    recompute the invariant with the same collapsed key, so neither can see it;
    refusing the record is the only fail-closed answer.

    Observed before the fix: three records (string / real turns / absent) produced
    `distinct (session_id, turns) = 2` and `--apply` dropped one, reporting green.

    Mutation: restore `content_digest(_turns(record))` unconditionally and the
    drop count goes to 1 (and `malformed_turns` to 0).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30), [
        {"session_id": "s", "conversation": "VERSION-A"},
        {"session_id": "s", "conversation": "VERSION-B"},
        {"session_id": "s"},
        _record("s", _turns(2)),
    ])
    before = dedupe.measure(root, today=TODAY)
    assert before.malformed_turns == 3, before.render("fixture")
    assert before.redundant_records == 0, (
        "the malformed records collided on the [] digest before the fix")
    assert dedupe.fingerprint({"session_id": "s", "conversation": "VERSION-A"}) is None
    assert dedupe.fingerprint({"session_id": "s"}) is None
    assert dedupe.fingerprint(_record("s", _turns(2))) is not None

    _b, after, target, _ = dedupe.apply(root, today=TODAY)
    assert target is None, "a malformed payload may never be dropped"
    assert after.malformed_turns == 3
    assert after.records == 4


def test_restore_does_not_merge_into_an_unterminated_tail(tmp_path):
    """Review F2.  The substrate's last line can be a TORN append, which the tool
    preserves byte-for-byte precisely because it cannot read it.  Appending a
    restored record straight onto it splices the two: both become unreadable and
    the record the restore exists to bring back is destroyed.

    Observed before the fix: `b'{"session_id": "half-writ{"session_id": "a", ...}'`
    — the restored record is inside the fragment.

    Mutation: drop the separator/terminator and the restored line parses as
    nothing.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    torn_day = _write_day(
        root, date(2026, 11, 30),
        [_record("a", _turns(2)), _record("a", _turns(2))],
        extra_bytes=b'{"session_id": "half-writ')
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tail")
    assert target is not None
    assert torn_day.read_bytes() == b'{"session_id": "half-writ', (
        "the dedupe itself must leave the torn fragment alone")

    assert dedupe.main(["--root", str(root), "--restore", "tail"]) == dedupe.EXIT_OK
    body = torn_day.read_bytes()
    assert b'{"session_id": "half-writ' in body
    assert b'{"session_id": "half-writ{"session_id"' not in body, (
        f"the restore spliced into the torn line: {body!r}")
    # The restored capture is readable again, and it is still exactly one line.
    recovered = [json.loads(line) for line in body.splitlines()
                 if line.startswith(b'{"session_id": "a"')]
    assert len(recovered) == 2, (
        "both dropped copies must come back intact — they are the same record, "
        "and a restore that loses one has lost the quarantine's evidence")


def test_check_clears_when_the_only_repeats_are_sealed_in_the_archive(tmp_path):
    """Review F3.  `--apply` never rewrites the sealed archive, so an exit code
    that counts archive-only repeats makes `--check` → `--apply` → `--verify`
    non-convergent: a permanently-red alarm is a gate nobody trusts.  The exit
    keys on what a run can RECLAIM; the archive-only repeats are still reported
    (as a line, not as a refusal).

    Mutation: exit 1 on `redundant_records` and the post-apply `--check` stays
    ACTIONABLE-red forever; exit 0 on it and the detector goes green on a
    session that was written twice.
    """
    root = tmp_path / "session-events"
    (root / "archive").mkdir(parents=True)
    same = _record("a", _turns(2))
    with gzip.open(root / "archive" / "2026-11-01.jsonl.gz", "wb") as fh:
        fh.write(json.dumps(same).encode() + b"\n")
        fh.write(json.dumps(same).encode() + b"\n")
    _write_day(root, date(2026, 11, 30), [_record("b", _turns(2))])

    report = dedupe.measure(root, today=TODAY)
    assert report.redundant_records == 1 and report.redundant_in_plain == 0
    # ⛔ NOT exit 0: the repeat is real and the alarm must still say so — an exit
    # code a caller reads must not go green on the signature of the two-producer
    # defect. NOT exit 1 either: there is nothing for `--apply` to do, so a
    # "did the loop converge?" caller accepts {0, 4} and stays convergent.
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE
    assert dedupe.main(["--root", str(root), "--apply", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_OK
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE


def test_apply_refuses_a_quarantine_stamp_already_in_use(tmp_path):
    """Review F4.  The manifest is the only index `--restore` reads, so a second
    run under an existing stamp OVERWRITES it and orphaning the first run's
    quarantined records — `--restore` then reports success while those records
    stay missing.  Refusing is the only reversible answer.

    Mutation: `mkdir(exist_ok=True)` and the second run silently orphans the
    first.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    assert dedupe.main(["--root", str(root), "--apply", "--stamp", "S",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_OK

    # A backfilled day carrying a NEW duplicate of the same session.
    dup_day = _write_day(root, date(2026, 11, 28), [_record("a", _turns(2))])
    assert dup_day.exists()
    assert dedupe.main(["--root", str(root), "--apply", "--stamp", "S",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_ERROR
    manifest = json.loads(
        (root / ".dedupe" / "S" / "manifest.json").read_text())
    assert len(manifest["files"]) == 1, (
        "the first run's manifest row was overwritten")


def test_the_manifest_leads_the_destruction(tmp_path, monkeypatch):
    """Review F6, cycle 2.  The manifest is the ONLY thing `--restore` reads, so a
    failure or a SIGINT part-way through the loop used to leave day files already
    rewritten and quarantined bytes with NO index — and the abort message read as
    "nothing happened".  The index must LEAD each replace.

    Observed before the fix: `_publish` raising ENOSPC on the second file left
    file 1 emptied, its quarantine on disk, and `manifest.json` absent, so
    `--restore` refused.

    Mutation: move `_write_manifest` back below the loop and the manifest is
    absent at the moment of the abort.
    """
    root = tmp_path / "session-events"
    for day in (date(2026, 11, 28), date(2026, 11, 29), date(2026, 11, 30)):
        _write_day(root, day, [_record("s", _turns(2)), _record("s", _turns(2))])

    real_publish = dedupe._publish
    calls = {"n": 0}

    def flaky(path, data, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        real_publish(path, data, **kwargs)

    monkeypatch.setattr(dedupe, "_publish", flaky)
    with pytest.raises(OSError):
        dedupe.apply(root, today=TODAY, stamp="boom")

    manifest_path = root / ".dedupe" / "boom" / "manifest.json"
    assert manifest_path.is_file(), (
        "a day file was already rewritten with no manifest on disk — the "
        "quarantine is unreachable by --restore")
    manifest = json.loads(manifest_path.read_text())
    # The write-ahead row names the file that WAS published; the one that failed
    # is named too, which is the harmless direction (restore re-appends a record
    # that is still there rather than losing one).
    assert manifest["files"], manifest
    assert (root / ".dedupe" / "boom" / "2026-11-28.jsonl.dropped.gz").exists()


def test_a_session_id_containing_a_colon_still_verifies(tmp_path):
    """Review F7, cycle 2.  The manifest stores `f"{sid}:{digest}"` and `verify`
    split it on the FIRST colon, so any `session_id` containing one could never
    match — `--verify` reported a capture MISSING that was sitting in the kept
    file, i.e. a false refusal on a healthy purge, which teaches an operator to
    ignore the check.

    Observed before the fix with `sid = "pi:cell-7:01a0b3"`: `2 capture(s) …
    present NEITHER in a day file NOR in the archive`, exit 3.

    Mutation: `partition(":")` and this row re-appears.
    """
    root = tmp_path / "session-events"
    sid = "pi:cell-7:01a0b3"
    rec = _record(sid, _turns(2))
    _write_day(root, date(2026, 11, 29), [rec])
    _write_day(root, date(2026, 11, 30), [rec, rec])

    _b, after, target, _ = dedupe.apply(root, today=TODAY, stamp="colon")
    assert target is not None
    assert after.distinct_keys == 1
    ok, message = dedupe.verify(root, "colon", today=TODAY)
    assert ok, message


def test_an_unreadable_archive_category_is_an_error_not_an_empty_one(tmp_path):
    """Review F8, cycle 2.  `archive_day_files` swallowed EVERY `OSError`, so an
    archive it could not list read as an EMPTY archive: `--check` reports zero
    redundancy and exits 0 over a substrate it could not read, and `verify`'s
    sealed set empties so a capture the archive holds reads as MISSING.  Only
    `ENOENT` (no archive at all) is "nothing sealed".

    Mutation: `except OSError: return []` and this row's `pytest.raises` fails.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    # No archive at all: the normal state of a young substrate.
    assert dedupe.archive_day_files(root) == []

    # An archive that exists but is not a directory.
    (root / "archive").write_text("not a directory")
    with pytest.raises(OSError):
        dedupe.archive_day_files(root)
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_ERROR


def test_check_reports_an_unreclaimable_repeat_as_neither_green_nor_actionable(
        tmp_path):
    """Review F9, cycle 2 — the other half of F3.  Exit 0 hides the signature of
    the two-producer defect; exit 1 makes the documented loop non-convergent.  The
    CLI therefore answers BOTH questions: `{0, 4}` = "no work left", `{1, 4}` =
    "a session was written more than once".

    Mutation: fold `EXIT_UNRECLAIMABLE` into `EXIT_OK` and the detector goes green
    on a substrate holding a repeated capture.
    """
    root = tmp_path / "session-events"
    (root / "archive").mkdir(parents=True)
    same = _record("a", _turns(2))
    with gzip.open(root / "archive" / "2026-11-01.jsonl.gz", "wb") as fh:
        fh.write(json.dumps(same).encode() + b"\n")
        fh.write(json.dumps(same).encode() + b"\n")

    code = dedupe.main(["--root", str(root), "--check", "--today", TODAY.isoformat()])
    assert code == dedupe.EXIT_UNRECLAIMABLE
    assert code not in (dedupe.EXIT_OK, dedupe.EXIT_REDUNDANT)


# ── cycle-3 regressions ──────────────────────────────────────────────────


def test_an_abort_leaves_the_row_for_the_file_it_published(tmp_path, monkeypatch):
    """Review F1, cycle 3 — the half cycle 2's fix missed.  The manifest WRITE was
    moved ahead of the replace but the ROW was still appended after it, so an
    abort left `files: []` beside a day file whose duplicate was already gone, and
    both documented recovery paths printed success (`restored 0`, `verify True`).

    Observed before the fix: `manifest.json` = `{"files": []}`, the day file already
    emptied, its `.dropped.gz` on disk with nothing naming it.

    Mutation: append the row after `_write_manifest` and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("s", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("s", _turns(2))])

    real_publish = dedupe._publish

    def boom(path, data, **kwargs):
        real_publish(path, data, **kwargs)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(dedupe, "_publish", boom)
    with pytest.raises(OSError):
        dedupe.apply(root, today=TODAY, stamp="row")

    manifest = json.loads(
        (root / ".dedupe" / "row" / "manifest.json").read_text())
    rows = [r for r in manifest["files"] if r.get("day") == "2026-11-30.jsonl"]
    assert rows, ("the quarantined bytes are on disk but no row names them — "
                  "That run's records are unreachable by --restore")
    ok, message = dedupe.verify(root, "row", today=TODAY)
    assert ok, message
    assert dedupe.main(["--root", str(root), "--restore", "row"]) == dedupe.EXIT_OK
    os.utime(root / "2026-11-30.jsonl", (AGED, AGED))
    assert dedupe.measure(root, today=TODAY).records == 2


def test_verify_refuses_a_corrupt_quarantine(tmp_path):
    """Review F2, cycle 3.  `--verify` never read the quarantine's bytes, so
    replacing a `.dropped.gz` with garbage left BOTH branches exiting 0 — a false
    PASS over an unread state, and the exact claim `verify`'s docstring makes.

    Mutation: drop the `quarantine_problems` call and both assertions pass
    silently.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="rot")
    assert target is not None
    gz = target / "2026-11-30.jsonl.dropped.gz"
    gz.write_bytes(b"\x1f\x8b\x08\x00truncated-garbage")

    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok and "not intact" in message, message
    ok, message = dedupe.verify(root, "rot", today=TODAY)
    assert not ok and "not intact" in message, message


def test_restore_of_a_corrupt_quarantine_is_an_error_not_a_traceback(tmp_path):
    """Review F3, cycle 3.  A corrupt member raises `zlib.error`, which is neither
    `OSError` nor `RuntimeError`, so it escaped `restore` AND `main` and surfaced
    as a traceback with exit 1 — not the documented `EXIT_ERROR`, and with the rows
    already restored unreported.

    Mutation: narrow the handler back to `OSError` and `main` raises.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="bad")
    assert target is not None
    (target / "2026-11-30.jsonl.dropped.gz").write_bytes(b"not a gzip member")
    assert dedupe.main(["--root", str(root), "--restore", "bad"]) == dedupe.EXIT_ERROR


def test_apply_fsyncs_the_quarantine_and_the_manifest_before_the_day_file(
        tmp_path, monkeypatch):
    """Reviews F4 (cycle 3) and F1 (cycle 4).  The ORDER is the property, not a
    count: the quarantined bytes must be durable, and the manifest's own RENAME
    must be durable (a directory fsync — fsyncing the temp file is not the same
    thing), BEFORE any day file is replaced.  Both mutations named in the cycle-3
    row survived a `len(calls) >= 4` assertion, so that assertion pinned nothing.

    Observed before the cycle-4 fix: the trace showed the stamp directory synced
    only BEFORE each manifest write, so the last row — the only row of a
    single-file run — rode a rename that was never directory-synced.

    Mutation: drop `_fsync_dir(target)` from `_write_manifest` and the
    "manifest replace is followed by a dir fsync" assertion reds; drop
    `_write_quarantine`'s fsync and the "gz fsync precedes the day replace"
    assertion reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    trace: list[tuple[str, str]] = []
    sizes: dict[str, list[int]] = {}
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        path = _fd_path(fd)
        trace.append(("fsync", path))
        # The size AT the fsync, so a trailer written afterwards is visible.
        sizes.setdefault(path, []).append(os.fstat(fd).st_size)
        return real_fsync(fd)

    def replace(src, dst, **kwargs):
        trace.append(("replace", str(dst)))
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    dedupe.apply(root, today=TODAY, stamp="order")

    day_replace = next(i for i, (op, path) in enumerate(trace)
                       if op == "replace" and path == str(day))
    quarantine_fsyncs = [i for i, (op, path) in enumerate(trace)
                         if op == "fsync" and path.endswith(".dropped.gz")]
    assert quarantine_fsyncs, f"the quarantined bytes were never fsynced: {trace}"
    assert max(quarantine_fsyncs) < day_replace, (
        f"the day file was replaced before its quarantine was durable: {trace}")
    # ⛔ The fsync must cover the gzip TRAILER, not just the payload. GzipFile
    # writes CRC32+ISIZE in `__exit__`, so an fsync inside the `with` leaves the
    # last bytes undurable — measured: 91 of 101 bytes. Comparing the size at the
    # fsync to the file's final size is the only assertion that can see it; the
    # order assertion above cannot.
    for qpath, seen_sizes in sizes.items():
        if not qpath.endswith(".dropped.gz"):
            continue
        final = os.path.getsize(qpath)
        assert seen_sizes[-1] == final, (
            f"the quarantine was fsynced at {seen_sizes[-1]} bytes but is {final} "
            f"bytes — its gzip trailer was written AFTER the fsync, so a crash "
            f"leaves it truncated: {qpath}")

    stamp_dir = os.path.realpath(str(root / ".dedupe" / "order"))
    manifest_replaces = [i for i, (op, path) in enumerate(trace)
                         if op == "replace" and path.endswith("manifest.json")]
    assert manifest_replaces, trace
    assert min(manifest_replaces) < day_replace, (
        f"the day file was replaced before ANY manifest naming it: {trace}")
    # NOTE: a trailing manifest write AFTER the loop is legitimate (it re-stamps
    # the same rows), so the assertion is "the first one precedes the replace",
    # not "all of them do".
    for idx in manifest_replaces:
        assert any(op == "fsync" and path == stamp_dir
                   for op, path in trace[idx + 1:]), (
            f"a manifest rename was not followed by a directory fsync, so its "
            f"dirent is not durable: {trace}")


def test_verify_accepts_a_kept_copy_that_lives_in_a_deferred_day_file(tmp_path):
    """Review F2, cycle 4.  `verify`'s stamp branch read only SETTLED files, so a
    kept copy sitting in a deferred one (today, or one a restore just re-dated)
    was reported as a LOST capture — a false refusal on a healthy substrate, and
    this module's own words for that are "how an operator learns to ignore the
    check".

    Mutation: iterate `plain_day_files` and this row reds with a "present NEITHER"
    message while the record is visibly in the substrate.
    """
    root = tmp_path / "session-events"
    kept = _record("x", _turns(2))
    _write_day(root, date(2026, 11, 28), [kept])
    _write_day(root, date(2026, 11, 30), [kept, _record("y", _turns(3))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="s2")
    assert target is not None

    # Make the day holding the kept copy DEFERRED (a writer is back on it), which
    # is exactly the state a `--restore` leaves behind.
    os.utime(root / "2026-11-28.jsonl", (time.time(), time.time()))
    ok, message = dedupe.verify(root, "s2", today=TODAY)
    assert ok, message


def test_apply_does_not_report_a_clean_verdict_over_repeats_it_printed(
        tmp_path, capsys):
    """Review F3, cycle 4.  `--apply` printed `nothing to do — no redundant record`
    and exited 0 while the report directly above it said `redundant records = 2`
    — the same false-clean cycle 3 removed from `--check`, left in the apply path.

    Mutation: restore the unconditional "nothing to do" line and this row reds.
    """
    root = tmp_path / "session-events"
    rec = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 30), [rec])
    _write_day(root, TODAY, [rec, rec], aged=False)

    assert dedupe.main(["--root", str(root), "--apply", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_OK
    out = capsys.readouterr().out
    assert "nothing to do — no redundant record" not in out
    assert "nothing reclaimable" in out



def test_check_sees_a_repeat_that_lives_only_in_the_deferred_today_file(tmp_path):
    """Review F5, cycle 3.  Files this tool may not REWRITE (today, or inside the
    settle grace) were also excluded from MEASUREMENT, so a duplicate sitting in
    the newest day file made `--check` print "no redundant copy" and exit 0 — the
    detector going green on the exact defect it exists to find.

    Mutation: enumerate only `plain_day_files` in `measure` and the deferred count
    drops to 0 and the exit goes to 0.
    """
    root = tmp_path / "session-events"
    rec = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 30), [rec])
    # TODAY's file: excluded from rewriting by the day-name gate, so its mtime is
    # irrelevant — this isolates the "deferred" class from the grace class.
    _write_day(root, TODAY, [rec, rec], aged=False)

    report = dedupe.measure(root, today=TODAY)
    assert report.deferred_files == 1
    assert report.redundant_deferred == 2, report.render("deferred")
    assert report.redundant_in_plain == 0
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE


def test_reclaim_does_not_report_an_unreadable_quarantine_as_empty(tmp_path):
    """Review F6, cycle 3.  `--reclaim` swallowed every `OSError` and printed
    "no quarantine directory — nothing retained" over a directory it could not
    read — the false-clean this PR removed from `archive_day_files`, on the number
    an operator uses to decide whether deleting the quarantine loses anything.

    Mutation: `except OSError` and the exit goes to 0 with a reassuring line.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="hidden")
    assert target is not None and any(target.iterdir())
    os.chmod(root / ".dedupe", 0o000)
    try:
        assert dedupe.main(["--root", str(root), "--check", "--reclaim",
                            "--today", TODAY.isoformat()]) == dedupe.EXIT_ERROR
    finally:
        os.chmod(root / ".dedupe", 0o755)


def test_the_whole_created_quarantine_chain_is_fsynced(tmp_path, monkeypatch):
    """Review F1, cycle 5 — the same class as cycle 4's manifest-rename fix, one
    directory level up.  `_publish` fsyncs the day file's directory and
    `_write_manifest` fsyncs the STAMP directory, but a new directory's dirent
    lives in its PARENT: sync only the leaf and a crash can leave the day file's
    destruction durable while `root/.dedupe/<stamp>/` is reachable only through
    unsynced dirents — so `--restore` cannot resolve the stamp at all.

    Observed before the fix (unmutated code, os.fsync traced): `root/.dedupe`
    fsynced? False.

    Mutation: call `_fsync_dir(target)` instead of `_fsync_dir_chain` and the
    `.dedupe` assertion reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    synced: list[str] = []
    real_fsync = os.fsync

    def fsync(fd):
        synced.append(_fd_path(fd))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    dedupe.apply(root, today=TODAY, stamp="chain")

    assert os.path.realpath(str(root / ".dedupe")) in synced, (
        "the .dedupe directory itself was never fsynced, so the stamp's dirent "
        f"is unproven: {synced}")
    assert os.path.realpath(str(root / ".dedupe" / "chain")) in synced


def test_apply_refuses_when_the_day_file_changed_after_it_was_read(
        tmp_path, monkeypatch):
    """Review P1 — the one finding in this round that loses a UNIQUE record.

    `plan` decides what to drop from ONE read, and the settle-grace gate is
    evaluated there — so it says "no writer was on this file a moment ago", not
    "no writer is on it now".  A writer that appends between the read and the
    publish was previously destroyed outright: the appended record is in neither
    `keep` nor `drop`, so it never reaches the quarantine, and
    `_assert_nothing_lost` cannot see it because both of its reads postdate the
    loss.  Observed before the fix: the day file left empty, the record absent
    from the quarantine, and the run reporting success.

    Mutation: drop the `_unchanged_stat` check in `apply` and this row's `apply`
    returns normally with the appended line gone.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    late = json.dumps(_record("backfilled", _turns(2, "late"))).encode() + b"\n"

    real_write_manifest = dedupe._write_manifest

    def write_manifest_then_a_peer_appends(target, manifest):
        real_write_manifest(target, manifest)
        with open(day, "ab") as fh:      # a backfill / peer restore / 2nd lane
            fh.write(late)

    monkeypatch.setattr(dedupe, "_write_manifest",
                        write_manifest_then_a_peer_appends)
    with pytest.raises(RuntimeError, match="changed while the purge was reading"):
        dedupe.apply(root, today=TODAY, stamp="race")

    assert late in day.read_bytes(), (
        "the record appended between the read and the publish was destroyed — a "
        "unique capture lost with nothing naming it")


def test_the_quarantine_fsync_covers_the_gzip_trailer(tmp_path, monkeypatch):
    """Review P2 — the fsync used to sit INSIDE the `GzipFile` `with` block, and
    `GzipFile.close()` is what writes the final deflate block, the CRC32 and the
    ISIZE.  So the bytes that make the member readable were written AFTER the
    fsync, while the day file's destruction that follows is durable: a crash
    leaves a `.dropped.gz` `--restore` refuses on the sha mismatch.

    The existing order row cannot see this — it only records that *an* fsync
    happened on a gz fd before the day replace.  This row samples the fd's size
    AT each fsync and requires it to equal the file's final size.

    Mutation: move the fsync back inside the `with` (or `fh.flush()` only) and
    the sizes differ by the 10-byte trailer.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    synced_at: dict[str, int] = {}
    real_fsync = os.fsync

    def fsync(fd):
        try:
            path = _fd_path(fd)
            size = os.fstat(fd).st_size
        except OSError:                                    # pragma: no cover
            return real_fsync(fd)
        if path.endswith(".dropped.gz"):
            synced_at[path] = max(synced_at.get(path, 0), size)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="trailer")
    assert target is not None
    assert synced_at, "the quarantine was never fsynced at all"
    for path, synced in synced_at.items():
        final = os.stat(path).st_size
        assert synced == final, (
            f"{path} was fsynced at {synced} of {final} bytes — "
            f"{final - synced} byte(s) (the gzip trailer) were written after "
            f"the fsync, so a crash can leave a quarantine `--restore` refuses")


def test_an_undecodable_manifest_is_an_error_not_a_traceback(tmp_path):
    """Review P1, cycle 8.  One exception type over from the non-object guard:
    every manifest site does `manifest_path.read_text(encoding="utf-8")` inside
    `except (OSError, json.JSONDecodeError)`, and `main` catches
    `(OSError, RuntimeError, EOFError, zlib.error)`.  `UnicodeDecodeError` is a
    `ValueError` and is in NONE of them, so a manifest with a stray byte escaped
    as a traceback with interpreter exit 1 — and 1 is `EXIT_REDUNDANT`. The same
    "a crash reads as a session was written twice" hole, one type over, on the
    two documented recovery paths.

    Mutation: drop `UnicodeDecodeError` from the three manifest handlers (and
    from `main`'s tuple) and this row dies with a traceback and rc 1.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="undecodable")
    assert target is not None
    (target / "manifest.json").write_bytes(b'{"files": [], \xff}')

    ok, message = dedupe.verify(root, "undecodable", today=TODAY)
    assert not ok, "verify passed over a manifest it could not decode"
    assert "cannot read" in message

    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "undecodable",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, (
        f"expected EXIT_VERIFY_FAILED, got {rc} — 1 is EXIT_REDUNDANT, so a "
        f"crash would read as 'a session was written twice'")
    assert rc != dedupe.EXIT_REDUNDANT

    problem = dedupe.restore(root, "undecodable")
    assert problem and "cannot read" in problem
    assert dedupe.main(["--root", str(root), "--restore", "undecodable"]) == (
        dedupe.EXIT_ERROR), "restore's documented EXIT_ERROR was not delivered"


def test_verify_refuses_a_non_list_index_rather_than_reading_zero_rows(tmp_path):
    """Review P2, cycle 8.  `verify` iterated `manifest.get("files") or []`, so a
    non-list `files` became ZERO ROWS and the verdict was PASS — `all 0 dropped
    capture(s) still resolve`, exit 0 — over a quarantine whose bytes were gone.
    `restore` and `quarantine_problems` already refuse that shape; the verifier
    that exists to prove reversibility was the one that did not.

    Mutation: restore `for row in manifest.get("files") or []` and this row
    reports a passing purge with the quarantined bytes deleted.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="nonseq")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"] = "corrupt"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    for dropped in target.glob("*.dropped.gz"):
        dropped.unlink()                     # the only copy is now gone too

    ok, message = dedupe.verify(root, "nonseq", today=TODAY)
    assert not ok, f"verify passed a purge whose quarantine it cannot index: {message}"
    assert "no 'files' list" in message
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "nonseq",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_VERIFY_FAILED


def test_the_apply_summary_counts_moved_records_from_the_plans(
        tmp_path, monkeypatch, capsys):
    """Review P2, cycle 8.  `--apply` printed `before.records - after.records`,
    and since the falsifier now tolerates a live producer appending mid-run, that
    subtraction can go NEGATIVE: measured `records moved: -3` while the true
    outcome was `kept 0 dropped 2`. A destruction tool's headline number must be
    the work it did, not arithmetic that a concurrent append can invert.

    Mutation: print the `before - after` subtraction again and this row sees a
    negative count.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    real = dedupe.measure
    calls = {"n": 0}

    def growing(path, **kwargs):
        report = real(path, **kwargs)
        calls["n"] += 1
        if calls["n"] > 1:              # the "after" read only
            report.records += 5         # five captures arrived mid-run
            report.bytes += 500
            for i in range(5):
                report.keys.add((f"arrived-{i}", "0" * 64))
            report.distinct_keys = len(report.keys)
        return report

    monkeypatch.setattr(dedupe, "measure", growing)
    assert dedupe.main(["--root", str(root), "--apply", "--stamp", "moved",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_OK
    out = capsys.readouterr().out
    assert "records moved: 1 " in out, (
        f"the summary did not report the one record actually dropped: {out!r}")
    assert "records moved: -" not in out, f"a negative move count was printed: {out!r}"


def test_a_lone_surrogate_is_not_reported_as_a_data_finding(tmp_path):
    """Review P1, cycle 9.  `content_digest` did `body.encode("utf-8")`, and
    `json.loads` accepts a LONE surrogate, so a record whose `conversation` holds
    one raised `UnicodeEncodeError` — a sibling of `UnicodeDecodeError`, and so in
    none of `main`'s handlers. The interpreter then exited **1**, which is
    `EXIT_REDUNDANT`: a crash reported as "a session was written twice".

    The input is realistic on THIS substrate, not contrived: the producer this
    change retires is a TypeScript hook, and a JS producer that truncates content
    mid-surrogate-pair emits exactly this (`node -e
    'JSON.stringify("\\u{1F600}".slice(0,1))'` -> `"\\ud83d"`).

    Mutation: put `body.encode("utf-8")` back and this row dies with
    UnicodeEncodeError / rc 1.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [
        {"session_id": "trunc",
         "conversation": [{"role": "user", "content": "\ud83d"}]},
    ])

    # The digest is computable at all (the crash site).
    assert dedupe.content_digest([{"role": "user", "content": "\ud83d"}])

    # The record is READ, not silently classed unparsable: two identities, none lost.
    report = dedupe.measure(root, today=TODAY)
    assert report.unparsable == 0, report.render(str(root))
    assert report.distinct_keys == 2, report.render(str(root))

    rc = dedupe.main(["--root", str(root), "--check", "--today", TODAY.isoformat()])
    assert rc != dedupe.EXIT_REDUNDANT, (
        "a lone surrogate was reported as EXIT_REDUNDANT — the documented \"a "
        "session was written twice\"; it is a crash, not a data finding")
    assert rc == dedupe.EXIT_OK, f"expected a clean --check, got {rc}"


def test_a_non_object_manifest_is_an_error_not_a_traceback(tmp_path):
    """Review P2 — `json.loads` succeeded, so every `manifest.get(...)` site was
    reached with a list/str/int and raised AttributeError, which is not in
    `main`'s handler: it escaped as a traceback and the interpreter exited 1 —
    and 1 is `EXIT_REDUNDANT`, so a caller reading the documented {1, 4} contract
    read a crash as "a session was written twice".

    Mutation: delete the `isinstance(manifest, dict)` guards and every
    assertion below becomes a traceback / exit 1.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="junk")
    assert target is not None
    (target / "manifest.json").write_text("[]", encoding="utf-8")

    ok, message = dedupe.verify(root, "junk", today=TODAY)
    assert not ok, "verify called a non-object manifest a reversible purge"
    assert "not a manifest object" in message
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "junk",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_VERIFY_FAILED
    # the no-stamp sweep must refuse it too, not read it as an empty quarantine
    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok and "not a manifest object" in message

    problem = dedupe.restore(root, "junk")
    assert problem and "not a manifest object" in problem
    assert dedupe.main(["--root", str(root), "--restore", "junk"]) == (
        dedupe.EXIT_ERROR), "restore's documented EXIT_ERROR was not delivered"


def test_apply_preserves_the_day_files_mode(tmp_path):
    """Review P2 — `_publish` created its temp with the default mode and
    `os.replace`d it over the day file, so a 0600 day file became 0644: captured
    conversations made world-readable by a "non-destructive" purge.  The
    substrate is type-2 user data (#3870); widening its read permissions is the
    one metadata change a dedupe must not make, and no other check compares it.

    Mutation: drop `mode=stat.S_IMODE(...)` from the `_publish` call and the mode
    becomes 0644 (subject to umask).

    ⛔ The umask is PINNED here (review P2, cycle 8). Left ambient, the row was
    not discriminating on every box: under `umask 077` the reverted fix also
    yields 0600 (`0666 & ~077`) and the row stayed GREEN over the very bug it
    names. It only red under a permissive umask, so the guarantee rested on
    whatever umask CI happened to run with. Pinned 0o022, the reverted fix yields
    0644 deterministically.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    os.chmod(day, 0o600)

    previous = os.umask(0o022)
    try:
        _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="mode")
    finally:
        os.umask(previous)
    assert target is not None
    mode = stat.S_IMODE(day.stat().st_mode)
    assert mode == 0o600, (
        f"the purge widened a 0600 day file to {oct(mode)} — captured "
        f"conversations became readable by every user on the box")


# ── cycle-8 review: the false-PASS class on `--verify` itself ────────────


def test_verify_refuses_a_manifest_that_names_no_files_while_bytes_are_held(
        tmp_path):
    """Review P1(a) — `--verify` reported ALL-CLEAR over a quarantine whose
    manifest named nothing.

    `quarantine_problems` and `verify` both iterated
    `manifest.get("files") or []`, so a manifest rewritten without its rows
    produced zero rows, zero problems, and `True, "all 0 dropped capture(s) still
    resolve"` — while `--restore` on the SAME on-disk state correctly refused
    ("has no 'files' list — nothing to restore").  One shape cannot be both
    clean and unrestorable; the capture's only copy was sitting in the
    quarantine and the verifier said there was nothing to check.

    Mutation: `return [], problems` -> `return [], []` for a non-list `files`,
    and this row reports a passing purge over an unindexed quarantine.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="A")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    # The rows are gone but the `.dropped.gz` holding the only copy is not.
    manifest.pop("files")
    manifest_path.write_text(json.dumps(manifest))

    ok, message = dedupe.verify(root, "A", today=TODAY)
    assert not ok, (
        "verify passed a quarantine that holds the only copy of a dropped "
        f"record but names no rows: {message}")
    assert dedupe.main(["--root", str(root), "--verify",
                        "--stamp", "A"]) == dedupe.EXIT_VERIFY_FAILED


def test_verify_refuses_a_quarantine_member_no_row_indexes(tmp_path):
    """Review P1(b) — reachable from the tool's OWN crash window.

    `apply` writes the `.dropped.gz` and THEN appends its manifest row, so a
    crash between the two leaves an orphaned member.  The stamp-level sweep only
    noticed a manifest absent ENTIRELY, so a member beside an INTACT manifest was
    never checked, `--verify` passed, and `--restore` silently restored only the
    indexed row — the orphan's records unrecoverable, and nothing said so.

    Mutation: make `_unindexed_members` return `[]` and this row reports a
    passing purge over a stranded capture.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="F")
    assert target is not None
    # The crash window: a member on disk that no row names.
    orphan = target / f"2026-11-29.jsonl{dedupe.QUARANTINE_SUFFIX}"
    with gzip.open(orphan, "wb") as fh:
        fh.write(b'{"session_id": "ghost", "conversation": []}\n')

    ok, message = dedupe.verify(root, "F", today=TODAY)
    assert not ok, (
        f"verify passed with an unindexed quarantine member on disk: {message}")
    assert "no manifest row" in message, message


def test_verify_does_not_count_a_fingerprint_it_could_not_parse(tmp_path):
    """Review P1(c) — the count claimed a check nobody ran.

    A row whose `dropped_fingerprints` held a non-string (or a string with no
    `:`) was `continue`d past, but `total_dropped` counted every entry — so
    `[123]` produced `True, "all 1 dropped capture(s) still resolve"` having
    examined zero.  The count and the examination must describe one population.

    Mutation: `continue` on a malformed entry and count it, and this row reads
    all-clear from an unexamined reference.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="E")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["dropped_fingerprints"] = [123]
    manifest_path.write_text(json.dumps(manifest))

    ok, message = dedupe.verify(root, "E", today=TODAY)
    assert not ok, f"verify passed without examining anything: {message}"
    assert "cannot be checked" in message, message


def test_a_malformed_manifest_shape_is_a_verdict_not_a_traceback(tmp_path):
    """Review P2 — `{"files": 5}` raised `TypeError` out of `verify` and out of
    `main`, which does not catch it, so the interpreter exited **1** — the
    documented `EXIT_REDUNDANT`, i.e. "a session was written twice".  A caller
    reading the documented {1, 4} contract saw a crash as a data finding.

    Mutation: iterate `manifest.get("files")` without the shape check and this
    row gets a TypeError instead of a refusal.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="T")
    assert target is not None
    (target / "manifest.json").write_text(json.dumps({"files": 5}))

    ok, message = dedupe.verify(root, "T", today=TODAY)
    assert not ok, message
    assert "files" in message, message
    # The CLI must deliver a VERDICT, never a traceback: 1 would read as
    # "reclaimable redundancy" for what is a malformed index, and 2 is the
    # crash code a TypeError used to escape as.
    assert dedupe.main(["--root", str(root), "--verify",
                        "--stamp", "T"]) == dedupe.EXIT_VERIFY_FAILED


def test_a_non_list_dropped_fingerprints_is_a_verdict_not_a_traceback(tmp_path):
    """Review P1, cycle 10.  The non-iterable-index `TypeError` this PR closed for
    `files` was still reachable ONE FIELD OVER: `_manifest_rows` shape-checked
    `files` and each row, but not `dropped_fingerprints`, so
    `for item in row.get("dropped_fingerprints") or []` raised
    `TypeError: 'int' object is not iterable` — not in `main`'s handler, so
    `--verify --stamp` exited **1**, the documented `EXIT_REDUNDANT`
    ("a session was written twice"), for a damaged index.  The no-stamp
    `--verify` never reads the field and passed the same shape, so the two
    branches also disagreed about one on-disk state.

    Mutation: remove the `dropped_fingerprints` shape check from `_manifest_rows`
    and this row gets a TypeError / rc 1 instead of a verdict.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"], "fixture manifest has no rows to damage"
    manifest["files"][0]["dropped_fingerprints"] = 5
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, f"verify passed an index it could not read: {message}"
    assert "dropped_fingerprints" in message, message

    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "tf",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, (
        f"expected EXIT_VERIFY_FAILED (3), got {rc} — 1 is EXIT_REDUNDANT, so a "
        f"crash would read as 'a session was written twice'")
    # The no-stamp sweep must agree with the stamp branch about this shape.
    problems = dedupe.quarantine_problems(root)
    assert any("dropped_fingerprints" in p for p in problems), problems


def test_a_row_that_states_dropped_but_names_none_is_not_certified_reversible(tmp_path):
    """Review P2, cycle 11.  `_manifest_rows` declared an absent/`None`/EMPTY
    `dropped_fingerprints` BENIGN, on the stated grounds that "a row legitimately
    carries an empty list".  That premise is false: `plan` only drops a line whose
    `fingerprint is not None` and `apply` only visits a plan with
    `touches` (`bool(self.drop)`), so every row this tool WRITES has
    `dropped >= 1` and a non-empty fingerprint list.  An empty one beside
    `dropped: 1` is therefore damage — and `verify` counted only the entries it
    could read, so it examined ZERO captures and certified the purge
    "all 0 dropped capture(s) still resolve" over a capture that resolves
    nowhere.  That is the false-PASS class this module refuses four times over
    (rowless-but-bytes, non-list `files`, non-list `dropped_fingerprints`,
    unparsable entries); the quarantined bytes are still on disk, but nothing
    tells the operator to restore them, which is the whole job of `--verify`.

    Mutation: drop the `not dropped` arm from `_manifest_rows` and this row
    reports `ok=True` / rc 0 over the emptied field.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    kept_path = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = manifest["files"][0]
    assert row["dropped"] == 1, row
    assert row["dropped_fingerprints"], row
    # The index loses the names, and the kept copy goes away, so the capture the
    # row says it dropped now resolves NOWHERE.
    row["dropped_fingerprints"] = []
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    kept_path.unlink()

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, (
        "verify certified a purge reversible from an index that names no dropped "
        f"capture at all: {message}")
    assert "dropped_fingerprints" in message or "dropped" in message, message

    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "tf",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, (
        f"expected EXIT_VERIFY_FAILED (3), got {rc}")
    # The no-stamp sweep must agree with the stamp branch about this shape.
    problems = dedupe.quarantine_problems(root)
    assert any("dropped" in p for p in problems), problems


def test_a_row_that_states_dropped_but_names_none_absent_field(tmp_path):
    """The `None`/absent arm of the same defect: a row whose
    `dropped_fingerprints` key is GONE, beside `dropped: 1`, is damage too.
    Deleting the key is the shape a half-written manifest takes.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["files"][0]["dropped_fingerprints"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, f"verify passed an index with no dropped names at all: {message}"


def test_a_legitimate_duplicate_collapse_is_not_refused(tmp_path):
    """Review P2, cycle 12 — the FALSE-BLOCK guard for the arm beside it.

    `dropped_fingerprints` is built by a SET comprehension, so duplicate lines
    collapse: one record written three times keeps the first and drops the other
    two, and the row reads `dropped=2` with `len(dropped_fingerprints)=1`.
    Measured on a healthy manifest.  A reviewer proposed grading that length
    against `dropped`, which would refuse every index carrying a repeated record —
    the one failure this loader must not produce.  The count is therefore graded
    against `dropped_line_sha256`, which IS a list (one entry per dropped line and
    so exactly `dropped`), and the fingerprint set only for emptiness.

    Mutation: grade `len(dropped_fingerprints)` against `dropped` and this row
    reds on a healthy quarantine.
    """
    root = tmp_path / "session-events"
    one = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 29), [one, one, one])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    row = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["files"][0]
    assert row["dropped"] == 2, row
    assert len(row["dropped_fingerprints"]) == 1, row
    assert len(row["dropped_line_sha256"]) == 2, row

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert ok, f"verify refused a HEALTHY quarantine over collapsed duplicates: {message}"
    assert dedupe.quarantine_problems(root) == [], dedupe.quarantine_problems(root)


def test_an_impossible_day_name_is_unrestorable_not_written_anywhere(tmp_path):
    """Review P2, cycle 15.  `restore` and `_manifest_rows` validated a row's `day`
    with the REGEX only, which checks digit SHAPE (a two-digit group accepts 13 and 45)
    and not the calendar.  The module already owned the semantic check in
    `day_of`, and the head commit's own claim was that verify and restore "agree
    about `day`" — they agreed on the name and both accepted an impossible one.

    Measured on the pre-fix tree with a row `day: "2026-13-45.jsonl"`: `restore`
    printed `restore S complete`, exited 0, and CREATED `2026-13-45.jsonl` holding
    the restored record — a name `classified_day_files` skips (because `day_of`
    returns None for it), so `--check` counted that file in no figure at all. A
    restore that misses, plus a false clean, on the recovery path.

    ⛔ Both guards are needed and the order is load-bearing: `day_of` reads
    `Path(name)`, which strips a leading `../`, so `../2026-11-30.jsonl` is
    regex-REJECTED but day_of-ACCEPTED. Swapping the regex for `day_of` would open
    a path traversal; the traversal row below pins that it stays closed.

    Mutation: drop the `day_of(...)` arm and this row reports rc 0 and creates the
    file.
    """
    root = tmp_path / "session-events"
    one = _record("s1", _turns(2))
    _write_day(root, date(2026, 11, 30), [one, one])
    _bk, _ap, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["day"] = "2026-13-45.jsonl"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    rc = dedupe.main(["--root", str(root), "--restore", "S", "--today", TODAY.isoformat()])
    assert rc != 0, "restore reported success over an impossible day name"
    assert not (root / "2026-13-45.jsonl").exists(), (
        "restore WROTE to an impossible day name, where no command reads it")
    problems = dedupe.quarantine_problems(root)
    assert any("day" in p for p in problems), problems


def test_a_day_name_cannot_traverse_out_of_the_root(tmp_path):
    """The guard beside the calendar check: `day_of` alone would accept
    `../2026-11-30.jsonl` (it reads `Path(name)`), so the full-string regex has to
    stay. This pins that the traversal route is refused, not just improbable.
    """
    root = tmp_path / "session-events"
    one = _record("s1", _turns(2))
    _write_day(root, date(2026, 11, 30), [one, one])
    _bk, _ap, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    escape = tmp_path / "2026-11-30.jsonl"
    manifest["files"][0]["day"] = "../2026-11-30.jsonl"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    before = escape.read_bytes() if escape.exists() else None

    rc = dedupe.main(["--root", str(root), "--restore", "S", "--today", TODAY.isoformat()])
    assert rc != 0, "restore accepted a traversal day name"
    assert (escape.read_bytes() if escape.exists() else None) == before, (
        "restore wrote outside the substrate root")


def test_a_missing_count_is_recovered_from_the_per_line_witness(tmp_path):
    """Review P2, cycle 14 — the FALSIFIER for the count-RECOVERY arm.

    Cycle 13 guarded the exact-length arm (`len(dropped_line_sha256) != dropped`)
    and left its sibling three lines below unguarded: when the `dropped` count is
    GONE, the per-line witness supplies it
    (`claimed = len(line_hashes)`). Measured: removing only that arm left the
    suite identical, while on this shape the real code refuses and the mutant
    reports `ok=True, "all 2 dropped capture(s) still resolve"`.

    The arm is load-bearing only in combination, which is why neither earlier row
    reached it: with `dropped` absent and the witness TRUNCATED, `claimed` cannot
    come from the count, and the "more names than the count allows" check — which
    is what catches the disagreement between the two surviving witnesses — never
    runs because `claimed` is not an int. Recovery supplies it, and the mismatch
    then reds.

    Mutation: delete the `elif not isinstance(claimed, int) and line_hashes:`
    arm and this row reports ok=True / rc 0.
    """
    root = tmp_path / "session-events"
    a = _record("a", _turns(2, "alpha"))
    b = _record("b", _turns(2, "beta"))
    _write_day(root, date(2026, 11, 29), [a, a, b, b])
    _bk, _ap, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = manifest["files"][0]
    assert row["dropped"] == 2, row
    assert len(row["dropped_fingerprints"]) == 2, row
    assert len(row["dropped_line_sha256"]) == 2, row
    del row["dropped"]
    row["dropped_line_sha256"] = row["dropped_line_sha256"][:1]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, (
        "verify accepted a row whose count is gone and whose per-line witness "
        f"names fewer lines than the fingerprints it claims: {message}")
    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "tf",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, f"expected EXIT_VERIFY_FAILED (3), got {rc}"


def test_a_shortened_per_line_witness_is_refused(tmp_path):
    """Review P2, cycle 13 — the FALSIFIER for the count arm beside the emptiness arm.

    Cycle 12 added two arms and tested only one of them. The emptiness arm
    (`wants_names`) had falsifiers; the EXACT-LENGTH arm
    (`len(dropped_line_sha256) != dropped` → damage) had none, so deleting the
    whole `isinstance(line_hashes, list)` block left the suite green (measured:
    71 passed either way). An unguarded arm is the no-op-gate class this module
    keeps refusing: the false PASS returns on the next refactor and nothing reds.

    `dropped_line_sha256` is a LIST comprehension — one entry per dropped line —
    so its length is exactly `dropped`, and a shortened list means the row can no
    longer account for what it dropped. `dropped_fingerprints` cannot serve here:
    it is a SET, so duplicate lines legitimately collapse it.

    Mutation: delete the `isinstance(line_hashes, list)` arm and this row reports
    ok=True / rc 0 over a row that dropped more than it names.
    """
    root = tmp_path / "session-events"
    one = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 29), [one, one, one])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = manifest["files"][0]
    assert row["dropped"] == 2 and len(row["dropped_line_sha256"]) == 2, row
    row["dropped_line_sha256"] = row["dropped_line_sha256"][:1]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, (
        "verify accepted a row whose per-line witness names fewer lines than the "
        f"drop count it states: {message}")
    assert "dropped_line_sha256" in message or "witness" in message, message
    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "tf",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, f"expected EXIT_VERIFY_FAILED (3), got {rc}"


def test_a_row_with_no_drop_information_at_all_is_not_certified(tmp_path):
    """Review P2, cycle 12.  The cycle-11 arm graded EMPTINESS against the
    `dropped` count, so a row stripped of BOTH drop fields still examined zero
    captures and certified the purge reversible — the same false PASS one layer
    down.  Two independent witnesses survive that removal: `quarantine` (apply
    writes a member only for a plan with `touches`) and `dropped_line_sha256`
    (one entry per dropped line).

    Mutation: drop the `wants_names` arm and this row reports ok=True / rc 0 over
    a row whose record now resolves nowhere.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    kept_path = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="tf")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    row = manifest["files"][0]
    assert row["quarantine"] and row["dropped_line_sha256"], row
    del row["dropped_fingerprints"]
    del row["dropped"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    kept_path.unlink()

    ok, message = dedupe.verify(root, "tf", today=TODAY)
    assert not ok, (
        "verify certified a purge reversible from a row with NO drop information "
        f"at all: {message}")
    rc = dedupe.main(["--root", str(root), "--verify", "--stamp", "tf",
                      "--today", TODAY.isoformat()])
    assert rc == dedupe.EXIT_VERIFY_FAILED, f"expected EXIT_VERIFY_FAILED (3), got {rc}"
    problems = dedupe.quarantine_problems(root)
    assert any("dropped" in p for p in problems), problems


def test_a_day_name_with_a_trailing_newline_is_refused(tmp_path):
    """Review P2, cycle 10.  `_DAY_FILE_RE` was anchored with `$`, which in Python
    also matches BEFORE a trailing newline, so the `restore` day-name guard
    accepted `"2026-11-30.jsonl\\n"` — `restore` then reported
    `restored 1 record(s)` and exit 0 while the real day file was left EMPTY and
    the record landed in a name the drain never globs.  `day_of()` uses the same
    regex, so `--verify` agreed, and both recovery paths reported a reversible
    purge over a restore that missed its target.

    Mutation: anchor with `$` again and this row restores into the oddly-named
    file and passes.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="nl")
    assert target is not None
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"], "fixture manifest has no rows to damage"
    manifest["files"][0]["day"] = manifest["files"][0]["day"] + "\n"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    problem = dedupe.restore(root, "nl")
    assert problem, (
        "restore accepted a day name with a trailing newline and reported "
        "success while writing into a file the drain never reads")
    assert "not a day file name" in problem, problem


def test_restore_refuses_to_append_through_a_symlinked_day_file(tmp_path):
    """Review P1, cycle 11.  `--restore` is the tool's documented RECOVERY
    command and it was the one write path that still FOLLOWED a link: `apply`
    refuses a symlinked day file before it enters a plan, and `_publish` uses
    `os.replace` (replaces the NAME, never writes through), but restore called
    `os.open(destination, O_WRONLY|O_APPEND|O_CREAT)` on `root / day` with no
    `O_NOFOLLOW` — so it appended captured conversations to wherever the link
    pointed and reported `restore ... complete`, exit 0. Measured before the fix
    against a link to a file OUTSIDE the substrate (the outside file gained the
    record) and against a DANGLING link (the tool CREATED the outside file).

    Mutation: drop `os.O_NOFOLLOW` from that open and this row appends the
    captured record into the outside file and returns None (success).
    """
    root = tmp_path / "session-events"
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"USER-NOTES\n")
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="sym")
    assert target is not None
    assert any(target.glob("*.dropped.gz")), "fixture produced no quarantine"

    day.unlink()
    day.symlink_to(outside)                       # the day file is now a link
    before = outside.read_bytes()

    problem = dedupe.restore(root, "sym")
    assert problem, (
        "restore reported success while appending through a symlinked day file")
    assert "symlink" in problem, problem
    assert outside.read_bytes() == before, (
        "captured records were published to a path the substrate does not own")


# Residual, deliberately NOT fixed here (review P2, cycle 11) — reported on the
# PR rather than silently dropped:
#  * the nested-quarantine recovery message tells the operator to `mv` the stamp
#    directory, but manifest rows store the member path as written, so `--restore`
#    still names the old nested location and dead-ends;
#  * a symlinked day file is counted as "deferred", whose printed advice is to
#    re-check after an hour — a symlink never clears, so that exit-4 arm cannot
#    clear without operator action, and no line names the link.


def test_the_rewrite_refuses_a_line_that_reached_neither_list(tmp_path, monkeypatch):
    """Review P2 — the old "prove it before publishing" check was a TAUTOLOGY.

    It compared `_split_kept(kept_bytes)` against `[line.raw for line in
    entry.keep]`, but `kept_bytes` IS the join of exactly those raws and
    `_split_kept` is the same `splitlines(keepends=True)` that produced them, so
    it could never fire (deleting it left every byte-preservation row green).
    The invariant that actually holds a loss out is that keep and drop PARTITION
    `entry.size` — the bytes the read produced.

    Mutation: the tautology (this row passes); the byte-partition check (this row
    reds when a line is dropped from BOTH lists).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30),
               [_record("a", _turns(2)), _record("b", _turns(4))])

    real_plan = dedupe.plan

    def plan_that_loses_a_line_from_both(root_, **kwargs):
        # ⛔ A line that reached NEITHER list: the silent-loss shape.  Popped from
        # `keep` only, leaving `drop` non-empty so `touches` stays true — the
        # keep/drop positions then no longer cover the file exactly once.
        # `_unchanged_stat` would refuse this file later too, so the PARTITION is
        # what has to catch it, and it is what makes the row discriminating:
        # delete the partition proof and the run reaches a rewrite that drops the
        # line with nothing naming it.
        plans = real_plan(root_, **kwargs)
        for entry in plans:
            if entry.keep and entry.drop:
                entry.keep.pop()
        return plans

    monkeypatch.setattr(dedupe, "plan", plan_that_loses_a_line_from_both)
    # The INVARIANT, not one implementation of it: a line in neither list must be

    # REFUSED.  The set-based falsifier is the guard that enforces it ("distinct
    # capture(s) vanished"): the line is still in `original`, so the byte-for-byte
    # read check passes, but its identity never reaches the rewritten file and is
    # never quarantined — so the surviving set shrinks.
    #
    # NOTE (review P2, cycle 9): this row previously accepted a second alternative
    # ("partition does not cover") from a keep/drop partition proof.  That proof
    # compared the plan to ITSELF — `plan` appends each line to exactly one list —
    # so it was true by construction for any plan the real constructor produces,
    # and it was removed rather than shipped as a gate that reads like protection
    # and cannot fail.  Only the falsifier is asserted now; do not re-add a second
    # alternative here without a guard that can actually fail.
    with pytest.raises(RuntimeError, match=r"distinct capture\(s\) vanished"):

        dedupe.apply(root, today=TODAY, stamp="lost")


def test_check_reports_reclaimable_bytes_separately_from_all_repeats(tmp_path):
    """Review P2 — the VERDICT line paired a reclaimable COUNT with an
    ALL-repeats BYTE figure.

    `redundant_bytes` counted every repeat (archive-only and deferred included)
    while the count beside it was `redundant_in_plain`, so an operator read
    "1 reclaimable record — 216 bytes renewable" where only 108 were
    reclaimable — the R1 "two measures must not be conflated" rule applied to
    the byte column, on the numbers printed before a destructive run.

    Mutation: `redundant_bytes_in_plain += redundant_bytes` (conflate the two
    fields) and `report.redundant_bytes_in_plain` above that the count describes
    catches it.

    ⚠️ SCOPE — this row pins the MEASUREMENT, not the PRINT. An earlier version
    of this docstring claimed "print `redundant_bytes` and this row sees bytes the
    count does not describe"; that mutation leaves this row GREEN, because it
    never calls `main`. The CLI's print IS pinned — by
    `test_the_check_verdict_quotes_only_the_bytes_it_can_reclaim` — so the
    mutation claim was misattributed, not the guard missing. Do not widen this
    docstring back without adding a `capsys` + `main` call here.
    """
    root = tmp_path / "session-events"
    long_turns = _turns(6, text="x" * 40)
    rec = _record("a", long_turns)
    # One plain duplicate (reclaimable) and one deferred duplicate (not).
    _write_day(root, date(2026, 11, 29), [rec])
    _write_day(root, date(2026, 11, 30), [rec])
    _write_day(root, TODAY, [rec], aged=False)  # deferred: today, unsettled

    report = dedupe.measure(root, today=TODAY)
    assert report.redundant_in_plain == 1, report
    assert report.redundant_bytes > report.redundant_bytes_in_plain, (
        "the fixture must exercise both populations, or the row is vacuous")
    assert report.redundant_bytes_in_plain > 0


def test_an_append_inside_the_publish_window_is_recovered(tmp_path, monkeypatch):
    """Review cycle 8, P1 — the residual no path-based check can close.

    `_unchanged_stat` runs ONCE, and between it and `os.replace` sits the whole of
    `_publish` (temp write, fsync, rename).  An append landing there was destroyed
    by the replace and invisible to every counter, `_assert_nothing_lost`
    included — both of its reads postdate the loss.  Measured: the unique record
    gone, absent from the quarantine, the manifest asserting the day was fully
    accounted for, and the run reporting success.

    The fix holds a descriptor on the inode the replace supersedes (`rename(2)`
    leaves open descriptors on the OLD inode) and appends back every byte written
    after this run's read.

    ⛔ THE ASSERTION IS EXACT BYTES, NOT "the late record is present".  The
    earlier fixture dropped EVERY record of the day, so "the appended tail" and
    "the whole superseded file" were byte-identical on it and a mutant that
    recovered the WHOLE file (offset 0) stayed green — a mutant that re-creates
    the very duplicates the purge just moved.  Keeping one record in the day
    separates the two, and the equality pins tail-only.

    Mutations: return 0 from `_reconcile_appended_tail` (the append is lost), or
    pread from offset 0 (the dropped copies come back).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    dup = _record("a", _turns(2))                 # redundant — will be moved out
    unique = _record("u", _turns(2, "unique"))    # kept
    day = _write_day(root, date(2026, 11, 30), [dup, unique])
    late = json.dumps(_record("late", _turns(2, "mid"))).encode() + b"\n"

    real_replace = os.replace

    def replace_after_a_peer_appends(src, dst, **kwargs):
        # the concurrent writer lands AFTER the change test, BEFORE the swap
        if str(dst) == str(day):
            with open(dst, "ab") as fh:
                fh.write(late)
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", replace_after_a_peer_appends)
    _b, _a, target, notes = dedupe.apply(root, today=TODAY, stamp="window")
    assert target is not None
    kept = json.dumps(unique).encode() + b"\n"
    assert day.read_bytes() == kept + late, (
        f"expected exactly the kept line plus the recovered tail, got "
        f"{day.read_bytes()!r}")
    assert any("recovered" in note for note in notes), notes
    after = dedupe.measure(root, today=TODAY)
    assert after.distinct_keys == 3, after.render("measure")   # a, u, late
    assert after.redundant_in_plain == 0, (
        "the recovery re-created the duplicate the purge had just moved out")


def test_the_quarantine_and_its_index_are_as_private_as_the_day_file(tmp_path):
    """Review cycle 8, P1 — the quarantine holds the SAME transcripts as the day
    file it came from, and was created `0666 & ~umask`.

    Measured on a 0600 substrate: `.dedupe/` 0755, the stamp directory 0755, the
    `.dropped.gz` 0644 (its content verified as the transcripts), the manifest
    0644 — while the day files were correctly preserved at 0600.  A "nothing is
    destroyed" purge therefore copied private conversations into a world-readable
    file one directory over, and a `--restore` that had to CREATE a day file
    created it 0644 beside its 0600 siblings.

    Mutation: drop the `os.fchmod` calls and the `mode=` on the two `mkdir`
    calls and every assertion below fails.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    dup = _record("a", _turns(2))
    day = _write_day(root, date(2026, 11, 30), [dup, _record("u", _turns(2))])
    os.chmod(day, 0o600)

    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="priv")
    assert target is not None
    gz = next(target.glob("*.dropped.gz"))
    assert stat.S_IMODE(gz.stat().st_mode) == 0o600, (
        f"the quarantine copy of the transcripts is "
        f"{oct(stat.S_IMODE(gz.stat().st_mode))}")
    assert stat.S_IMODE((target / "manifest.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(target.stat().st_mode) == 0o700, (
        f"the stamp directory is {oct(stat.S_IMODE(target.stat().st_mode))}")
    assert stat.S_IMODE((root / ".dedupe").stat().st_mode) == 0o700, (
        f".dedupe is {oct(stat.S_IMODE((root / '.dedupe').stat().st_mode))}")

    # a restore that has to CREATE the day file must not widen it either
    day.unlink()
    assert dedupe.main(["--root", str(root), "--restore", "priv"]) == dedupe.EXIT_OK
    assert stat.S_IMODE(day.stat().st_mode) == 0o600, (
        f"a restored day file was created "
        f"{oct(stat.S_IMODE(day.stat().st_mode))} beside 0600 siblings")


def test_a_symlinked_day_file_is_measured_not_invisible(tmp_path):
    """Review cycle 8, P1 — the flagship detector read green over bytes it never
    opened.

    `classified_day_files` used `is_file(follow_symlinks=False)`, so a
    `YYYY-MM-DD.jsonl` symlink dropped out with no counter and no message — while
    the drain READS symlinked day files and the seal tool handles them explicitly.
    Measured: a substrate whose only duplicate lived in a symlinked day file
    answered "VERDICT: the substrate holds no redundant copy" and exited 0.

    It is DEFERRED, not settled: this tool must never publish over a path that is
    not the file it measured, so the repeat is counted and reported (exit 4) and
    never "reclaimed" through the link.

    Mutation: restore `follow_symlinks=False` and the verdict goes back to exit 0
    ("no redundant copy") over a session that was written twice.
    """
    root = tmp_path / "session-events"
    rec = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 29), [rec])
    hidden = root / "elsewhere.jsonl"
    hidden.write_bytes(json.dumps(rec).encode() + b"\n")
    os.utime(hidden, (AGED, AGED))
    link = root / "2026-11-30.jsonl"
    link.symlink_to(hidden)

    code = dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()])
    assert code != dedupe.EXIT_OK, (
        "the detector reported NO redundant copy while a written-twice session "
        "sat in a day file it never opened")
    report = dedupe.measure(root, today=TODAY)
    # ⛔ TWO, not one (cycle 16): this fixture also drops a FOREIGN-NAMED
    # `elsewhere.jsonl` in the root, which the drain reads and which used to be in
    # no population at all. The `== 1` this row carried was the invisibility this
    # very test is named after, one file over — the symlinked day file was counted
    # and the foreign name beside it was not. Both are duplicates of the settled
    # `2026-11-29.jsonl`, so both are now deferred and both are counted.
    assert report.redundant_deferred == 2, report.render("measure")
    # and it must never be rewritten through the link
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="sym")
    assert target is None, "the purge rewrote a file reached through a symlink"
    assert link.is_symlink() and hidden.read_bytes() == (
        json.dumps(rec).encode() + b"\n")


def test_the_consumers_wider_population_is_measured_not_read_as_clean(tmp_path):
    """Review P1, cycle 16 — the flagship detector read green over a file the
    CONSUMER reads.

    `classified_day_files` admitted only `.jsonl` whose `day_of` was not None, and
    `archive_day_files` matched only `*.jsonl.gz` UNDER `archive/`. The consumer
    has no day-name contract: `session_events_drain._candidate_files` walks
    `(root/"archive", root)` and accepts ANY name ending `.jsonl` or
    `.jsonl.gz`. So three shapes sat in NO population while being read and
    re-POSTed by the drain — a foreign-named `.jsonl` in the root, a `.jsonl.gz`
    in the root, and an uncompressed `.jsonl` in `archive/`.

    Measured before the fix: `2026-11-25.jsonl` beside `backfill.jsonl` holding
    one record gave `redundant=0`, `records=1`, and `--check` exited **0** — the
    `EXIT_OK` state whose own table entry says "no repeat at all" — over a session
    that WAS written twice.

    They stay DEFERRED (measured, never rewritten): `plain_day_files` is the
    writable set and is deliberately narrower, so nothing here can be published
    over. The repeat is counted and the verdict is 4 — "a repeat exists and this
    tool will not reclaim it" — never 0.

    Mutation: restore the `day is None: continue` in `classified_day_files` and
    the first case exits 0 again.
    """
    rec = _record("a", _turns(2))

    # (1) a foreign-named .jsonl in the root
    root = tmp_path / "foreign"
    _write_day(root, date(2026, 11, 25), [rec])
    foreign = root / "backfill.jsonl"
    foreign.write_bytes(json.dumps(rec).encode() + b"\n")
    os.utime(foreign, (AGED, AGED))
    assert dedupe.measure(root, today=TODAY).redundant_records == 1
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE
    # ...and it is still never rewritten
    assert dedupe.plain_day_files(root, today=TODAY) == [root / "2026-11-25.jsonl"]

    # (2) a .jsonl.gz in the ROOT (the drain reads it; archive_day_files does not)
    root = tmp_path / "rootgz"
    _write_day(root, date(2026, 11, 25), [rec])
    with gzip.open(root / "2026-11-20.jsonl.gz", "wb") as fh:
        fh.write(json.dumps(rec).encode() + b"\n")
    os.utime(root / "2026-11-20.jsonl.gz", (AGED, AGED))
    assert dedupe.measure(root, today=TODAY).redundant_records == 1
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE

    # (3) an uncompressed .jsonl in archive/ (archive_day_files matches only .gz)
    root = tmp_path / "archplain"
    _write_day(root, date(2026, 11, 25), [rec])
    archived = root / "archive" / "2026-11-20.jsonl"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_bytes(json.dumps(rec).encode() + b"\n")
    os.utime(archived, (AGED, AGED))
    assert dedupe.measure(root, today=TODAY).redundant_records == 1
    assert dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_UNRECLAIMABLE


def test_a_nested_quarantine_is_reported_not_read_as_clean(tmp_path):
    """Review cycle 8, P2 — the stamp guard stops NEW nested quarantines; a
    directory an older run created is still invisible to the no-stamp sweep,
    which reads it as clean.

    Measured before the fix: `.dedupe/run/2026-12-02/{manifest.json,
    *.dropped.gz}` with a fingerprint that resolves nowhere → `--verify` exit 0,
    i.e. a false PASS over bytes never opened.

    Mutation: drop the `rglob` arms and `--verify` returns ok over that shape.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    nested = root / ".dedupe" / "run" / "2026-12-02"
    nested.mkdir(parents=True)
    (nested / "manifest.json").write_text(json.dumps(
        {"files": [{"day": "2026-11-30.jsonl",
                    "quarantine": ".dedupe/run/2026-12-02/2026-11-30.jsonl.dropped.gz",
                    "dropped_fingerprints": ["gone:0000"]}]}), encoding="utf-8")
    with gzip.open(nested / "2026-11-30.jsonl.dropped.gz", "wb") as fh:
        fh.write(b'{"session_id": "gone"}\n')

    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok, "verify passed over a nested quarantine it never opened"
    assert "nested" in message, message
    assert dedupe.main(["--root", str(root), "--verify", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_VERIFY_FAILED


def test_a_nested_or_absolute_stamp_cannot_escape_the_substrate(tmp_path):
    """Review cycle 8, P2 — a stamp is a PATH SEGMENT and was joined unchecked.

    Three failures came from one flag (all measured): a NESTED stamp wrote a
    quarantine the no-stamp `--verify` cannot enumerate (it reads direct children
    of `.dedupe/`), so `--verify` exited 0 over bytes it never opened; the
    recovery hint printed `target.name` (the LAST segment), so the documented
    `--restore` failed on its first try; and an ABSOLUTE stamp escaped the
    substrate, left a stray directory outside it, and raised an uncaught
    `ValueError` — traceback, interpreter exit 1 == `EXIT_REDUNDANT`, i.e. a crash
    reported as "a session was written twice".

    Mutation: drop the `_STAMP_RE` check in `_quarantine_dir` and every assertion
    below fails.  (An EMPTY `--stamp` is NOT a traversal: `apply` reads it as "use
    the default stamp", which is documented behaviour.)
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    escaped = tmp_path / "escaped"
    for bad in ("run/2026-12-02", str(escaped), "..", "a\\b"):
        code = dedupe.main(["--root", str(root), "--apply", "--stamp", bad,
                            "--today", TODAY.isoformat()])
        assert code == dedupe.EXIT_ERROR, f"{bad!r} was accepted as a stamp"
    assert not escaped.exists(), "an absolute stamp wrote OUTSIDE the substrate"
    assert not (root / ".dedupe" / "run").exists(), (
        "a nested stamp created a quarantine the no-stamp verify cannot see")
    assert dedupe.main(["--root", str(root), "--restore", "a/b"]) == (
        dedupe.EXIT_ERROR)


def test_the_check_verdict_quotes_only_the_bytes_it_can_reclaim(
        tmp_path, capsys):
    """Pins the `redundant_bytes_in_plain` fix: the verdict used to pair the
    RECLAIMABLE count with the TOTAL redundant bytes, so a box holding an
    archive-only repeat beside one reclaimable copy was told it could free ~94x
    the payload it actually could (measured: "1 reclaimable record(s) — 10216
    bytes" over a 108-byte reclaim).

    Mutation: print `report.redundant_bytes` in the verdict and the figure jumps
    to the archive-only repeat's size while the count stays 1.
    """
    root = tmp_path / "session-events"
    (root / "archive").mkdir(parents=True)
    big = _record("archived", _turns(2, "x" * 400))
    with gzip.open(root / "archive" / "2026-11-01.jsonl.gz", "wb") as fh:
        for _ in range(2):          # BOTH copies sealed ⇒ nothing to reclaim
            fh.write(json.dumps(big).encode() + b"\n")
    plain = _record("reclaimable", _turns(2))
    _write_day(root, date(2026, 11, 29), [plain])
    _write_day(root, date(2026, 11, 30), [plain])

    code = dedupe.main(["--root", str(root), "--check", "--today",
                        TODAY.isoformat()])
    err = capsys.readouterr().err
    assert code == dedupe.EXIT_REDUNDANT, err
    expected = len(json.dumps(plain).encode() + b"\n")
    assert f"{expected} bytes" in err, (
        f"the verdict did not quote the reclaimable payload ({expected} bytes): "
        f"{err}")
    report = dedupe.measure(root, today=TODAY)
    assert report.redundant_bytes_in_plain == expected, report.render("measure")
    assert report.redundant_bytes > report.redundant_bytes_in_plain, (
        "fixture produced no archive-only repeat, so this row would prove nothing")


def test_restore_refuses_a_row_that_is_not_an_object(tmp_path):
    """Review cycle 11, P2 — the documented undo path reported success over an
    index it did not read.

    The rowless arm refuses a manifest that names no rows while quarantined bytes
    sit beside it, because the manifest is the ONLY thing that says which day a
    `.dropped.gz` belongs to. A list whose entries are all NON-OBJECTS is the same
    state one shape over: `restore` `continue`d each one, `restored` stayed 0, and
    `main` printed "restore S complete" with exit 0 — while `verify` and
    `quarantine_problems` refuse that exact on-disk shape.

    Measured before the fix: `{"files": [5]}` beside a live `.dropped.gz` holding
    the only copy of a dropped record -> `restore` rc 0, `verify --stamp` rc 3.

    Mutation: `continue` instead of returning a problem, and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="damaged")
    assert target is not None
    gz = target / "2026-11-30.jsonl.dropped.gz"
    assert gz.exists(), "fixture must quarantine bytes, or the row proves nothing"
    (target / "manifest.json").write_text(json.dumps({"files": [5]}),
                                        encoding="utf-8")

    problem = dedupe.restore(root, "damaged")
    assert problem is not None, (
        "restore claimed success over a manifest whose rows it never read")
    assert "not an object" in problem, problem
    assert dedupe.main(["--root", str(root), "--restore", "damaged"]) == (
        dedupe.EXIT_ERROR)


def test_reclaim_counts_bytes_in_a_nested_quarantine(tmp_path, capsys):
    """Review cycle 11, P2 — the figure an operator uses to decide "may I delete
    the quarantine?" said "nothing there" over the only copy of dropped records.

    `_print_reclaim` counted only DIRECT-child files of each stamp directory, so
    a stamp holding a NESTED quarantine — the shape this module says exists on
    boxes that ran a pre-guard version — printed
    `0 bytes retained (deleting it frees these)`, and with nothing else retained
    the tool then printed "quarantines hold no bytes", while
    `quarantine_problems` refused that same tree.

    Measured before the fix: a 303-byte nested `.dropped.gz` -> "0 bytes retained"
    and "quarantines hold no bytes".

    Mutation: `os.scandir(entry.path)` one level deep and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    nested = root / ".dedupe" / "run" / "2026-12-02"
    nested.mkdir(parents=True)
    payload = b'{"session_id": "kept-only-here"}\n'
    with gzip.open(nested / "2026-11-30.jsonl.dropped.gz", "wb") as fh:
        fh.write(payload)
    retained = (nested / "2026-11-30.jsonl.dropped.gz").stat().st_size
    assert retained > 0

    code = dedupe.main(["--root", str(root), "--check", "--reclaim",
                        "--today", TODAY.isoformat()])
    out = capsys.readouterr().out
    assert "quarantines hold no bytes" not in out, (
        f"--reclaim reported an empty quarantine over {retained} retained "
        f"bytes: {out}")
    assert f"{retained} bytes" in out, (
        f"--reclaim did not count the nested member's {retained} bytes: {out}")
    # `--check` exits 0 here and that is CORRECT: its exit code answers "is there
    # a redundant copy", not "is the quarantine readable" (that is `--verify`,
    # which reds on this same tree with exit 3). The point of this row is the BYTE
    # FIGURE, which must not read zero.
    assert code == dedupe.EXIT_OK, code


def test_verify_refuses_a_member_under_no_stamp(tmp_path):
    """Review cycle 11, P3 — `--verify` read green over bytes nothing enumerated.

    The no-stamp sweep exempted `nested.parent == base` on the premise that the
    stamp loop covers a member sitting directly in `.dedupe/`. That loop
    enumerates DIRECTORIES only, so the exemption covered nothing: a member
    directly in `.dedupe/` was skipped by the sweep, skipped by the stamp loop
    (it is not a directory), and skipped by `--reclaim` — read as clean by every
    path and opened by none. Measured before the fix: a 72-byte
    `.dedupe/2026-11-30.jsonl.dropped.gz` -> `verify ok = True`,
    `quarantine_problems: []`.

    `apply` cannot produce this shape, which is why it is P3 rather than a loss
    vector — but "we cannot make it" is not "it is clean", and this tool exists to
    keep those two apart.

    Mutation: restore the `nested.parent == base` exemption and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    base = root / ".dedupe"
    base.mkdir()
    loose = base / "2026-11-30.jsonl.dropped.gz"
    with gzip.open(loose, "wb") as fh:
        fh.write(b'{"session_id": "orphan"}\n')

    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok, "verify passed over a quarantine member under no stamp"
    assert "NO stamp" in message, message
    assert dedupe.main(["--root", str(root), "--verify", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_VERIFY_FAILED


def test_the_abort_message_does_not_promise_an_unrunnable_restore(
        tmp_path, monkeypatch, capsys):
    """Review cycle 11, P3 — the abort advice named a recovery that cannot run in
    the window it is most likely to print in.

    The row is appended in memory and published by `_write_manifest`, so when THAT
    write is what fails the `.dropped.gz` is on disk with NO manifest — and the
    message still said "Nothing is lost: every dropped record is in the quarantine
    and indexed by its manifest, so `--restore <stamp>` … tells you where you
    are". Measured with `_write_manifest` raising OSError(28): stamp dir holds the
    `.dropped.gz`, manifest absent, `--restore` fails with ENOENT, and the day file
    was untouched (nothing was lost — the ADVICE was wrong).

    Mutation: restore the single-sentence promise and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(dedupe, "_write_manifest", boom)
    code = dedupe.main(["--root", str(root), "--apply", "--stamp", "nos",
                        "--today", TODAY.isoformat()])
    err = capsys.readouterr().err
    assert code == dedupe.EXIT_ERROR, err
    assert "NOT restorable" in err, (
        f"the abort advice did not name the unindexed case: {err}")
    assert "every dropped record is in the quarantine" not in err, (
        f"the abort advice still promises an index that was never written: {err}")


def test_reclaim_and_verify_fail_closed_on_an_unreadable_stamp_dir(
        tmp_path, capsys):
    """Review cycle 12, P2 — this round's own recursive walk, one shape over.

    `Path.rglob`/`Path.glob` SILENTLY SWALLOW `PermissionError` (pathlib's
    `_RecursiveWildcardSelector` catches it and skips the subtree), so an
    unreadable directory contributed zero bytes and zero problems. Measured at
    the previous head: `.dedupe/S` chmod 000 holding three `.dropped.gz` printed
    `S: 0 bytes retained (deleting it frees these)` + `quarantines hold no
    bytes` and exited 0, and `--verify` returned PASS — a false clean over the
    exact bytes an operator is deciding whether to delete, and a false PASS on
    the verifier that exists to prove a purge reversible. Same false-clean the
    `chmod 000` fix closed on the FILE axis, surviving on the DIRECTORY axis.

    Mutations: `rglob("*")` here, or `rglob` again in the no-stamp sweep, and one
    of the two assertions below goes green over unread state.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    stamp = root / ".dedupe" / "locked"
    stamp.mkdir(parents=True)
    for n in range(3):
        with gzip.open(stamp / f"2026-11-{28 + n}.jsonl.dropped.gz", "wb") as fh:
            fh.write(b"x" * 1000)
    os.chmod(stamp, 0o000)
    try:
        code = dedupe.main(["--root", str(root), "--check", "--reclaim",
                            "--today", TODAY.isoformat()])
        out = capsys.readouterr().out
        assert code == dedupe.EXIT_ERROR, (
            f"--reclaim answered {code} over a stamp dir it could not read: {out}")
        assert "quarantines hold no bytes" not in out, out

        ok, message = dedupe.verify(root, today=TODAY)
        assert not ok, "verify passed over a quarantine subtree it never opened"
        assert "cannot read" in message, message
    finally:
        os.chmod(stamp, 0o755)


def test_a_legal_stamp_name_ending_in_the_suffix_is_not_a_loose_member(tmp_path):
    """Review cycle 12, P3 — the new loose-member sweep fired on a LEGITIMATE
    stamp directory.

    `_STAMP_RE` accepts any `[A-Za-z0-9][A-Za-z0-9._-]*`, so a legal `--stamp`
    can itself end in `.dropped.gz`; `apply` then creates
    `.dedupe/2026-11-30.jsonl.dropped.gz/` as a DIRECTORY. A name-only match
    reported that fully-indexed, fully-restorable quarantine as a loose,
    unreadable member — so ONE legal stamp made the documented
    `--check -> --apply -> --verify` loop red forever.

    Measured before the fix: apply rc 0, restore rc 0 (1 record), verify rc 3.

    Mutation: drop the `is_file()`/directory discrimination and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    stamp = "2026-11-30.jsonl.dropped.gz"
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp=stamp)
    assert target is not None and target.is_dir()
    assert dedupe.main(["--root", str(root), "--verify", "--today",
                        TODAY.isoformat()]) == dedupe.EXIT_OK, (
        "a legal stamp name made --verify permanently red")
    assert dedupe.main(["--root", str(root), "--restore", stamp]) == dedupe.EXIT_OK


def test_reclaim_counts_a_loose_member_under_the_quarantine_root(
        tmp_path, capsys):
    """Review cycle 12, P3 — the other half of the nested-count fix had no
    falsifier.

    Deleting the whole `if entry.is_file(): …` branch left the suite green: the
    nested row covers a file inside a stamp dir, and the loose-member row only
    called `--verify`. So the branch that counts a member sitting DIRECTLY in
    `.dedupe/` — the number the operator reads before deleting — was unpinned.

    Mutation: remove that branch and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    base = root / ".dedupe"
    base.mkdir()
    loose = base / "2026-11-30.jsonl.dropped.gz"
    with gzip.open(loose, "wb") as fh:
        fh.write(b'{"session_id": "orphan"}\n')
    retained = loose.stat().st_size
    assert retained > 0

    dedupe.main(["--root", str(root), "--check", "--reclaim",
                 "--today", TODAY.isoformat()])
    out = capsys.readouterr().out
    assert "quarantines hold no bytes" not in out, out
    assert f"{retained} bytes" in out, (
        f"--reclaim did not count the loose member's {retained} bytes: {out}")


def test_verify_and_restore_agree_that_a_bad_day_name_is_unrestorable(tmp_path):
    """Review cycle 12, P2 — the loader checked `files`, the row objects and
    `dropped_fingerprints`, but never `day`, so the undo path and the verifier
    disagreed about one on-disk shape — the exact sentence the non-object arm was
    graded on ("one shape cannot be both clean and unrestorable").

    Measured at the previous head: a row whose `day` is `"not-a-day-file"` gave
    `--verify --stamp` exit 0 ("all 1 dropped capture(s) still resolve") and
    `quarantine_problems` `[]`, while `restore` refused with "is not a day file
    name". Same damage class as `{"files": 5}`: a half-written or hand-edited
    index.

    Mutation: drop the `day` check from `_manifest_rows` and verify goes green
    over a manifest restore refuses.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="baddays")
    assert target is not None
    manifest = json.loads((target / "manifest.json").read_text())
    manifest["files"][0]["day"] = "not-a-day-file"
    (target / "manifest.json").write_text(json.dumps(manifest))

    ok, message = dedupe.verify(root, "baddays", today=TODAY)
    assert not ok, "verify certified a manifest whose day name restore refuses"
    assert "day file name" in message, message
    assert dedupe.restore(root, "baddays") is not None


def test_restore_refuses_an_unindexed_member_beside_a_valid_manifest(
        tmp_path, monkeypatch):
    """Review cycle 12, P3 — `restore` never consulted `_unindexed_members`.

    A manifest that indexes SOME rows while a `.dropped.gz` sits beside it
    unindexed is reachable from `apply`'s OWN crash window (the member is written,
    then its row is published by `_write_manifest`). Restoring what IS indexed and
    printing "complete" tells the operator the purge is undone when part of it is
    not.

    Measured before the fix, with `_write_manifest` raising ENOSPC on the second
    call: both `.dropped.gz` files on disk, a manifest naming only the first,
    `--restore` rc 0 "complete", `--verify` rc 3 "has no manifest row".

    Mutation: drop the `_unindexed_members` call from `restore` and this row reds.
    """
    root = tmp_path / "session-events"
    shared = _record("a", _turns(2))
    # The SAME session on all three days: days 29 and 30 are redundant against 28,
    # so `apply` rewrites two day files and publishes two manifest rows — which is
    # what makes the second `_write_manifest` call exist to fail.
    _write_day(root, date(2026, 11, 28), [shared])
    _write_day(root, date(2026, 11, 29), [shared])
    _write_day(root, date(2026, 11, 30), [shared])

    real_write = dedupe._write_manifest
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError(28, "No space left on device")
        return real_write(*a, **k)

    monkeypatch.setattr(dedupe, "_write_manifest", flaky)
    with pytest.raises(OSError):
        dedupe.apply(root, today=TODAY, stamp="stranded")

    target = root / ".dedupe" / "stranded"
    members = sorted(p.name for p in target.glob("*.dropped.gz"))
    assert len(members) >= 2, members
    problem = dedupe.restore(root, "stranded")
    assert problem is not None, (
        "restore reported success over quarantine bytes no row indexes")
    assert "not named by any row" in problem, problem


def test_the_abort_message_names_a_discriminator_that_works(
        tmp_path, monkeypatch, capsys):
    """Review cycle 12, P3 — the abort advice promised a discrimination
    `--verify --stamp` does not perform.

    The message lists three states and asserted `--verify --stamp` "tells you
    which of the three you are looking at". It separates only the third (a
    missing/rowless manifest, or a member no row indexes): (1) "row published,
    day file rewritten" and (2) "row published, publish never happened" BOTH read
    `ok`, because `verify` maps fingerprints against the substrate and never
    compares a day file to `kept_sha256`. That field is a deliberately unread
    forensic breadcrumb — a legitimate later append makes the hash differ, so a
    mismatch proves nothing and only a match would, which is a no-op gate (a
    `grep -rn kept_sha256` finding only the writer is the intended state).

    The discrimination that DOES exist is `--check`: a day file whose publish
    never happened still holds the copy the purge would have dropped, so
    `--check` reports the redundancy again. This row pins BOTH halves — the
    message no longer claims the impossible one, and the one it now names really
    answers.

    Mutations: restore "`--verify --stamp` tells you which of the three" and the
    first assertion reds; make `--check` stop re-reporting the survivors and the
    last one does.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(dedupe, "_publish", boom)
    code = dedupe.main(["--root", str(root), "--apply", "--stamp", "nos",
                        "--today", TODAY.isoformat()])
    err = capsys.readouterr().err
    assert code == dedupe.EXIT_ERROR, err
    assert "CANNOT tell (1) from (2)" in err, (
        f"the abort advice still claims `--verify` separates the two publish "
        f"states: {err}")
    assert "tells you which of the three" not in err, err

    monkeypatch.undo()
    # The claim the message now makes, EXECUTED rather than matched: the publish
    # never happened, so the day file the row names still holds its copy and
    # `--check` reports the redundancy again.
    assert dedupe.main(["--root", str(root), "--check",
                        "--today", TODAY.isoformat()]) == dedupe.EXIT_REDUNDANT
    untouched_day = root / "2026-11-30.jsonl"
    assert len(untouched_day.read_text(encoding="utf-8").splitlines()) == 1, (
        "fixture must still hold the copy the aborted purge would have dropped "
        "(a published row leaves that file with zero records)")
def test_verify_refuses_a_non_regular_member_not_just_a_regular_one(tmp_path):
    """Review cycle 16, P2 — a REGRESSION the stat-based sweep introduced.

    Replacing the name-based sweep with `_walk_files` (which yielded only
    `is_file()` entries) dropped every member whose `stat` could not confirm a
    regular file: a DANGLING SYMLINK, a FIFO, a socket, a device node. Measured on
    the parent head: a loose
    `.dedupe/2026-11-30.jsonl.dropped.gz -> /nonexistent/target` went from
    `--verify` rc 3 ("under NO stamp directory … its bytes were NOT read") to
    rc 0 with `quarantine_problems == []` — a NEW false green over a member
    sitting exactly where the bytes should be, in the state where the bytes are
    unreachable. The no-follow rule means "do not descend through a symlinked
    directory", not "ignore a symlink that IS a member".

    Mutation: yield only `entry.is_file()` entries and this row reds.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    base = root / ".dedupe"
    base.mkdir()
    (base / "2026-11-30.jsonl.dropped.gz").symlink_to("/nonexistent/target")

    ok, message = dedupe.verify(root, today=TODAY)
    assert not ok, "verify passed over a dangling quarantine member it never read"
    assert "NO stamp" in message, message

    # ⛔ THE FIFO ASSERTION THAT USED TO SIT HERE COULD NOT FAIL (review cycle 2,
    # P3). The dangling symlink above is still in place, so `verify` is already
    # `not ok` from that problem alone and a FIFO assertion beside it passes no
    # matter what the walk does — measured: mutating the walk to
    # `elif entry.is_file() or entry.is_symlink():` (drop FIFOs, keep symlinks)
    # left the row GREEN while the product still handled FIFOs correctly. The FIFO
    # case needs its OWN fixture; see
    # `test_a_fifo_named_by_a_row_is_refused_rather_than_blocking` below, which is
    # the shape that actually bites (a member a ROW names, not an unindexed one).


def test_a_quarantine_path_with_a_nul_byte_is_an_error_not_a_crash(tmp_path, capsys):
    """Review cycle 16, P2 — `ValueError: embedded null byte` escaped every
    handler and the interpreter exited **1**, the documented `EXIT_REDUNDANT`
    ("a session was written twice"), as a traceback.

    `gzip.open` raises ValueError for a NUL-bearing path; `restore` caught
    `(OSError, EOFError, zlib.error)` and `main` the same plus `RuntimeError,
    UnicodeError`, so it was in neither. The row names a path that can never be a
    quarantine member, which is also what the loader now refuses.

    ⚠️ TWO GUARDS, and the row is honest about which one it exercises: today the
    `_quarantine_rel_ok` loader guard refuses this path before `gzip.open` is ever
    reached, so the `ValueError` arm in `main` is DEFENCE IN DEPTH and unreachable
    through this input. Removing only the handler therefore leaves this row green
    (measured) — do not claim otherwise.

    Mutation that DOES red it (measured): remove the NUL arm from
    `_quarantine_rel_ok` AND `ValueError` from `main`'s tuple TOGETHER. Either one
    alone keeps this row green — which is the honest statement of what is being
    pinned: the guarantee is the PAIR, one blocking the path and one refusing to
    let any future `ValueError` escape as `EXIT_REDUNDANT`.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="nul")
    assert target is not None
    manifest = json.loads((target / "manifest.json").read_text())
    # ⛔ THE PATH MUST PASS EVERY OTHER RULE IN `_quarantine_rel_ok` AND BE
    # REJECTED BY THE NUL ARM ALONE. An earlier cut used `a\x00b`, which also
    # fails the `len(parts) >= 2` / `parts[0] == QUARANTINE_DIRNAME` rule — so the
    # row stayed GREEN with the NUL check removed (measured), i.e. it named a
    # mutation it could not catch. `.dedupe/a\x00b` is the shape that isolates it.
    manifest["files"][0]["quarantine"] = ".dedupe/a\u0000b"
    (target / "manifest.json").write_text(json.dumps(manifest))

    code = dedupe.main(["--root", str(root), "--verify", "--stamp", "nul",
                        "--today", TODAY.isoformat()])
    err = capsys.readouterr().err
    # 2 or 3 are both honest ("could not read" / "not intact"); what must NEVER
    # happen is 1, which the tool documents as "a session was written twice".
    assert code in (dedupe.EXIT_ERROR, dedupe.EXIT_VERIFY_FAILED), (code, err)
    assert code != dedupe.EXIT_REDUNDANT
    assert "Traceback" not in err
    assert dedupe.restore(root, "nul") is not None


def test_the_stranded_refusal_names_the_verified_remedy(tmp_path, monkeypatch):
    """Review cycle 16, P2 — the stranded refusal was correct but left the
    operator wedged with no in-tool path, in the exact state it cites.

    After a mid-run abort, the day file that WAS replaced stays unrestored and both
    `--verify` branches also refuse, so `--restore` refusing without a remedy is a
    dead end. The remedy was verified: move the unindexed member out of the stamp
    dir, and the indexed rows then restore cleanly (rc 0).

    Mutation: return the bare list of members with no remedy and this row reds.
    """
    root = tmp_path / "session-events"
    shared = _record("a", _turns(2))
    _write_day(root, date(2026, 11, 28), [shared])
    _write_day(root, date(2026, 11, 29), [shared])
    _write_day(root, date(2026, 11, 30), [shared])

    real_write = dedupe._write_manifest
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError(28, "No space left on device")
        return real_write(*a, **k)

    monkeypatch.setattr(dedupe, "_write_manifest", flaky)
    with pytest.raises(OSError):
        dedupe.apply(root, today=TODAY, stamp="wedge")

    problem = dedupe.restore(root, "wedge")
    assert problem is not None
    assert "not named by any row" in problem, problem
    assert "mv " in problem, (
        f"the refusal names no remedy, so the operator is wedged: {problem}")
    # ⛔ The destination must be PER-STAMP. A shared directory makes the printed
    # `mv` overwrite the member a previous incident was told to preserve, because
    # member names are date-derived and therefore repeat (review cycle 18).
    # BOTH keys: the stamp (so a second incident for the same day cannot collide)
    # AND the substrate (the DEFAULT stamp is second-resolution, so two `--root`s
    # swept in the same second share a stamp — measured, and that is the shape that
    # silently replaced one substrate's preserved member with another's).
    assert f"session-events-stranded/{root.name}/wedge" in problem, (
        f"the remedy steers two incidents at one directory, so the second "
        f"silently overwrites the first: {problem}")
    # ⛔ ASSERT THE EXACT DESTINATION, not `str(root.parent) in problem` — that
    # bare form is VACUOUS here: the message already quotes `manifest_path`
    # (root/.dedupe/...), and `str(root.parent)` is a PREFIX of `str(root)`, so the
    # assertion passed with the substrate key removed entirely (measured). The
    # destination string is what has to be present.
    expected_dest = f"{root.parent}/session-events-stranded/{root.name}/wedge"
    assert expected_dest in problem, (
        f"the remedy is not keyed on the SUBSTRATE ({expected_dest} absent), so "
        f"two roots swept in the same second share a destination: {problem}")
    # ⛔ QUOTED: `root.parent` is arbitrary filesystem text, and unquoted a
    # substrate under a directory with a space made `mkdir -p` read the tail as a
    # second argument — "succeeding" while creating a stray tree in the operator's
    # CWD, after which `mv` failed. The rendered command must quote it.
    assert f"'{expected_dest}'" in problem, (
        f"the rendered command interpolates an arbitrary path UNQUOTED, so a "
        f"space breaks it and litters the CWD: {problem}")


def test_reclaim_does_not_follow_symlinks_or_double_count_one_inode(
        tmp_path, capsys):
    """Review cycle 16, P3 — `--reclaim` followed links it documents as not
    followed, and counted one inode twice.

    `entry.is_dir()` FOLLOWS symlinks and `stat()` follows them, while the helper
    it calls documents "Symlinked directories are NOT followed". Measured: a
    10-byte member plus `link -> member` reported 10 + 10 ("deleting these frees
    20" over 10 real bytes), and a symlinked stamp directory pointing OUTSIDE the
    substrate had its 5000 bytes counted as retained.

    ⛔ THE ASSERTION IS THE SUM, NOT ONE STRING. An earlier cut asserted
    `"20 bytes" not in out`, which could never fail: the double count prints
    `10 bytes` TWICE, never the string `20 bytes` (measured — that cut stayed
    green under this very mutation, which is the misattributed-mutation defect
    this PR keeps closing). The row now sums every figure the tool prints and
    compares it to the sum of `lstat()` sizes, so a followed link changes the
    total.

    Mutations: `entry.is_dir()` (follows, walking a symlinked stamp dir) and
    `stat()` instead of `lstat(follow_symlinks=False)` (one inode counted twice).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    base = root / ".dedupe"
    base.mkdir()
    real = base / "real.dropped.gz"
    real.write_bytes(b"0123456789")
    (base / "link.dropped.gz").symlink_to(real)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.dropped.gz").write_bytes(b"x" * 5000)
    (base / "S").symlink_to(outside, target_is_directory=True)
    # ⛔ A REAL stamp dir holding a member AND a symlink to it. This is what
    # exercises the WALK's `lstat()` (the recursive branch), which the member-only
    # fixture above does not reach: reverting `size += inner.lstat().st_size` to
    # `inner.stat().st_size` counted the member twice and left every row green
    # (measured by the reviewer). The stamp dir is folded into the same sum.
    stamp = base / "realstamp"
    stamp.mkdir()
    (stamp / "2026-11-29.jsonl.dropped.gz").write_bytes(b"y" * 126)
    (stamp / "alias.dropped.gz").symlink_to(stamp / "2026-11-29.jsonl.dropped.gz")

    dedupe.main(["--root", str(root), "--check", "--reclaim",
                 "--today", TODAY.isoformat()])
    out = capsys.readouterr().out
    printed = sum(int(m) for m in re.findall(r"^(?:\s+)\S+: (\d+) bytes retained",
                                             out, re.MULTILINE))
    # `Path.is_dir()` gained `follow_symlinks` only in 3.13; the repo floor is
    # 3.12, so the expectation is built through DirEntry (which has had it all
    # along) rather than pinning this row to a newer interpreter.
    expected = 0

    def lstat_tree(root_: Path) -> int:
        total = 0
        with os.scandir(root_) as entries:
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    total += lstat_tree(Path(e.path))
                else:
                    total += e.stat(follow_symlinks=False).st_size
        return total

    expected = lstat_tree(base)
    assert printed == expected, (
        f"the retained figure is {printed}B but only {expected}B exist "
        f"(lstat, no-follow) — a link was followed or an inode counted twice:\n{out}")
    assert "5000" not in out, f"a symlinked stamp dir was walked: {out}"


@pytest.mark.timeout(60)
def test_a_fifo_named_by_a_row_is_refused_rather_than_blocking(tmp_path):
    """Review cycle 2, P2 — the recovery commands produced NO VERDICT AT ALL.

    `_quarantine_rel_ok` validates the row's `quarantine` STRING, so a member that
    is a FIFO passes it, and `gzip.open` → `open(2)` then BLOCKS until a writer
    opens the other end (`man 7 fifo`: "Normally, opening the FIFO blocks until the
    other end is opened also"). Measured at the head before this fix: a stamp whose
    row names a FIFO member ran `--verify --stamp`, `--restore` and `--verify` all
    past a 20 s bound — rc 124, three commands with no answer. A recovery command
    that never returns is the one failure an operator cannot read, and it is the
    same member class `_walk_files`' docstring names (dangling symlink, FIFO,
    socket, device node) closed on the SWEEP and left open on the two paths that
    actually OPEN the member.

    `open_quarantine_member` now opens `O_RDONLY|O_NOFOLLOW|O_NONBLOCK` and refuses
    anything that is not `S_ISREG` on the OPEN descriptor. `O_NONBLOCK` is what
    unblocks it — a first cut with `O_RDONLY|O_NOFOLLOW` still hung (measured
    rc 124 on all three), because opening a FIFO read-only blocks whatever the
    other flags are.

    ⛔ `@pytest.mark.timeout(60)` is part of the assertion: if this regresses, the
    failure is a RED row, never a suite that hangs forever.

    Mutation: drop `O_NONBLOCK` from the open flags (row reds by timeout), or drop
    the `S_ISREG` test (row reds on `verify` answering 0 over a member it could not
    read).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    rels = [row["quarantine"] for row in manifest["files"] if row.get("quarantine")]
    assert rels, "fixture must index a quarantine member, or the row proves nothing"
    member = root / rels[0]
    member.unlink()
    os.mkfifo(member)
    assert os.path.stat.S_ISFIFO(os.lstat(member).st_mode), "fixture must be a FIFO"

    # All three readers must ANSWER, and agree: the bytes are not readable.
    problems = dedupe.quarantine_problems(root, "S")
    assert problems, "verify said nothing about a member it could not read"
    assert "not a regular file" in problems[0], problems
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
        dedupe.EXIT_VERIFY_FAILED)
    assert dedupe.main(["--root", str(root), "--verify"]) == dedupe.EXIT_VERIFY_FAILED
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR


@pytest.mark.timeout(60)
def test_a_non_regular_restore_destination_is_refused_not_blocked(tmp_path):
    """Review cycle 3, P2 — the DESTINATION axis of the member fix: the read that
    precedes the guarded write was unbounded.

    `restore` reads the day file through `read_lines` BEFORE it reaches the
    `O_NOFOLLOW` append, so the no-follow policy the write documents was not in
    force on the read that runs first. Measured on a real post-`--apply` stamp:

      * day file replaced by a FIFO -> `--restore` rc 124 (still running, no
        output at all) while `--verify --stamp` answered 0 — the verifier calling a
        purge reversible over a tree the undo cannot touch;
      * day file symlinked to `/dev/zero` -> `--restore` raised `MemoryError` out
        as interpreter exit **1**, the value this tool documents as
        `EXIT_REDUNDANT` ("a session was written twice").

    Now `read_lines` and the last-byte probe both go through `open_regular`
    (`O_RDONLY|O_NONBLOCK`, `S_ISREG` on the open descriptor), `restore` converts
    the refusal into a RETURNED problem, and `quarantine_problems` reports a
    destination `--restore` cannot write into — so `--verify` and `--restore`
    agree about the tree instead of contradicting each other.

    ⛔ `@pytest.mark.timeout(60)` is part of the assertion: a regression is a RED
    row, never a suite that hangs.

    Mutation: drop `O_NONBLOCK` from `open_regular`'s flags and this row reds by
    timeout; drop the `S_ISREG` test and it reds on `/dev/zero` (MemoryError /
    rc 1); drop the `quarantine_problems` destination arm and the agreement
    assertion reds with `--verify` answering 0 (measured: `1 failed` and only this
    row).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None and any(target.glob("*.dropped.gz"))

    # (a) a FIFO at the destination: both commands must ANSWER and AGREE.
    day.unlink()
    os.mkfifo(day)
    problem = dedupe.restore(root, "S")
    assert problem is not None, "restore claimed success over a FIFO day file"
    assert "not a regular file" in problem, problem
    problems = dedupe.quarantine_problems(root, "S")
    assert problems, "verify answered 0 over a destination restore cannot write into"
    assert any("not a regular file" in p for p in problems), problems
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
        dedupe.EXIT_VERIFY_FAILED)
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR

    # (b) a symlink to a character device: refused, never read without a bound.
    day.unlink()
    day.symlink_to("/dev/zero")
    problem = dedupe.restore(root, "S")
    assert problem is not None, "restore claimed success through a /dev/zero link"
    assert "not a regular file" in problem or "symlink" in problem, problem
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
        dedupe.EXIT_VERIFY_FAILED)
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR

    # (c) control: a healthy destination still restores, so this is not an
    # over-blocking guard.
    day.unlink()
    _write_day(root, date(2026, 11, 30), [])
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_OK


def test_a_row_with_no_day_is_a_verdict_not_a_crash(tmp_path, capsys):
    """Review cycle 4, P2 — a REGRESSION the destination arm introduced.

    `quarantine_problems` was the only place in the module that SUBSCRIPTED the
    row's `day` (`root / row["day"]`); `restore` and `_manifest_rows` both guard
    the shape with `.get()` + `isinstance`, and `_manifest_rows` deliberately KEEPS
    such a row so its shape problem is reported. Subscripting pre-empted that, and
    `main` has no `KeyError`/`TypeError` arm, so a damaged index left the
    interpreter at exit **1** — the value this tool documents as `EXIT_REDUNDANT`,
    "a session was written twice" — while `--restore` answered rc 2 on the same
    tree. Measured at the head that introduced it: rc 1 with a traceback; at its
    parent, rc 3 plus the shape problem.

    Mutation: `destination = root / row["day"]` again and every assertion below
    reds (KeyError for the absent case, TypeError for `null`/`7`).
    """
    for label, value in (("absent", ...), ("null", None), ("int", 7)):
        root = tmp_path / label / "session-events"
        _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
        _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
        _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
        assert target is not None
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        row = manifest["files"][0]
        if value is ...:
            row.pop("day", None)
        else:
            row["day"] = value
        (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        code = dedupe.main(["--root", str(root), "--verify", "--stamp", "S"])
        err = capsys.readouterr().err
        assert code == dedupe.EXIT_VERIFY_FAILED, (
            f"a row with a {label} day exited {code}, not EXIT_VERIFY_FAILED "
            f"(exit 1 is EXIT_REDUNDANT — a crash read as a data finding): {err}")


def test_restore_and_verify_agree_when_nothing_is_pending(tmp_path):
    """Review cycle 4, P3 — the destination arm and the short-circuit disagreed.

    `quarantine_problems` grades the destination for EVERY row, but `restore`
    reached its destination probe only after `if not pending: continue`, so on a
    tree where each dropped record was already present `restore` printed
    "restore S complete" with exit 0 while `--verify --stamp` refused the SAME
    tree (rc 3). That is the "one shape cannot be both clean and unrestorable"
    contradiction the sibling bad-day row exists to prevent, reintroduced by this
    commit's own short-circuit.

    Mutation: move the probe back below `if not pending: continue` and the
    disagreement assertions red (restore returns 0 while verify returns 3).
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None and any(target.glob("*.dropped.gz"))

    # Nothing pending: the kept day already holds the record the purge dropped,
    # and the destination is a SYMLINK — which `--verify` refuses.
    holder = tmp_path / "holds-the-record.jsonl"
    holder.write_bytes((root / "2026-11-29.jsonl").read_bytes())
    day.unlink()
    day.symlink_to(holder)

    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
        dedupe.EXIT_VERIFY_FAILED)
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR, (
        "restore reported `complete` over a destination verify refuses — the "
        "verifier and the undo path disagreed about one on-disk state")

    # Control: a healthy destination with nothing pending still restores cleanly,
    # so this is agreement, not a blanket refusal.
    day.unlink()
    _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_OK


def test_verify_refuses_a_destination_the_restore_cannot_write_to(tmp_path):
    """Review cycle 5, P2 — readability is not writability, and the gap is a
    green that authorises destroying the only copy.

    The destination arm graded `S_ISREG`, and the restore-side probe opened via
    `open_regular` — both `O_RDONLY`. A REGULAR destination with no write
    permission therefore passed both while the append failed `EACCES`:

        chmod 0400 <purged day>  --verify --stamp S -> rc 0, "all 1 dropped
        capture(s) still resolve";  --restore S -> rc 2 EACCES

    That rc 0 is what an operator reads before deleting `.dedupe/S` — the tool's
    only copy of the dropped records — so the disagreement destroys them. The two
    sides now ask the APPEND's question (`O_WRONLY | O_APPEND`, no write) through
    one shared `probe_restore_destination`, so they agree by construction.

    Mutation: make `probe_restore_destination` open `O_RDONLY` and this reds on
    the verify assertion; delete the verifier's call and it reds the same way
    while `restore` still refuses.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None and any(target.glob("*.dropped.gz"))

    day.chmod(0o400)
    try:
        assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
            dedupe.EXIT_VERIFY_FAILED), (
            "verify certified a purge as reversible over a destination the undo "
            "cannot write — the green an operator reads before deleting the "
            "quarantine those records exist nowhere else in")
        assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR
    finally:
        day.chmod(0o600)

    # Control: restoring the permission restores agreement the other way, so this
    # is not a blanket refusal of the destination axis.
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == dedupe.EXIT_OK
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_OK


def test_verify_refuses_a_stamp_whose_day_file_cannot_be_created(tmp_path):
    """Review cycle 6, P3 — the CREATION axis, one arm over from the write axis.

    `probe_restore_destination` answers "can I append into this EXISTING file", and
    the absent destination was answered "fine" on the grounds that `restore`
    creates it. It creates it through `O_CREAT`, whose failure mode is the PARENT
    directory, so the two sides disagreed again:

        destination removed, root 0755 -> --verify --stamp S rc 0, --restore S rc 0
        destination removed, root 0500 -> --verify --stamp S rc 0, --restore S rc 2
                                          cannot open …: [Errno 13] Permission denied

    It needs two independent drifts (the day file gone since the purge, and the
    root not writable by whoever runs `--verify`), which is why it is a P3 — but
    the rc 0 is still the licence to delete the quarantine. The absent case now
    asks `O_TMPFILE` in the parent (an unnamed inode, no name left behind), falling
    back to `os.access(parent, W_OK|X_OK)` only on a filesystem that cannot answer.

    Mutation: `except FileNotFoundError: return None` again and the verify
    assertion below reds (rc 0 where it must be rc 3) while `restore` still
    refuses.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None and any(target.glob("*.dropped.gz"))

    day.unlink()
    root.chmod(0o500)
    try:
        assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
            dedupe.EXIT_VERIFY_FAILED), (
            "verify certified a purge as reversible while the destination does "
            "not exist and cannot be created — `restore` then cannot put a single "
            "record back into it")
        assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_ERROR
    finally:
        root.chmod(0o700)

    # Control: a writable parent restores agreement — verify greens, and the undo
    # creates the day file and puts the record back.
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == dedupe.EXIT_OK
    assert dedupe.main(["--root", str(root), "--restore", "S"]) == dedupe.EXIT_OK
    assert day.exists()


def test_the_creation_probe_does_not_need_a_linux_only_constant(tmp_path, monkeypatch):
    """Review cycle 2, P2 — `os.O_TMPFILE` is Linux-only, and an unguarded lookup
    is a CRASH read as a data finding.

    `O_TMPFILE` is not defined by CPython outside Linux (the docs list it as
    Linux-3.11+ only). On darwin the attribute lookup raises `AttributeError`
    BEFORE `os.open` runs, so the `except OSError` arm cannot catch it, it escapes
    `main`'s handler tuple, and the interpreter exits **1** — this tool's
    `EXIT_REDUNDANT`, "a session was written twice". Measured on the head that
    introduced it: with `os.O_TMPFILE` absent, a stamp whose purged day file had
    been removed produced a traceback and exit 1 on BOTH the writable and the
    unwritable root, i.e. the answer was never computed at all.

    Mutation: replace `getattr(os, "O_TMPFILE", 0)` with `os.O_TMPFILE` and this
    test raises `AttributeError` instead of asserting the two verdicts.
    """
    root = tmp_path / "session-events"
    _write_day(root, date(2026, 11, 29), [_record("a", _turns(2))])
    day = _write_day(root, date(2026, 11, 30), [_record("a", _turns(2))])
    _b, _a, target, _ = dedupe.apply(root, today=TODAY, stamp="S")
    assert target is not None and any(target.glob("*.dropped.gz"))
    day.unlink()

    monkeypatch.delattr(os, "O_TMPFILE", raising=False)
    assert not hasattr(os, "O_TMPFILE"), "the simulation did not remove the constant"

    # Writable parent: the platform-agnostic answer is "fine", not a crash.
    assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == dedupe.EXIT_OK
    # Unwritable parent: the same refusal the O_TMPFILE arm gives, never exit 1.
    root.chmod(0o500)
    try:
        assert dedupe.main(["--root", str(root), "--verify", "--stamp", "S"]) == (
            dedupe.EXIT_VERIFY_FAILED)
    finally:
        root.chmod(0o700)
