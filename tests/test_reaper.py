"""Reaper tests — discovery + classification (plan Task 1).

Covers: socket-location + registry dual-signal classification, MIN_UPTIME
boot cooldown (env-overridable), symlink safety, per-file error isolation,
unknown old-settings dirname protection, client-count via CLIENT LIST.
"""
from __future__ import annotations

import contextlib
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

# #3752: discovery must target the PRIVATE per-session temp root, never the
# shared system temp dir. `scan_root()` asserts the isolation is installed and
# refuses to hand back the shared tree, so the delta-sweep fixtures below can
# no longer silently degrade into an O(whole-host) scan that also matches
# another test's (or another session's) redis.socket / redis.pid.
from tests._signal_hygiene import harness_relinquish_sigalrm
from tests._tmpdir_hygiene import SessionRedisResidue, scan_root
from tortoise.embedded_reaper import (
    _parse_min_uptime,
    discover,
)

pytest.importorskip("redislite")


@pytest.fixture(autouse=True)
def _isolate_zero_client_state(tmp_path, monkeypatch):
    """#1642 FIX 3: never read/write the user's real zero-client
    confirmation state during tests (the suite's own sweep otherwise
    records every discovered live server into ~/.tortoise)."""
    from tortoise import embedded_reaper
    monkeypatch.setattr(embedded_reaper, "ZERO_CLIENT_STATE_PATH",
                        str(tmp_path / "reaper-zero-client.json"))


# ── #7923: the zero-client state path must resolve at CALL time ────────────
# The path used to be an import-time constant off `os.path.expanduser("~")`,
# with no env override — so a suite that redirected $HOME after import (the
# private session root) still wrote the state file into the developer's real
# $HOME, and a per-test fixture that only patched the attribute could not move
# the frozen constant. These four pin the resolution contract; the autouse
# `_isolate_zero_client_state` above is deliberately undone (attribute ->
# None) so the resolver, not the seam, is under test.


def _reset_state_path(monkeypatch):
    """Clear both the attribute seam and the env override."""
    from tortoise import embedded_reaper
    monkeypatch.setattr(embedded_reaper, "ZERO_CLIENT_STATE_PATH", None)
    monkeypatch.delenv(embedded_reaper.ZERO_CLIENT_STATE_PATH_ENV,
                       raising=False)
    return embedded_reaper


def test_zero_client_state_path_resolves_ambient_home_at_call_time(
        tmp_path, monkeypatch):
    """#7923: the path follows the ambient $HOME at CALL time, so redirecting
    HOME after import (the per-session test root) moves it with it."""
    reaper = _reset_state_path(monkeypatch)
    home_a = tmp_path / "home_a"
    monkeypatch.setenv("HOME", str(home_a))
    assert reaper._zero_client_state_path() == str(
        home_a / ".tortoise" / "reaper-zero-client.json")
    # Not frozen: a later $HOME redirect relocates the path.
    home_b = tmp_path / "home_b"
    monkeypatch.setenv("HOME", str(home_b))
    assert reaper._zero_client_state_path() == str(
        home_b / ".tortoise" / "reaper-zero-client.json")


def test_zero_client_state_path_env_override_wins_over_home(
        tmp_path, monkeypatch):
    """#7923 indicator 2: TORTOISE_ZERO_CLIENT_STATE_PATH redirects the path,
    mirroring TORTOISE_INDEX_LOCK_DIR."""
    reaper = _reset_state_path(monkeypatch)
    override = tmp_path / "session" / "reaper-zero-client.json"
    monkeypatch.setenv("HOME", str(tmp_path / "real_home"))
    monkeypatch.setenv(reaper.ZERO_CLIENT_STATE_PATH_ENV, str(override))
    assert reaper._zero_client_state_path() == str(override)


def test_zero_client_state_write_honours_env_override(tmp_path, monkeypatch):
    """#7923 indicator 1's mechanism: a redirected state path keeps the write
    out of the real $HOME entirely."""
    reaper = _reset_state_path(monkeypatch)
    real_home = tmp_path / "real_home"
    override = tmp_path / "session" / ".tortoise" / "reaper-zero-client.json"
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv(reaper.ZERO_CLIENT_STATE_PATH_ENV, str(override))

    reaper._zero_client_state_write(
        {"/x/redis.socket": {"pid": 1, "start": 2.0, "first_seen": 3.0}})

    assert override.is_file(), "the override path must receive the write"
    assert json.loads(override.read_text()) == {
        "/x/redis.socket": {"pid": 1, "start": 2.0, "first_seen": 3.0}}
    assert not (real_home / ".tortoise" / "reaper-zero-client.json").exists()
    assert reaper._zero_client_state_read() == {
        "/x/redis.socket": {"pid": 1, "start": 2.0, "first_seen": 3.0}}


def test_zero_client_state_path_attribute_seam_still_wins(
        tmp_path, monkeypatch):
    """Back-compat: the module attribute remains the highest-precedence
    redirect, so the existing fixtures (and any operator patch) keep working."""
    from tortoise import embedded_reaper
    seam = tmp_path / "seam.json"
    monkeypatch.setattr(embedded_reaper, "ZERO_CLIENT_STATE_PATH", str(seam))
    monkeypatch.setenv(embedded_reaper.ZERO_CLIENT_STATE_PATH_ENV,
                       str(tmp_path / "env.json"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert embedded_reaper._zero_client_state_path() == str(seam)


def test_zero_client_state_confirmation_writes_inside_override(
        tmp_path, monkeypatch):
    """#7923 end-to-end through the confirmation path: the state persisted for a
    live 0-client candidate lands under the env override (the per-session test
    tree), never under the developer's real $HOME."""
    from tortoise import embedded_reaper
    monkeypatch.setattr(embedded_reaper, "ZERO_CLIENT_STATE_PATH", None)
    real_home = tmp_path / "real_home"
    override = tmp_path / "session" / ".tortoise" / "reaper-zero-client.json"
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv(embedded_reaper.ZERO_CLIENT_STATE_PATH_ENV,
                       str(override))
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr(embedded_reaper, "_pid_alive", lambda p: True)
    monkeypatch.setattr(embedded_reaper, "_pid_is_redis", lambda p: True)

    rec = _zero_client_candidate("/tmp/fake-orphan-7923.sock", os.getpid())
    embedded_reaper._mark_orphan_confirmation([rec])

    assert override.is_file(), "the confirmation state must be persisted"
    assert not (real_home / ".tortoise").exists(), \
        "no state may be written under the real $HOME"


@pytest.fixture(autouse=True)
def _clean_redislite_residue():
    """Remove redislite servers + socket dirs spawned by THIS test.

    These tests discover redislite servers via socket scans; servers/socket
    dirs left behind by earlier tests in the same run (or prior runs) made
    them order-flaky. Clean only the DELTA the test introduced — never pkill
    pre-existing servers (session-shared fixtures, local dev daemons) or
    delete their socket dirs (#493, code-review #803).

    The population is SESSION-scoped (`SessionRedisResidue`,
    tests/_tmpdir_hygiene.py): the old snapshot was a HOST-WIDE `pgrep` whose
    delta therefore also held every server a concurrent CI job on this shared
    runner started while the test ran, so the teardown SIGTERMed other runs'
    servers (#7522) — and a `pgrep` that TIMED OUT collapsed to an empty
    baseline, which turned the same teardown into the host-wide `pkill` its
    docstring says is lethal.

    ⚠️ The reaping is the code AFTER the `yield` and nothing else: pytest never
    inspects the object a fixture yields, so `yield SessionRedisResidue()`
    performs NO cleanup at all — the whole kill/rmtree block would be dead
    while this docstring kept promising it (the declaration-with-no-reader
    failure this PR exists to close, in test-infra form). Pinned by
    `test_the_autouse_teardown_actually_calls_reap`.
    """
    residue = SessionRedisResidue()
    yield
    residue.reap()


def test_the_autouse_teardown_actually_calls_reap(monkeypatch):
    """The finaliser must CALL `reap()` — the code after the `yield`.

    `SessionRedisResidue` takes its baseline in `__init__` and reaps ONLY in
    `reap()`; pytest never inspects the object a fixture yields
    (https://docs.pytest.org/en/stable/explanation/fixtures.html), so
    `yield SessionRedisResidue()` performs no cleanup whatsoever — the
    kill/rmtree block is dead while the fixture's docstring still promises it.
    That is this PR's own failure mode (#4493: a declaration with no reader
    reads as a measurement that does not exist) in test-infra form: nothing
    reds, and every server a test leaked stays discoverable for the rest of
    the module — the order-flakiness the fixture exists to prevent (#493).

    Driven as a plain generator (`inspect.unwrap` steps past pytest's
    direct-call guard, which returns the undecorated generator function), so
    the assertion is about the finaliser's REAL body, not about its source
    text.
    """
    from tortoise import embedded_reaper

    # No real process probe: the baseline is beside the point here.
    monkeypatch.setattr(embedded_reaper, "_pgrep_redis_servers_or_none",
                        lambda: [])
    monkeypatch.setattr(embedded_reaper, "_batch_cmdlines_or_none",
                        lambda pids: {})
    reaped: list[bool] = []
    monkeypatch.setattr(SessionRedisResidue, "reap",
                        lambda self: reaped.append(True))

    setup_and_teardown = inspect.unwrap(_clean_redislite_residue)
    assert inspect.isgeneratorfunction(setup_and_teardown), (
        "the teardown fixture must be a yield fixture: a `return`-style body "
        "has no finaliser at all"
    )
    events = setup_and_teardown()
    next(events)                      # setup — the before-snapshot
    list(events)                      # drain — runs the finaliser

    assert reaped == [True], (
        "the autouse teardown never called reap(): `yield "
        "SessionRedisResidue()` is a no-op finaliser, so the servers and "
        "socket dirs THIS test spawned are never removed and every later "
        "discovery scan in the module also finds them"
    )


@pytest.fixture(scope="module", autouse=True)
def _sweep_stale_residue():
    """Remove socket dirs whose server is already dead (module start).

    Restores cross-run self-healing without ever touching LIVE servers:
    a dir whose redis.pid does not belong to a running process is residue by
    definition (crashed run, killed server) — remove it so later tests in
    this module see the same clean state a fresh CI runner would.
    """
    tmp = scan_root()  # #3752: private root, never the shared temp dir
    try:
        for entry in os.scandir(tmp):
            if not entry.is_dir():
                continue
            pid_file = os.path.join(entry.path, "redis.pid")
            if not os.path.exists(pid_file):
                continue
            try:
                with open(pid_file) as f:
                    pid = int(f.read().strip())
                os.kill(pid, 0)  # alive?
                continue  # live server (ours or another process) — leave alone
            except ProcessLookupError:
                # Provably dead — residue from a crashed/killed run.
                import shutil
                shutil.rmtree(entry.path, ignore_errors=True)
            except (ValueError, OSError, PermissionError):
                # Unreadable pid, or a live process we may not signal — leave alone.
                continue
    except Exception:
        pass
    yield


def _make_no_path_server():
    """Start a no-path FalkorDB -> tempdir socket; return (db, socket_path).

    Socket taken from db.client.socket_file (no shared-tempdir walk, so
    concurrent test sessions spawning servers in the same tempdir cannot
    confuse the lookup). Returns the REALPATH'd socket (matching
    discover() output — macOS /var -> /private/var symlink).

    #3767: constructed through the GUARDED `tortoise.FalkorDB` (not raw
    redislite) so the fixture is faithful to production — a real embedded
    server carries tortoise's `.tortoise-owners` instrument, which is the
    positive ownership claim reap() now requires before a fast (unconfirmed)
    kill.
    """
    from tortoise import FalkorDB
    db = FalkorDB()  # no path -> fresh tempdir server
    time.sleep(1)
    sock = os.path.realpath(db.client.socket_file)
    if not os.path.exists(sock):
        db.close()
        raise AssertionError("no redis.socket for spawned server")
    return db, sock


def _pid_for_socket(socket_path: str) -> int | None:
    """Find the redis-server PID bound to a socket via ps/lsof.

    NOTE: ps shows the symlink form of the path (/var/...) while sockets
    are often realpath'd (/private/var/...), so prefer reading redis.pid
    from the socket's dir over this helper.
    """
    out = subprocess.run(
        ["ps", "-eo", "pid,args"], capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        if "redis-server" in line and socket_path in line:
            return int(line.split()[0])
    return None


# ── Classification basics ────────────────────────────────────────────

def test_discover_classifies_no_path_orphan(monkeypatch):
    """No-path server (socket under tempdir, no db_filename) -> candidate
    once past the boot cooldown."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    db, sock = _make_no_path_server()
    try:
        found = discover()
        matches = [s for s in found if s["socket_path"] == sock]
        assert matches, "no-path server not discovered"
        assert matches[0]["classification"] == "candidate"
        assert matches[0]["pid"] is not None
    finally:
        db.close()


def test_boot_cooldown_protects_fresh_servers():
    """Freshly spawned server (uptime < 30s) -> protected, not candidate."""
    db, sock = _make_no_path_server()
    try:
        found = discover()
        match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
        assert match["classification"] == "protected"
    finally:
        db.close()


def test_min_uptime_env_override(monkeypatch):
    """TORTOISE_REAPER_MIN_UPTIME=0 disables the cooldown."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    db, sock = _make_no_path_server()
    try:
        found = discover()
        match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
        assert match["classification"] == "candidate"
    finally:
        db.close()


def test_discover_protects_path_based_server_under_tempdir():
    """Path-based server whose socket IS under tempdir must still be
    protected (registry db_filename signal overrides socket location)."""
    from tortoise.projection import FalkorProjection
    path = os.path.join(tempfile.gettempdir(), f"reaper-protected-{os.getpid()}.db")
    proj = FalkorProjection(path)
    try:
        time.sleep(1)
        found = discover()
        # The socket for a path-based server is in the dbdir (here tempdir),
        # but the registry has db_filename -> protected
        matches = [s for s in found if path in s.get("dbdir", "")]
        # Fall back to any candidate match on the settings file
        if not matches:
            matches = [s for s in found if s["classification"] == "protected"
                       and tempfile.gettempdir() in s.get("dbdir", "")]
        assert matches, "path-based server under tempdir not discovered"
        assert all(m["classification"] == "protected" for m in matches)
    finally:
        proj.close()
        for suffix in (".db", ".db.settings"):
            try:  # noqa: SIM105
                os.remove(path + suffix)
            except OSError:
                pass


def test_discover_protects_path_based_server_with_old_settings(tmp_path):
    """Fabricate pre-#90 .settings WITHOUT db_filename; .db file present in
    parent dir -> protected despite socket under tempdir."""
    dbdir = tmp_path / "redislite_oldformat"
    dbdir.mkdir()
    (dbdir / "tortoise.db").write_bytes(b"redis-db-bytes")
    socket_path = dbdir / "redis.socket"
    socket_path.write_text("")  # socket file artifact (probe will fail -> skip)
    (dbdir / "tortoise.db.settings").write_text(json.dumps({
        "pidfile": str(dbdir / "redis.pid"),
        "unixsocket": str(socket_path),
        "dbdir": str(dbdir),
        # NOTE: no db_filename — pre-#90 format
    }))
    with monkeypatch_tempdir(tmp_path):
        found = discover()
        matches = [s for s in found if str(dbdir) in s.get("dbdir", "")]
        assert matches, "old-format server not discovered"
        assert matches[0]["classification"] == "protected"


def test_discover_unknown_old_settings_pattern_scoped_absent_full_scan_protected(
        tmp_path, caplog):
    """Pre-#90 .settings, no db_filename, no .db file, non-matching dirname
    -> protected (boot cooldown: no live pid) — never crash, never killable.

    Issue #1005 semantics: the dir sits inside an ephemeral pytest tmp tree,
    so it is no longer flagged as an 'unrecognized pattern' (the tree itself
    is known-ephemeral); protection now comes from the boot cooldown. The
    unrecognized-pattern warning only applies outside ephemeral trees.

    #4068 re-argument: discovery is now scoped to the ephemeral namespace,
    and `my-custom-name` is OUTSIDE it — so the scoped sweep does not
    enumerate the dir at all, which is strictly STRONGER than classifying
    it `protected`. The classification claim is preserved (and the escape
    hatch's purpose is pinned) by asserting both halves.
    """
    dbdir = tmp_path / "my-custom-name"  # non-matching (out-of-namespace) name
    dbdir.mkdir()
    socket_path = dbdir / "redis.socket"
    socket_path.write_text("")
    (dbdir / "custom.db.settings").write_text(json.dumps({
        "pidfile": str(dbdir / "redis.pid"),
        "unixsocket": str(socket_path),
        "dbdir": str(dbdir),
    }))
    with monkeypatch_tempdir(tmp_path):
        # (a) scoped discovery: out-of-namespace name -> not enumerated
        assert [s for s in discover()
                if str(dbdir) in s.get("dbdir", "")] == []
        # (b) detect-only hatch: discovered AND classified protected
        found = discover(full_scan=True)
        matches = [s for s in found if str(dbdir) in s.get("dbdir", "")]
        assert matches, "unknown-pattern server not discovered under --full-scan"
        assert matches[0]["classification"] == "protected"


def test_full_scan_does_not_add_actions_beyond_scoped(monkeypatch):
    """Adversarial class 4: `--full-scan` restores the pre-#4068 UN-SCOPED
    enumeration, but it cannot add an ACTION. The fixture is aged past the
    boot-cooldown guard and carries a REAL dead socket, so the removal chain
    actually runs — and is refused by CONTAINMENT (the dir's name is outside
    the ephemeral namespace). Removing Guard 1 reddens this test."""
    import shutil
    import time as _t

    import tortoise.embedded_reaper as _R
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        outdir = base / "my-custom-name"
        outdir.mkdir()
        sp = outdir / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()  # real dead socket -> the probe guard would NOT refuse
        (outdir / "redis.pid").write_text("99999999\n")
        (outdir / "x.settings").write_text(json.dumps({
            "pidfile": str(outdir / "redis.pid"), "unixsocket": str(sp),
            "dbdir": str(outdir), "dbfilename": "redis.db"}))
        old = _t.time() - 120
        os.utime(str(outdir), (old, old))  # past the boot-cooldown guard
        # `outdir` realpaths under the tempdir but its NAME is out of the
        # discovery namespace, so containment (not probe/age) must refuse.
        monkeypatch.setattr(_R, "_real_gettempdir", lambda: str(base))
        for full_scan in (False, True):
            acted = _R._run_sweep(dry_run=False, batch_size=None,
                                  full_scan=full_scan, sweep_pid_files=False)
            assert not [r for r in acted
                        if str(outdir) in str(r.get("dbdir", ""))], (
                            full_scan, acted)
        assert outdir.is_dir() and sp.exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_live_candidate_is_found_by_pass1_regardless_of_dir_name(
        tmp_path, monkeypatch):
    """The PASS-1 LEMMA the scoped discovery's kill-losslessness rests on:
    a LIVE server is enumerated by pgrep + cmdline regardless of its socket
    dir's name, so the scoped pass 2 losing an out-of-namespace name costs
    no kill. Pinned so a pass-1 regression reddens here."""
    import tortoise.embedded_reaper as _R
    for name in ("my-custom-name", "another-custom-name"):
        d = tmp_path / name
        d.mkdir()
        (d / "redis.socket").write_text("")
    # pass 1 resolves the dir from the live pid's cmdline (name-independent).
    # ⛔ THE `_or_none` SEAM (#10757 P3): `discover` reads it directly so a
    # FAILED probe is distinguishable from a measured zero. Patching the
    # collapsing `_pgrep_redis_servers` here silently stops reaching pass 1 at
    # all — measured: this test then saw the host's 27 real servers and redded.
    monkeypatch.setattr(_R, "_pgrep_redis_servers_or_none", lambda: [424242])
    monkeypatch.setattr(_R, "_socket_dir_from_cmdline",
                        lambda pid: str(tmp_path / "my-custom-name"))
    monkeypatch.setattr(_R, "_classify_dir",
                        lambda d, s, known_pid=None: {
                            "pid": known_pid, "socket_path": s, "dbdir": d,
                            "classification": "protected", "settings": None})
    with monkeypatch_tempdir(tmp_path):
        recs = list(_R.discover())
    assert [r["dbdir"] for r in recs] == [str(tmp_path / "my-custom-name")], recs


def test_symlinked_decoy_dir_never_reaped(monkeypatch):
    """Adversarial class 1: an ephemeral-named SYMLINK pointing OUTSIDE the
    reaper's tempdir. Discovery cannot enumerate it (symlinked entries are
    skipped), and a crafted record is refused by CONTAINMENT on the realpath
    — the target is not under the tempdir. The fixture is aged past the
    boot-cooldown guard and carries a REAL dead socket, so the refusal is
    provably containment's and not a probe/age abort; the link and its target
    survive. Removing Guard 1 lets the target be renamed/rmtree'd and this
    test reddens."""
    import shutil
    import time as _t

    import tortoise.embedded_reaper as _R
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        target = base / "decoy-target"
        target.mkdir()
        sp = target / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()  # real dead socket file (persists)
        (target / "redis.pid").write_text("99999999\n")  # > pid_max
        (target / "x.settings").write_text(json.dumps({
            "pidfile": str(target / "redis.pid"), "unixsocket": str(sp),
            "dbdir": str(target), "dbfilename": "redis.db"}))
        old = _t.time() - 120
        os.utime(str(target), (old, old))  # past the boot-cooldown guard
        link = base / "tmpDECOYXX"
        link.symlink_to(target, target_is_directory=True)
        # the reaper's tempdir is redirected elsewhere, so the link's realpath
        # (the target) is OUT of tree -> containment must refuse
        monkeypatch.setattr(_R, "_real_gettempdir",
                            lambda: "/nonexistent-4068-other-root")
        assert _R._is_ephemeral_dir(os.path.realpath(str(link)),
                                    _R._real_gettempdir()) is False
        rec = {
            "pid": None, "socket_path": str(link / "redis.socket"),
            "dbdir": str(link), "path_based": True, "dir_missing": False,
            "client_count": None, "uptime": None,
            "classification": "stale_socket", "settings": None,
        }
        acted = _R.reap([rec], dry_run=False)
        assert not [r for r in acted
                    if str(link) in str(r.get("dbdir", ""))], acted
        assert link.is_symlink() and target.is_dir()
        assert (target / "redis.socket").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_namespace_match_with_escaping_realpath_refused(monkeypatch):
    """Adversarial class 2: a record whose `dbdir` realpaths OUTSIDE the
    reaper's tempdir is refused by the destruction CONTAINMENT guard. The
    fixture is aged past the boot-cooldown guard and carries a REAL dead
    socket, so neither the probe nor the age guard can be the reason —
    removing Guard 1 reddens this test."""
    import shutil
    import time as _t

    import tortoise.embedded_reaper as _R
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        sp = base / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()  # real dead socket -> the probe guard would NOT refuse
        old = _t.time() - 120
        os.utime(str(base), (old, old))  # past the boot-cooldown guard
        # redirect the reaper's notion of the tempdir so `base` is out of tree
        monkeypatch.setattr(_R, "_real_gettempdir",
                            lambda: "/nonexistent-4068-other-root")
        assert _R._is_ephemeral_dir(os.path.realpath(str(base)),
                                    _R._real_gettempdir()) is False
        rec = {"dbdir": str(base), "socket_path": str(sp)}
        assert _R._remove_stale_socket_dir(rec, dry_run=False) is None
        assert base.is_dir() and sp.exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ── Error isolation ─────────────────────────────────────────────────

def test_discover_skips_permission_denied_dir_continues_sweep(tmp_path, monkeypatch, caplog):
    """chmod-000 subdir -> skip + continue; other candidates still found."""
    denied = tmp_path / "redislite_denied"
    denied.mkdir()
    (denied / "redis.socket").write_text("")
    os.chmod(denied, 0o000)
    try:
        db, sock = _make_no_path_server()  # noqa: RUF059
        try:
            monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
            with monkeypatch_tempdir(tmp_path):
                # tempdir now only contains the denied dir; no-path server
                # lives in the REAL tempdir, so point discovery at a dir
                # containing both via a custom scan root is not supported —
                # instead assert the denied dir is skipped without crash.
                found = discover()
                assert isinstance(found, list)
        finally:
            db.close()
    finally:
        os.chmod(denied, 0o755)  # restore so tmp_path teardown works


def test_discover_skips_corrupt_settings_continues_sweep(tmp_path, caplog):
    """One corrupt/unreadable .settings must not crash the sweep."""
    bad = tmp_path / "redislite_corrupt"
    bad.mkdir()
    (bad / "redis.socket").write_text("")
    (bad / "bad.db.settings").write_bytes(b"\x00\x01binary-garbage")
    db, sock = _make_no_path_server()  # noqa: RUF059
    try:
        with monkeypatch_tempdir(tmp_path):
            found = discover()
            assert isinstance(found, list)
    finally:
        db.close()
    assert "corrupt" in caplog.text.lower() or "skip" in caplog.text.lower() or \
        "warning" in caplog.text.lower()


# ── Symlink safety ──────────────────────────────────────────────────

def test_discover_handles_symlinked_tempdir(tmp_path, monkeypatch):
    """Symlink pointing at a tempdir with an orphan -> still found + correctly
    classified (realpath on both sides)."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    db, sock = _make_no_path_server()  # noqa: RUF059
    try:
        monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
        # create a fake orphan under the symlinked dir
        fake = real / "redislite_symlink_test"
        fake.mkdir()
        fake_socket = fake / "redis.socket"
        fake_socket.write_text("")
        (fake / "fake.db.settings").write_text(json.dumps({
            "pidfile": str(fake / "redis.pid"),
            "unixsocket": str(fake_socket),
            "dbdir": str(link / "redislite_symlink_test"),
        }))
        found = discover()
        # Should not crash; both realpath forms handled
        assert isinstance(found, list)
    finally:
        db.close()


# ── #4068: scoped, in-process discovery ─────────────────────────────

def test_scoped_discovery_predicate_equivalence_at_depth_1(tmp_path):
    """For depth-1 dirs the DISCOVERY predicate `_ephemeral_name` and the
    destruction predicate `_is_ephemeral_dir` are the SAME set. The scoped
    walk's removal-losslessness rests on this — it must redden if either
    side changes, so it asserts on the function actually used by
    `_scan_socket_dirs`, not on an inlined copy of its body."""
    from tortoise.embedded_reaper import (
        _ephemeral_name,
        _is_ephemeral_dir,
    )
    tmp_real = os.path.realpath(str(tmp_path))
    for name in ["tmp", "tmpx", "redislite_x", "tortoise_a", "tt_", "lme-x",
                 "my-custom-name", "d", "ask_sdk_x"]:
        d = tmp_path / name
        d.mkdir()
        assert _ephemeral_name(name) == _is_ephemeral_dir(
            os.path.realpath(str(d)), tmp_real), name


def test_discovery_tests_the_name_before_is_symlink(
        tmp_path, monkeypatch):
    """The perf win IS the ordering: a foreign entry costs a dirent read and
    is never even symlink-tested. `DirEntry.is_symlink()` is C-level and
    invisible to an `os.stat` counter, so the ORDER is pinned directly: the
    predicate is called for every entry, `is_symlink` only for matches."""
    calls = {"predicate": 0, "is_symlink": 0}
    real_scandir = os.scandir
    real_is_symlink = os.DirEntry.is_symlink

    class _CountingEntry:
        def __init__(self, e):
            self._e = e
            self.name = e.name
            self.path = e.path

        def is_symlink(self):
            calls["is_symlink"] += 1
            return real_is_symlink(self._e)

    class _CountingScan:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __iter__(self):
            for e in self._it:
                yield _CountingEntry(e)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()
            return False

    for i in range(500):
        (tmp_path / f"foreign_{i}").mkdir()
    (tmp_path / "tmpAAAAAAAA").mkdir()
    (tmp_path / "tmpAAAAAAAA" / "redis.socket").write_text("")
    from tortoise.embedded_reaper import _ephemeral_name as _real_pred
    from tortoise.embedded_reaper import _iter_candidate_dirs

    monkeypatch.setattr(os, "scandir", _CountingScan)

    def _counting_pred(name):
        calls["predicate"] += 1
        return _real_pred(name)

    res = _iter_candidate_dirs(str(tmp_path), predicate=_counting_pred)
    assert res.dirs == [str(tmp_path / "tmpAAAAAAAA")]
    assert calls["predicate"] == 501, calls
    assert calls["is_symlink"] == 1, calls


def test_find_socket_dirs_scoped_skips_custom_full_scan_finds(tmp_path):
    from tortoise.embedded_reaper import _scan_socket_dirs
    for name in ("my-custom-name", "redislite_ok"):
        d = tmp_path / name
        d.mkdir()
        (d / "redis.socket").write_text("")
    assert _scan_socket_dirs(str(tmp_path)).dirs == [
        str(tmp_path / "redislite_ok")]
    assert set(_scan_socket_dirs(str(tmp_path), full_scan=True).dirs) == {
        str(tmp_path / "my-custom-name"), str(tmp_path / "redislite_ok")}


def test_find_socket_dirs_finds_either_marker_name(tmp_path):
    from tortoise.embedded_reaper import _scan_socket_dirs
    (tmp_path / "tmpAAAAAAA1").mkdir()
    (tmp_path / "tmpAAAAAAA2").mkdir()
    (tmp_path / "tmpAAAAAAA1" / "redis.socket").write_text("")
    (tmp_path / "tmpAAAAAAA2" / "redis.pid").write_text("")
    assert len(_scan_socket_dirs(str(tmp_path)).dirs) == 2


def test_find_socket_dirs_symlinked_marker_file_still_discovered(tmp_path):
    """A symlink NAMED redis.socket inside a real ephemeral dir is found —
    `find -name` matches it too."""
    from tortoise.embedded_reaper import _scan_socket_dirs
    d = tmp_path / "tmpZZZZZZZZ"
    d.mkdir()
    (tmp_path / "elsewhere.socket").write_text("")
    os.symlink(tmp_path / "elsewhere.socket", d / "redis.socket")
    assert _scan_socket_dirs(str(tmp_path)).dirs == [str(d)]


def test_symlinked_dir_not_enumerated(tmp_path, tmp_path_factory):
    """Parity with `find` without -L: a symlinked depth-1 dir is not descended."""
    from tortoise.embedded_reaper import _scan_socket_dirs
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path_factory.mktemp("outside")  # OUTSIDE the scanned root
    (target / "redis.socket").write_text("")
    (root / "tmpLINKLINK").symlink_to(target, target_is_directory=True)
    (root / "tmpREALONE1").mkdir()
    (root / "tmpREALONE1" / "redis.socket").write_text("")
    res = _scan_socket_dirs(str(root), full_scan=True)
    assert res.dirs == [str(root / "tmpREALONE1")] and res.complete


def test_find_socket_dirs_budget_expiry_partial_and_warns(tmp_path, caplog):
    import time as _t

    from tortoise.embedded_reaper import _scan_socket_dirs
    for i in range(50):
        d = tmp_path / f"tmp{i:08d}"
        d.mkdir()
        (d / "redis.socket").write_text("")
    with caplog.at_level("WARNING"):
        res = _scan_socket_dirs(str(tmp_path), deadline=_t.monotonic() - 1.0)
    assert res.complete is False and res.dirs == []
    assert "budget" in caplog.text.lower()


def test_iter_candidate_dirs_oserror_mid_iteration_is_partial(
        tmp_path, monkeypatch, caplog):
    """A mid-iteration OSError keeps the entries already yielded."""
    from tortoise.embedded_reaper import _iter_candidate_dirs
    (tmp_path / "tmphit").mkdir()
    (tmp_path / "tmpboom").mkdir()
    real = os.scandir

    class _It:
        def __init__(self):
            self._it = real(str(tmp_path))
            self._n = 0

        def __iter__(self):
            return self

        def __next__(self):
            self._n += 1
            if self._n > 1:
                raise OSError("nope")
            return next(self._it)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(os, "scandir", lambda p: _It())
    with caplog.at_level("WARNING"):
        res = _iter_candidate_dirs(str(tmp_path), predicate=lambda n: True)
    assert res.complete is False and len(res.dirs) == 1
    assert "failed" in caplog.text.lower()


def test_iter_candidate_dirs_empty_root_is_complete(tmp_path):
    from tortoise.embedded_reaper import _iter_candidate_dirs
    res = _iter_candidate_dirs(str(tmp_path), predicate=lambda n: True)
    assert res.dirs == [] and res.complete is True


def test_discover_full_scan_keyword_reaches_walk(tmp_path):
    from tortoise.embedded_reaper import discover
    d = tmp_path / "my-custom-name"
    d.mkdir()
    (d / "redis.socket").write_text("")
    with monkeypatch_tempdir(tmp_path):
        assert [r for r in discover()
                if r["dbdir"].endswith("my-custom-name")] == []
        found = [r for r in discover(full_scan=True)
                 if r["dbdir"].endswith("my-custom-name")]
    assert found and found[0]["classification"] == "protected"


def test_scan_set_equality_against_independent_predicate(tmp_path):
    """Acceptance #3: the scoped set equals the set computed independently
    from the invariant (ephemeral name AND a marker present)."""
    from tortoise.embedded_reaper import _ephemeral_name, _scan_socket_dirs
    expected = set()
    for name, marker in [("tmpAAAAAAA1", "redis.socket"),
                         ("redislite_ok", "redis.pid"),
                         ("tortoise_x", "redis.socket"),
                         ("my-custom-name", "redis.socket"),
                         ("d", "redis.socket"),
                         ("ask_sdk_x", "redis.pid")]:
        d = tmp_path / name
        d.mkdir()
        (d / marker).write_text("")
        if _ephemeral_name(name):
            expected.add(str(d))
    assert set(_scan_socket_dirs(str(tmp_path)).dirs) == expected


# ── CLIENT LIST / SKIPME ────────────────────────────────────────────

def test_reaper_excludes_own_connection_from_client_count(monkeypatch):
    """SKIPME — the reaper's own health-check connection must not inflate
    client_count for discovered servers."""
    from tortoise.embedded_reaper import _client_list
    db, sock = _make_no_path_server()
    try:
        clients = _client_list(sock)
        # redislite's own internal connection may show; assert parseable
        assert isinstance(clients, list)
        assert all(isinstance(c, dict) for c in clients)
    finally:
        db.close()


def _force_raw_resp_fallback(monkeypatch):
    """Hide redis-cli so _client_list exercises the raw-RESP path (the
    fallback that must be non-destructive, issue #849)."""
    import subprocess as sp
    real_run = sp.run

    def _no_redis_cli(*args, **kwargs):
        if args and args[0] and str(args[0][0]).endswith("redis-cli"):
            raise FileNotFoundError("redis-cli absent (test)")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(
        "tortoise.embedded_reaper.subprocess.run", _no_redis_cli)


def test_client_list_raw_resp_fallback_probe_is_non_destructive(monkeypatch):
    """Regression #849: with redis-cli absent, _client_list falls back to raw
    RESP over a plain socket and must NOT kill the server it probes."""
    import redis as _redis  # noqa: I001
    from tortoise.embedded_reaper import _client_list
    _force_raw_resp_fallback(monkeypatch)
    db, sock = _make_no_path_server()
    try:
        # ps args show the symlink form (/var/...) while sock is realpath'd
        # (/private/var/...), so read the server PID from redis.pid instead.
        pid = int(Path(os.path.dirname(sock), "redis.pid").read_text().strip())
        assert _pid_alive_for(pid), "probed server not alive before probe"
        clients = _client_list(sock)
        assert isinstance(clients, list)
        assert all(isinstance(c, dict) for c in clients)
        # The probed server must survive the probe and keep serving.
        time.sleep(1)
        assert _pid_alive_for(pid), "probe killed the probed server (#849)"
        r = _redis.Redis(unix_socket_path=sock, socket_connect_timeout=2)
        try:
            assert r.ping(), "probed server no longer serves queries"
        finally:
            r.close()
    finally:
        db.close()


def test_client_list_raw_resp_fallback_never_uses_redislite_client(monkeypatch):
    """Regression #849: the raw-RESP fallback must NOT construct a redislite
    client — its close() shuts down the probed server whenever it believes it
    is the last client (_connection_count() <= 1), killing the orphan.
    Deterministic on all platforms/versions (the kill itself is timing- and
    version-dependent)."""
    import redislite.falkordb_client as _fc  # noqa: I001
    from tortoise.embedded_reaper import _client_list
    db, sock = _make_no_path_server()
    _force_raw_resp_fallback(monkeypatch)
    calls = []

    class _SpyFalkorDB:
        def __init__(self, *a, **k):
            calls.append(k)

    monkeypatch.setattr(_fc, "FalkorDB", _SpyFalkorDB)
    try:
        clients = _client_list(sock)
        assert isinstance(clients, list)
        assert all(isinstance(c, dict) for c in clients)
        assert calls == [], "raw-RESP fallback constructed a redislite client"
    finally:
        db.close()


def test_client_list_fails_closed_on_dead_socket():
    """Probe against a dead socket -> None (fail closed), NOT [] — an empty
    list would look like "zero clients" and license a kill."""
    from tortoise.embedded_reaper import _client_list
    assert _client_list("/nonexistent/reaper-probe.sock") is None


def test_client_list_fails_closed_on_garbage_reply(monkeypatch, tmp_path):
    """Malformed/non-bulk RESP reply -> None (fail closed), never a bogus
    zero-client verdict."""
    from tortoise.embedded_reaper import _client_list
    _force_raw_resp_fallback(monkeypatch)
    # Short path: macOS AF_UNIX sun_path is limited to ~104 bytes and
    # pytest tmp_path is too long.
    tmpdir = tempfile.mkdtemp(prefix="reaper_probe_")
    sock_path = os.path.join(tmpdir, "garbage.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)

    def _serve():
        conn, _ = srv.accept()
        try:
            conn.recv(4096)
            conn.sendall(b"-ERR nonsense\r\n")  # error reply, not bulk string
        finally:
            conn.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        assert _client_list(sock_path) is None
    finally:
        t.join(timeout=5)
        srv.close()
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── #3629: a recorded socket path over the AF_UNIX `sun_path` cap ────
#
# macOS/BSD cap `sun_path` at 104 bytes INCLUDING the NUL terminator, so the
# kernel refuses a LONGER path at BIND — but a path the reaper RECORDS can
# still exceed it. `_classify_dir` stores `os.path.realpath(socket_path)`, and
# the `/var` -> `/private/var` expansion adds 8 bytes to a server that bound
# successfully under `/var` (measured on this box with a `tortoise_test_*`
# dir: bind 98 bytes OK, recorded realpath 106). The reaper's own
# `STALE_QUARANTINE_SUFFIX` move-in-place produces the same shape.
#
# The workaround (probe through a SHORT tempdir symlink to the same inode)
# existed in `_probe_socket_any` only. The CLIENT LIST probe connected on the
# raw recorded path, so connect() failed ENAMETOOLONG for a LIVE, IDLE
# server: `_active_client_count` returned None ("client state unknown"), and
# `reap()` skipped it — "CLIENT LIST probe failed, skipping (fail closed)".
# An orphan over the cap could therefore NEVER be reaped, however dead its
# owner records were. The #4238 selection-binding gate (`_socket_served_by`)
# and `phase1_probe` connected on the same path and failed closed with it.
#
# These tests build the shape PORTABLY: bind at a SHORT name, then RENAME the
# directory to a long one (a rename has no `sun_path` limit, so this works on
# Linux too — the cap only applies to the socket APIs).

_LONG_PATH_PAD = 90


@contextlib.contextmanager
def _server_over_the_sun_path_cap():
    """Yield `(socket_path, socket_dir)` for a live CLIENT LIST responder
    whose recorded path is LONGER than the AF_UNIX `sun_path` cap.

    Asserts the setup rather than trusting it: a path within the cap would
    make every test below pass vacuously.
    """
    tmpdir = tempfile.mkdtemp(prefix="tortoise_test_",
                              dir=tempfile.gettempdir())
    short_sock = os.path.join(tmpdir, "redis.socket")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(short_sock)
    srv.listen(8)
    stop = threading.Event()

    def _serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            try:
                conn.recv(4096)
                conn.sendall(b"$0\r\n\r\n")  # empty bulk = zero clients
            except OSError:
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    long_dir = tmpdir + "." + "q" * _LONG_PATH_PAD
    try:
        os.rename(tmpdir, long_dir)
        sock_path = os.path.join(long_dir, "redis.socket")
        assert len(sock_path.encode()) > 104, (
            "test setup: the path must exceed the AF_UNIX sun_path cap, or "
            f"these tests prove nothing (got {len(sock_path.encode())} bytes)")
        yield sock_path, long_dir
    finally:
        stop.set()
        srv.close()
        shutil.rmtree(long_dir, ignore_errors=True)


def test_connectable_path_short_path_is_yielded_unchanged(monkeypatch):
    """#3629: a path within the cap needs NO symlink — the common case must
    not pay a syscall, and must not depend on a writable tempdir."""
    from tortoise.embedded_reaper import _connectable_path

    def _boom(*_a, **_k):  # pragma: no cover - only fires on a regression
        raise AssertionError("a short path must not be shortened")

    monkeypatch.setattr(os, "symlink", _boom)
    with _connectable_path("/tmp/short-3629.sock") as probe_path:
        assert probe_path == os.path.abspath("/tmp/short-3629.sock")


def test_client_list_probes_a_path_over_the_sun_path_cap():
    """#3629: a live server whose recorded path exceeds the cap is reachable
    through the short symlink — `_client_list` reports its VERIFIED zero
    clients (`[]`), not `None` ("unknown", fail closed)."""
    from tortoise.embedded_reaper import _active_client_count, _client_list
    with _server_over_the_sun_path_cap() as (sock_path, _dir):
        assert _client_list(sock_path) == [], (
            "a live over-cap server must probe, not read as unknown (#3629)")
        assert _active_client_count(sock_path) == 0


def test_socket_served_by_reads_the_peer_through_the_short_symlink():
    """#3629: the #4238 selection-binding gate is the LAST refusal before a
    kill — it must verify through the short symlink too, not read
    ENAMETOOLONG as 'not served by this pid'."""
    from tortoise.embedded_reaper import _socket_served_by
    with _server_over_the_sun_path_cap() as (sock_path, _dir):
        assert _socket_served_by(sock_path, os.getpid()) is True
        assert _socket_served_by(sock_path, os.getpid() + 1) is False


def test_client_list_fails_closed_when_a_long_path_cannot_be_shortened(
        monkeypatch):
    """#3629 fail-closed preservation: when the short symlink cannot be made,
    the probe stays `None`/`undetermined` — never a bogus zero-client verdict
    that would license a kill."""
    from tortoise.embedded_reaper import (
        _client_list,
        _connectable_path,
        _probe_socket_any,
        _socket_served_by,
    )

    def _no_symlink(*_a, **_k):
        raise OSError("symlink unavailable")

    monkeypatch.setattr(os, "symlink", _no_symlink)
    with _server_over_the_sun_path_cap() as (sock_path, _dir):
        with _connectable_path(sock_path) as probe_path:
            assert probe_path is None
        assert _client_list(sock_path) is None
        assert _probe_socket_any(sock_path) == "undetermined"
        assert _socket_served_by(sock_path, os.getpid()) is False


def test_phase1_probe_reads_a_live_path_over_the_cap(monkeypatch):
    """#3629: `phase1_probe` must keep a live over-cap server as a
    `candidate` — an 'undetermined' verdict would strand it (a live server
    must never stay stale_socket/undetermined, #1383)."""
    from tortoise.embedded_reaper import phase1_probe
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: False)
    # `_derive_real_pid` resolves the server from the LIVE process's argv/
    # lsof — a property of the real redis-server population, not of the
    # connect path under test here, so it is stubbed.
    monkeypatch.setattr("tortoise.embedded_reaper._derive_real_pid",
                        lambda _sp, _pid: os.getpid())
    with _server_over_the_sun_path_cap() as (sock_path, _dir):
        rec = phase1_probe({"classification": "stale_socket", "pid": None,
                            "socket_path": sock_path})
    assert rec["classification"] == "candidate"


def test_reap_reaps_an_orphan_whose_socket_path_exceeds_the_cap(monkeypatch):
    """#3629 END-TO-END REGRESSION: an orphan-CONFIRMED live candidate whose
    recorded socket path is over the AF_UNIX cap must be KILLED.

    Pre-fix it was skipped by the CLIENT LIST gate ('probe failed, skipping
    (fail closed)'), so this class accumulated forever on the --only-safe
    cron even though every owner record proved the server abandoned.
    """
    from tortoise import embedded_reaper as R
    killed = []
    monkeypatch.setattr(R, "_kill", lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr(R, "_is_detached", lambda p: True)
    with _server_over_the_sun_path_cap() as (sock_path, sock_dir):
        rec = {
            "classification": "candidate", "dir_missing": False,
            "socket_path": sock_path, "dbdir": sock_dir,
            "pid": os.getpid(), "path_based": False, "client_count": 0,
            # `_live` (a pass-1 record) also exercises the #4238
            # selection-binding gate, which connects on the same path.
            "_live": True, "settings": {}, "_orphan_confirmed": True,
        }
        acted = R.reap([rec], dry_run=False, only_safe=True)
    assert killed == [os.getpid()], (
        "an orphan-confirmed server over the sun_path cap was not reaped "
        "(#3629)")
    assert acted


def test_orphan_confirmation_needs_no_probe_when_all_owners_are_dead(
        monkeypatch, tmp_path):
    """#3629, pinned: `_mark_orphan_confirmation` must confirm a live
    EPHEMERAL server whose `client_count is None` (the probe failed — here,
    for the over-cap path) when every owner record is provably dead. The
    #3599 per-server signal is checked BEFORE the CLIENT LIST fail-closed
    branch, so the issue's second bullet is already satisfied; this test is
    the guard that keeps it that way."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)
    rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
    rec["path_based"] = False
    rec["client_count"] = None  # the probe could not answer
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "an all-owners-dead server must be confirmed even when the CLIENT "
        "LIST probe could not answer (#3629/#3599)")


# ── _parse_min_uptime ───────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("0", 0),
    ("30", 30),
    ("30.5", 30),      # float -> truncate
    ("-1", 0),         # negative -> 0
    ("abc", 30),       # non-numeric -> default
    ("", 30),          # empty -> default
    ("999999", 999999),# huge -> accepted
])
def test_parse_min_uptime_values(raw, expected, monkeypatch, caplog):
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", raw)
    assert _parse_min_uptime() == expected


def test_parse_min_uptime_missing(monkeypatch):
    monkeypatch.delenv("TORTOISE_REAPER_MIN_UPTIME", raising=False)
    assert _parse_min_uptime() == 30


# ── helper: point gettempdir at tmp_path ────────────────────────────

class monkeypatch_tempdir:
    """Context manager temporarily redirecting tempfile.gettempdir()."""

    def __init__(self, tmp_path):
        self.tmp_path = str(tmp_path)
        self._orig = None

    def __enter__(self):
        import tempfile as tf
        self._orig = tf.gettempdir
        tf.gettempdir = lambda: self.tmp_path
        return self

    def __exit__(self, *exc):
        import tempfile as tf
        tf.gettempdir = self._orig
        return False


# ── Task 2: reap() kill logic ───────────────────────────────────────

def _spawn_orphan(monkeypatch=None):
    """Spawn a no-path server in a subprocess, SIGKILL the parent WITHOUT
    close() -> leaves a genuine orphan (socket + pid + tempdir persist).
    Returns the orphan's socket_path (realpath'd).

    The child prints its own socket path (db.client.socket_file) so no
    shared-tempdir walk is needed — concurrent test sessions spawning
    redislite servers in the same tempdir cannot confuse the lookup.
    """
    import subprocess as sp
    import sys as _sys
    code = (
        "import os,subprocess,sys,time; os.environ.pop('TORTOISE_DB_URI',None);\n"
        "from tortoise import FalkorDB; db=FalkorDB();\n"
        "print('READY ' + db.client.socket_file, flush=True); time.sleep(30)"
    )
    proc = sp.Popen([_sys.executable, "-c", code],
                    stdout=sp.PIPE, text=True)
    import select
    if not select.select([proc.stdout], [], [], 30)[0]:
        proc.kill()
        proc.wait()
        raise AssertionError("orphan spawn timed out")
    line = proc.stdout.readline().strip()  # wait READY <socket>
    if not line.startswith("READY "):
        proc.kill()
        proc.wait()
        raise AssertionError("orphan spawn failed: %r" % line)  # noqa: UP031
    sock = line.split(None, 1)[1]
    time.sleep(1)
    proc.kill()
    proc.wait()
    time.sleep(1)
    if not os.path.exists(sock):
        raise AssertionError("orphan socket vanished: %s" % sock)  # noqa: UP031
    return os.path.realpath(sock)


def test_reap_kills_idle_orphan(monkeypatch):
    """Genuine orphan (SIGKILL'd parent) -> reap() kills it."""
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    found = discover()
    match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
    assert match["classification"] == "candidate"
    pid = match["pid"]
    reap([match], dry_run=False)
    time.sleep(1)
    assert not _pid_alive_for(pid), "orphan not killed"


def test_reap_skips_orphan_with_active_client(monkeypatch):
    """Orphan with a LIVE client (redis-py connected) -> reap() must NOT kill."""
    import redis as _redis  # noqa: I001
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    client = _redis.Redis(unix_socket_path=sock, socket_connect_timeout=2)
    client.ping()
    time.sleep(3)  # age the connection so CLIENT LIST sees it as a real client (age >= 2s)
    try:
        found = discover()
        match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
        pid = match["pid"]
        reap([match], dry_run=False)
        time.sleep(1)
        assert _pid_alive_for(pid), "server killed despite active client"
    finally:
        client.close()
        # cleanup: kill the orphan we created
        found = discover()
        match = [s for s in found if s["socket_path"] == sock]
        if match:
            reap(match, dry_run=False)


def test_reap_skips_path_based_server(monkeypatch):
    """Path-based server (protected) -> reap() never kills it."""
    from tortoise.projection import FalkorProjection  # noqa: I001
    from tortoise.embedded_reaper import discover, reap
    path = os.path.join(tempfile.gettempdir(), f"reaper-protected-{os.getpid()}.db")
    proj = FalkorProjection(path)
    try:
        time.sleep(1)
        found = discover()
        matches = [s for s in found if s["classification"] == "protected"
                   and path in (s.get("settings") or {}).get("dbdir", "")]
        if not matches:
            matches = [s for s in found if s["classification"] == "protected"]
        assert matches, "protected server not discovered"
        reap(matches, dry_run=False)
        time.sleep(1)
        # protected server must still be running (never killed)
        alive = [s for s in matches if s["pid"] and _pid_alive_for(s["pid"])]
        assert alive, "path-based server was killed!"
    finally:
        proj.close()
        for suffix in (".db", ".db.settings"):
            try:  # noqa: SIM105
                os.remove(path + suffix)
            except OSError:
                pass


def test_reap_removes_tempdir_after_kill(monkeypatch):
    """After reap() kills a candidate, its tempdir is removed."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    from tortoise.embedded_reaper import discover, reap
    found = discover()
    match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
    dbdir = match["dbdir"]
    reap([match], dry_run=False)
    time.sleep(1)
    assert not os.path.exists(dbdir), "tempdir not cleaned after kill"


def test_reap_kill_removes_socket_dir_and_ephemeral_data_dir(monkeypatch):
    """#1642 FIX 2: the kill path removes BOTH the socket dir (record
    dbdir) AND a separate ephemeral registry data dir — a kill previously
    left the data dir (e.g. a tortoise_test_x_* path) as a permanent
    tempdir entry (observed: 32k entries). Exercises the actual reap()
    kill-path cleanup loop."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        sock_dir = base / "redislite_x"
        sock_dir.mkdir()
        sp = sock_dir / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()
        (sock_dir / "redis.pid").write_text("99999999\n")
        data_dir = base / "tortoise_test_y"
        data_dir.mkdir()
        (data_dir / "x.db.settings").write_text("{}")
        rec = {
            "classification": "candidate", "dir_missing": False,
            "socket_path": str(sp), "pid": os.getpid(),
            "dbdir": str(sock_dir), "path_based": False,
            "settings": {"dir": str(data_dir), "dbfilename": "redis.db"},
        }
        acted = reap([rec], dry_run=False, only_safe=False)  # noqa: F841
        assert killed == [os.getpid()]
        assert not sock_dir.exists(), "socket dir not cleaned after kill"
        assert not data_dir.exists(), \
            "ephemeral data dir not cleaned after kill (#1642 FIX 2)"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_reap_kill_preserves_non_ephemeral_data_dir(monkeypatch):
    """#1642 FIX 2: a user-path (non-ephemeral) registry data dir is NEVER
    rmtree'd by the kill path — the containment check is the safety
    boundary (path-based data outlives the test tree)."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        sock_dir = base / "redislite_x"
        sock_dir.mkdir()
        sp = sock_dir / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()
        user_dir = Path(tempfile.gettempdir()) / \
            f"reaper-user-data-test-{os.getpid()}"  # non-ephemeral name
        user_dir.mkdir()
        (user_dir / "keep.db.settings").write_text("{}")
        try:
            rec = {
                "classification": "candidate", "dir_missing": False,
                "socket_path": str(sp), "pid": os.getpid(),
                "dbdir": str(sock_dir), "path_based": False,
                "settings": {"dir": str(user_dir), "dbfilename": "user.db"},
            }
            acted = reap([rec], dry_run=False, only_safe=False)  # noqa: F841
            assert killed == [os.getpid()]
            assert not sock_dir.exists(), "socket dir should be cleaned"
            assert user_dir.exists(), \
                "non-ephemeral user data dir must be preserved"
        finally:
            shutil.rmtree(user_dir, ignore_errors=True)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_discover_walk_runs_on_large_tempdir(monkeypatch):
    """#1642 FIX 2 (#1449): the stale-socket walk runs even when the
    tempdir's entry count exceeds max_tempdir_entries — pollution can no
    longer disable cleanup (previously the walk was skipped wholesale above
    5000 entries, the chicken-and-egg hole). The walk no longer consults
    st_nlink at all: the find-based scan finds this stale dir regardless."""
    from tortoise.embedded_reaper import discover
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        found = discover(max_tempdir_entries=5000)
        matches = [s for s in found if str(dbdir) in s.get("dbdir", "")]
        assert matches, "stale-socket walk skipped on large tempdir (#1449)"
        assert matches[0]["classification"] == "stale_socket"


def test_reap_dry_run_does_not_kill(monkeypatch):
    """dry_run=True (default) logs planned kills, kills nothing."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    from tortoise.embedded_reaper import discover, reap
    found = discover()
    match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
    pid = match["pid"]
    reap([match], dry_run=True)
    time.sleep(1)
    assert _pid_alive_for(pid), "dry-run killed the orphan"


def test_reap_fails_closed_when_client_probe_unknown(monkeypatch):
    """Regression #849: if CLIENT LIST state is unknown (probe failure),
    reap() must skip the server — never kill on unknown client state."""
    from tortoise.embedded_reaper import _active_client_count, reap  # noqa: F401
    db, sock = _make_no_path_server()
    try:
        # Build the candidate record directly (discover() is racy under
        # concurrent test sessions sharing the tempdir).
        dbdir = os.path.dirname(sock)
        pid = int(Path(dbdir, "redis.pid").read_text().strip())
        record = {
            "pid": pid,
            "socket_path": sock,
            "dbdir": dbdir,
            "client_count": 0,
            "uptime": 999,
            "classification": "candidate",
            "settings": None,
        }
        monkeypatch.setattr(
            "tortoise.embedded_reaper._active_client_count", lambda _s: None)
        acted = reap([record], dry_run=False)
        assert acted == []
        time.sleep(1)
        assert _pid_alive_for(pid), "server killed on unknown client state"
    finally:
        db.close()


def test_reap_skips_hung_server_not_dead():
    """A record classified 'undetermined' -> NEVER acted upon."""
    from tortoise.embedded_reaper import reap
    record = {
        "pid": None,
        "socket_path": "/nonexistent/hung.sock",
        "dbdir": "/nonexistent",
        "client_count": 0,
        "uptime": 999,
        "classification": "undetermined",
        "settings": None,
    }
    acted = reap([record], dry_run=False)
    assert acted == []


def test_phase1_removes_stale_socket_on_econnrefused(tmp_path, monkeypatch, caplog):
    """Phase 1: dead registry PID + dead socket -> stale_socket."""
    from tortoise.embedded_reaper import phase1_probe
    dbdir = tmp_path / "redislite_stale"
    dbdir.mkdir()
    fake_socket = dbdir / "redis.socket"
    fake_socket.write_text("")
    record = {
        "pid": 999999,
        "socket_path": os.path.realpath(str(fake_socket)),
        "dbdir": os.path.realpath(str(dbdir)),
        "classification": "candidate",
    }
    updated = phase1_probe(record)
    assert updated["classification"] in ("stale_socket", "undetermined")


def test_phase1_reclassifies_live_respawned_server(monkeypatch):
    """Phase 1: stale registry PID + live socket -> real PID derived, not removed."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    from tortoise.embedded_reaper import discover, phase1_probe
    found = discover()
    match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
    live_pid = match["pid"]
    match["pid"] = 999999  # simulate stale registry pid
    updated = phase1_probe(match)
    assert updated["classification"] != "stale_socket"
    if updated["pid"] != 999999:
        assert updated["pid"] == live_pid


def _pid_alive_for(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False


# ── Task 3: CLI, singleton lock, timeout ────────────────────────────

def _run_cli(*args, timeout=600):
    """Run the reaper CLI as a subprocess; return (rc, stdout, stderr).

    Default timeout matches the reaping budget the slow --no-dry-run tests
    pass via ``--timeout`` (600s): reap() serially probes + kills every
    orphan the carve-out process has accumulated by the time the reaper
    suite runs last, which comfortably exceeds the CLI's own 120s default
    on a loaded runner (#1988). The CLI is budgeted, not speed-tested.
    """
    import subprocess as sp
    import sys as _sys
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    proc = sp.run(
        [_sys.executable, "-m", "tortoise.embedded_reaper", *args],
        capture_output=True, text=True, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _reaper_main(args):
    """Run `embedded_reaper.main()` IN-PROCESS without losing the guard (#7655).

    `main()` owns SIGALRM for its sweep (its own process in production), but
    in-process it leaves the pytest-timeout guard disarmed for the rest of the
    test. Relinquish SIGALRM for the call and restore the harness handler +
    timer afterwards.
    """
    from tortoise.embedded_reaper import main as _main
    with harness_relinquish_sigalrm():
        return _main(args)


def test_cli_defaults_to_dry_run(monkeypatch):
    """CLI with no args defaults to dry-run (no processes killed)."""
    import subprocess as sp  # noqa: F401, I001
    import sys as _sys  # noqa: F401
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    # capture the orphan pid directly from the socket's pidfile
    dbdir = os.path.dirname(sock)
    pid = int(open(os.path.join(dbdir, "redis.pid")).read().strip())  # noqa: SIM115
    try:
        rc, out, err = _run_cli()
        assert rc == 0
        assert "DRY-RUN" in (out + err) or "dry" in (out + err).lower()
        # orphan must still be alive (dry-run)
        assert _pid_alive_for(pid), "dry-run killed the orphan"
    finally:
        found = discover()
        match = [s for s in found if s["socket_path"] == sock]
        if match:
            reap(match, dry_run=False)


@pytest.mark.timeout(660)  # full-sweep CLI: reap() serially probes + kills every orphan the carve-out process accumulated — see _run_cli docstring (#1988); the 600s CLI budget exceeds the carve-out job's global --timeout=300 on loaded runners (longmem move added +177 embedded tests to the same process); 660 > sp.run's own 600s cap so ITS child-kill (lock release) governs, never pytest's signal
def test_cli_no_dry_run_kills(monkeypatch):
    """--no-dry-run actually kills orphans.

    The assertion is pile-size-independent: the CLI is a cron tool whose
    per-run kill budget is DEFAULT_BATCH_SIZE (50) by design — a fresh
    orphan behind an ambient pile at/over the cap is legitimately
    deferred to the next sweep ("remainder converges next sweep"), NOT a
    --no-dry-run failure. So the kill VERB is pinned by the sweep's
    observed DEATHS among pre-existing live candidates — the probe gone
    (reachable pile) or >= 1 ambient socket from the before-snapshot no
    longer alive (batch-truncated pile) — which no concurrent new spawn
    can satisfy. The probe must additionally be gone whenever the
    ambient live-candidate pile sits BELOW the batch cap (the
    single-sweep guarantee). The carve-out process accumulates ~119 live
    embedded servers from the longmem module (Linux CI keeps daemonized
    servers until process-end atexit); batch-truncation semantics
    themselves are covered by test_cli_batch_size_limits_kills.
    """
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    try:
        from tortoise.embedded_reaper import DEFAULT_BATCH_SIZE, _pid_alive, discover

        def _live_candidates() -> list[dict]:
            return [
                r for r in discover()
                if r.get("classification") == "candidate"
                and r.get("pid") and _pid_alive(r["pid"])
            ]

        before = _live_candidates()
        # Ambient live candidates that predate our probe orphan (pgrep
        # sorts ascending by PID, so the freshly-spawned probe — highest
        # PID — sweeps last; the CLI can only reach it when fewer than
        # the batch cap of OTHER live candidates precede it).
        ambient_socks = {
            r["socket_path"] for r in before if r["socket_path"] != sock
        }
        rc, out, err = _run_cli("--no-dry-run", "--timeout", "600")
        assert rc == 0
        after = _live_candidates()
        # The kill verb, pinned pile-independently by observed deaths
        # among pre-existing live candidates: probe gone (reachable
        # pile) or an ambient socket from the before-snapshot died
        # (batch-truncated pile). A --no-dry-run regression (flag
        # silently treated as dry-run) kills nothing — neither term
        # fires. NOTE: the CLI's own "(N killed)" summary is NOT a
        # reliable pin — it counts acted candidate records, and the
        # dry-run branch appends to acted too.
        probe_gone = not any(r["socket_path"] == sock for r in after)
        ambient_survivors = sum(
            1 for r in after if r["socket_path"] in ambient_socks
        )
        assert probe_gone or ambient_survivors < len(ambient_socks), (
            f"--no-dry-run killed nothing: probe_gone={probe_gone} "
            f"ambient {len(ambient_socks)} -> {ambient_survivors} "
            f"rc={rc} out={out!r} err={err!r}"
        )
        if len(ambient_socks) < DEFAULT_BATCH_SIZE:  # single-sweep reach
            assert probe_gone, "orphan not killed by --no-dry-run"
    finally:
        from tortoise.embedded_reaper import discover, reap
        found = discover()
        match = [s for s in found if s["socket_path"] == sock]
        if match:
            reap(match, dry_run=False)


def test_cli_json_output(monkeypatch):
    """--json emits parseable machine-readable output."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    try:
        import json as _json
        rc, out, err = _run_cli("--json")  # noqa: RUF059
        assert rc == 0
        data = _json.loads(out)
        assert isinstance(data, list)
    finally:
        from tortoise.embedded_reaper import discover, reap
        found = discover()
        match = [s for s in found if s["socket_path"] == sock]
        if match:
            reap(match, dry_run=False)


@pytest.mark.timeout(660)  # full-sweep CLI: reap() over the carve-out process's accumulated orphans — see _run_cli docstring (#1988); 600s CLI budget exceeds the job's global --timeout=300 on loaded runners; 660 > sp.run's 600s cap so ITS child-kill governs
def test_cli_batch_size_limits_kills(monkeypatch):
    """--batch-size N limits kills per run."""
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    socks = [_spawn_orphan() for _ in range(2)]
    try:
        rc, _out, _err = _run_cli("--no-dry-run", "--batch-size", "1",
                                 "--timeout", "600")
        assert rc == 0
        from tortoise.embedded_reaper import discover
        found = discover()
        remaining = [s for s in found if s["socket_path"] in socks]
        assert len(remaining) >= 1, "batch-size 1 killed more than 1"
    finally:
        from tortoise.embedded_reaper import discover, reap
        found = discover()
        match = [s for s in found if s["socket_path"] in socks]
        if match:
            reap(match, dry_run=False)


@pytest.mark.timeout(660)  # full-sweep CLI (same budget rationale as test_cli_no_dry_run_kills; 660 > sp.run's 600s cap)
def test_cli_singleton_lock_prevents_concurrent(monkeypatch):
    """Second concurrent instance (lock held mid-sweep) is refused with a
    NON-ZERO exit and a message naming the VERIFIED live holder.

    #4299: the refusal used to exit 0 and print the raw lock-record contents as
    "reaper already running (PID N)". The holder here is THIS pytest process,
    so the honest message names a live test session (#4473) and the exit is
    non-zero — a fire that swept nothing must not record as success."""
    from tortoise.embedded_reaper import _ReaperLock
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    lock = _ReaperLock()
    assert lock.acquire(), "could not acquire lock for test"
    try:
        rc, out, err = _run_cli("--no-dry-run", "--timeout", "600",
                                timeout=600)
        text = out + err
        assert rc == 1, f"a refusal must not report success (rc={rc})"
        assert "already running" not in text.lower(), (
            "the holder is a test session, not a reaper — calling it a reaper "
            "is the #4299 misreport")
        # The POSITIVE wording is deliberately NOT pinned to one verdict pole,
        # and the KIND is not asserted here (#4299 review, cycle 1):
        # `_holder_kind` is a heuristic over argv, pinned by its own unit test
        # with an explicit argv, and the pole this refusal lands on is
        # probe-dependent — when `ps -o lstart=` times out (2s, on a loaded
        # host: the condition #3599 documents) the verdict is the honest
        # `unknown` pole instead. Asserting "LIVE test session" here would pin
        # a flake to this box AND red on a green commit the day xdist is
        # re-admitted (an xdist worker's argv carries no `pytest`; the CI
        # workflow keeps that `-n` guard inert one line from live). What must
        # hold on BOTH honest poles: a refusal that treats the lock as real
        # (not stale) and never names a reaper.
        assert ("not stale" in text) or ("cannot be verified" in text), text
    finally:
        lock.release()


@pytest.mark.timeout(660)  # full-sweep CLI (same budget rationale as test_cli_no_dry_run_kills; 660 > sp.run's 600s cap)
def test_cli_singleton_lock_released_on_sigkill(monkeypatch):
    """SIGKILL the lock-holder -> fcntl auto-releases -> second acquires."""
    import subprocess as sp
    import sys as _sys
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    holder = sp.Popen(
        [_sys.executable, "-c",
         "import time; from tortoise.embedded_reaper import _ReaperLock; "
         "l=_ReaperLock(); print('LOCKED', l.acquire(), flush=True); "
         "time.sleep(60)"],
        stdout=sp.PIPE, stderr=sp.PIPE, text=True, env=env,
    )
    # wait for the holder to acquire
    assert holder.stdout.readline().strip() == "LOCKED True"
    time.sleep(1)
    holder.kill()  # SIGKILL while holding lock
    holder.wait(timeout=5)
    time.sleep(1)
    rc, out, err = _run_cli("--no-dry-run", "--timeout", "600",
                            timeout=600)
    # should run normally (lock released via kernel), not 'already running'
    assert rc == 0
    assert "already running" not in (out + err).lower()


# ── Issue #1005: ephemeral-test-tree classification + concurrency guard ──

def test_is_ephemeral_dir_recognizes_test_prefixes():
    """Ephemeral markers: any basename prefix under the tempdir."""
    from tortoise.embedded_reaper import _is_ephemeral_dir, _real_gettempdir
    tmp = _real_gettempdir()
    assert _is_ephemeral_dir(os.path.join(tmp, "tortoise_shared_embedded_x"), tmp)
    assert _is_ephemeral_dir(os.path.join(tmp, "tortoise_m0_x"), tmp)
    assert _is_ephemeral_dir(os.path.join(tmp, "tt_own_x"), tmp)
    assert _is_ephemeral_dir(os.path.join(tmp, "pytest-of-user"), tmp)
    assert _is_ephemeral_dir(os.path.join(tmp, "pack_v3_bad_x"), tmp)
    assert not _is_ephemeral_dir(os.path.join(tmp, "unknown-prefix-x"), tmp)
    # user-home dirs are NOT under the tempdir -> never ephemeral
    assert not _is_ephemeral_dir("/Users/u/tortoise-test-home-1", tmp)


def test_is_ephemeral_dir_linux_tmp_root_never_matches():
    """Regression (#1005 review P1): on Linux the tempdir root IS /tmp —
    the root's own 'tmp' component must never classify everything beneath
    it as ephemeral, and /tmp2 siblings must not match via string prefix."""
    from tortoise.embedded_reaper import _is_ephemeral_dir
    assert not _is_ephemeral_dir("/tmp/unknown-prefix-x", "/tmp")
    assert not _is_ephemeral_dir("/tmp/myapp", "/tmp")
    assert not _is_ephemeral_dir("/tmp2/something", "/tmp")
    assert not _is_ephemeral_dir("/tmp", "/tmp")  # the root itself
    assert _is_ephemeral_dir("/tmp/pytest-of-user/pytest-1/test_x", "/tmp")
    assert _is_ephemeral_dir("/tmp/tortoise_test_abc", "/tmp")
    assert _is_ephemeral_dir("/tmp/tt_own_1", "/tmp")


def test_classify_path_server_under_ephemeral_tree_is_candidate(monkeypatch):
    """Path-based server whose dir is an ephemeral test tree -> candidate
    (previously 'protected' — the #1005 dominant leak source)."""
    from tortoise.embedded_reaper import _classify, _real_gettempdir
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    tmp = _real_gettempdir()
    dbdir = os.path.join(tmp, "tortoise_shared_embedded_abc")
    socket_dir = os.path.join(tmp, "redislite_xyz")
    registry = {"dir": dbdir, "dbfilename": "shared.db", "pidfile": "/nonexistent/pid"}
    assert _classify(socket_dir, dbdir, tmp, registry) == "candidate"


def test_classify_dir_marks_dir_missing(tmp_path, monkeypatch):
    """Registry dir removed (pytest cleaned the tree) -> dir_missing=True,
    which makes the record safe under concurrent suites."""
    from tortoise.embedded_reaper import _classify_dir
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    socket_dir = tmp_path / "redislite_sock"
    socket_dir.mkdir()
    (socket_dir / "redis.socket").touch()
    gone_dir = tmp_path / "gone"
    registry_file = socket_dir / "x.settings"
    registry_file.write_text(
        '{"dir": "%s", "dbfilename": "redis.db"}' % str(gone_dir))  # noqa: UP031
    record = _classify_dir(str(socket_dir), str(socket_dir / "redis.socket"))
    assert record is not None
    assert record["dir_missing"] is True


def test_reap_only_safe_skips_live_ephemeral_without_killing(monkeypatch):
    """only_safe=True must skip live ephemeral candidates (0-client between
    tests of a concurrent suite) and only act on dir_missing records."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    live = {"classification": "candidate", "dir_missing": False,
            "socket_path": "/tmp/s1", "pid": 424242}
    gone = {"classification": "candidate", "dir_missing": True,
            "socket_path": "/tmp/s2", "pid": 424243}
    acted = reap([live, gone], dry_run=False, only_safe=True)
    assert acted == []  # gone's pid is dead -> skipped at liveness check
    assert killed == []  # nothing was killed


def test_reap_detached_orphan_full_sweep(monkeypatch):
    """A genuine orphan (spawning subprocess SIGKILLed) is reaped by the
    FULL sweep (only_safe=False — the single-suite end sweep / explicit
    reap). Under only_safe=True the reaper NEVER kills live-pid servers
    (#1557: redislite daemonizes to ppid=1, so all servers are "detached"
    and the orphan is indistinguishable from a concurrent suite's live
    server — only_safe's contract is "never disturb a concurrent suite",
    #1005). Genuine orphans converge at the full end sweep.
    """
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    sock = _spawn_orphan()
    found = discover()
    match = [s for s in found if s["socket_path"] == sock][0]  # noqa: RUF015
    assert match["classification"] == "candidate"
    pid = match["pid"]
    reap([match], dry_run=False, only_safe=False)
    time.sleep(1)
    assert not _pid_alive_for(pid), "detached orphan was not reaped in full sweep"


def test_reap_only_safe_protects_live_parented_server(monkeypatch):
    """only_safe=True must NOT reap a candidate whose direct parent is a
    LIVE process (e.g. a concurrent suite's in-process fixture server at
    0-client between tests) — the detached criterion is parent-exact.
    """
    from tortoise.embedded_reaper import reap  # noqa: I001
    import os as _os
    live_parent = _os.getpid()  # this pytest process is alive
    kept = []

    def fake_kill(pid, timeout):
        kept.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": "/tmp/s-live-parent", "pid": live_parent}
    # The record's pid is this live pytest process, whose own parent is a live
    # process — NOT detached — so only_safe must skip it before any probe.
    acted = reap([rec], dry_run=False, only_safe=True)
    assert acted == []
    assert kept == []  # live-parented server never killed in only_safe


def test_active_suite_tokens_lists_markers(monkeypatch, tmp_path):
    """active_suite_tokens() returns non-hidden marker filenames only, and
    skips stale markers whose pid is dead (#1005 review P2)."""
    from tortoise.embedded_reaper import ACTIVE_SUITES_DIR, active_suite_tokens  # noqa: F401
    marker_dir = tmp_path / "active_suites"
    marker_dir.mkdir(parents=True)
    (marker_dir / "1234-abc").write_text(f"pid={os.getpid()}\n")
    (marker_dir / "99999999-dead").write_text("pid=99999999\n")  # dead by
    # construction on macOS AND Linux (99999999 > pid_max on both)
    (marker_dir / "poison-empty").write_text("")
    (marker_dir / "poison-bad").write_text("pid=" + "9" * 100)  # OverflowError
    (marker_dir / ".hidden").write_text("x")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    # malformed/empty/stale markers are skipped; only the live one counts
    assert active_suite_tokens() == ["1234-abc"]


def test_active_suite_markers_recycled_pid_is_stale(monkeypatch, tmp_path):
    """#1642 FIX 5: a marker whose pid is LIVE but whose process start time
    does NOT match the recorded start is a recycled pid — treated as stale
    (absent). A SIGKILLed suite whose pid number was reused can therefore
    never defer later sweeps to only-safe forever. Markers with the correct
    (pid, start) identity stay live."""
    from tortoise.embedded_reaper import (
        _process_start_time,
        active_suite_markers,
    )
    marker_dir = tmp_path / "active_suites"
    marker_dir.mkdir(parents=True)
    start = _process_start_time(os.getpid())
    assert start is not None, "cannot derive own start time"
    (marker_dir / "right-identity").write_text(
        f"pid={os.getpid()}\nstart={start}\n")
    # Wrong start: the pid is live but it is a DIFFERENT process now.
    (marker_dir / "recycled-pid").write_text(
        f"pid={os.getpid()}\nstart={start - 999999}\n")
    # Legacy marker without a start field: pid-only verification (back-compat).
    (marker_dir / "legacy-no-start").write_text(f"pid={os.getpid()}\n")
    (marker_dir / "dead-pid").write_text("pid=99999999\nstart=1.0\n")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    markers = active_suite_markers()
    tokens = sorted(m["token"] for m in markers)
    assert tokens == ["legacy-no-start", "right-identity"], tokens


def test_active_suite_markers_carries_the_xdist_run_id(monkeypatch, tmp_path):
    """#6136: the marker's optional `run=` line is surfaced as `run`, so a
    teardown can tell a SIBLING xdist worker (same run, different pid) from a
    genuinely concurrent suite. A marker without the line (pre-#6136, or a
    non-xdist session) reads `run=None` — fail-closed: nothing is a sibling,
    so every foreign marker keeps its pre-#6136 deferral semantics."""
    from tortoise.embedded_reaper import (
        _process_start_time,
        active_suite_markers,
    )
    marker_dir = tmp_path / "active_suites"
    marker_dir.mkdir(parents=True)
    start = _process_start_time(os.getpid())
    assert start is not None, "cannot derive own start time"
    (marker_dir / "with-run").write_text(
        f"pid={os.getpid()}\nstart={start}\nrun=deadbeef01234567\n")
    (marker_dir / "no-run").write_text(
        f"pid={os.getpid()}\nstart={start}\n")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    by_token = {m["token"]: m for m in active_suite_markers()}
    assert set(by_token) == {"with-run", "no-run"}
    assert by_token["with-run"]["run"] == "deadbeef01234567"
    assert by_token["no-run"]["run"] is None


def test_dead_suite_marker_does_not_hold_the_only_safe_gate(
        monkeypatch, tmp_path):
    """#4487 directive (verified ALREADY satisfied): the only-safe gate must be
    honest about corpse markers.

    A suite that dies abnormally leaves its marker behind and nothing on this
    host unlinks it (measured 2026-09-21 12:4x: 100 marker files, 95 with a
    dead pid). The gate must treat a marker whose PID is dead as ABSENT — by
    the guard itself, not a separate janitor — so a pile of corpses can never
    keep ``suites_active`` True forever. A LIVE marker must still hold the
    gate shut (#1005/#1557).

    This is a REGRESSION test, not a mutation test: the filter already exists
    (``active_suite_markers`` skips ``not _pid_identity_matches``), so it
    passes pre-fix. It pins the property against future edits.
    """
    from tortoise.embedded_reaper import (
        ZERO_CLIENT_CONFIRM_MINUTES,  # noqa: F401
        _mark_orphan_confirmation,
        _process_start_time,
        active_suite_tokens,
    )
    marker_dir = tmp_path / "active_suites"
    marker_dir.mkdir()
    # A SIGKILLed suite's corpse: pid provably dead on both platforms, and a
    # recorded start so the identity read is the one under test.
    (marker_dir / "99999999-dead").write_text("pid=99999999\nstart=1.0\n")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)  # confirm on the SECOND sweep
    assert active_suite_tokens() == [], (
        "a dead-pid corpse must not count as a live suite (the gate must "
        "not be pinned shut by SIGKILLed suites)")

    # A server dir that exists (not the socketless path) with 0 clients.
    sockdir = tmp_path / "sockdir"
    sockdir.mkdir()
    sock = str(sockdir / "redis.socket")
    for _ in range(2):
        rec = _zero_client_candidate(sock, os.getpid())
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "with an empty LIVE suite set (corpses ignored) the window path must "
        "confirm — otherwise a corpse pile re-shuts the #4487 gate")

    # A LIVE suite marker re-shuts the gate for a fresh 0-client server.
    start = _process_start_time(os.getpid())
    assert start is not None
    (marker_dir / f"{os.getpid()}-live").write_text(
        f"pid={os.getpid()}\nstart={start}\n")
    assert active_suite_tokens(), "the live marker must be seen"
    sock2 = str(tmp_path / "sockdir2" / "redis.socket")
    (tmp_path / "sockdir2").mkdir()
    for _ in range(2):
        rec2 = _zero_client_candidate(sock2, os.getpid())
        rec2["path_based"] = False
        _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is not True, (
        "a LIVE suite's marker must still hold the gate shut (#1557)")


def test_parse_lstart_both_platform_formats():
    """#1642 FIX 5: ps -o lstart= formats differ between macOS (day before
    month) and Linux (month before day); both must parse, plus a
    space-padded single-digit day."""
    from tortoise.embedded_reaper import _parse_lstart
    macos = _parse_lstart("Sun 23 Aug 23:03:24 2026")
    linux = _parse_lstart("Wed Aug 23 10:00:00 2026")
    assert macos is not None and linux is not None
    assert abs(macos - linux) > 1  # different processes/times, both parsed
    single = _parse_lstart("Wed Aug  2 10:00:00 2026")
    assert single is not None
    assert _parse_lstart("garbage not a date") is None
    assert _parse_lstart("") is None


# ── #1231: stale index-lock pid-file sweep ──────────────────────────

def test_sweep_stale_index_pid_files_removes_dead_holder(tmp_path):
    """A crash-left index-*.pid lock (dead recorded pid, flock free) is
    removed; the file no longer exists after the sweep (#1231 T3)."""
    from tortoise.embedded_reaper import sweep_stale_index_pid_files
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    stale = lock_dir / "index-crashed.pid"
    stale.write_text("999999999 0\n")  # pid 999999999 is dead everywhere
    old = time.time() - 120
    os.utime(stale, (old, old))  # older than the 30s min-age guard

    removed = sweep_stale_index_pid_files(str(lock_dir), dry_run=False)
    assert removed == [str(stale)]
    assert not stale.exists()


def test_sweep_stale_index_pid_files_skips_live_holder(tmp_path):
    """A lock held by a live process (flock taken) is NEVER removed — the
    force_release TOCTOU guard refuses while the flock is contended."""
    from tortoise.index_lock import SessionIndexLock  # noqa: I001
    from tortoise.embedded_reaper import sweep_stale_index_pid_files
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock = SessionIndexLock("sess-live", str(lock_dir))
    assert lock.acquire() == "acquired"
    old = time.time() - 120
    os.utime(lock.path, (old, old))  # old file, but flock is HELD

    removed = sweep_stale_index_pid_files(str(lock_dir), dry_run=False)
    assert removed == []
    assert lock.path.exists()
    lock.release()


def test_sweep_stale_index_pid_files_age_guard(tmp_path):
    """A fresh lock file (younger than the min-age guard) is never touched,
    mirroring the socket walk's boot cooldown."""
    from tortoise.embedded_reaper import sweep_stale_index_pid_files
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    fresh = lock_dir / "index-fresh.pid"
    fresh.write_text("999999999 0\n")  # dead pid, but file is brand-new

    removed = sweep_stale_index_pid_files(str(lock_dir), dry_run=False)
    assert removed == []
    assert fresh.exists()


def test_sweep_stale_index_pid_files_skips_non_lock_files(tmp_path):
    """Non index-*.pid files in the lock dir are ignored."""
    from tortoise.embedded_reaper import sweep_stale_index_pid_files
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    other = lock_dir / "capture-abc.pid"  # different prefix (extension's)
    other.write_text("999999999\n")
    old = time.time() - 120
    os.utime(other, (old, old))

    removed = sweep_stale_index_pid_files(str(lock_dir), dry_run=False)
    assert removed == []
    assert other.exists()


def test_sweep_stale_index_pid_files_dry_run_does_not_remove(tmp_path):
    """dry_run=True reports the would-remove candidate without touching it."""
    from tortoise.embedded_reaper import sweep_stale_index_pid_files
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    stale = lock_dir / "index-crashed.pid"
    stale.write_text("999999999 0\n")
    old = time.time() - 120
    os.utime(stale, (old, old))

    removed = sweep_stale_index_pid_files(str(lock_dir), dry_run=True)
    assert removed == [str(stale)]
    assert stale.exists()  # dry-run never mutates


def test_run_sweep_includes_stale_pid_files(tmp_path, monkeypatch):
    """_run_sweep appends stale index-pid removals to its acted list."""
    from tortoise.embedded_reaper import _run_sweep
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    stale = lock_dir / "index-crashed.pid"
    stale.write_text("999999999 0\n")
    old = time.time() - 120
    os.utime(stale, (old, old))
    monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(lock_dir))
    # No redis servers involved — discover() finds nothing; the pid sweep is
    # the only actor. _run_sweep takes the reaper lock; it must be free.
    monkeypatch.setattr("tortoise.embedded_reaper.discover",
                        lambda jobs=1, **kw: [])
    acted = _run_sweep(dry_run=False, batch_size=None, only_safe=True)
    pid_actions = [a for a in acted if a.get("classification") == "stale_pid_file"]
    assert len(pid_actions) == 1
    assert pid_actions[0]["pid_file"] == str(stale)
    assert not stale.exists()


def test_socket_dir_from_cmdline_config_file_form(tmp_path):
    """#1365: redis-server may start with a config FILE (unixsocket directive
    inside it) instead of an inline `unixsocket:` argv — the live pass must
    parse both forms or it silently misses live orphans on Linux."""
    import tortoise.embedded_reaper as er
    sock = tmp_path / "redis.socket"
    cfg = tmp_path / "redis.config"
    cfg.write_text(f"unixsocket '{sock}'\ndir '{tmp_path}'\n")
    er._PROC_INFO_CACHE = {
        424242: {"cmdline": f"/x/redis-server {cfg} --loadmodule /y/falkordb.so",
                 "etime": "00:00:01"},
        424243: {"cmdline": f"/x/redis-server unixsocket:{sock} --loadmodule /y.so",
                 "etime": "00:00:01"},
        424244: {"cmdline": f"/x/redis-server --unixsocket {sock} --daemonize yes",
                 "etime": "00:00:01"},
    }
    try:
        d1 = er._socket_dir_from_cmdline(424242)  # config-file form
        d2 = er._socket_dir_from_cmdline(424243)  # inline colon form
        d3 = er._socket_dir_from_cmdline(424244)  # long-form (Linux re-exec)
    finally:
        er._PROC_INFO_CACHE = {}
    assert d1 == str(tmp_path)
    assert d2 == str(tmp_path)
    assert d3 == str(tmp_path)


# ── #1383: probe contract + zombie-aware _pid_alive (plan Task 1) ────

def test_probe_socket_dead_socket_file_exists():
    """A real dead unix socket (bind+close, file persists) -> 'dead'."""
    from tortoise.embedded_reaper import _probe_socket
    d = tempfile.mkdtemp(prefix="reaper_probe_")
    try:
        sp = os.path.join(d, "redis.socket")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sp)
        s.close()  # file persists, no listener -> ECONNREFUSED
        assert _probe_socket(sp) == "dead"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_probe_socket_missing_file():
    """No socket file at all -> 'missing' (NOT 'dead' — mid-startup window)."""
    from tortoise.embedded_reaper import _probe_socket
    assert _probe_socket("/nonexistent/reaper-missing.sock") == "missing"


def test_probe_socket_alive_listener():
    """A live listener -> 'alive'."""
    from tortoise.embedded_reaper import _probe_socket
    d = tempfile.mkdtemp(prefix="reaper_probe_")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sp = os.path.join(d, "live.sock")
    srv.bind(sp)
    srv.listen(1)
    try:
        assert _probe_socket(sp) == "alive"
    finally:
        srv.close()
        shutil.rmtree(d, ignore_errors=True)


def test_pid_alive_zombie_returns_false():
    """Linux-only: a real zombie (forked child that exited, never waited)
    is NOT alive — the /proc stat Z check (#1365 precedent)."""
    if not os.path.exists("/proc"):
        pytest.skip("no /proc on this platform")
    from tortoise.embedded_reaper import _pid_alive
    pid = os.fork()
    if pid == 0:
        os._exit(0)  # child dies immediately; parent never waits -> zombie
    deadline = time.time() + 10
    while time.time() < deadline:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().split()[2]
        if state == "Z":
            break
        time.sleep(0.05)
    else:
        os.waitpid(pid, 0)
        pytest.fail("child never became a zombie")
    try:
        assert not _pid_alive(pid), "zombie reported alive"
    finally:
        os.waitpid(pid, 0)  # reap the zombie


def test_pid_alive_live_and_dead_unchanged():
    """Non-zombie behavior unchanged: live pid True, dead pid False."""
    from tortoise.embedded_reaper import _pid_alive
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(99999999) is False


# ── #1383: classification honesty — dead-pid → stale_socket (plan Task 2) ─

def _make_dead_pid_dir(base=None, name="tmp"):
    """Synthetic leftover dir with a real dead socket + registry pointing at
    a provably-dead pid. Uses a SHORT base dir: macOS AF_UNIX sun_path is
    limited to ~104 bytes and pytest tmp_path is too long. Returns
    (dbdir, socket_real)."""
    if base is None:
        base = Path(tempfile.mkdtemp(prefix="tt_"))
    dbdir = base / name
    dbdir.mkdir(exist_ok=True)
    sp = dbdir / "redis.socket"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sp))
    s.close()  # real dead socket file (persists)
    (dbdir / "redis.pid").write_text("99999999\n")  # > pid_max everywhere
    (dbdir / "x.settings").write_text(json.dumps({
        "pidfile": str(dbdir / "redis.pid"),
        "unixsocket": str(sp),
        "dbdir": str(dbdir),
        "dbfilename": "redis.db",
    }))
    return dbdir, os.path.realpath(str(sp))


class _stale_dir_env:
    """Context manager: (dbdir, sock) under a SHORT ephemeral base with
    tempfile.gettempdir() pointed at it (so discover's pass-2 walk finds
    the dir), tree removed on exit."""

    def __init__(self, name="tmp"):
        self.name = name

    def __enter__(self):
        self.base = Path(tempfile.mkdtemp(prefix="tt_"))
        self.dbdir, self.sock = _make_dead_pid_dir(self.base, name=self.name)
        self._cm = monkeypatch_tempdir(self.base)
        self._cm.__enter__()
        return self.dbdir, self.sock

    def __exit__(self, *exc):
        self._cm.__exit__(*exc)
        shutil.rmtree(self.base, ignore_errors=True)
        return False


def test_discover_classifies_dead_pid_dir_stale_socket():
    """Indicator (a): a dead-pid leftover dir -> 'stale_socket', NOT the
    phantom 'candidate' (reap() can never act on dead-pid candidates)."""
    from tortoise.embedded_reaper import discover
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        found = discover()
        matches = [s for s in found if str(dbdir) in s.get("dbdir", "")]
        assert matches, "dead-pid dir not discovered"
        assert matches[0]["classification"] == "stale_socket"


def test_classify_live_never_stale_socket_for_respawned_server(monkeypatch):
    """Regression (PM3): a LIVE pgrep'd server whose registry pidfile is
    stale must NOT classify stale_socket — the known_pid pass-through keeps
    classification based on the authoritative live pid. #1642 FIX 5: the
    known_pid stands in for a real pgrep'd redis-server, so _pid_is_redis
    is patched (a live non-redis pid is a recycled number and correctly
    classifies stale_socket)."""
    from tortoise.embedded_reaper import _classify_dir
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: pid == os.getpid())
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    dbdir, sock = _make_dead_pid_dir(base, name="redislite_x")
    try:
        rec = _classify_dir(str(dbdir), sock, known_pid=os.getpid())
        assert rec["classification"] in ("candidate", "protected")
        assert rec["classification"] != "stale_socket"
        rec2 = _classify_dir(str(dbdir), sock)
        assert rec2["classification"] == "stale_socket"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_classify_live_never_stale_socket_for_path_based_server(monkeypatch):
    """Regression (review P1): the known_pid pass-through must ALSO hold for
    PATH-BASED servers (user dir + user dbfilename in the registry) — the
    #1427 orphan branches previously dropped known_pid and re-read the stale
    registry pidfile, misclassifying a LIVE server as stale_socket.
    #1642 FIX 5: known_pid patched as a real redis-server (see respawned
    test)."""
    from tortoise.embedded_reaper import _classify_dir
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: pid == os.getpid())
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        dbdir = base / "redislite_pb"
        dbdir.mkdir()
        sp = dbdir / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()
        (dbdir / "redis.pid").write_text("99999999\n")  # stale/dead owner
        # Path-based registry: user dir OUTSIDE the ephemeral tempdir +
        # user dbfilename (Signal 1 + Signal 2 both say "protected class").
        (dbdir / "x.settings").write_text(json.dumps({
            "pidfile": str(dbdir / "redis.pid"),
            "unixsocket": str(sp),
            "dir": str(Path.home()),
            "dbfilename": "pathbased_reaper_test.db",
        }))
        # LIVE server (pgrep-found): must never classify stale_socket.
        rec = _classify_dir(str(dbdir), str(sp), known_pid=os.getpid())
        assert rec["classification"] in ("candidate", "protected"), \
            f"live path-based server misclassified: {rec['classification']}"
        assert rec["classification"] != "stale_socket"
        # Dead leftover dir walk (no known_pid): stays stale_socket — the
        # #1427 orphan reclassification must not regress.
        rec2 = _classify_dir(str(dbdir), str(sp))
        assert rec2["classification"] == "stale_socket"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_classify_dir_client_count_none_on_probe_failure(monkeypatch):
    """Probe-failed client count records None, not a false 0 — must FAIL
    pre-fix (old behavior records 0) and pin the fix. #1642 FIX 5: the
    known_pid stands in for a real pgrep'd redis-server, so _pid_is_redis
    is patched (a live non-redis pid would otherwise classify recycled -
    stale_socket)."""
    from tortoise.embedded_reaper import _classify_dir
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: pid == os.getpid())
    with _stale_dir_env() as (dbdir, sock):
        monkeypatch.setattr(
            "tortoise.embedded_reaper._active_client_count", lambda _s: None)
        rec = _classify_dir(str(dbdir), sock, known_pid=os.getpid())
        assert rec is not None
        assert rec["classification"] == "candidate"
        assert rec["client_count"] is None, \
            "probe failure must not record 0"



# ── #1383: reap() stale branch — guarded rmtree (plan Task 3) ─────────

def _mark_quarantine(q: str) -> None:
    """Write the reaper-owned marker (#1383 security review Issue 3): the
    quarantine sweep only rmtrees dirs carrying it, so fabricated dirs in
    these tests must carry it too."""
    from tortoise.embedded_reaper import REAPER_OWNED_MARKER
    with open(os.path.join(q, REAPER_OWNED_MARKER), "w") as fh:
        fh.write("reaper-owned\n")


def _backdate_dir(dbdir, seconds=120):
    old = time.time() - seconds
    os.utime(dbdir, (old, old))


def _stale_record(dbdir, sock):
    return {
        "pid": 99999999,  # dead everywhere (> pid_max)
        "socket_path": sock,
        "dbdir": str(dbdir),
        "client_count": None,
        "uptime": None,
        "classification": "stale_socket",
        "settings": None,
    }


def test_reap_removes_stale_socket_dir():
    """Old dead-pid dir -> rmtree'd; acted list contains it with the
    renamed path recorded for --json correlation."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert any(a["dbdir"] == str(dbdir) for a in acted)
        assert any(".reaper-stale-" in a.get("removed_dir", "") for a in acted), \
            "acted record must carry the renamed path in removed_dir"
        assert not os.path.exists(dbdir), "stale dir not removed"


def test_reap_stale_socket_dry_run_reports_without_mutating():
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        acted = reap([_stale_record(dbdir, sock)], dry_run=True)
        assert acted  # reported as would-act
        assert os.path.exists(dbdir), "dry-run must not mutate"


def test_reap_stale_socket_aborts_when_pidfile_pid_alive(monkeypatch):
    """Respawn window: pidfile now holds a LIVE REDIS pid (a server
    respawned on the same socket) -> abort, keep dir. #1642 FIX 5: the
    discriminator is now redis-identity — a live non-redis pid is a
    recycled number (see the recycled-pid test below), so the redis check
    is patched here to model a genuine respawn."""
    from tortoise.embedded_reaper import reap
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: True)
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        (dbdir / "redis.pid").write_text(f"{os.getpid()}\n")  # live pid
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert acted == []
        assert os.path.exists(dbdir)


def test_reap_stale_socket_recycled_pid_proceeds(monkeypatch):
    """#1642 FIX 5: a stale dir whose pidfile holds a LIVE but NON-redis pid
    is a recycled number — the recorded server is provably gone, so the
    guarded removal proceeds (the socket re-probe + age guards still gate;
    this dir is a dead-socket old leftover). Previously the live-pid check
    aborted and the leftover was never cleaned (recycled pids defeated
    kill(0) liveness forever)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        (dbdir / "redis.pid").write_text(f"{os.getpid()}\n")  # live, non-redis
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert any(a["dbdir"] == str(dbdir) for a in acted)
        assert not os.path.exists(dbdir)


def test_reap_stale_socket_aborts_when_socket_alive():
    """A live listener on the socket -> abort, keep dir."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        os.remove(sock)  # macOS bind() refuses to overwrite an existing file
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock)
        srv.listen(1)
        try:
            acted = reap([_stale_record(dbdir, sock)], dry_run=False)
            assert acted == []
            assert os.path.exists(dbdir)
        finally:
            srv.close()


def test_reap_stale_socket_aborts_when_socket_missing():
    """No socket file (mid-startup window) -> abort, keep dir."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        os.remove(sock)  # socket file gone -> 'missing' verdict
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert acted == []
        assert os.path.exists(dbdir)


def test_reap_stale_socket_already_gone_reported_acted():
    """Guard 1: an already-vanished dir is reported acted (no error)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        shutil.rmtree(dbdir, ignore_errors=True)  # dir genuinely gone
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert any(a["dbdir"] == str(dbdir) for a in acted)


def test_reap_stale_socket_rename_failure_aborts(monkeypatch):
    """Guard 6: os.rename OSError -> abort, dir intact, WARN logged."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        real_rename = os.rename

        def _boom(src, dst):
            raise OSError("simulated rename failure")

        monkeypatch.setattr("tortoise.embedded_reaper.os.rename", _boom)
        try:
            acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        finally:
            monkeypatch.setattr("tortoise.embedded_reaper.os.rename", real_rename)
        assert acted == []
        assert os.path.exists(dbdir)


def test_reap_stale_socket_quarantine_probe_alive_leaves_dir(monkeypatch):
    """Guard 7: post-rename re-probe 'alive' (respawn in the window) ->
    leave quarantine, NEVER delete. The TOCTOU closer, pinned."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        calls = {"n": 0}

        def _seq_probe(path, timeout=2.0):
            calls["n"] += 1
            return "dead" if calls["n"] == 1 else "alive"  # guard 4 dead, guard 7 alive

        monkeypatch.setattr("tortoise.embedded_reaper._probe_socket", _seq_probe)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert acted == []
        assert not os.path.exists(dbdir)  # renamed away
        import glob as _g
        quars = _g.glob(str(dbdir) + ".reaper-stale-*")
        assert quars, "quarantine dir must exist (not deleted)"


def test_reap_stale_socket_quarantine_moved_pid_alive_aborts(monkeypatch):
    """Guard 8: a live pid written into the MOVED pidfile during the
    window (backlog-full hardening) -> leave quarantine, never delete.
    #1642 FIX 5: only a live REDIS pid aborts — the test's live pid stands
    in for a respawned server, so _pid_is_redis is patched."""
    from tortoise.embedded_reaper import reap
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: pid == os.getpid())
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        real_rename = os.rename

        def _rename_and_rewrite(src, dst):
            real_rename(src, dst)
            Path(dst, "redis.pid").write_text(f"{os.getpid()}\n")  # live pid now

        monkeypatch.setattr("tortoise.embedded_reaper.os.rename", _rename_and_rewrite)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert acted == []
        import glob as _g
        assert _g.glob(str(dbdir) + ".reaper-stale-*"), "quarantine kept"


def test_reap_stale_socket_rejects_quarantine_dir():
    """Re-entry guard: a dbdir already containing the quarantine suffix is
    never re-renamed (discover pass 2 also skips them — plan-review P1)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        _backdate_dir(dbdir)
        q = str(dbdir) + ".reaper-stale-999"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        acted = reap([_stale_record(q, os.path.join(q, "redis.socket"))],
                     dry_run=False)
        assert acted == []
        assert os.path.exists(q)


def test_reap_stale_budget_caps_removals(monkeypatch):
    """STALE_SWEEP_BUDGET caps stale removals per reap() call; the rest
    stay for the next sweep."""
    from tortoise.embedded_reaper import reap
    monkeypatch.setattr("tortoise.embedded_reaper.STALE_SWEEP_BUDGET", 5)
    n = 10  # budget + 5; decoupled from the production constant
    with _stale_dir_env() as (dbdir, sock):
        base = dbdir.parent
        dirs = [(dbdir, sock)]
        for i in range(n - 1):
            d, s = _make_dead_pid_dir(base, name=f"redislite_b{i}")
            _backdate_dir(d)
            dirs.append((d, s))
        _backdate_dir(dbdir)
        acted = reap([_stale_record(d, s) for d, s in dirs], dry_run=False)
        assert len(acted) == 5
        remaining = [d for d, _ in dirs if os.path.exists(d)]
        assert len(remaining) == 5, "budget cap must leave the remainder"


def test_reap_stale_does_not_call_client_list(monkeypatch):
    """Stale removal never probes CLIENT LIST (no server exists to list)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)

        def _boom(_s):
            raise AssertionError("CLIENT LIST must not be probed for stale records")

        monkeypatch.setattr("tortoise.embedded_reaper._active_client_count", _boom)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert any(a["dbdir"] == str(dbdir) for a in acted)


def test_reap_stale_socket_age_guard_protects_fresh_dir():
    """Dir younger than STALE_SOCKET_MIN_AGE_DEFAULT -> abort (boot window)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):  # fresh mtime
        acted = reap([_stale_record(dbdir, sock)], dry_run=False)
        assert acted == []
        assert os.path.exists(dbdir)


def test_reap_stale_socket_refuses_non_ephemeral_dir():
    """Containment: a non-tempdir/non-ephemeral dbdir is never removed."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        rec = _stale_record(dbdir, sock)
        rec["dbdir"] = "/some/user/path/not-under-tmpdir"  # attacker/crafted
        acted = reap([rec], dry_run=False)
        assert acted == []
        assert os.path.exists(dbdir)


def test_reap_stale_socket_does_not_consume_kill_budget():
    """Stale removals don't increment killed: batch_size=0 still removes."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False, batch_size=0)
        assert any(a["dbdir"] == str(dbdir) for a in acted)
        assert not os.path.exists(dbdir)


def test_reap_only_safe_acts_on_stale_socket():
    """only_safe admits stale_socket removal (guards are the safety)."""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        acted = reap([_stale_record(dbdir, sock)], dry_run=False, only_safe=True)
        assert any(a["dbdir"] == str(dbdir) for a in acted)
        assert not os.path.exists(dbdir)


def test_reap_dead_pid_candidate_log_wording(monkeypatch, caplog):
    """The liveness-gate log now says 'dead pid', not 'dead socket connect'."""
    from tortoise.embedded_reaper import reap
    rec = {"classification": "candidate", "pid": 99999999,
           "socket_path": "/tmp/x.sock", "dbdir": "/tmp/x"}
    reap([rec], dry_run=False)
    assert "dead pid" in caplog.text
    assert "dead socket connect" not in caplog.text


def test_reap_mixed_list_budget_exhaustion_stale_still_processed(monkeypatch):
    """Ordering: interleaved dead-pid candidates (discarded at the
    liveness gate) must NOT block later stale removals, and stale removals
    never consume the kill budget. (Branch-ordering property; the literal
    budget-exhaustion path is pinned by the batch_size=0 test.)"""
    from tortoise.embedded_reaper import reap
    with _stale_dir_env() as (s1, _sock1):
        base = s1.parent
        s2, _sock2 = _make_dead_pid_dir(base, name="redislite_s2")
        _backdate_dir(s1)
        _backdate_dir(s2)
        cand = {"classification": "candidate", "pid": 99999999,
                "socket_path": "/tmp/c.sock", "dbdir": "/tmp/c"}
        acted = reap([cand, _stale_record(s1, os.path.join(s1, "redis.socket")),
                      cand, _stale_record(s2, os.path.join(s2, "redis.socket"))],
                     dry_run=False, batch_size=1)
        # candidate dead-pid is skipped at the liveness gate; both stales removed
        assert len([a for a in acted if a.get("classification") == "stale_socket"]) == 2
        assert not os.path.exists(s1) and not os.path.exists(s2)


def test_stale_dir_reuse_pidfile_rewrite_does_not_refresh_dir_mtime(monkeypatch):
    """Pins the documented assumption: an in-place pidfile rewrite updates
    the FILE mtime, not the DIR mtime — the age guard alone does NOT catch
    a reused old dir; guards 3/4 (pidfile re-read + socket probe) carry it.
    #1642 FIX 5: the guards catch a LIVE REDIS pid (respawn); the test's
    live pid stands in for the respawned server via the _pid_is_redis
    patch (an alive non-redis pid is a recycled number and correctly
    proceeds to removal)."""
    from tortoise.embedded_reaper import reap
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda pid: pid == os.getpid())
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        before = os.stat(dbdir).st_mtime_ns
        time.sleep(0.02)
        Path(dbdir, "redis.pid").write_text(f"{os.getpid()}\n")  # in-place rewrite
        after = os.stat(dbdir).st_mtime_ns
        assert before == after, "dir mtime must not refresh on file rewrite"
        # and the guards must still catch the live server: reap aborts via
        # guard 3 (pidfile now holds the live pytest pid)
        rec = _stale_record(dbdir, sock)
        rec["classification"] = "stale_socket"
        acted = reap([rec], dry_run=False)
        assert acted == []
        assert os.path.exists(dbdir)


# ── #4098: shared-tempdir marker-write hardening (CWE-377) ──────────

def test_stale_marker_write_never_follows_symlink(monkeypatch):
    """#4098 / CWE-377 / SEI CERT FIO21-C: the pre-rename marker write must
    never follow a symlink planted at the marker path.

    The candidate dir is discovered in a SHARED, world-writable tempdir
    (Linux `/tmp`, mode 1777), so its owner may be a different local uid than
    the reaper's. A plain `open(path, "w")` at `REAPER_OWNED_MARKER` FOLLOWS a
    symlink there, converting "write a marker" into "truncate any file the
    reaper's uid can write".

    The fixture is a decoy aged past the boot-cooldown guard, carrying a REAL
    dead socket AND a planted symlink at the marker path, with the tempdir
    redirected onto a scratch base — so the truncation is provably the marker
    write's and no abort at an earlier guard can explain it.

    Removed the `O_NOFOLLOW`/dir-fd guard (the pre-#4098 body: plain
    `open(..., "w")`) -> the symlink target is truncated to "reaper-owned\\n",
    i.e. this test reddens (verified by mutation).
    """
    from tortoise.embedded_reaper import (
        REAPER_OWNED_MARKER,
        STALE_QUARANTINE_SUFFIX,
        _is_ephemeral_dir,
        _run_sweep,
    )
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        target = base / "victim-writable-file.txt"
        target.write_text("ORIGINAL CONTENT\n")
        dbdir, _sock = _make_dead_pid_dir(base, name="tmpEVILXX")
        # THE ATTACK: the marker path is a symlink out of the candidate dir.
        (dbdir / REAPER_OWNED_MARKER).symlink_to(target)
        _backdate_dir(dbdir)  # past STALE_SOCKET_MIN_AGE_DEFAULT
        assert _is_ephemeral_dir(os.path.realpath(str(dbdir)),
                                 os.path.realpath(str(base))), \
            "fixture must be inside the ephemeral namespace — else the " \
            "refusal would be containment's, not the marker guard's"
        # No pgrep in the fixture: pass 2 is what must discover the decoy.
        # ⛔ MEASURED-zero, not a failed probe (#10757 P3): discover reads the
        # `_or_none` seam, so this is a COMPLETE census (a `None` here would
        # make it truncated and the assertion below would be about that
        # instead of about pass 2).
        monkeypatch.setattr(
            "tortoise.embedded_reaper._pgrep_redis_servers_or_none",
            lambda: [])
        with monkeypatch_tempdir(base):
            acted = _run_sweep(dry_run=False, batch_size=None,
                               sweep_pid_files=False)
        assert target.read_text() == "ORIGINAL CONTENT\n", \
            "reaper followed a planted marker symlink and truncated a file " \
            "outside the candidate dir (CWE-377)"
        # The hardened write must not leak the candidate either: the planted
        # entry is removed (never followed) and the dir is REAPED (not merely
        # renamed and left quarantined by a guard-7/8 abort).
        dbdir_real = os.path.realpath(str(dbdir))
        assert any(a.get("dbdir") == dbdir_real for a in acted), \
            "hardened marker write must still let the sweep reap the dir"
        assert not [p for p in base.iterdir()
                    if STALE_QUARANTINE_SUFFIX in p.name], \
            "the dir must be fully reaped, not left as a quarantine"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_marker_write_non_regular_occupant_fails_closed(monkeypatch):
    """#4098 adversarial class 2/3: an occupant that cannot be removed makes
    `_open_marker_no_follow` fail CLOSED — it must never return a non-regular
    fd, and the caller must abort the record rather than rename/rmtree.

    `os.unlink` is neutered so the planted symlink survives every attempt and
    the retry is exhausted; a DIRECTORY occupant is the other unremovable
    case. (The retry-exhaustion *outcome* is pinned end-to-end by
    `test_stale_marker_write_never_follows_symlink`; this test pins that the
    helper never follows and never hands back a non-regular fd.)
    """
    from tortoise.embedded_reaper import (
        REAPER_OWNED_MARKER,
        _open_marker_no_follow,
    )
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        victim = base / "victim.txt"
        victim.write_text("ORIGINAL\n")
        decoy = base / "tmpDECOY"
        decoy.mkdir()
        marker = decoy / REAPER_OWNED_MARKER
        dir_fd = os.open(str(decoy), os.O_RDONLY | os.O_DIRECTORY)
        try:
            # case 1: symlink that is re-planted through the neutered unlink
            marker.symlink_to(victim)
            monkeypatch.setattr(os, "unlink", lambda *a, **k: None)
            assert _open_marker_no_follow(dir_fd) is None
            assert victim.read_text() == "ORIGINAL\n"
            monkeypatch.undo()
            # case 2: a DIRECTORY occupant cannot be unlinked at all
            marker.unlink()
            marker.mkdir()
            assert _open_marker_no_follow(dir_fd) is None
            assert marker.is_dir()
        finally:
            os.close(dir_fd)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_marker_write_error_skips_one_record_not_the_sweep(monkeypatch):
    """#4098 review-cycle-1 P1 regression pin: a transient marker-write
    failure (ENOSPC) must skip THIS record and let the sweep continue — it
    must never propagate out of `reap()` (the remaining records include live
    orphans), and a later record in the same call must still be acted on.
    The pre-#4098 `with open(...)` had this isolation; the first cut of the
    dir_fd rewrite lost it.
    """
    from tortoise.embedded_reaper import reap
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        d1, s1 = _make_dead_pid_dir(base, name="tmpONE")
        d2, s2 = _make_dead_pid_dir(base, name="tmpTWO")
        _backdate_dir(d1)
        _backdate_dir(d2)
        real_write = os.write
        state = {"n": 0}

        def _poisoned_write(fd, data):
            state["n"] += 1
            if state["n"] == 1:
                raise OSError(28, "ENOSPC")
            return real_write(fd, data)

        monkeypatch.setattr(os, "write", _poisoned_write)
        monkeypatch.setattr("tortoise.embedded_reaper._real_gettempdir",
                            lambda: os.path.realpath(str(base)))
        acted = reap([_stale_record(d1, s1), _stale_record(d2, s2)],
                     dry_run=False)
        assert os.path.exists(str(d1)), \
            "the failed record must be left intact (retried next sweep)"
        assert not os.path.exists(str(d2)), \
            "a later record must still be reaped — the failure is per-record"
        assert [a.get("dbdir") for a in acted] == [str(d2)], acted
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_reaper_lock_never_follows_symlink(tmp_path):
    """#4098 / CWE-377: the singleton lock lives in the SHARED tempdir
    (`<tempdir>/.tortoise-reaper-<uid>/.reaper.lock`), so a symlink
    planted at the lock path must be REFUSED (ELOOP from O_NOFOLLOW) — the pre-#4098
    `open(path, "a")` truncated the symlink target."""
    from tortoise.embedded_reaper import _ReaperLock
    lock_dir = tmp_path / ".tortoise"
    lock_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("IMPORTANT\n")
    lock_path = lock_dir / ".reaper.lock"
    os.symlink(str(victim), str(lock_path))
    lock = _ReaperLock(str(lock_path))
    assert lock.acquire() is False, "a planted symlink must never be followed"
    assert victim.read_text() == "IMPORTANT\n", \
        "the lock open truncated the symlink target (CWE-377)"


def test_marker_write_never_truncates_a_planted_hardlink(tmp_path):
    """#4098 review: a HARDLINK planted at the marker name is a REGULAR file,
    so an `O_TRUNC` open would truncate a file outside the candidate dir. The
    `st_nlink == 1` gate refuses it; the attacker's LINK is removed (which
    never touches the victim's content) and a fresh marker is created — so
    the write succeeds against a NEW file and the victim is untouched."""
    from tortoise.embedded_reaper import _open_marker_no_follow
    victim = tmp_path / "victim.txt"
    victim.write_text("IMPORTANT\n")
    cand = tmp_path / "tmpCANDIDATE"
    cand.mkdir()
    planted = cand / ".reaper-owned"
    os.link(str(victim), str(planted))
    assert os.stat(str(victim)).st_nlink == 2
    dir_fd = os.open(str(cand), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = _open_marker_no_follow(dir_fd)
        assert fd is not None, "a fresh marker after unlinking the link"
        os.write(fd, b"reaper-owned\n")
        os.close(fd)
    finally:
        os.close(dir_fd)
    assert victim.read_text() == "IMPORTANT\n", \
        "the marker open truncated the hardlink target"
    assert os.stat(str(victim)).st_nlink == 1, "the attacker's link must be gone"
    assert planted.read_text() == "reaper-owned\n"


def test_reaper_lock_refuses_a_foreign_owned_lock_dir(tmp_path, monkeypatch):
    """#4098 review: the lock dir lives in the shared tempdir, so it may have
    been created by ANOTHER local uid. `exist_ok=True` + `fchmod` do not make
    that safe (the owner can chmod back and unlink/recreate the lock file,
    splitting the singleton flock across two inodes) — the dir must be OURS
    or `acquire()` fails closed."""
    from tortoise.embedded_reaper import _ReaperLock
    lock_dir = tmp_path / ".tortoise"
    lock_dir.mkdir()
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
    lock = _ReaperLock(str(lock_dir / ".reaper.lock"))
    assert lock.acquire() is False, "a foreign-owned lock dir must be refused"


def test_lock_holder_pid_never_follows_a_symlinked_lock_dir(
        tmp_path, monkeypatch):
    """#4098 review: `O_NOFOLLOW` alone protects the BASENAME, so a symlink
    planted at the lock DIR would still redirect the holder read
    (log spoofing) and could serve an unbounded file before `signal.alarm` is
    armed. The read is anchored on the dir fd and must return 'unknown'."""
    import tortoise.embedded_reaper as _R
    real_dir = tmp_path / "real-dot-tortoise"
    real_dir.mkdir()
    (real_dir / ".reaper.lock").write_text("4242")
    link = tmp_path / ".tortoise"
    link.symlink_to(real_dir, target_is_directory=True)
    monkeypatch.setattr(_R, "_LOCK_PATH", str(link / ".reaper.lock"))
    assert _R._lock_holder_pid() == "unknown"


def test_lock_holder_pid_ignores_a_foreign_owned_lock_dir(tmp_path, monkeypatch):
    """#4098 review: the holder read gated the lock FILE but not its DIR, so
    an attacker-owned dir holding a world-readable regular `.reaper.lock`
    still fed attacker-chosen text into the reaper log. Apply the same
    ownership gate `acquire()` uses."""
    import tortoise.embedded_reaper as _R
    lock_dir = tmp_path / f".tortoise-reaper-{os.geteuid()}"
    lock_dir.mkdir()
    (lock_dir / ".reaper.lock").write_text("4242")
    monkeypatch.setattr(_R, "_LOCK_PATH", str(lock_dir / ".reaper.lock"))
    # Sanity: with our real euid the holder IS read.
    assert _R._lock_holder_pid() == "4242"
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    assert _R._lock_holder_pid() == "unknown", \
        "a foreign-owned lock dir's contents are attacker-authored"


def test_lock_contention_is_silent(tmp_path, caplog, monkeypatch):
    """#4098 cycle-4 P2: the single `except OSError` around flock + seek +
    truncate + write + flush conflated CONTENTION with FAILURE. Contention is
    the ordinary case and must stay silent — a warning there fires on every
    concurrent run — while a real fault must be loud."""
    import logging

    import tortoise.embedded_reaper as er

    path = str(tmp_path / ".tortoise-reaper-x" / ".reaper.lock")
    holder, waiter = er._ReaperLock(path), er._ReaperLock(path)
    assert holder.acquire()
    try:
        with caplog.at_level(logging.WARNING, logger=er.logger.name):
            assert waiter.acquire() is False, "the second sweeper must not acquire"
        assert not [r for r in caplog.records if "reaper lock unavailable" in r.message], \
            "ordinary lock contention must NOT warn (it fires on every run)"
    finally:
        holder.release()


def test_lock_write_failure_is_loud_not_silent(tmp_path, caplog, monkeypatch):
    """#4098 cycle-4 P2: a full/read-only tempfs (ENOSPC/EDQUOT/EIO) fails in
    seek/truncate/write/flush, which the old single `except OSError` swallowed
    as if it were contention — a silent, permanent-looking disable."""
    import logging

    import tortoise.embedded_reaper as er

    path = str(tmp_path / ".tortoise-reaper-y" / ".reaper.lock")
    lock = er._ReaperLock(path)

    class _BadIO:
        def __init__(self, fh):
            self._fh = fh

        def __getattr__(self, name):
            return getattr(self._fh, name)

        def truncate(self, *a, **kw):
            raise OSError(28, "No space left on device")

    real_fdopen = os.fdopen
    monkeypatch.setattr(os, "fdopen", lambda fd, mode: _BadIO(real_fdopen(fd, mode)))
    with caplog.at_level(logging.WARNING, logger=er.logger.name):
        assert lock.acquire() is False, "a write failure must fail closed"
    assert any("cannot write the lock file" in r.message for r in caplog.records), \
        "a non-contention fault must be loud, not mistaken for contention"
    assert lock._fh is None


def test_lock_flock_failure_is_loud_not_silent(tmp_path, caplog, monkeypatch):
    """#4098 cycle-5: covers the `cannot take the lock` branch — a flock
    failure that is NOT contention (EINTR/EIO) must be loud. Previously the
    single handler reported it as if another sweeper held the lock."""
    import fcntl
    import logging

    import tortoise.embedded_reaper as er

    lock = er._ReaperLock(str(tmp_path / ".tortoise-reaper-z" / ".reaper.lock"))

    def _boom(*_a, **_kw):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(fcntl, "flock", _boom)
    with caplog.at_level(logging.WARNING, logger=er.logger.name):
        assert lock.acquire() is False, "a flock fault must fail closed"
    assert any("cannot take the lock" in r.message for r in caplog.records), \
        "a non-contention flock failure must be loud"
    assert lock._fh is None


def test_reaper_lock_holder_pid_never_blocks_on_fifo(tmp_path, monkeypatch):
    """#4098 cycle-2 P1: `_lock_holder_pid()` is evaluated in `main()` BEFORE
    `signal.alarm(timeout)` is armed, so a FIFO planted at the lock path must
    not block it — `open(FIFO, O_RDONLY)` without `O_NONBLOCK` hung reaper
    startup forever with the watchdog disabled. A non-regular path is not the
    lock this module wrote -> "unknown"."""
    import tortoise.embedded_reaper as er
    fifo = tmp_path / ".reaper.lock"
    os.mkfifo(str(fifo))
    monkeypatch.setattr(er, "_LOCK_PATH", str(fifo))
    assert er._lock_holder_pid() == "unknown"


@pytest.mark.timeout(30)
def test_reaper_lock_symlinked_dir_is_not_chmodded(tmp_path):
    """#4098 cycle-2 P2: `os.chmod` FOLLOWS a symlink (Linux has no lchmod),
    so tightening a pre-existing lock DIR must not run on the
    path — a planted symlink reached the mode change before the O_NOFOLLOW
    gate. The dir is opened O_NOFOLLOW first and tightened through the fd."""
    from tortoise.embedded_reaper import _ReaperLock
    victim = tmp_path / "victimdir"
    victim.mkdir()
    os.chmod(str(victim), 0o755)
    lock_dir = tmp_path / ".tortoise"
    os.symlink(str(victim), str(lock_dir))
    lock = _ReaperLock(str(lock_dir / ".reaper.lock"))
    assert lock.acquire() is False, "a symlinked lock dir must be refused"
    assert (os.stat(str(victim)).st_mode & 0o777) == 0o755, \
        "the planted symlink redirected a chmod onto an unrelated dir"


# ── #4299: the refusal reports a VERIFIED holder, never a raw record ──
#
# The singleton lock is a `flock`, so it cannot go stale; the refusal's defect
# is that it never identified the holder (a raw read of the mutable record file
# was printed as "reaper already running (PID N)"). `lock_holder_verdict` is
# the decision that replaces that read, and these tests pin it: a pid is
# presented as the holder only when it is ALIVE and its start time MATCHES
# (pid recycling) — otherwise the refusal says the record is stale or
# unverifiable. Every probe is a parameter, so the decision is exercised with
# fakes, never by killing a live process.


def _verdict(record, *, alive=(), starts=None, commands=None):
    """`lock_holder_verdict` on fakes: the seam this module's callers use."""
    import tortoise.embedded_reaper as er
    alive, starts = set(alive), starts or {}
    commands = commands or {}
    return er.lock_holder_verdict(
        record,
        is_alive=lambda pid: pid in alive,
        start_time_of=lambda pid: starts.get(pid),
        command_of=lambda pid: commands.get(pid, ""),
    )


_REAPER_CMD = "/x/.venv/bin/python -m tortoise.embedded_reaper --no-dry-run"
_PYTEST_CMD = "/y/.venv/bin/python -m pytest tests/test_reaper.py"


def test_holder_kind_checks_the_runner_before_the_module_marker():
    """A pytest argv that MENTIONS `embedded_reaper` is a test session.

    #4299: the kinds are ordered, and the order matters. Testing the module
    marker first would classify `python -m pytest tests/test_embedded_reaper.py`
    (or `-k embedded_reaper`) as a running SWEEP — and `main()` exits 0 for a
    `live-reaper` holder, so the fire would record as success while a test
    session held the lock and nothing was swept.
    """
    import tortoise.embedded_reaper as er
    for cmd in ("/y/.venv/bin/python -m pytest tests/test_embedded_reaper.py",
                "/y/.venv/bin/python -m pytest -k embedded_reaper tests/",
                "/y/.venv/bin/py.test -q"):
        assert er._holder_kind(cmd) == "test session", cmd
    assert er._holder_kind(_REAPER_CMD) == "reaper"
    assert er._holder_kind("/x/bin/python3.12") == "python3.12"
    assert er._holder_kind("") == "process"


def test_lock_holder_verdict_verifies_a_live_reaper():
    """A live pid whose start time matches IS the holder — and is named."""
    v = _verdict("pid=111\nstart=1000.0\n", alive=[111],
                 starts={111: 1000.5}, commands={111: _REAPER_CMD})
    assert v.state == "live-reaper" and v.verified and v.pid == 111
    assert "already running" in v.describe()


def test_lock_holder_verdict_names_a_live_non_reaper_holder():
    """#4473 measured this holder: a pytest session, not a reaper.

    The refusal must say so — calling every holder a reaper is the misreport
    that made ordinary contention read as a wedged reaper.
    """
    v = _verdict("pid=222\nstart=2000.0\n", alive=[222],
                 starts={222: 2000.0}, commands={222: _PYTEST_CMD})
    assert v.state == "live-other" and v.kind == "test session" and v.verified
    assert "already running" not in v.describe()
    assert "not stale" in v.describe()


def test_lock_holder_verdict_never_names_a_dead_pid_as_the_holder():
    """A DEAD recorded pid is never the holder.

    The caller only asks after `flock` was refused, so a dead pid in the
    record proves the record does not describe the holder: it must not be
    reported as the running reaper.
    """
    v = _verdict("pid=999\nstart=1000.0\n", alive=[], starts={})
    assert v.state == "stale-record" and not v.verified
    assert "already running" not in v.describe()
    assert "not alive" in v.describe()


def test_lock_holder_verdict_rejects_a_recycled_pid():
    """An ALIVE pid whose start time differs is a recycled number, not the holder."""
    v = _verdict("pid=111\nstart=500.0\n", alive=[111],
                 starts={111: 1000.0}, commands={111: _REAPER_CMD})
    assert v.state == "stale-record" and not v.verified
    assert "recycled" in v.describe()


def test_lock_holder_verdict_rejects_a_pid_only_legacy_record():
    """A record with no `start=` line is not verifiable — never a holder.

    That form is exactly what a fossil looks like (`acquire()` writes the
    start time now), so it must not be trusted just because the pid is alive.
    """
    v = _verdict("4242", alive=[4242], starts={4242: 7.0})
    assert v.state == "unknown" and not v.verified
    assert "cannot be verified" in v.describe()


def test_lock_holder_verdict_has_no_age_input():
    """#4299: the verdict takes NO clock and NO record mtime.

    An age bound was considered and deliberately rejected: a held flock
    already proves the holder is alive and `(pid, start)` identifies it, so an
    age clause can only ever fire on the TRUE holder — reporting it as
    "stale", which is the #4299 misdiagnosis re-introduced. No safe constant
    exists either (`--timeout` is unbounded; the suite-end sweep runs past its
    own budget by design), and the wedged-holder case is exactly when the
    operator most needs the true pid.

    The removal is bound by the SIGNATURE: an age gate needs an input (a
    clock, a record mtime, or a module bound), and adding any of them turns
    this red.
    """
    import inspect

    import tortoise.embedded_reaper as er
    params = set(inspect.signature(er.lock_holder_verdict).parameters)
    assert params == {"record", "is_alive", "start_time_of", "command_of"}, params
    assert not hasattr(er, "LOCK_RECORD_MAX_AGE_S"), \
        "no record-age bound may exist: it can only misfire on the true holder"
    # ...and a live, identity-matched holder is verified.  This is the one case
    # an age clause would have broken, so it is asserted directly.
    v = _verdict("pid=111\nstart=1000.0\n", alive=[111],
                 starts={111: 1000.0}, commands={111: _REAPER_CMD})
    assert v.verified and v.state == "live-reaper"


def test_lock_holder_verdict_reports_an_unreadable_start_as_unverified():
    """Cannot read the live start time -> cannot verify -> not a holder."""
    v = _verdict("pid=111\nstart=1000.0\n", alive=[111], starts={})
    assert v.state == "unknown" and not v.verified
    assert "unreadable" in v.describe()


def test_lock_holder_verdict_reports_a_missing_record_as_unverified():
    for record in (None, "", "not-a-record", "pid=abc\n"):
        v = _verdict(record)
        assert v.state == "unknown" and not v.verified, record


def test_lock_holder_verdict_rejects_a_non_finite_or_unparsable_start():
    """A bad `start=` must never become a VERIFIED holder (#4299 review, cycle 1).

    Two guards here had NO test — removing either left the whole suite green
    (found by mutation testing, S1/S3):

      * ``float(start_raw)`` raising: `start=abc` must return ``None``, not
        propagate a `ValueError` out of the REFUSAL path, which runs before
        `signal.alarm(timeout)` is armed — a malformed record would replace a
        clean refusal with a traceback.
      * ``math.isfinite(start)``: a non-finite start must NOT be treated as a
        matching start. ``abs(anything - nan) > 2.0`` is **False**, so without
        the guard `start=nan` falls through to the live-holder branch and is
        reported as ``verified`` — a FAIL-OPEN confidence claim, the same trap
        `_owner_records` documents from the #3599 review (`1e400` -> inf
        takes the identical path).
    """
    import tortoise.embedded_reaper as er
    for record in ("pid=5\nstart=abc\n", "pid=5\nstart=nan\n",
                   "pid=5\nstart=inf\n", "pid=5\nstart=-inf\n",
                   "pid=5\nstart=1e999\n"):
        assert er._parse_lock_record(record) is None, record
        v = _verdict(record, alive=[5], starts={5: 1.0},
                     commands={5: _REAPER_CMD})
        assert v.state == "unknown" and not v.verified, record


def test_lock_holder_verdict_rejects_an_unparsable_or_nonpositive_pid():
    """The parser is TOTAL: a record it cannot read returns None, never raises.

    #4299 review cycle 1 (P1, found independently by two reviewers):
    `pid_raw.isdigit()` is True for non-decimal Unicode digits (`²`, `①`) that
    `int()` rejects — the exact trap `_owner_records` documents — so the
    pre-fix parser raised `ValueError: invalid literal for int()` from the
    refusal path. `pid<=0` is the sibling guard: `os.kill(0, 0)` succeeds
    against the caller's own process group (#3599), so `pid=0` can never be a
    holder.

    Cycle 2 added the OTHER half of the gate: a guarded `int()` alone accepts
    `+5` and `5_0`, forms no writer emits, so the pid must be ASCII DECIMAL
    digits (`isascii() and isdigit()`), with the guarded `int()` kept as the
    totality backstop.

    BOTH halves of that gate are bound here, and each catches a different set:
    `\u0665`/`\uff15` are `isdigit()`-True NON-ASCII decimals that `int()`
    parses happily (so `isascii()` is load-bearing, not decoration), while
    `+5`/`5_0` are admitted by `int()` and rejected by `isdigit()`.
    """
    import tortoise.embedded_reaper as er
    for record in ("pid=\u00b2\nstart=1.0\n", "\u00b2", "pid=\u2460\nstart=1.0\n",
                   "pid=\u0665\nstart=1.0\n", "pid=\uff15\nstart=1.0\n",
                   "pid=0\nstart=1.0\n", "pid=-1\nstart=1.0\n",
                   "pid=+5\nstart=1.0\n", "pid=5_0\nstart=1.0\n",
                   "pid=0x5\nstart=1.0\n"):
        assert er._parse_lock_record(record) is None, record
        v = _verdict(record, alive=[0, 1], starts={0: 1.0, 1: 1.0})
        assert v.state == "unknown" and not v.verified, record


def test_lock_holder_verdict_is_total_for_a_pid_beyond_the_int_limit():
    """#4299: the guarded `int()` is the backstop that keeps the parse TOTAL.

    `isascii() and isdigit()` admit a pid of ANY length, and CPython's
    int-string conversion RAISES above ~4300 digits — so the `try/except` is
    load-bearing for totality, not decoration: removing it reddens THIS test
    while every other parser test stays green.

    (The `isascii()` half of the gate is bound separately, by
    `test_lock_holder_verdict_rejects_an_unparsable_or_nonpositive_pid`: the
    non-ASCII DECIMAL digits `\u0665`/`\uff15` are `isdigit()`-True and `int()`
    parses them to 5, so without `isascii()` they parse to a pid taken from a
    record this module did not write — the defect #4299 removes.)

    It cannot arrive through `_lock_record_read()` (which caps the read at 128
    bytes), so this pins the contract for a direct call rather than an input
    reachable in production. The assertion is the CONTRACT (never raise), not
    the interpreter's limit: with `PYTHONINTMAXSTRDIGITS=0` a huge pid parses,
    so demanding `None` would pin the environment instead of the behaviour.
    """
    import tortoise.embedded_reaper as er
    parsed = er._parse_lock_record("pid=" + "1" * 4301 + "\nstart=1.0\n")
    assert parsed is None or parsed[1] == 1.0, parsed


def test_lock_holder_verdict_pins_the_start_tolerance_boundary():
    """#4299 review, cycle 2: the 2s boundary itself is pinned.

    Mutating `abs(live_start - start) > _LOCK_START_TOLERANCE` to `>=` left the
    whole suite green (every other case differs by 0.0 / 0.5 / 500s), so which
    side of the boundary counts as the holder was unpinned. The tolerance
    exists because `ps -o lstart=` has 1s resolution, so two reads of the SAME
    process can differ by up to that — a difference of exactly 2.0 must still
    be the holder (`>` and not `>=`). The other side would report a LIVE
    holder's record as "stale", which is the #4299 misdiagnosis re-introduced.
    """
    import tortoise.embedded_reaper as er
    tol = er._LOCK_START_TOLERANCE
    assert tol == 2.0, "the 2s tolerance is tied to `ps -o lstart=`'s 1s resolution"
    for delta, state in ((0.0, "live-reaper"), (1.999, "live-reaper"),
                         (tol, "live-reaper"), (tol + 0.001, "stale-record")):
        v = _verdict("pid=7\nstart=1000.0\n", alive=[7],
                     starts={7: 1000.0 + delta}, commands={7: _REAPER_CMD})
        assert v.state == state, f"delta={delta} -> {v.state}, expected {state}"


def test_the_verdict_uses_the_real_probes_it_is_wired_to(monkeypatch):
    """#4299 review, cycle 2: `_lock_holder_verdict()`'s WIRING is pinned.

    The pure decision is tested with fakes, but NOTHING asserted that the
    production wrapper passes the REAL probes to it. Breaking the wiring
    (`start_time_of=lambda pid: None`, i.e. it can never verify anything) left
    the whole suite green, because every remaining real-probe test accepts the
    honest `unknown` pole — so the VERIFIED path could silently stop
    verifying. Pin the wiring where it cannot flake: the record, the live start
    time, and the command line all come through the module's own seams, so no
    real `ps` timeout decides the assertion.

    This is also why the two CLI tests may stay classification-independent:
    the verified pole is bound end to end of the DECISION here
    (`_lock_record_read` -> `_process_start_time` -> `_cmdline` -> verdict),
    while the holder KIND stays pinned by its explicit-argv unit test.
    """
    import tortoise.embedded_reaper as er
    monkeypatch.setattr(er, "_lock_record_read",
                        lambda: f"pid={os.getpid()}\nstart=4242.0\n")
    monkeypatch.setattr(er, "_process_start_time", lambda pid: 4242.0)
    monkeypatch.setattr(er, "_cmdline", lambda pid: _REAPER_CMD)
    v = er._lock_holder_verdict()
    assert v.state == "live-reaper" and v.verified, v.describe()
    assert v.pid == os.getpid(), v.describe()
    # The same wiring must report a NON-reaper holder as one...
    monkeypatch.setattr(er, "_cmdline", lambda pid: _PYTEST_CMD)
    assert er._lock_holder_verdict().state == "live-other"
    # ...and a start time it cannot read as UNVERIFIABLE, never as the holder.
    monkeypatch.setattr(er, "_process_start_time", lambda pid: None)
    assert er._lock_holder_verdict().state == "unknown"
    # A record it cannot read at all is the honest `unknown` pole too.
    monkeypatch.setattr(er, "_lock_record_read", lambda: None)
    assert er._lock_holder_verdict().state == "unknown"


def test_a_start_time_probe_failure_never_fails_the_lock(tmp_path, monkeypatch):
    """#4299 review, cycle 2: the DIAGNOSTIC probe must never break the LOCK.

    `acquire()` wraps `_process_start_time` in `except Exception` ("never fail
    the LOCK over a diagnostic") — a guard with NO test: replacing it with a
    bare call left the suite green, so a `ps` failure would escape `acquire()`
    (whose contract is return-False-never-raise) and take the reaper down
    instead of degrading to the pid-only record.
    """
    import tortoise.embedded_reaper as er

    def _boom(pid):
        raise RuntimeError("ps blew up")

    monkeypatch.setattr(er, "_process_start_time", _boom)
    path = str(tmp_path / f".tortoise-reaper-{os.geteuid()}" / ".reaper.lock")
    monkeypatch.setattr(er, "_LOCK_PATH", path)
    lock = er._ReaperLock(path)
    assert lock.acquire() is True, "a probe fault must not fail the lock"
    try:
        assert er._parse_lock_record(er._lock_record_read()) == (os.getpid(), None), (
            "an unreadable start degrades to the pid-ONLY record, never to a "
            "wrong pid")
        # ...and that record is reported as UNVERIFIABLE, not as a holder.
        # (No probe runs: the verdict returns at the `start is None` check.)
        assert er._lock_holder_verdict().state == "unknown"
    finally:
        lock.release()


def test_the_lock_resolves_the_start_time_before_taking_the_flock(
        tmp_path, monkeypatch):
    """#4299: the wrong-holder race fix IS the ORDER — start time, then flock.

    The record must be rewritten in the microseconds after `flock` returns, so
    a `ps` call (up to its 2s timeout on a loaded box) must not sit in that
    window; if it does, a contender refused in the gap reads the PREVIOUS
    holder's complete record and names that still-live process as the holder.

    #4299 review cycle 1: this ordering was bound by NO test — moving the
    resolution back after the flock left the suite green, because the fossil
    test only asserts the fields are PRESENT, which both orderings satisfy.
    Bind the ORDER itself, over the seam.
    """
    import fcntl as _fcntl

    import tortoise.embedded_reaper as er
    order = []
    monkeypatch.setattr(
        er, "_process_start_time",
        lambda pid: (order.append("start"), 1234.5)[1])
    real_flock = _fcntl.flock

    def _flock(*args, **kwargs):
        order.append("flock")
        return real_flock(*args, **kwargs)

    monkeypatch.setattr(_fcntl, "flock", _flock)
    path = str(tmp_path / f".tortoise-reaper-{os.geteuid()}" / ".reaper.lock")
    monkeypatch.setattr(er, "_LOCK_PATH", path)
    lock = er._ReaperLock(path)
    assert lock.acquire()
    try:
        assert order == ["start", "flock"], (
            "the holder's start time must be resolved BEFORE the flock is "
            "taken: a `ps` call in the post-flock window is the "
            "wrong-holder race (#4299)")
        parsed = er._parse_lock_record(er._lock_record_read())
        assert parsed is not None and parsed[0] == os.getpid()
        assert parsed[1] == 1234.5, "the PRE-flock start time is what is stored"
    finally:
        lock.release()


def test_lock_record_text_round_trips_pid_and_start():
    """`_lock_record_text` -> `_parse_lock_record` preserves both fields."""
    import tortoise.embedded_reaper as er
    text = er._lock_record_text(4242, 1759876800.0)
    assert er._parse_lock_record(text) == (4242, 1759876800.0)
    # A start time that could not be read is written pid-only (and is then
    # reported as unverifiable, never as a verified holder).
    assert er._parse_lock_record(er._lock_record_text(4242, None)) == (4242, None)


def test_reaper_lock_distinguishes_a_refusal_from_contention(tmp_path):
    """#4299: a `_refuse()` fault must not read as "another sweeper holds it".

    `acquire()` returns False for both, but only the contention case has a
    live holder; the refusal case (foreign-owned dir, FIFO at the lock path,
    write/flock fault) means NO lock was ever taken and must be reported as a
    fault — `main()` keys on `refusal` for exactly that.
    """
    import tortoise.embedded_reaper as er
    path = str(tmp_path / ".tortoise-reaper-a" / ".reaper.lock")
    holder, waiter = er._ReaperLock(path), er._ReaperLock(path)
    assert holder.acquire()
    try:
        assert waiter.acquire() is False
        assert waiter.refusal is None, "contention is not a fault"
    finally:
        holder.release()
    fifo_dir = tmp_path / ".tortoise-reaper-b"
    fifo_dir.mkdir()
    os.mkfifo(str(fifo_dir / ".reaper.lock"))
    bad = er._ReaperLock(str(fifo_dir / ".reaper.lock"))
    assert bad.acquire() is False
    # The exact reason is platform-dependent (macOS refuses at `fdopen`,
    # Linux at the `S_ISREG` check); what must hold is that it is a FAULT.
    assert bad.refusal, "a non-regular lock path is a fault, not contention"
    # A later contention attempt on the SAME object clears the stale fault
    # marker. It must be the object that already FAULTED: a fresh `_ReaperLock`
    # gets `refusal = None` from `__init__`, so asserting on one pins only
    # "contention does not set a fault" and leaves `acquire()`'s
    # `self.refusal = None` reset unbound (#4299 review, cycle 2 — a mutation
    # deleting that line left the whole suite green).
    fifo_dir2 = tmp_path / ".tortoise-reaper-c"
    holder2 = er._ReaperLock(str(fifo_dir2 / ".reaper.lock"))
    assert holder2.acquire()
    try:
        bad.path = holder2.path
        assert bad.acquire() is False and bad.refusal is None, (
            "a later contention attempt on the previously faulted object must "
            "clear the stale fault marker — `acquire()` resets `refusal`")
    finally:
        holder2.release()


def test_reaper_main_reports_contention_and_refusal_by_exit_code(
        monkeypatch, tmp_path, caplog):
    """#4299's exit-code semantics, at the `main()` seam.

    Exit 0 only when a VERIFIED sweep holds the lock (the drain is being
    served and this fire correctly yielded). A live NON-reaper holder, an
    unverifiable holder, or a `_refuse()` fault means nothing swept — the
    vacuous `return 0` the issue's own table cites as evidence the schedule
    "worked" while 1219 fires drained nothing.

    A `_refuse()` fault is NOT contention: no lock was ever taken, so the
    refusal must not be reported as a held lock at all.
    """
    import logging

    import tortoise.embedded_reaper as er

    def _verdict_is(state):
        monkeypatch.setattr(
            er, "_lock_holder_verdict",
            lambda: er.LockHolder(state, 7, "test session", "because"))

    def _contended(self):
        self.refusal = None
        return False

    monkeypatch.setattr(er._ReaperLock, "release", lambda self: None)

    monkeypatch.setattr(er._ReaperLock, "acquire", _contended)
    _verdict_is("live-reaper")
    assert _reaper_main(["--no-dry-run", "--timeout", "5"]) == 0, \
        "a verified sweep holding the lock means the fire did its job"
    _verdict_is("live-other")
    assert _reaper_main(["--no-dry-run", "--timeout", "5"]) == 1
    _verdict_is("unknown")
    assert _reaper_main(["--no-dry-run", "--timeout", "5"]) == 1

    def _refused(self):
        self.refusal = "the lock directory is not owned by this uid"
        return False

    def _must_not_be_consulted():
        raise AssertionError(
            "a `_refuse()` fault must not be reported as a held lock: no lock "
            "was taken, so there is no holder to describe (#4299)")

    monkeypatch.setattr(er._ReaperLock, "acquire", _refused)
    monkeypatch.setattr(er, "_lock_holder_verdict", _must_not_be_consulted)
    with caplog.at_level(logging.WARNING, logger=er.logger.name):
        caplog.clear()   # drop the contention-case records asserted above
        assert _reaper_main(["--no-dry-run", "--timeout", "5"]) == 1, \
            "a fault that skipped the sweep must not report success"
    assert not any("HELD (kernel flock)" in r.message for r in caplog.records), \
        "a refusal path must not claim the lock is held"


def test_a_fossil_record_does_not_block_the_next_sweep(tmp_path, monkeypatch):
    """#4299: the lock is reclaimed by the KERNEL, not by validating the record.

    A record naming a dead pid with no holder at all is not a lock — the next
    acquire succeeds (flock is free) and rewrites the record with its own
    pid AND start time, so the fossil cannot mislead the next reader either.

    The start time is bound OVER THE SEAM. The record's `start=` comes from the
    holder's own `ps -o lstart=` probe, which returns ``None`` on a 2s timeout
    on a loaded host (#4299 review, cycle 2) — so asserting ``start is not
    None`` against the real probe would red on a GREEN commit. Pin what the
    holder RESOLVES and assert the record carries exactly that.
    """
    import tortoise.embedded_reaper as er
    path = str(tmp_path / f".tortoise-reaper-{os.geteuid()}" / ".reaper.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("pid=999999\nstart=1.0\n")   # a fossil: no holder
    monkeypatch.setattr(er, "_LOCK_PATH", path)
    monkeypatch.setattr(er, "_process_start_time", lambda pid: 1234.5)
    lock = er._ReaperLock(path)
    assert lock.acquire() is True, "a fossil record must not be a lock"
    try:
        text = er._lock_record_read()
        parsed = er._parse_lock_record(text)
        assert parsed is not None, text
        pid, start = parsed
        assert pid == os.getpid() and start == 1234.5, (
            "the new holder must record pid AND the start time it resolved "
            "BEFORE the flock (#4299)")
        verdict = er._lock_holder_verdict()
        # The record now carries OUR identity — the fossil's dead pid is gone.
        # Asserted classification-independently, because `_holder_kind` is a
        # heuristic over the holder's argv and this test must not pin a probe:
        # a `ps` timeout would yield the honest `unknown` pole, and an xdist
        # worker's argv carries no `pytest` (#4299 review, cycle 1). The
        # classification itself is pinned by
        # `test_holder_kind_checks_the_runner_before_the_module_marker` with an
        # explicit argv. What must hold here: the fossil never survives — OUR
        # pid is the recorded one and it is not read as a stale record.
        assert verdict.state != "stale-record", verdict.describe()
        assert verdict.pid == os.getpid(), verdict.describe()
    finally:
        lock.release()


def test_cli_refusal_never_names_a_dead_recorded_pid(monkeypatch):
    """An unverifiable holder must not be presented as the running reaper.

    Reproduces the condition the refusal cannot rule out deterministically: a
    live holder whose RECORD names a pid that is gone. The refusal must call
    the record stale — never print "already running (PID <dead>)" — and must
    not exit 0.
    """
    from tortoise.embedded_reaper import _ReaperLock
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    lock = _ReaperLock()
    assert lock.acquire(), "could not acquire lock for test"
    try:
        # The fossil: the record names a pid that is gone (and a start time
        # that could not match it), while THIS live process holds the flock.
        with open(lock.path, "w") as fh:
            fh.write(f"pid={gone.pid}\nstart=1.0\n")
        rc, out, err = _run_cli("--no-dry-run", "--timeout", "60", timeout=60)
        text = out + err
        assert rc == 1, f"a refusal that swept nothing must not exit 0 (rc={rc})"
        assert "already running" not in text.lower(), text
        assert f"already running (PID {gone.pid})" not in text, text
        assert "stale" in text and "not alive" in text, text
    finally:
        lock.release()


def test_open_marker_no_follow_replaces_fifo_without_blocking(tmp_path):
    """#4098 in-scope class 3: a FIFO at the marker path must not block the
    write (`O_NONBLOCK`) — it is removed and replaced by a regular file."""
    import stat as _stat

    from tortoise.embedded_reaper import (
        REAPER_OWNED_MARKER,
        _open_marker_no_follow,
    )
    decoy = tmp_path / "tmpFIFO"
    decoy.mkdir()
    marker = decoy / REAPER_OWNED_MARKER
    os.mkfifo(str(marker))
    dir_fd = os.open(str(decoy), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = _open_marker_no_follow(dir_fd)
        assert fd is not None, "a FIFO occupant must be replaced, not block"
        assert _stat.S_ISREG(os.fstat(fd).st_mode)
        os.write(fd, b"reaper-owned\n")
        os.close(fd)
    finally:
        os.close(dir_fd)
    assert not os.path.islink(str(marker))
    assert marker.read_text() == "reaper-owned\n"


# ── #1383: pipeline integration — quarantine sweep (plan Task 4) ─────

def test_discover_skips_quarantine_dirs():
    """Plan-review P1: discover pass 2 must skip *.reaper-stale-* dirs —
    they are reaper-owned and handled exclusively by the quarantine sweep.
    Without the skip, a guard-7-preserved LIVE server in a quarantine dir
    would classify 'candidate' next sweep and be killed."""
    from tortoise.embedded_reaper import discover
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        _backdate_dir(dbdir)
        dbdir_real = os.path.realpath(str(dbdir))
        q = dbdir_real + ".reaper-stale-777"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        found = discover()
        assert all(str(dbdir) not in s.get("dbdir", "") for s in found)
        assert all(".reaper-stale-" not in s.get("dbdir", "") for s in found)


def test_phase1_probe_missing_socket_undetermined():
    """#1383: a vanished socket (mid-startup) fails closed to
    'undetermined' — never 'stale_socket' (which licenses removal)."""
    from tortoise.embedded_reaper import phase1_probe
    with _stale_dir_env() as (dbdir, sock):
        os.remove(sock)
        rec = {"pid": 99999999, "socket_path": sock,
               "dbdir": str(dbdir), "classification": "candidate"}
        assert phase1_probe(rec)["classification"] == "undetermined"


def test_reap_phase1_stale_socket_end_to_end():
    """discover() -> phase1_probe -> reap() removes a dead-pid leftover dir."""
    from tortoise.embedded_reaper import discover, phase1_probe, reap
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        _backdate_dir(dbdir)
        dbdir_real = os.path.realpath(str(dbdir))
        found = discover()
        matches = [s for s in found if dbdir_real in s.get("dbdir", "")]
        assert matches and matches[0]["classification"] == "stale_socket"
        resolved = phase1_probe(matches[0])
        assert resolved["classification"] == "stale_socket"
        acted = reap([resolved], dry_run=False)
        assert any(a["dbdir"] == dbdir_real for a in acted)
        assert not os.path.exists(dbdir)


def test_run_sweep_removes_stale_socket_record(monkeypatch):
    """_run_sweep (the conftest/CLI entry) reaps stale_socket records.
    sweep_pid_files=False so the test never touches ~/.tortoise; wrapped in
    monkeypatch_tempdir so the quarantine sweep stays inside the test tree."""
    from tortoise.embedded_reaper import _run_sweep
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(dbdir.parent / "locks"))
        monkeypatch.setattr(
            "tortoise.embedded_reaper.discover",
            lambda jobs=1, **kw: [_stale_record(dbdir, sock)])
        acted = _run_sweep(dry_run=False, batch_size=None, only_safe=True,
                           sweep_pid_files=False)
        assert any(a.get("dbdir") == str(dbdir) for a in acted)
        assert not os.path.exists(dbdir)


def test_run_sweep_live_quarantine_not_killed():
    """Plan-review P1 pin: a guard-7 live quarantine dir must NOT be killed
    or deleted by a full _run_sweep — the quarantine is reaper-owned."""
    from tortoise.embedded_reaper import _run_sweep
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        _backdate_dir(dbdir)
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-888"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        # A live listener bound on the moved socket (server moved with the dir)
        moved_sock = os.path.join(q, "redis.socket")
        os.remove(moved_sock)  # macOS bind() refuses to overwrite a stale file
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(moved_sock)
        srv.listen(1)
        try:
            acted = _run_sweep(dry_run=False, batch_size=None, only_safe=True,
                               sweep_pid_files=False)
            assert os.path.exists(q), "live quarantine must be kept"
            assert not any(a.get("dbdir") == str(q) for a in acted)
        finally:
            srv.close()


def test_run_sweep_pass1_live_server_in_quarantine_not_killed(monkeypatch):
    """Cycle-2 P2-2 pin: a pgrep-able LIVE server whose dir was renamed to
    quarantine is re-discovered by pass 1 at its ORIGINAL (now-gone)
    cmdline path. With the known_pid pass-through it classifies 'candidate'
    — safety depends on reap()'s CLIENT LIST failing closed on the moved
    socket (FileNotFoundError). Pins the interplay so a future
    retry-widening can't convert it into a wrongful kill."""
    from tortoise.embedded_reaper import _run_sweep, _classify_dir  # noqa: I001
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-900"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        # A live listener on the MOVED socket (server moved with its dir)
        moved_sock = os.path.join(q, "redis.socket")
        os.remove(moved_sock)  # macOS bind() refuses to overwrite a stale file
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(moved_sock)
        srv.listen(1)
        live_pid = 42424242
        # Make ONLY the fake live pid 'alive' (all real pids report dead).
        monkeypatch.setattr("tortoise.embedded_reaper._pid_alive",
                            lambda pid: pid == live_pid)
        # #1642 FIX 5: the fake live pid stands in for a real pgrep'd
        # redis-server (a live non-redis pid would classify recycled -
        # stale_socket instead of the dangerous candidate shape).
        monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                            lambda pid: pid == live_pid)
        monkeypatch.setattr("tortoise.embedded_reaper._socket_dir_from_cmdline",
                            # #3767: REALPATH'd — production returns a
                            # canonical path and `_has_ownership_claim`'s
                            # absent-dir arm compares it against the
                            # already-canonical `dbdir_real`. A raw
                            # `/var/...` here never matches `/private/var/...`
                            # on macOS, so the ownership claim refused and
                            # the record classified 'protected' instead of
                            # the 'candidate' shape this test pins.
                            lambda pid: os.path.realpath(str(dbdir)))
        # ⛔ The `_or_none` seam `discover` actually reads (#10757 P3).
        monkeypatch.setattr(
            "tortoise.embedded_reaper._pgrep_redis_servers_or_none",
            lambda: [live_pid])
        try:
            rec = _classify_dir(str(dbdir), sock, known_pid=live_pid)
            assert rec["classification"] == "candidate"  # the dangerous shape
            acted = _run_sweep(dry_run=False, batch_size=None,
                               only_safe=False, sweep_pid_files=False)
            # reap()'s CLIENT LIST fails closed on the moved socket -> no
            # kill, and the quarantine sweep keeps the live dir (live probe)
            assert os.path.exists(q), "live quarantine must survive the sweep"
            assert not any(a.get("pid") == live_pid for a in acted)
        finally:
            srv.close()


def test_run_sweep_combined_quarantine_and_pid_files(monkeypatch):
    """One _run_sweep performs BOTH the quarantine sweep and the index-pid
    sweep; both classes appear in acted (regression guard)."""
    from tortoise.embedded_reaper import _run_sweep
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        _backdate_dir(dbdir)
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-999"
        os.rename(dbdir, q)  # dead quarantine -> removed
        _mark_quarantine(q)
        locks = dbdir.parent / "locks"
        locks.mkdir()
        stale_pid = locks / "index-crashed.pid"
        stale_pid.write_text("999999999 0\n")
        old = time.time() - 120
        os.utime(stale_pid, (old, old))
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(locks))
        monkeypatch.setattr("tortoise.embedded_reaper.discover", lambda jobs=1, **kw: [])
        acted = _run_sweep(dry_run=False, batch_size=None, only_safe=True)
        classes = {a.get("classification") for a in acted}
        assert "stale_quarantine" in classes
        assert "stale_pid_file" in classes
        assert not os.path.exists(q)
        assert not stale_pid.exists()


def test_cli_json_emits_stale_socket_shape(monkeypatch):
    """S9: the CLI --json contract carries the new classification + path
    keys for stale actions. Reaper lock monkeypatched so a dev-box cron
    reaper can't make the test non-hermetic (cycle 2)."""
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(dbdir.parent / "locks"))
        monkeypatch.setattr("tortoise.embedded_reaper._ReaperLock.acquire",
                            lambda self: True)
        monkeypatch.setattr("tortoise.embedded_reaper._ReaperLock.release",
                            lambda self: None)
        monkeypatch.setattr(
            "tortoise.embedded_reaper.discover",
            lambda jobs=1, **kw: [_stale_record(dbdir, sock)])
        import io
        import json as _json
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        rc = _reaper_main(["--no-dry-run", "--json", "--timeout", "60"])
        assert rc == 0
        data = _json.loads(out.getvalue())
        stale = [d for d in data if d.get("classification") == "stale_socket"]
        assert stale, "stale_socket missing from --json output"
        assert stale[0].get("removed_dir"), \
            "stale acted record must carry removed_dir"
        assert not os.path.exists(dbdir)


def test_sweep_quarantine_dirs_dry_run_reports_without_mutating():
    """Quarantine dry-run reports would-remove without touching the dir."""
    from tortoise.embedded_reaper import _sweep_quarantine_dirs
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-123"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        removed = _sweep_quarantine_dirs(dry_run=True)
        assert q in removed
        assert os.path.exists(q), "dry-run must not mutate"


def test_sweep_quarantine_dirs_removes_dead_leftover():
    """Partial-rmtree / respawn leftovers under *.reaper-stale-* converge."""
    from tortoise.embedded_reaper import _sweep_quarantine_dirs
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-123"
        os.rename(dbdir, q)  # simulate a quarantine from a prior sweep
        _mark_quarantine(q)
        removed = _sweep_quarantine_dirs(dry_run=False)
        assert q in removed
        assert not os.path.exists(q)


def test_quarantine_sweep_budget_expiry_partial(monkeypatch, caplog):
    """#4068: the quarantine scan shares the bounded primitive — expiry is a
    WARNING + partial result, never an exception or a silent empty sweep."""
    import tortoise.embedded_reaper as _R
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-123"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        monkeypatch.setattr(_R, "SOCKET_WALK_TIMEOUT", -1.0)
        with caplog.at_level("WARNING"):
            removed = _R._sweep_quarantine_dirs(dry_run=True)
        assert removed == []
        assert "budget" in caplog.text.lower()
        assert os.path.exists(q), "partial scan must not mutate"


def test_sweep_quarantine_dirs_keeps_live_leftover():
    """A quarantine whose socket is live is WARNed and kept (forensic)."""
    from tortoise.embedded_reaper import _sweep_quarantine_dirs
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-456"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        moved_sock = os.path.join(q, "redis.socket")
        os.remove(moved_sock)  # macOS bind() refuses to overwrite a stale file
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(moved_sock)
        srv.listen(1)
        try:
            removed = _sweep_quarantine_dirs(dry_run=False)
            assert q not in removed
            assert os.path.exists(q)
        finally:
            srv.close()


def test_sweep_quarantine_dirs_skips_symlink():
    """Symlinked *.reaper-stale-* entries are never probed or removed
    (mirror discover pass 2; cycle-2 P2-4)."""
    from tortoise.embedded_reaper import _sweep_quarantine_dirs
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        link = dbdir.parent / "redislite_x.reaper-stale-999"
        link.symlink_to(dbdir, target_is_directory=True)
        removed = _sweep_quarantine_dirs(dry_run=False)
        assert str(link) not in removed
        assert os.path.islink(link)
        assert os.path.exists(dbdir)


def test_sweep_quarantine_dirs_removes_socketless_partial():
    """A partial-rmtree quarantine that lost its socket (SIGALRM interrupt)
    converges: rmtree'd once its dir mtime passes the age gate."""
    from tortoise.embedded_reaper import _sweep_quarantine_dirs
    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        q = os.path.realpath(str(dbdir)) + ".reaper-stale-654"
        os.rename(dbdir, q)
        _mark_quarantine(q)
        _mark_quarantine(q)
        os.remove(os.path.join(q, "redis.socket"))  # socket gone (partial rmtree)
        old = time.time() - 120
        os.utime(q, (old, old))  # aged shell
        removed = _sweep_quarantine_dirs(dry_run=False)
        assert q in removed
        assert not os.path.exists(q)


# ── #1383: bounded probe retry (plan Task 5) ─────────────────────────

class _DelayedRespServer:
    """Threaded fake unix-socket server with per-connection handling.
    Modes: first_delay (bool) HOLDS conn 1 until the client's read times
    out and closes (deterministic — no sleep-vs-timeout margin), then
    serves conn 2 immediately; never_reply (bool) holds every connection."""

    def __init__(self, payload=b"$11\r\nid=1 age=5\n\r\n",
                 first_delay=True, never_reply=False):
        self.payload = payload
        self.first_delay = first_delay
        self.never_reply = never_reply
        self.accepts = 0
        self._srv = None
        self._tmp = None
        self._lock = threading.Lock()

    def __enter__(self):
        import tempfile as _tf
        self._tmp = _tf.mkdtemp(prefix="rp_")
        self.sock_path = os.path.join(self._tmp, "d.sock")
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.sock_path)
        self._srv.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def wait_accepts(self, n, timeout=3.0):
        """Bounded poll for the accept counter (no timing assumptions)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self.accepts >= n:
                    return
            time.sleep(0.02)
        with self._lock:
            raise AssertionError(
                f"expected {n} accepts, got {self.accepts}")

    def _serve(self):
        try:
            while True:
                conn, _ = self._srv.accept()
                with self._lock:
                    self.accepts += 1
                    n = self.accepts
                threading.Thread(
                    target=self._handle, args=(conn, n), daemon=True).start()
        except OSError:
            pass

    def _handle(self, conn, n):
        try:
            conn.recv(4096)  # consume CLIENT LIST
            if self.never_reply or (n == 1 and self.first_delay):
                # Hold conn 1 until the client's read-times-out and closes
                # (recv returns b"" on client close) — DETERMINISTIC first
                # attempt timeout regardless of scheduling. Then serve conn 2
                # immediately (no timing margins; plan-review P1).
                while conn.recv(4096):
                    time.sleep(0.05)
                return
            conn.sendall(self.payload)
        except OSError:
            pass  # client closed first — the hold produced the timeout
        finally:
            try:  # noqa: SIM105
                conn.close()
            except OSError:
                pass

    def __exit__(self, *exc):
        try:  # noqa: SIM105
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=5)
        import shutil as _sh
        _sh.rmtree(self._tmp, ignore_errors=True)
        return False


def test_raw_resp_client_list_retries_on_read_timeout():
    """First read times out (conn 1 held, deterministic), retry succeeds
    -> clients parsed, exactly 2 connections (bounded retry, indicator b)."""
    from tortoise.embedded_reaper import _raw_resp_client_list
    with _DelayedRespServer(first_delay=True, never_reply=False) as srv:
        result = _raw_resp_client_list(srv.sock_path)
        assert result is not None
        assert any(c.get("id") == "1" for c in result)
        # The client parses the payload only after conn-2's handler thread
        # sent it — which runs only after accept() #2 incremented the
        # counter (payload receipt implies accept #2; bounded poll, no
        # timing assumption).
        srv.wait_accepts(2)


def test_raw_resp_client_list_retries_exhausted_returns_none():
    """never_reply: both attempts time out -> None (fail closed)."""
    from tortoise.embedded_reaper import _raw_resp_client_list
    with _DelayedRespServer(first_delay=True, never_reply=True) as srv:
        result = _raw_resp_client_list(srv.sock_path)
        assert result is None
        srv.wait_accepts(2)  # both attempts were made, bounded


def test_raw_resp_client_list_does_not_retry_dead_socket():
    """ConnectionRefusedError is a reliable verdict — no retry, None."""
    from tortoise.embedded_reaper import _raw_resp_client_list
    d = tempfile.mkdtemp(prefix="rp_")
    try:
        sp = os.path.join(d, "d.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sp)
        s.close()  # dead socket file
        assert _raw_resp_client_list(sp) is None
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_raw_resp_client_list_does_not_retry_missing_socket():
    """FileNotFoundError (mid-startup) — no retry, None."""
    from tortoise.embedded_reaper import _raw_resp_client_list
    assert _raw_resp_client_list("/nonexistent/reaper-missing.sock") is None


def test_reap_only_safe_protects_live_pid_dir_present(monkeypatch):
    """#1557: only_safe must NOT kill a LIVE-pid server while a suite is
    active — even when its dir is intact and it has 0 clients. Redislite
    servers daemonize to ppid=1, so _is_detached is True for ALL of them:
    the detached criterion cannot discriminate a concurrent suite's
    between-tests idle server from a genuine orphan. Protect ANY live-pid
    server under only_safe while a live suite marker exists (the #1005
    concurrency guarantee). Genuine dir-gone orphans have a DEAD pid and go
    through the stale_socket path.
    """
    import subprocess as sp
    import sys as _sys

    from tortoise.embedded_reaper import ACTIVE_SUITES_DIR, discover, phase1_probe, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    # Register a live suite marker (the conftest writes pid=<os.getpid()>).
    os.makedirs(ACTIVE_SUITES_DIR, exist_ok=True)
    marker = os.path.join(ACTIVE_SUITES_DIR, f"test-{os.getpid()}-{time.time_ns()}")
    with open(marker, "w") as fh:
        fh.write(f"pid={os.getpid()}\n")
    try:
        code = (
            "import os,time; os.environ.pop('TORTOISE_DB_URI',None);\n"
            "from redislite.falkordb_client import FalkorDB; db=FalkorDB();\n"
            "print('READY ' + db.client.socket_file, flush=True); time.sleep(30)"
        )
        proc = sp.Popen([_sys.executable, "-c", code],
                        stdout=sp.PIPE, text=True)
        try:
            import select
            if not select.select([proc.stdout], [], [], 30)[0]:
                proc.kill()
                raise AssertionError("server did not start")
            sock = proc.stdout.readline().strip().split()[-1]
            # Redislite writes the server pid to redis.pid in the socket's
            # dir — more robust than ps-scanning (ps truncates long cmdlines
            # under load, which made "server pid not found" flaky in CI).
            pidfile = os.path.join(os.path.dirname(sock), "redis.pid")
            for _ in range(50):
                if os.path.exists(pidfile):
                    break
                time.sleep(0.1)
            server_pid = int(Path(pidfile).read_text().strip())
            assert _pid_alive_for(server_pid), "server should be live"
            # End-to-end: discover + phase1 + reap(only_safe=True) must NOT
            # kill a live server while a suite is active (dir present, 0
            # clients — the concurrent-suite between-tests case).
            found = discover()
            # discover() returns realpath'd socket paths — compare against
            # the realpath so the match is not vacuous (#1558 review P1).
            real_sock = os.path.realpath(sock)
            match = [s for s in found if s["socket_path"] == real_sock]
            assert match, f"server not discovered: {real_sock}"
            assert match[0]["classification"] == "candidate", \
                f"expected candidate, got {match[0]['classification']}"
            match = [phase1_probe(match[0])]
            reap(match, dry_run=False, only_safe=True)
            time.sleep(0.5)
            assert _pid_alive_for(server_pid), (
                "live-pid server killed under only_safe while suite active "
                "— #1557 / #1005 concurrency guarantee")
        finally:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        os.unlink(marker) if os.path.exists(marker) else None


def test_reap_only_safe_protects_live_pid_dir_gone(monkeypatch):
    """#1557: only_safe must NOT kill a LIVE-pid server whose dir is
    missing — the test-tempdir lifecycle race. Same protection as the
    dir-present case (any live-pid server while a suite is active)."""
    import subprocess as sp
    import sys as _sys

    from tortoise.embedded_reaper import ACTIVE_SUITES_DIR, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    os.makedirs(ACTIVE_SUITES_DIR, exist_ok=True)
    marker = os.path.join(ACTIVE_SUITES_DIR, f"test-{os.getpid()}-{time.time_ns()}")
    with open(marker, "w") as fh:
        fh.write(f"pid={os.getpid()}\n")
    try:
        code = (
            "import os,time; os.environ.pop('TORTOISE_DB_URI',None);\n"
            "from redislite.falkordb_client import FalkorDB; db=FalkorDB();\n"
            "print('READY ' + db.client.socket_file, flush=True); time.sleep(30)"
        )
        proc = sp.Popen([_sys.executable, "-c", code],
                        stdout=sp.PIPE, text=True)
        try:
            import select
            if not select.select([proc.stdout], [], [], 30)[0]:
                proc.kill()
                raise AssertionError("server did not start")
            sock = proc.stdout.readline().strip().split()[-1]
            pidfile = os.path.join(os.path.dirname(sock), "redis.pid")
            for _ in range(50):
                if os.path.exists(pidfile):
                    break
                time.sleep(0.1)
            server_pid = int(Path(pidfile).read_text().strip())
            assert _pid_alive_for(server_pid), "server should be live"
            record = {"socket_path": sock, "pid": server_pid,
                      "dbdir": "/nonexistent/race-dir", "dir_missing": True,
                      "classification": "candidate"}
            acted = reap([record], dry_run=False, only_safe=True)
            time.sleep(0.5)
            assert _pid_alive_for(server_pid), (
                "live-pid dir-gone server killed under only_safe — #1557 race")
            assert not any(r.get("socket_path") == sock for r in acted), \
                "server should not be acted on"
        finally:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        os.unlink(marker) if os.path.exists(marker) else None


# ── #1642 FIX 3: orphan confirmation (detachment + persisted 0-client) ──

def _markerless_suite(monkeypatch, tmp_path):
    """Point ACTIVE_SUITES_DIR at an empty dir so _mark_orphan_confirmation
    sees no live suite markers (confirmation allowed)."""
    marker_dir = tmp_path / "no-suites"
    marker_dir.mkdir()
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))


def _zero_client_candidate(socket_path, pid, dbdir="", path_based=False):
    return {"classification": "candidate", "socket_path": socket_path,
            "pid": pid, "dbdir": dbdir, "client_count": 0,
            "path_based": path_based, "settings": None}


def test_mark_orphan_confirmation_two_sweeps(monkeypatch, tmp_path):
    """#1642 FIX 3: a live 0-client candidate is NOT confirmed on first
    observation (state recorded); after the confirmation window elapses
    with the same (pid, start) identity, it IS confirmed. A recycled pid
    (start mismatch) restarts the window (FIX 5)."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation, _process_start_time
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)  # confirm on the SECOND sweep (window elapsed)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    start = _process_start_time(os.getpid())  # noqa: F841
    rec = _zero_client_candidate("/tmp/fake-orphan.sock", os.getpid())
    # Sweep 1: first observation -> recorded, NOT confirmed.
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True
    # Sweep 2 (window elapsed, identity unchanged): confirmed.
    rec2 = _zero_client_candidate("/tmp/fake-orphan.sock", os.getpid())
    _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is True
    # A server that gained clients clears its state entry (not confirmed).
    rec3 = _zero_client_candidate("/tmp/fake-orphan.sock", os.getpid())
    rec3["client_count"] = 2
    _mark_orphan_confirmation([rec3])
    assert rec3.get("_orphan_confirmed") is not True
    rec4 = _zero_client_candidate("/tmp/fake-orphan.sock", os.getpid())
    _mark_orphan_confirmation([rec4])
    assert rec4.get("_orphan_confirmed") is not True, \
        "state must reset after the server had clients"


def test_mark_orphan_confirmation_no_confirmation_while_suite_active(
        monkeypatch, tmp_path):
    """#1642 FIX 3/4: while ANY live suite marker exists, live servers are
    never orphan-confirmed — a concurrent suite's between-tests idle server
    must not be killable by the cron's only_safe sweep (#1557/#1005)."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    marker_dir = tmp_path / "active"
    marker_dir.mkdir()
    (marker_dir / "other-suite").write_text(f"pid={os.getpid()}\n")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    for _ in range(2):  # even after the window, no confirmation
        rec = _zero_client_candidate("/tmp/fake-orphan.sock", os.getpid())
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True


def test_reap_only_safe_kills_orphan_confirmed_candidate(monkeypatch, tmp_path):
    """#1642 FIX 3: only_safe kills a live-pid candidate ONLY when it is
    orphan-confirmed (persisted 0-client + no live suite markers) — the
    cron mode's discriminator that #1557's blanket live-pid protection
    lacked. The CLIENT LIST double-check still runs before the kill."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    # redislite servers daemonize to ppid=1 — every candidate is detached.
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached", lambda p: True)
    # #4136: a kill is only authorized by a candidate dir owned by our euid.
    owned = tmp_path / "redislite_owned"
    owned.mkdir()
    confirmed = {"classification": "candidate", "dir_missing": False,
                 "socket_path": "/tmp/s-confirmed", "pid": os.getpid(),
                 "dbdir": str(owned),
                 "path_based": False, "_orphan_confirmed": True}
    acted = reap([confirmed], dry_run=False, only_safe=True)
    assert killed == [os.getpid()]
    assert acted  # killed
    unconfirmed = {"classification": "candidate", "dir_missing": False,
                   "socket_path": "/tmp/s-unconfirmed", "pid": os.getpid(),
                   "dbdir": str(owned),
                   "path_based": False}
    killed.clear()
    acted = reap([unconfirmed], dry_run=False, only_safe=True)
    assert killed == [], "unconfirmed live server killed under only_safe"
    assert acted == []


def test_reap_path_based_requires_confirmation(monkeypatch, tmp_path):
    """#1642 FIX 3: a path_based (user-data) candidate is killed in the
    FULL sweep only when orphan-confirmed; without confirmation it is
    protected even at 0 clients (its data outlives the test tree)."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    owned = tmp_path / "redislite_owned"
    owned.mkdir()
    unconfirmed = {"classification": "candidate", "dir_missing": False,
                   "socket_path": "/tmp/pb-unconfirmed", "pid": os.getpid(),
                   "dbdir": str(owned),
                   "path_based": True}
    acted = reap([unconfirmed], dry_run=False, only_safe=False)
    assert killed == [], "unconfirmed path-based server killed in full sweep"
    assert acted == []
    confirmed = {"classification": "candidate", "dir_missing": False,
                 "socket_path": "/tmp/pb-confirmed", "pid": os.getpid(),
                 "dbdir": str(owned),
                 "path_based": True, "_orphan_confirmed": True}
    acted = reap([confirmed], dry_run=False, only_safe=False)
    assert killed == [os.getpid()]


def test_reap_ephemeral_full_sweep_kills_without_confirmation(monkeypatch, tmp_path):
    """#1642 FIX 3: ephemeral test-tree candidates keep the existing FULL
    sweep contract — 0-client (double-checked) candidates are killed on
    first pass (the 445-kill wave behavior); only_safe still requires
    confirmation (covered above)."""
    from tortoise.embedded_reaper import reap
    killed = []

    def fake_kill(pid, timeout):
        killed.append(pid)

    monkeypatch.setattr("tortoise.embedded_reaper._kill", fake_kill)
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    owned = tmp_path / "redislite_owned"
    owned.mkdir()
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": "/tmp/eph", "pid": os.getpid(),
           "dbdir": str(owned),
           "path_based": False}
    acted = reap([rec], dry_run=False, only_safe=False)  # noqa: F841
    assert killed == [os.getpid()]


# ── #1642 FIX 7: lme-* ephemeral prefix ─────────────────────────────

def test_lme_prefix_is_ephemeral():
    """#1642 FIX 7: longmem_eval's lme-* per-question trees (58 dirs were
    observed protected on the dev box) are now ephemeral test trees — a
    dead-pid lme- leftover classifies stale_socket (reapable), not
    protected forever."""
    from tortoise.embedded_reaper import _classify, _is_ephemeral_dir, _real_gettempdir
    tmp = _real_gettempdir()
    assert _is_ephemeral_dir(os.path.join(tmp, "lme-abc123"), tmp)
    socket_dir = os.path.join(tmp, "lme-abc123")
    registry = {"dir": socket_dir, "dbfilename": "redis.db",
                "pidfile": "/nonexistent/pid"}
    # A dead-pid lme- leftover reclassifies stale_socket (previously
    # 'protected' via the unrecognized-pattern fail-closed).
    assert _classify(socket_dir, socket_dir, tmp, registry, pid=99999999) \
        == "stale_socket"


def test_mark_orphan_confirmation_socketless_server(monkeypatch, tmp_path):
    """#1642 FIX 3: a live socket-LESS server (socket dir gone — no client
    can exist, probes cannot succeed) is orphan-confirmed via the persisted
    state once the window + (pid, start) identity + no-live-markers hold —
    the missing-dir signal substitutes for the 0-client CLIENT LIST probe
    (274 socket-less orphans observed on the dev box). A probe failure with
    the dir still present stays fail-closed (never confirmed)."""
    import json as _json

    from tortoise.embedded_reaper import (
        _mark_orphan_confirmation,
        _process_start_time,
        _socket_dir_missing,
    )
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock_path = "/nonexistent/dir-1642/redis.socket"
    assert _socket_dir_missing(sock_path)
    # seed the state with an observation from 10+ min ago
    state_path = tmp_path / "state.json"
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_STATE_PATH",
                        str(state_path))
    _json.dump({sock_path: {"pid": os.getpid(),
                            "start": _process_start_time(os.getpid()),
                            "first_seen": time.time() - 600}},
               open(state_path, "w"))  # noqa: SIM115
    rec = _zero_client_candidate(sock_path, os.getpid())
    rec["client_count"] = None  # probe cannot succeed (no socket)
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True
    # A candidate whose socket DIR still exists but whose probe failed is
    # never confirmed (transient failure -> fail closed).
    rec2 = _zero_client_candidate("/tmp/1642-dir-exists.sock", os.getpid())
    rec2["client_count"] = None
    _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is not True


def test_reap_kills_confirmed_socketless_orphan(monkeypatch):
    """#1642 FIX 3: reap() kills a CONFIRMED socket-less orphan directly —
    the CLIENT LIST gates are skipped because no client can exist (the
    missing-dir signal is stronger than a 0-client probe). An UNCONFIRMED
    socket-less candidate stays protected (fail closed — probes cannot
    succeed)."""
    from tortoise.embedded_reaper import reap
    killed = []
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached", lambda p: True)
    # #4136: the socket-less kill is authorized by the pid's OWN argv naming
    # the dir (the unforgeable pass-1 binding) — simulated here.
    monkeypatch.setattr("tortoise.embedded_reaper._socket_dir_from_cmdline",
                        lambda p: "/nonexistent/1642")
    confirmed = {"classification": "candidate", "dir_missing": False,
                 "socket_path": "/nonexistent/1642/redis.socket",
                 "dbdir": "/nonexistent/1642",
                 "pid": os.getpid(), "path_based": False,
                 "_orphan_confirmed": True}
    acted = reap([confirmed], dry_run=False, only_safe=True)
    assert killed == [os.getpid()]
    assert acted
    unconfirmed = {"classification": "candidate", "dir_missing": False,
                   "socket_path": "/nonexistent/1642b/redis.socket",
                   "dbdir": "/nonexistent/1642b",
                   "pid": os.getpid(), "path_based": False}
    killed.clear()
    acted = reap([unconfirmed], dry_run=False, only_safe=True)
    assert killed == []
    assert acted == []


def test_mark_orphan_confirmation_recycled_pid_restarts_window(
        monkeypatch, tmp_path):
    """#1642 FIX 5 (review P1): a recycled pid — the SAME pid now a DIFFERENT
    redis-server (different process start) — must NOT inherit the old
    first_seen window. Without this, the new server would be orphan-
    confirmed on its first sweep and killed at 0 clients (the #1557
    live-server hazard)."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)  # confirm on the SECOND sweep (window elapsed)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    from tortoise.embedded_reaper import _zero_client_state_read, _zero_client_state_write
    sock = "/tmp/fake-orphan-recycled.sock"
    # Sweep 1: first observation -> recorded (window starts).
    _mark_orphan_confirmation([_zero_client_candidate(sock, os.getpid())])
    # Simulate a RECYCLED pid: rewrite the persisted entry with the OLD
    # server's start (a different process start than the current pid).
    state = _zero_client_state_read()
    entry = state[sock]
    entry["start"] = entry["start"] - 999_999.0  # old server's start
    _zero_client_state_write(state)
    # Sweep 2 (window elapsed, but identity CHANGED): must NOT confirm.
    rec2 = _zero_client_candidate(sock, os.getpid())
    _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is not True, \
        "recycled pid must restart the confirmation window, not inherit it"


def test_lock_is_tempdir_scoped_not_home_scoped():
    """#1658: the sweep lock must be TEMPDIR-scoped (machine-global), not
    HOME-scoped. Two sweepers with different $HOME on a shared box each flock
    a different inode if the lock lives under ~/.tortoise — both acquire and
    run overlapping sweeps (reaping each other's live sockets). The lock
    must live under the real gettempdir, the same convention as
    ACTIVE_SUITES_DIR."""
    import tempfile as _tf

    import tortoise.embedded_reaper as er

    lock_path = er._LOCK_PATH
    # Lock must be under the real tempdir, NOT under $HOME.
    assert os.path.realpath(_tf.gettempdir()) in lock_path, \
        f"_LOCK_PATH {lock_path!r} must be tempdir-scoped (was ~/.tortoise)"
    assert os.path.expanduser("~") not in lock_path, \
        f"_LOCK_PATH {lock_path!r} must not be HOME-scoped"
    # #4098: the lock DIR is uid-scoped. A fixed name under a shared /tmp is
    # pre-creatable by any local uid, and the ownership gate in acquire()
    # then fails closed FOREVER — a zero-privilege denial of the reaper.
    assert f"-{os.geteuid()}" in os.path.basename(os.path.dirname(lock_path)), \
        f"lock dir {os.path.dirname(lock_path)!r} must be uid-scoped (#4098)"


def test_foreign_owned_lock_dir_fails_closed_and_warns(tmp_path, caplog, monkeypatch):
    """#4098 review: a lock dir created by ANOTHER local uid must not be used
    (its owner can chmod back and unlink/recreate the lock, splitting the
    singleton flock across two inodes). Refuse — and say so, rather than
    silently skipping every sweep for the rest of the machine's uptime."""
    import logging

    import tortoise.embedded_reaper as er

    lock_dir = tmp_path / f".tortoise-reaper-{os.geteuid()}"
    lock_dir.mkdir()
    fake = er._ReaperLock(str(lock_dir / ".reaper.lock"))
    real = os.geteuid()
    # Simulate a dir owned by someone else by making the CALLER's euid look
    # foreign — no root needed.
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    with caplog.at_level(logging.WARNING, logger=er.logger.name):
        assert fake.acquire() is False, "a foreign-owned lock dir must fail closed"
    assert any("not owned by this uid" in r.message for r in caplog.records), \
        "the refusal must be loud, not silent"
    assert fake._fh is None, "no fd may be left open on the refusal path"


def test_symlink_at_lock_dir_refuses_loudly(tmp_path, caplog):
    """#4098 review: `os.makedirs(exist_ok=True)` accepts a SYMLINK to a
    directory, so a planted link at the uid-scoped lock-dir name fails later
    at `O_NOFOLLOW|O_DIRECTORY` with ELOOP. That refusal used to be silent,
    which is indistinguishable from ordinary lock contention — and under a
    sticky `/tmp` the victim cannot remove it, so the reaper would stop
    sweeping for good without a word. Every refusal must be logged."""
    import logging

    import tortoise.embedded_reaper as er

    real_dir = tmp_path / "elsewhere"
    real_dir.mkdir()
    planted = tmp_path / f".tortoise-reaper-{os.geteuid()}"
    os.symlink(str(real_dir), str(planted))
    lock = er._ReaperLock(str(planted / ".reaper.lock"))
    with caplog.at_level(logging.WARNING, logger=er.logger.name):
        assert lock.acquire() is False, "a symlinked lock dir must fail closed"
    assert any("reaper lock unavailable" in r.message for r in caplog.records), \
        "the ELOOP refusal must be loud, not silent"
    assert lock._fh is None
    assert not os.path.exists(str(real_dir / ".reaper.lock")), \
        "no lock file may be created through the planted symlink"


def test_cross_home_sweepers_share_one_lock():
    """#1658: two _ReaperLock instances with DIFFERENT $HOME on the SAME
    tempdir must contend on ONE flock — only one acquires. (Before the fix,
    a per-HOME lock path meant each got its own inode and both acquired.)"""
    import tempfile as _tf

    from tortoise.embedded_reaper import _ReaperLock

    # Both locks point at the same tempdir-scoped lock file — exactly what
    # two different-HOME sweepers on one machine now share.
    shared = os.path.join(
        os.path.realpath(_tf.gettempdir()), ".tortoise", ".reaper.lock")
    lock_a = _ReaperLock(shared)
    lock_b = _ReaperLock(shared)
    assert lock_a.acquire(), "first sweeper must acquire"
    try:
        assert not lock_b.acquire(), \
            "second sweeper (same tempdir) must observe the lock held"
    finally:
        lock_a.release()
    # After release, the second can acquire.
    assert lock_b.acquire(), "second sweeper acquires after release"
    lock_b.release()


# ── #3599: per-server owner records (the fleet-deadlock fix) ──────────────
# The bug: orphan confirmation was gated on a GLOBAL condition
# (`not suites_active`) that a host running many concurrent sessions never
# satisfies, so the only_safe cron and the conftest end-sweep were permanent
# no-ops and every SIGKILLed lane leaked its servers (527 orphans, load 98
# on 10 CPUs). The fix makes orphanhood a PER-SERVER question answered from
# the owner records tortoise.FalkorDB writes into each server's socket dir.

def _owner_dir(base, name=None):
    from tortoise.embedded_reaper import OWNERS_DIRNAME
    d = Path(base) / (name or OWNERS_DIRNAME)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_owner(d, pid, start):
    (Path(d) / f"{pid}-{start}").write_text("")


def _dead_pid() -> int:
    """A PID that is provably dead at the moment it is returned (#3599
    review: `wait()` releases the pid to the OS, so it can in principle be
    recycled — the previous version claimed otherwise and did not check).

    Callers that need deadness guaranteed for the duration of the test
    should additionally force it through `_pid_alive_except_dead`.
    """
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    from tortoise.embedded_reaper import _pid_alive
    assert not _pid_alive(p.pid), (
        f"reaped pid {p.pid} still reads alive — the test's deadness "
        f"premise does not hold")
    return p.pid


def _own_start() -> int:
    """This process's start time as an int, asserted present.

    `_process_start_time` returns None when `ps` times out — the exact
    loaded-host condition #3599 is written around — and `int(None)` would
    ERROR the fixture instead of testing the behaviour. Fail with a clear
    diagnostic instead (#3599 review).
    """
    from tortoise.embedded_reaper import _process_start_time
    start = _process_start_time(os.getpid())
    assert start is not None, (
        "`ps` could not report this process's start time — the test host is "
        "too loaded for this fixture to be meaningful")
    return int(start)


def _pid_alive_except_dead(monkeypatch, dead_pids) -> None:
    """Install a `_pid_alive` that is True for every pid except `dead_pids`.

    #3599: owner deadness is decided by `_pid_alive` — a start time that
    merely cannot be READ is not evidence of death (see the fail-closed
    rule in `_owner_records`), so a test that wants a dead owner must say
    so through `_pid_alive` rather than withholding a start time. The
    blanket `lambda p: True` used for the *server* pid would otherwise make
    every deliberately-dead owner look live.
    """
    dead = set(dead_pids)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive",
                        lambda p: p not in dead)


def _live_foreign_suite_marker(monkeypatch, tmp_path):
    """A LIVE suite marker owned by another process (this test).

    This is the exact fleet condition under which the pre-#3599 reaper could
    never confirm anything: `suites_active` is True forever, so every live
    orphan stayed protected.
    """
    from tortoise.embedded_reaper import _process_start_time  # noqa: F401
    marker_dir = tmp_path / "active-suites"
    marker_dir.mkdir(exist_ok=True)
    (marker_dir / "other-suite").write_text(
        f"pid={os.getpid()}\nstart={_own_start()}\n")
    monkeypatch.setattr("tortoise.embedded_reaper.ACTIVE_SUITES_DIR",
                        str(marker_dir))
    from tortoise.embedded_reaper import active_suite_tokens
    assert active_suite_tokens(), "fixture must produce a LIVE marker"


def _sock_dir_with_owners(tmp_path, name="sock"):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    return d


def test_owner_records_parsing(tmp_path):
    """_owner_records: None without records (fail closed), counts live vs
    dead owners, ignores foreign files, treats an unverifiable start as
    LIVE, and never counts a malformed entry as dead."""
    from tortoise.embedded_reaper import _owner_records
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    # No owners dir at all -> None (uninstrumented spawn).
    assert _owner_records(sp) is None
    # An EMPTY owners dir is no evidence either -> None.
    _owner_dir(sock)
    assert _owner_records(sp) is None

    mine = _own_start()
    _write_owner(_owner_dir(sock), os.getpid(), mine)
    assert _owner_records(sp) == (1, 1)
    _write_owner(_owner_dir(sock), _dead_pid(), 1234567890)
    assert _owner_records(sp) == (1, 2), "dead owner must not count live"
    # An 'unknown' START is unverifiable — but the PID is not. A dead pid
    # with an unknown start is still a STALE record, not a live owner: if it
    # counted live, nothing would ever prune it (nothing ages owner files)
    # and the server could never be orphan-confirmed again. 99999999 is
    # beyond this platform's pid space, so it is provably dead.
    _write_owner(_owner_dir(sock), 99999999, "unknown")
    assert _owner_records(sp) == (1, 3), (
        "a dead pid is dead even with an unreadable start — otherwise the "
        "record is immortal and its server is never reaped")
    # Foreign non-record files are ignored entirely.
    (_owner_dir(sock) / "README").write_text("not an owner record")
    (_owner_dir(sock) / ".hidden").write_text("")
    assert _owner_records(sp) == (1, 3)
    # #3599 review cycle 3: a pid prefix that `isdigit()` accepts but
    # `int()` rejects (non-decimal Unicode digits) must not RAISE —
    # `_owner_records` is called unguarded from `_mark_orphan_confirmation`
    # ("never raises"), so an unguarded `int()` here killed the whole sweep
    # and silently disabled orphan reclamation.
    (_owner_dir(sock) / "\u00b2-unknown").write_text("")
    (_owner_dir(sock) / "\u2460-123").write_text("")
    assert _owner_records(sp) == (1, 3)


def test_owner_records_live_pid_with_unknown_start_stays_live(tmp_path):
    """#3599 review-cycle-2 regression: a LIVE owner whose start stamp is
    `unknown` (the writer's `ps`-unavailable fallback) must still count
    LIVE — that is the fail-closed direction. Only a provably DEAD pid may
    be dropped from the live count."""
    from tortoise.embedded_reaper import _owner_records
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    _write_owner(_owner_dir(sock), os.getpid(), "unknown")
    assert _owner_records(sp) == (1, 1), (
        "an alive owner with an unknown start is LIVE (fail closed)")


def test_owner_records_live_pid_with_unreadable_start_stays_live(
        monkeypatch, tmp_path):
    """#3599 P0 REGRESSION: an ALIVE owner pid whose start time cannot be
    read (a `ps` timeout — this host's loaded condition) must count LIVE.

    `_pid_identity_matches` returns False for BOTH "recycled pid" and
    "alive but start unreadable"; using it here made `_owner_records`
    report (0, 1) for a server with a live owner, `_mark_orphan_
    confirmation` set `_orphan_confirmed`, and the reaper killed a live
    suite's server at its next 0-client moment (#1005/#1557)."""
    from tortoise.embedded_reaper import _owner_records, _process_start_time
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    _write_owner(_owner_dir(sock), os.getpid(), _process_start_time(os.getpid()))
    assert _owner_records(sp) == (1, 1)
    # ps cannot report this pid's start -> must fail CLOSED (still LIVE).
    monkeypatch.setattr("tortoise.embedded_reaper._process_start_time",
                        lambda p: None)
    assert _owner_records(sp) == (1, 1), (
        "a live pid with an unreadable start time is LIVE — counting it "
        "dead orphan-confirms a running server (#3599 P0)")


def test_owner_records_nonfinite_start_is_never_a_dead_owner(tmp_path):
    """#3599 review FAIL-OPEN REGRESSION: `float()` accepts 'nan'/'inf'/
    '1e400', and `abs(current - nan) < 2.0` is False, so a non-finite start
    used to take the RECYCLED-PID path and count a LIVE owner as dead — a
    false orphan verdict, i.e. the reaper killing a live suite's server.
    A non-finite stamp is UNVERIFIABLE, not a mismatch."""
    from tortoise.embedded_reaper import _owner_records
    for i, bad in enumerate(("nan", "inf", "-inf", "1e400", "-1e400")):
        sock = _sock_dir_with_owners(tmp_path, name=f"sock-{i}")
        sp = str(sock / "redis.socket")
        _write_owner(_owner_dir(sock), os.getpid(), bad)
        assert _owner_records(sp) == (1, 1), (
            f"a live owner with start={bad!r} must count LIVE, not dead — "
            f"counting it dead orphan-confirms a running server")


def test_owner_records_malformed_start_dead_pid_is_stale(tmp_path):
    """#3599 review (fail-closed, P2): an unparsable start must not make a
    DEAD owner's record immortal. Nothing prunes owner files, so
    `live += 1` without a liveness check would pin `owners[0] > 0` forever
    and that server could never be reaped again — the per-server #3599
    deadlock."""
    from tortoise.embedded_reaper import _owner_records
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    _write_owner(_owner_dir(sock), 99999999, "abc")  # dead pid + bad start
    assert _owner_records(sp) == (0, 1), (
        "a dead pid with an unparsable start is a STALE record")
    # And the same unparsable start on a LIVE pid stays fail-closed.
    _write_owner(_owner_dir(sock), os.getpid(), "abc")
    assert _owner_records(sp) == (1, 2)


def test_owner_records_pid_zero_is_not_an_owner(tmp_path):
    """#3599 review: `os.kill(0, 0)` targets the caller's own process group
    and SUCCEEDS, so a file named `0` read as a LIVE owner forever and
    permanently disabled reaping for that server. A real owner pid is
    always >= 1."""
    from tortoise.embedded_reaper import _owner_records
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    _write_owner(_owner_dir(sock), 0, "unknown")
    _write_owner(_owner_dir(sock), 0, 1234567890)
    assert _owner_records(sp) is None, (
        "pid 0 is not a valid owner record -> no evidence at all")


def test_owner_pid_alive_treats_permission_as_live(monkeypatch):
    """#3599 review: `_pid_alive` returns False on EPERM because for its
    original callers that is the SAFE direction. For an owner record it is
    the DANGEROUS one (False => 'owner dead' => orphan => kill), so a pid we
    merely cannot signal must count LIVE."""
    from tortoise.embedded_reaper import _owner_pid_alive
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive",
                        lambda p: False)

    def _eperm(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("tortoise.embedded_reaper.os.kill", _eperm)
    assert _owner_pid_alive(1234) is True, (
        "a pid that exists but is not signalable by us must count LIVE")

    def _esrch(pid, sig):
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr("tortoise.embedded_reaper.os.kill", _esrch)
    assert _owner_pid_alive(1234) is False


def test_owner_records_connected_client_is_never_confirmed(
        monkeypatch, tmp_path):
    """#3599 review (coverage): a server with CONNECTED CLIENTS is never
    orphan-confirmed, even when every owner record is dead. This pins the
    `cc > 0` guard that must stay ABOVE the new per-server arm — if the
    owner check moved first, a served server could be confirmed (and then
    killed at its next 0-client probe)."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)
    rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
    rec["path_based"] = False
    rec["client_count"] = 2
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True, (
        "a server with connected clients must never be confirmed")


# ── #4577: the held-flock liveness signal (kernel fact, not inference) ──────
# The writer (`embedded_lifecycle.record_owner`) holds a SHARED flock on
# `<socket_dir>/.tortoise-owners/.lock` for the process's lifetime; the
# kernel releases it on death. The reader probe below is the PRIMARY
# liveness signal; `_owner_records` stays as the fallback for pre-change
# owners (no `.lock` file) for which the probe reads UNKNOWN.

def _hold_owner_lock(sock_dir):
    """Hold a SHARED flock on `<sock_dir>/.tortoise-owners/.lock`, exactly
    as a live owner process does. Caller releases via `_release_owner_lock`."""
    import fcntl

    from tortoise.embedded_reaper import OWNER_LOCK_NAME
    d = _owner_dir(sock_dir)
    fd = os.open(str(Path(d) / OWNER_LOCK_NAME),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    return fd


def _release_owner_lock(fd):
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def test_owner_lock_held_blocks_orphan_confirmation(monkeypatch, tmp_path):
    """#4577: a live owner's SHARED flock on `.tortoise-owners/.lock` is a
    KERNEL-FACT liveness signal — the server must never be orphan-confirmed
    while it is held, even though every owner RECORD is provably dead (the
    record-based signal alone WOULD confirm it).

    Mutation: delete the `if _owner_lock_held(...) is True:` branch from
    `_mark_orphan_confirmation`; the dead-pid record then reads `(0, 1)`,
    `no_live_owner` fires, the record IS confirmed, and the held-lock
    assertion fails."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation, _owner_records
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES", 0.0)
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    # Every owner RECORD is dead -> the record chain confirms on its own.
    _write_owner(_owner_dir(sock), 99999999, 1234567890)
    assert _owner_records(sp) == (0, 1), "test precondition: all records dead"

    fd = _hold_owner_lock(sock)
    try:
        rec = _zero_client_candidate(sp, os.getpid())
        _mark_orphan_confirmation([rec])
        assert rec.get("_orphan_confirmed") is not True, (
            "a held owner lock must veto orphan confirmation")
    finally:
        _release_owner_lock(fd)

    # With the lock released the SAME dead-owner record confirms: the lock
    # was the veto, and a free lock is not itself an authorization.
    rec2 = _zero_client_candidate(sp, os.getpid())
    _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is True, (
        "without the lock the dead-owner record must still confirm")


def test_owner_lock_released_by_the_kernel_on_holder_death(
        monkeypatch, tmp_path):
    """#4577: a SIGKILLed owner holds nothing — the kernel releases the flock
    with the process, so the probe reads False and the dead-pid record then
    confirms exactly as before.

    Mutation: make `_owner_lock_held` test the lock file's EXISTENCE
    (`os.path.exists`) instead of attempting `flock(LOCK_EX|LOCK_NB)`; the
    dead holder's `.lock` file survives, the probe wrongly returns True, the
    confirmation never happens, and the `_orphan_confirmed` assertion fails."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation, _owner_lock_held
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    proc = None
    try:
        sp = str(base / "redis.socket")
        child = (
            "import os, sys, fcntl\n"
            "d = os.path.join(sys.argv[1], '.tortoise-owners')\n"
            "os.makedirs(d, exist_ok=True)\n"
            "fd = os.open(os.path.join(d, '.lock'),\n"
            "             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_SH)\n"
            "open(os.path.join(d, '%d-0' % os.getpid()), 'w').close()\n"
            "print('READY', flush=True)\n"
            "sys.stdin.readline()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child, str(base)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        assert proc.stdout.readline().strip() == "READY", "child never ready"
        assert _owner_lock_held(sp) is True, "child must hold the lock"
        proc.kill()  # SIGKILL: no teardown runs in the child
        proc.wait(timeout=30)
        proc = None

        assert _owner_lock_held(sp) is False, (
            "the kernel must release a SIGKILLed holder's flock")
        _markerless_suite(monkeypatch, tmp_path)
        monkeypatch.setattr(
            "tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES", 0.0)
        rec = _zero_client_candidate(sp, os.getpid())
        _mark_orphan_confirmation([rec])
        assert rec.get("_orphan_confirmed") is True, (
            "a dead holder's record must confirm as before")
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
        shutil.rmtree(base, ignore_errors=True)


def test_owner_lock_missing_falls_back_to_records(monkeypatch, tmp_path):
    """#4577 backward compatibility: an owner created BEFORE this change has
    no `.lock` file. The probe must read UNKNOWN (None) — never "orphan" —
    and the existing record chain must decide exactly as before.

    Mutation: change the reader's missing-file `return None` to
    `return False`; the `is None` assertion fails. (Returning True would be
    worse still: a genuine dead-owner orphan would be protected forever.)"""
    from tortoise.embedded_reaper import _mark_orphan_confirmation, _owner_lock_held
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES", 0.0)
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")

    # Live record, no lock: the record chain protects it (fallback path).
    _write_owner(_owner_dir(sock), os.getpid(), _own_start())
    assert _owner_lock_held(sp) is None, (
        "a pre-change owner has no lock -> UNKNOWN, never a verdict")
    rec = _zero_client_candidate(sp, os.getpid())
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True, (
        "no lock -> fall back to records, which show a live owner")

    # Dead record, no lock: the record chain still confirms (unchanged flow).
    shutil.rmtree(_owner_dir(sock))
    _write_owner(_owner_dir(sock), 99999999, 1234567890)
    rec2 = _zero_client_candidate(sp, os.getpid())
    _mark_orphan_confirmation([rec2])
    assert rec2.get("_orphan_confirmed") is True, (
        "no lock -> the existing dead-owner record still confirms")


def test_owner_lock_symlink_is_not_followed(tmp_path):
    """#4577 / #4098: a symlink planted at `.lock` must not be followed. If
    the reader followed it, it would probe — and see a SHARED lock on — the
    link TARGET (an attacker-chosen file), reporting a live owner that does
    not exist. `O_NOFOLLOW` makes the open fail, which reads UNKNOWN.

    Mutation: drop `O_NOFOLLOW` from the reader's `os.open`; the symlink is
    followed, the target's shared lock is observed, the probe returns True
    instead of None, and the assertion fails."""
    import fcntl

    from tortoise.embedded_reaper import _owner_lock_held
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    target = tmp_path / "victim.lock"
    target.write_text("")
    (Path(_owner_dir(sock)) / ".lock").symlink_to(target)
    fd = os.open(str(target), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        assert _owner_lock_held(sp) is None, (
            "the probe must not follow a symlink planted at `.lock`")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_owner_lock_probe_never_blocks_on_a_planted_fifo(tmp_path):
    """#4577 review P1: `_owner_lock_held` must never BLOCK on a planted
    non-regular `.lock`. `open(FIFO, O_RDONLY)` with no writer parks FOREVER,
    and the probe runs for every candidate in `_mark_orphan_confirmation` —
    including the conftest end-sweep, which arms NO SIGALRM watchdog — so a
    single planted FIFO would hang the sweep and pin every orphan on the
    host. The module already guards its own lock path this way (#4098).

    Mutation: drop `O_NONBLOCK` or the `S_ISREG` check from
    `_owner_lock_held`; this test then hangs (pytest-timeout reds it)."""
    from tortoise.embedded_reaper import (
        OWNER_LOCK_NAME,
        OWNERS_DIRNAME,
        _owner_lock_held,
    )
    decoy = tmp_path / "decoy"
    (decoy / OWNERS_DIRNAME).mkdir(parents=True)
    lock = decoy / OWNERS_DIRNAME / OWNER_LOCK_NAME
    os.mkfifo(lock)
    sp = str(decoy / "redis.socket")
    assert _owner_lock_held(sp) is None, (
        "a non-regular `.lock` must read UNKNOWN, never block the probe")
    # A REAL regular lock file still probes normally (the guard is not
    # over-broad): free -> False.
    os.unlink(lock)
    lock.write_text("")
    assert _owner_lock_held(sp) is False


def test_owner_lock_probe_none_path_never_raises():
    """#4577 review P2: the probe's contract is "never raises"; a falsy
    `socket_path` must return UNKNOWN rather than raise TypeError from
    `os.path.dirname(None)`.

    Mutation: remove the `if not socket_path: return None` guard."""
    from tortoise.embedded_reaper import _owner_lock_held
    assert _owner_lock_held(None) is None  # type: ignore[arg-type]
    assert _owner_lock_held("") is None


def test_reap_skips_server_whose_owner_lock_is_held(monkeypatch, tmp_path):
    """#4577: reap() must never kill — nor even report as a would-kill — a
    server whose owner holds the shared lock, even when the dead-owner
    records and the 0-client probe would otherwise authorize it.

    Mutation: delete the `if _owner_lock_held(...) is True:` branch from
    `reap()`; with the lock held the dry run below appends the record to
    `acted`, so the `acted == []` assertion fails."""
    from tortoise.embedded_reaper import reap
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: None)
    sock_dir = tmp_path / "redislite_lockreap"
    sock_dir.mkdir()
    sp = str(sock_dir / "redis.socket")
    _write_owner(_owner_dir(sock_dir), 99999999, 1234567890)  # all records dead
    rec = {
        "classification": "candidate", "socket_path": sp,
        "pid": os.getpid(), "dbdir": str(sock_dir), "path_based": False,
        "client_count": 0, "_orphan_confirmed": True, "settings": None,
    }
    fd = _hold_owner_lock(sock_dir)
    try:
        acted = reap([rec], dry_run=True, only_safe=False)
        assert acted == [], "a held owner lock must block the kill"
    finally:
        _release_owner_lock(fd)
    # Released: the confirmed dead-owner orphan is a would-kill again.
    acted2 = reap([rec], dry_run=True, only_safe=False)
    assert acted2 and acted2[0] is rec, (
        "with the lock released the confirmed orphan is a would-kill")


def _load_embedded_orphans():
    """Import tools/embedded_orphans.py by path (it is a CLI, not a module)."""
    import importlib.util
    path = (Path(__file__).resolve().parent.parent
            / "tools" / "embedded_orphans.py")
    spec = importlib.util.spec_from_file_location("embedded_orphans", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_embedded_orphans_census_fails_closed_when_enumeration_fails(
        monkeypatch):
    """#3599 declared threat class 4: the census must exit 2 when it cannot
    RUN, never 0.

    `_pgrep_redis_servers` swallows a missing OR TIMING-OUT pgrep and returns
    `[]`, which is indistinguishable from "no servers" — so the census would
    print `orphans: 0`, `within_budget: true` and exit 0 on a host where
    orphans may be accumulating (precisely the load level #3599 documents).
    That is the exact fail-open the tool exists to catch.
    """
    mod = _load_embedded_orphans()
    # (a) pgrep absent entirely.
    monkeypatch.setattr(mod.shutil, "which", lambda _n: None)
    with pytest.raises(RuntimeError):
        mod.census()
    # (b) pgrep PRESENT but timing out — the case a `which()` check misses.
    monkeypatch.setattr(mod.shutil, "which", lambda _n: "/usr/bin/pgrep")

    def _timeout(*_a, **_k):
        raise mod.subprocess.TimeoutExpired("pgrep", 5)

    monkeypatch.setattr(mod.subprocess, "run", _timeout)
    with pytest.raises(RuntimeError):
        mod.census()
    # (c) an unexpected non-zero/one exit code is not an answer either.
    class _Bad:
        returncode = 2
        stdout = ""

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _Bad())
    with pytest.raises(RuntimeError):
        mod.census()
    # (d) and main() must map that to exit 2, not a traceback and not 0.
    def _boom(**_kw):
        raise RuntimeError("cannot enumerate")

    monkeypatch.setattr(mod, "census", _boom)
    assert mod.main([]) == 2


def test_run_sweep_plain_list_discover_seam(monkeypatch):
    """A monkeypatched `discover` returning a plain list must not break
    `_run_sweep` and must read as INCOMPLETE (fail-closed) — an unknown
    result is never a finished scan (#4068)."""
    from tortoise.embedded_reaper import _run_sweep
    monkeypatch.setattr("tortoise.embedded_reaper.discover",
                        lambda jobs=1, **kw: [])
    res = _run_sweep(dry_run=True, batch_size=None, sweep_pid_files=False)
    assert list(res) == [] and res.complete is False


def test_parse_full_scan_env_truthiness():
    from tortoise.embedded_reaper import _env_truthy
    for raw in ("1", "true", "TRUE", "yes", "On"):
        assert _env_truthy(raw) is True, raw
    for raw in (None, "", "0", "false", "no", "off", "garbage"):
        assert _env_truthy(raw) is False, raw


def test_cli_full_scan_resolves_from_flag_and_env(monkeypatch, capsys):
    """CLI flag > env > default, and the resolved value reaches `_run_sweep`."""
    import tortoise.embedded_reaper as _R
    seen = {}

    def _fake_run_sweep(**kw):
        seen.update(kw)
        return _R._ScanAwareList()

    monkeypatch.setattr(_R, "_run_sweep", _fake_run_sweep)
    monkeypatch.setattr(_R._ReaperLock, "acquire", lambda self: True)
    monkeypatch.setattr(_R._ReaperLock, "release", lambda self: None)
    monkeypatch.delenv("TORTOISE_REAPER_FULL_SCAN", raising=False)

    assert _reaper_main([]) == 0 and seen["full_scan"] is False
    assert _reaper_main(["--full-scan"]) == 0 and seen["full_scan"] is True
    monkeypatch.setenv("TORTOISE_REAPER_FULL_SCAN", "1")
    assert _reaper_main([]) == 0 and seen["full_scan"] is True
    monkeypatch.setenv("TORTOISE_REAPER_FULL_SCAN", "0")
    assert _reaper_main([]) == 0 and seen["full_scan"] is False
    capsys.readouterr()


def test_main_surfaces_truncation(monkeypatch, capsys):
    """#4068: a truncated discovery must never read as a finished sweep."""
    import tortoise.embedded_reaper as _R

    def _truncated(**kw):
        out = _R._ScanAwareList()
        out.complete = False
        return out

    monkeypatch.setattr(_R, "_run_sweep", _truncated)
    monkeypatch.setattr(_R._ReaperLock, "acquire", lambda self: True)
    monkeypatch.setattr(_R._ReaperLock, "release", lambda self: None)
    assert _reaper_main(["--no-dry-run"]) == 0
    assert "SCAN TRUNCATED" in capsys.readouterr().out


def test_census_reports_truncation(monkeypatch, capsys):
    """#4068: --deep is detect-only and bounded; a truncated scan must be
    reported (dict key + stderr warning), and must NOT change the exit code."""
    mod = _load_embedded_orphans()
    monkeypatch.setattr(mod, "census", lambda **kw: {
        "live_servers": 0, "orphans": 0, "orphan_details": [],
        "protected": 0, "unclassified": 0, "stale_socket_dirs": 0,
        "stale_socket_dir_sample": [], "census_truncated": True})
    assert mod.main(["--deep"]) == 0
    assert "PARTIAL" in capsys.readouterr().err


def test_deep_census_uses_the_unscoped_scan(monkeypatch):
    """`--deep` must request full_scan (detect-only) and surface the
    scan's completeness without raising on an incomplete scan."""
    mod = _load_embedded_orphans()
    import tortoise.embedded_reaper as _R
    seen = {}

    def _fake_scan(tmpdir, **kw):
        seen.update(kw)
        return _R._ScanResult([], complete=False)

    monkeypatch.setattr(_R, "_scan_socket_dirs", _fake_scan)
    monkeypatch.setattr(mod, "_enumerate_servers_strict", lambda: [])
    res = mod.census(deep=True)
    assert seen.get("full_scan") is True
    assert res["census_truncated"] is True


def test_embedded_orphans_inconclusive_is_not_clean(monkeypatch, capsys):
    """#3599: a census whose EVERY server failed classification learned
    nothing about the invariant — it must not report it satisfied."""
    mod = _load_embedded_orphans()
    monkeypatch.setattr(mod, "census", lambda **kw: {
        "live_servers": 3, "orphans": 0, "orphan_details": [],
        "protected": 0, "unclassified": 3, "stale_socket_dirs": 0,
        "stale_socket_dir_sample": []})
    assert mod.main([]) == 2
    assert "INCONCLUSIVE" in capsys.readouterr().err


def test_embedded_orphans_never_uses_the_swallowing_enumerator(monkeypatch):
    """#3599 adversarial review (fail-open): the census must not probe with
    one pgrep and enumerate with another. `_pgrep_redis_servers` swallows a
    timeout/OSError as `[]`, so a guard probe that ANSWERS followed by a real
    call that TIMES OUT would report `live_servers: 0`, `orphans: 0` and exit
    0. The census now enumerates with its own strict call and must never
    consult the swallowing one."""
    mod = _load_embedded_orphans()
    import tortoise.embedded_reaper as _R

    def _boom():
        raise AssertionError(
            "census must enumerate STRICTLY, never via "
            "_pgrep_redis_servers (which swallows a timeout as an empty "
            "list — the fail-open this guards)")

    monkeypatch.setattr(_R, "_pgrep_redis_servers", _boom)
    monkeypatch.setattr(mod.shutil, "which", lambda _n: "/usr/bin/pgrep")

    class _Ok:
        returncode = 0
        stdout = ""

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _Ok())
    res = mod.census()  # must not reach _pgrep_redis_servers at all
    assert res["live_servers"] == 0


def test_pgrep_redis_servers_or_none_distinguishes_failure_from_zero(
        monkeypatch):
    """#4740: `_pgrep_redis_servers` collapses a probe FAILURE into `[]`, which
    reads identically to a measured zero. The gate binds its bound to the
    sweep's `left`, so an unmeasured residue must be `None`, not a plausible
    0 — while the swallowing function's contract for its many other callers
    is unchanged."""
    import tortoise.embedded_reaper as _R

    class _Ok:
        returncode = 0
        stdout = "111\n222\n"

    monkeypatch.setattr(_R.subprocess, "run", lambda *a, **k: _Ok())
    assert _R._pgrep_redis_servers_or_none() == [111, 222]

    def _timeout(*_a, **_k):
        raise _R.subprocess.TimeoutExpired("pgrep", 5)

    monkeypatch.setattr(_R.subprocess, "run", _timeout)
    assert _R._pgrep_redis_servers_or_none() is None
    assert _R._pgrep_redis_servers() == []

    def _missing(*_a, **_k):
        raise OSError("pgrep not found")

    monkeypatch.setattr(_R.subprocess, "run", _missing)
    assert _R._pgrep_redis_servers_or_none() is None
    assert _R._pgrep_redis_servers() == []

    # pgrep exits 1 on NO MATCHES — a successful probe reporting zero, never a
    # failure. An unexpected status (2/3) is a failure, not an answer.
    class _NoMatch:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(_R.subprocess, "run", lambda *a, **k: _NoMatch())
    assert _R._pgrep_redis_servers_or_none() == []

    class _Bad:
        returncode = 2
        stdout = ""

    monkeypatch.setattr(_R.subprocess, "run", lambda *a, **k: _Bad())
    assert _R._pgrep_redis_servers_or_none() is None

    # A seam handing back NON-TEXT stdout is "undeterminable", not a crash
    # (#10757 review P3). The delegation moved `_pgrep_redis_servers`'s callers
    # through THIS reader, so if it parses `out.stdout` directly it drops
    # `_stdout_text`'s type guard — the class #4496 measured (a bare
    # `.splitlines()` escaping as `AttributeError` from a probe documented as
    # "or None"). Both readings must be `None`/`[]`, never an exception.
    class _NoText:
        returncode = 0
        stdout = None

    monkeypatch.setattr(_R.subprocess, "run", lambda *a, **k: _NoText())
    assert _R._pgrep_redis_servers_or_none() is None
    assert _R._pgrep_redis_servers() == []


def test_discover_reports_a_FAILED_pass1_probe_as_a_TRUNCATED_census(
        tmp_path, monkeypatch):
    """#8599 review P3 (#10757): `discover()` reads the `_or_none` form, so a
    pass-1 probe that FAILED makes the census TRUNCATED (`complete is False`).

    Why the flag is load-bearing rather than tidy: `_run_sweep` publishes
    `discovered_pids` only when `records.complete` (pinned by
    `test_run_sweep_reports_discovered_pids_unmeasured_when_the_scan_was_short`),
    and the #8599 vanished term is read off that set. A pass-1 failure used to
    collapse to `[]`, so the census read as MEASURED and the vanished term
    claimed every live server pass 1 would have named as a natural exit — the
    fail-open the `dropped` flag closes for pass 2, one door over, reachable
    under exactly the load that produced #8599.

    All three readings are pinned in one test on purpose: `complete is False`
    unconditionally would satisfy the failure arm alone, and the measured-zero
    arm (pgrep exit 1 — a SUCCESSFUL probe reporting none) is the one that must
    NOT be truncated, since a `None`-on-empty reader would disable the term on
    every quiet host.
    """
    import tortoise.embedded_reaper as _R

    # Only the pass-1 reading varies; pass 2 walks an empty scoped tempdir, so
    # a `False` here cannot come from the walk or from `dropped`.
    monkeypatch.setattr(_R, "_socket_dir_from_cmdline", lambda pid: None)
    for probe, expected, why in (
        (lambda: None, False, "a FAILED probe (timeout / missing / status 2)"),
        (lambda: [], True, "a measured zero (pgrep exit 1)"),
        (lambda: [424242], True, "measured pids"),
    ):
        monkeypatch.setattr(_R, "_pgrep_redis_servers_or_none", probe)
        with monkeypatch_tempdir(tmp_path):
            out = _R.discover()
        assert out.complete is expected, (
            f"{why} must give complete={expected}: got {out.complete!r}. A "
            f"census that is truncated but reads as measured lets the #8599 "
            f"vanished term count every unlisted live server as a natural exit")


def test_reap_refuses_when_an_owner_attached_after_confirmation(
        monkeypatch, tmp_path):
    """#3599 adversarial review (fail-open): `_orphan_confirmed` is set during
    the sweep, but a co-tenant can attach before the kill. `reap()` must
    re-read the owner records at kill time — `_active_client_count` ignores
    connections younger than its age floor, and the socketless path skips
    both probes, so the CLIENT LIST double-check alone cannot see it."""
    from tortoise.embedded_reaper import reap
    killed = []
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    # A LIVE owner that appeared after the sweep confirmed an orphan.
    _write_owner(_owner_dir(sock), os.getpid(), _own_start())
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": str(sock / "redis.socket"), "pid": os.getpid(),
           "path_based": False, "client_count": 0,
           "_orphan_confirmed": True}
    acted = reap([rec], dry_run=False, only_safe=True)
    assert killed == [], (
        "a live owner record present at kill time must block the kill")
    assert not acted


def test_reap_still_kills_when_owners_are_all_dead(monkeypatch, tmp_path):
    """The other half: re-reading the owner records must not stop the reap
    the per-server signal authorises."""
    from tortoise.embedded_reaper import reap
    killed = []
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), _dead_pid(), 1234567890)
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": str(sock / "redis.socket"), "pid": os.getpid(),
           "path_based": False, "client_count": 0,
           "_orphan_confirmed": True}
    acted = reap([rec], dry_run=False, only_safe=True)
    assert killed == [os.getpid()]
    assert acted


def test_owner_records_recycled_pid_is_dead(monkeypatch, tmp_path):
    """#3599: the fail-closed start check must still let a RECYCLED pid
    (a different process now using the dead owner's pid) be counted dead —
    otherwise owner records would be immortal on a busy PID-reusing host."""
    from tortoise.embedded_reaper import _owner_records
    sock = _sock_dir_with_owners(tmp_path)
    sp = str(sock / "redis.socket")
    _write_owner(_owner_dir(sock), os.getpid(), 1000000.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._process_start_time",
                        lambda p: 2000000.0)
    assert _owner_records(sp) == (0, 1), (
        "a pid whose recorded start differs from the live process's start "
        "is a recycled pid -> dead owner")


def test_owner_records_dead_owner_confirms_despite_live_suite_marker(
        monkeypatch, tmp_path):
    """#3599 THE REGRESSION TEST: a server whose only owner is provably dead
    is orphan-confirmed on the FIRST sweep even while another suite is live.

    Pre-fix this returned not-confirmed (the global `suites_active` gate),
    which is precisely why the only_safe reaper never reaped anything on a
    fleet host."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)
    rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
    rec["path_based"] = False
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "a dead-owner server must be confirmed even with a live suite "
        "marker — otherwise the fleet deadlock returns (#3599)")


def test_owner_records_live_owner_is_never_confirmed(monkeypatch, tmp_path):
    """The over-kill guard: a server with ANY live owner is not an orphan,
    even with no suite markers and after the whole confirmation window."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation, _process_start_time
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), os.getpid(),
                 int(_process_start_time(os.getpid())))
    for _ in range(2):
        rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True


def test_owner_records_shared_server_co_tenant_keeps_it_protected(
        monkeypatch, tmp_path):
    """#3599 P0 GUARD (shared server): owner A died, owner B is live and
    attached after A — the server must NOT be confirmed. A creator-only
    record would orphan-confirm it and kill a live co-tenant's server
    (the #1557 hazard).

    #3599 review (P1): this runs MARKERLESS with the confirmation window
    poked to 0 and TWO sweeps, so the pre-fix/global-gate path WOULD confirm
    on the second sweep. With a live foreign marker present instead, the
    suite gate alone would suppress confirmation and the test could not
    fail — it would be a guard with no discriminating power. Deleting the
    `owners[0] > 0` early return must break this test.
    """
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)   # creator, dead
    _write_owner(_owner_dir(sock), os.getpid(), _own_start())  # live co-tenant
    for _ in range(2):
        rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True, (
        "a live co-tenant's server must never be confirmed as an orphan, "
        "even markerless with the window elapsed")


def test_owner_records_no_live_suite_still_protects_socket_dir_missing(
        monkeypatch, tmp_path):
    """#3599 review (restored pre-existing guard, P1): a MISSING socket dir
    is not instant proof of orphanhood.

    A live server whose socket dir was unlinked still serves clients over
    already-established unix connections, and a path-based CLIENT LIST probe
    cannot see them. Confirm only through the pre-existing window path
    (which needs no live suite markers) — the immediate-confirm arm the
    first cut of #3599 added would have killed such a server, which is the
    #1557 test-tempdir lifecycle race a prior review rated P1 (PR #1558).
    """
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    gone = tmp_path / "gone-dir" / "redis.socket"  # parent never created
    for _ in range(3):  # even after the persisted window would have elapsed
        rec = _zero_client_candidate(str(gone), os.getpid())
        rec["client_count"] = None
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
        assert rec.get("_orphan_confirmed") is not True, (
            "a missing socket dir must not confirm while a suite is live")


def test_owner_records_path_based_socket_dir_missing_not_confirmed(
        monkeypatch, tmp_path):
    """#3599 review (restored guard): `path_based` is the blast-radius
    boundary, so a USER-DATA server whose socket dir vanished must not be
    confirmed either — the immediate arm was not `path_based`-gated."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    gone = tmp_path / "gone-pb" / "redis.socket"
    rec = _zero_client_candidate(str(gone), os.getpid())
    rec["client_count"] = None
    rec["path_based"] = True
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True


def test_owner_records_uninstrumented_spawn_falls_back_to_global_gate(
        monkeypatch, tmp_path):
    """No owner records -> the #1642 global gate still governs (fail
    closed). A raw-redislite spawn must not become reapable just because the
    new signal is absent."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)  # no owners dir
    for _ in range(2):
        rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True


def test_owner_records_path_based_server_keeps_conservative_gate(
        monkeypatch, tmp_path):
    """A USER-DATA (path_based) server with a dead owner is NOT auto-
    confirmed: its db outlives the test tree, so it keeps the #1642
    window+no-live-suite gate. This is the blast-radius boundary for the
    #3599 fix."""
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)
    rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
    rec["path_based"] = True
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is not True


def test_socket_dir_missing_confirms_only_without_live_suite(
        monkeypatch, tmp_path):
    """#3599 second signal, CONSERVATIVE (restored pre-existing semantics):
    with NO live suite markers the socket-dir-missing server does confirm
    through the window path, which is exactly the pre-#3599 contract.

    This is the other half of
    `test_owner_records_no_live_suite_still_protects_socket_dir_missing`:
    the signal still works, it just is not immediate.
    """
    from tortoise.embedded_reaper import _mark_orphan_confirmation
    _markerless_suite(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_alive", lambda p: True)
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    gone = tmp_path / "gone-ok" / "redis.socket"  # parent never created
    for _ in range(2):
        rec = _zero_client_candidate(str(gone), os.getpid())
        rec["client_count"] = None
        rec["path_based"] = False
        _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "with no live suite markers the window path must still confirm a "
        "socketless server")


def test_reap_only_safe_kills_owner_confirmed_orphan_with_live_suite(
        monkeypatch, tmp_path):
    """#3599 end-to-end gate trace: the two-stage path that was dead pre-fix.

    Stage 1: `_mark_orphan_confirmation` confirms a server whose only owner
    is provably dead — WHILE a live foreign suite marker exists. Pre-fix the
    global `suites_active` gate left `_orphan_confirmed` unset, so stage 2
    was unreachable.
    Stage 2: the real `reap(only_safe=True)` then kills that record even
    though the live suite marker is still there. `_is_detached` is forced
    FALSE (the `ps`-timeout case on a loaded host) so the record can only be
    admitted by the `_orphan_confirmed` term of the only_safe guard — with
    it forced True the assertion would pass even if that new term were
    deleted (#3599 review).
    """
    from tortoise.embedded_reaper import _mark_orphan_confirmation, reap
    _live_foreign_suite_marker(monkeypatch, tmp_path)
    monkeypatch.setattr("tortoise.embedded_reaper.ZERO_CLIENT_CONFIRM_MINUTES",
                        0.0)
    dead = _dead_pid()
    _pid_alive_except_dead(monkeypatch, [dead])
    monkeypatch.setattr("tortoise.embedded_reaper._pid_is_redis",
                        lambda p: True)
    sock = _sock_dir_with_owners(tmp_path)
    _write_owner(_owner_dir(sock), dead, 1234567890)
    rec = _zero_client_candidate(str(sock / "redis.socket"), os.getpid())
    rec["path_based"] = False
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "stage 1: pre-fix the live suite marker blocked confirmation")

    killed = []
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached",
                        lambda p: False)
    rec["client_count"] = 0
    acted = reap([rec], dry_run=False, only_safe=True)
    assert killed == [os.getpid()], (
        "stage 2: a confirmed dead-owner orphan must be killed under "
        "only_safe even while another suite is live and detachment cannot "
        "be determined")
    assert acted


def test_reap_only_safe_refuses_unconfirmed_live_candidate(monkeypatch):
    """#3599 review: the refusal direction of the same gate — an
    UNCONFIRMED live candidate is never killed under only_safe when
    detachment cannot be determined."""
    from tortoise.embedded_reaper import reap
    killed = []
    monkeypatch.setattr("tortoise.embedded_reaper._kill",
                        lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr("tortoise.embedded_reaper._active_client_count",
                        lambda _s: 0)
    monkeypatch.setattr("tortoise.embedded_reaper._is_detached",
                        lambda p: False)
    rec = {"classification": "candidate", "socket_path": "/tmp/s-unconf",
           "pid": os.getpid(), "path_based": False, "client_count": 0}
    acted = reap([rec], dry_run=False, only_safe=True)
    assert killed == [], "an unconfirmed live candidate must not be killed"
    assert not acted


# ── #4136: PROVENANCE GUARD (T2/T3/T4) ──────────────────────────────────────
# Declared adversarial surface (the escalated set of #4098; implementation
# issue #4136):
#   IN SCOPE — T2 (an attacker-authored candidate dir, owned by a DIFFERENT
#   local uid, authorizes a SIGTERM), T3 (the kill path rmtrees a
#   registry-supplied `dir=` pointing at a bystander), T4 (discovery↔action
#   TOCTOU: the ownership verdict is re-read at the action), and the added
#   class T3b (the quarantine sweep rmtrees a foreign-owned
#   `*.reaper-stale-*` dir).
#   OUT OF SCOPE — same-uid co-tenants (already inside the trust boundary),
#   and an INTERMEDIATE path-component swap (`O_NOFOLLOW` protects the final
#   component; final-component refusal + the action-time ownership read are
#   what is covered here). No override/allowlist for cross-uid reaping exists
#   BY DECISION (#4136).
#   #4237 (surfaced by this section's adversarial review, rated out of scope
#   there): the final-component refusal above is defeated by the path's
#   SPELLING — a trailing separator makes the kernel resolve the final
#   component as a directory — so `_normalize_candidate_dir` now runs first
#   and the guard and its action share one path string. Same class, closed
#   in scope: `test_dir_owned_by_euid_refuses_a_trailing_separator_symlink`,
#   `test_cleanup_tempdir_leaves_a_trailing_separator_symlink_target_intact`.
# A second local uid cannot be created from a test process without root, so
# the foreign-uid precondition is simulated the way the guard READS it: the
# invoking `os.geteuid()` is made to differ from the directory's real
# `st_uid`. That is the exact inequality the guard tests, asserted against a
# real st_uid — the guard itself is never mocked (except where a per-path
# ownership split is required to isolate T3 while the kill is admitted).

def _owned_dir(base: Path, name: str) -> str:
    d = base / name
    d.mkdir()
    return str(d)


def _foreign_euid_of(path: str):
    """A geteuid value that differs from `path`'s real owner (the cross-uid
    inequality the provenance guard reads)."""
    return os.stat(path).st_uid + 1


def test_provenance_guard_reads_real_ownership(monkeypatch, tmp_path):
    """`_dir_owned_by_euid` is the boundary: same-uid dir -> True; a foreign
    owner, a missing path, a non-directory, a symlink, and None all fail
    closed."""
    from tortoise import embedded_reaper as R
    owned = _owned_dir(tmp_path, "tmp_owned")
    assert R._dir_owned_by_euid(owned) is True
    monkeypatch.setattr(os, "geteuid", lambda: _foreign_euid_of(owned))
    assert R._dir_owned_by_euid(owned) is False
    monkeypatch.undo()
    assert R._dir_owned_by_euid(str(tmp_path / "does-not-exist")) is False
    plain = tmp_path / "plain-file"
    plain.write_text("x")
    assert R._dir_owned_by_euid(str(plain)) is False
    link = tmp_path / "link-to-owned"
    link.symlink_to(owned, target_is_directory=True)
    assert R._dir_owned_by_euid(str(link)) is False
    assert R._dir_owned_by_euid(None) is False


def test_reap_refuses_to_kill_from_a_foreign_owned_candidate_dir(
        monkeypatch, tmp_path):
    """T2 (#4136): a candidate dir owned by a DIFFERENT local uid cannot
    authorize a SIGTERM, however complete the evidence inside it (the
    decoy's fake RESP server, pidfile and owner records are all the
    attacker's)."""
    from tortoise import embedded_reaper as R
    killed = []
    monkeypatch.setattr(R, "_kill", lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr(R, "_active_client_count", lambda _s: 0)
    monkeypatch.setattr(R, "_is_detached", lambda p: True)
    decoy = _owned_dir(tmp_path, "tmpEVIL")  # this process owns it...
    monkeypatch.setattr(os, "geteuid", lambda: _foreign_euid_of(decoy))
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": os.path.join(decoy, "redis.socket"),
           "dbdir": decoy, "pid": os.getpid(), "path_based": False,
           "settings": {"dir": decoy, "dbfilename": "redis.db"},
           "_orphan_confirmed": True}
    acted = R.reap([rec], dry_run=False, only_safe=True)
    assert killed == [], "a foreign-owned candidate dir authorized a SIGTERM"
    assert acted == []
    assert os.path.isdir(decoy), "kill-path cleanup ran on a foreign dir"


def test_reap_kills_from_a_same_uid_candidate_dir(monkeypatch, tmp_path):
    """Control for T2: the legitimate same-uid population is unaffected."""
    from tortoise import embedded_reaper as R
    killed = []
    monkeypatch.setattr(R, "_kill", lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr(R, "_active_client_count", lambda _s: 0)
    monkeypatch.setattr(R, "_is_detached", lambda p: True)
    owned = _owned_dir(tmp_path, "redislite_owned")
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": os.path.join(owned, "redis.socket"),
           "dbdir": owned, "pid": os.getpid(), "path_based": False,
           "settings": {"dir": owned, "dbfilename": "redis.db"},
           "_orphan_confirmed": True}
    acted = R.reap([rec], dry_run=False, only_safe=True)
    assert killed == [os.getpid()]
    assert acted


def test_reap_refuses_socketless_kill_without_a_pid_binding(
        monkeypatch, tmp_path):
    """T2/T4 socket-less arm (#4136): when the candidate dir is gone, the
    kill is authorized ONLY by the pid's own argv naming that dir — an
    attacker's decoy whose dir vanished mid-sweep is refused (fail closed)."""
    from tortoise import embedded_reaper as R
    killed = []
    monkeypatch.setattr(R, "_kill", lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr(R, "_active_client_count", lambda _s: 0)
    monkeypatch.setattr(R, "_is_detached", lambda p: True)
    monkeypatch.setattr(R, "_socket_dir_from_cmdline", lambda p: None)
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": "/nonexistent/4136/redis.socket",
           "dbdir": "/nonexistent/4136", "pid": os.getpid(),
           "path_based": False, "_orphan_confirmed": True}
    acted = R.reap([rec], dry_run=False, only_safe=True)
    assert killed == [], "an unbound socket-less record authorized a kill"
    assert acted == []


def test_reap_kill_path_refuses_to_rmtree_a_foreign_owned_reg_dir(
        monkeypatch, tmp_path):
    """T3 (#4136): `reap()`'s post-kill cleanup must not rmtree a
    registry-supplied `dir=` that is foreign-owned. The kill IS admitted
    (the candidate dir is ours), so this isolates the CLEANUP guard from the
    kill-admission guard — the per-path ownership split is how a second uid
    is simulated without root."""
    from tortoise import embedded_reaper as R
    killed = []
    monkeypatch.setattr(R, "_kill", lambda pid, timeout: killed.append(pid))
    monkeypatch.setattr(R, "_active_client_count", lambda _s: 0)
    sock_dir = _owned_dir(tmp_path, "redislite_owned")
    bystander = _owned_dir(tmp_path, "tortoise_bystander")
    (Path(bystander) / "important.txt").write_text("keep\n")
    real_guard = R._dir_owned_by_euid
    monkeypatch.setattr(
        R, "_dir_owned_by_euid",
        lambda p: (False if os.path.realpath(p) == os.path.realpath(bystander)
                   else real_guard(p)))
    rec = {"classification": "candidate", "dir_missing": False,
           "socket_path": os.path.join(sock_dir, "redis.socket"),
           "dbdir": sock_dir, "pid": os.getpid(), "path_based": False,
           "settings": {"dir": bystander, "dbfilename": "redis.db"}}
    R.reap([rec], dry_run=False, only_safe=False)
    assert killed == [os.getpid()], "test setup: the kill must be admitted"
    assert not os.path.exists(sock_dir), \
        "the candidate's OWN dir must still be cleaned after a kill"
    assert os.path.exists(bystander), \
        "kill-path cleanup rmtree'd a foreign-owned reg_dir (T3)"
    assert (Path(bystander) / "important.txt").exists()


def test_cleanup_tempdir_refuses_a_foreign_owned_dir(monkeypatch, tmp_path):
    """T3 choke point (#4136): EVERY rmtree goes through `_cleanup_tempdir`,
    which refuses a foreign-owned target."""
    from tortoise import embedded_reaper as R
    victim = _owned_dir(tmp_path, "tortoise_bystander")
    (Path(victim) / "data.txt").write_text("keep\n")
    monkeypatch.setattr(os, "geteuid", lambda: _foreign_euid_of(victim))
    assert R._cleanup_tempdir(victim) is False
    assert os.path.isdir(victim), "a foreign-owned dir was rmtree'd"
    assert (Path(victim) / "data.txt").read_text() == "keep\n"


def test_cleanup_tempdir_still_removes_a_same_uid_dir(monkeypatch, tmp_path):
    """Control for the choke point: same-uid removal is unchanged."""
    from tortoise import embedded_reaper as R
    owned = _owned_dir(tmp_path, "tortoise_owned")
    result = R._cleanup_tempdir(owned)
    assert result is not False, "same-uid removal must never be refused"
    assert not os.path.exists(owned)


def test_dir_owned_by_euid_refuses_a_trailing_separator_symlink(tmp_path):
    """#4237: a trailing separator must not turn a REFUSED final symlink into
    an authorized one.

    `O_NOFOLLOW` protects the final component only, and a trailing separator
    (or its POSIX-identical `/.` spelling) makes the kernel resolve that
    component as a directory — `os.open("<link>/", O_RDONLY|O_DIRECTORY|
    O_NOFOLLOW)` SUCCEEDS on macOS and `fstat` then reports the TARGET's
    `st_uid`. The guard must return the same no-follow verdict for every
    spelling of the same path, so the record can never authorize an action on
    a directory it never proved ours.
    """
    from tortoise import embedded_reaper as R
    owned = _owned_dir(tmp_path, "tm4237_owned")
    link = tmp_path / "tm4237_link"
    link.symlink_to(owned, target_is_directory=True)
    assert R._dir_owned_by_euid(str(link)) is False
    for form in (str(link) + os.sep,
                 str(link) + os.sep + ".",
                 str(link) + os.sep + "." + os.sep):
        assert R._dir_owned_by_euid(form) is False, (
            f"{form!r} followed the final symlink through the "
            f"trailing-separator spelling (#4237)")
    # The separator itself is not what fails — a GENUINE owned dir stays
    # accepted with one (normalization, not rejection), so legitimate
    # `dir=/tmp/x/` registry values are not silently stranded.
    assert R._dir_owned_by_euid(owned + os.sep) is True
    assert R._dir_owned_by_euid(owned + os.sep + ".") is True
    # A path that is only separators IS the filesystem root: fail closed.
    assert R._dir_owned_by_euid(os.sep) is False
    assert R._dir_owned_by_euid(os.sep + os.sep) is False


def test_cleanup_tempdir_leaves_a_trailing_separator_symlink_target_intact(
        tmp_path):
    """#4237 end-to-end: `_cleanup_tempdir("<symlink-to-our-dir>/")` must
    REFUSE, not rmtree the TARGET.

    `shutil.rmtree` refuses a symlink at the top level only when it can see
    one (`os.path.islink("<link>/")` is False and the fd it opens is the
    target), so BOTH the guard and the removal follow the symlink through the
    separator. The target here is same-uid — the declared-in-scope half of
    #4136 — which makes the guard's own verdict the only thing between the
    call and the target's contents.
    """
    from tortoise import embedded_reaper as R
    target = tmp_path / "tm4237_target"
    target.mkdir()
    (target / "important.txt").write_text("keep\n")
    link = tmp_path / "tm4237_link"
    link.symlink_to(target, target_is_directory=True)

    assert R._cleanup_tempdir(str(link) + os.sep) is False
    assert R._cleanup_tempdir(str(link) + os.sep + ".") is False
    assert (target / "important.txt").read_text() == "keep\n", (
        "the trailing separator made _cleanup_tempdir rmtree the symlink's "
        "target (#4237)")
    # Control: the bare symlink was already refused, and stays refused.
    assert R._cleanup_tempdir(str(link)) is False
    assert (target / "important.txt").exists()


def test_cleanup_tempdir_binds_rmtree_to_the_normalized_path(
        monkeypatch, tmp_path):
    """#4237 guard/action agreement: the path handed to `shutil.rmtree` is the
    SAME string the ownership verdict was read from, so rmtree's own
    top-level symlink refusal cannot be defeated by the spelling the caller
    used (a verdict read from one path and an action taken on another is the
    defect class, not just the symlink)."""
    from tortoise import embedded_reaper as R
    seen = []
    monkeypatch.setattr(R.shutil, "rmtree",
                        lambda p, **kw: seen.append(p))
    owned = _owned_dir(tmp_path, "tm4237_owned")
    assert R._cleanup_tempdir(owned + os.sep) is True
    assert seen == [owned], f"rmtree got {seen!r}, not the guarded path"


def test_stale_action_refuses_a_foreign_owned_dir(monkeypatch):
    """T4/T3 stale path (#4136): the rename-aside + rmtree action refuses a
    directory not owned by the invoking euid."""
    from tortoise import embedded_reaper as R
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        monkeypatch.setattr(os, "geteuid",
                            lambda: _foreign_euid_of(str(dbdir)))
        acted = R._remove_stale_socket_dir(_stale_record(dbdir, sock),
                                           dry_run=False)
        assert acted is None, "stale action acted on a foreign-owned dir"
        assert os.path.exists(dbdir)


def test_stale_action_rechecks_ownership_at_action_time(monkeypatch):
    """T4 (#4136): the ownership verdict is re-read at the ACTION, not
    trusted from discovery or the guard chain — the world changes mid-chain
    and the action must still refuse."""
    from tortoise import embedded_reaper as R
    with _stale_dir_env() as (dbdir, sock):
        _backdate_dir(dbdir)
        rec = _stale_record(dbdir, sock)
        real_probe = R._probe_socket_any
        real_geteuid = os.geteuid
        flipped = {"done": False}

        def probe_then_flip(path, timeout=R.PROBE_SOCKET_TIMEOUT):
            out = real_probe(path, timeout=timeout)
            # T4: ownership state changes AFTER the guard chain has begun.
            os.geteuid = lambda: real_geteuid() + 1
            flipped["done"] = True
            return out

        monkeypatch.setattr(R, "_probe_socket_any", probe_then_flip)
        try:
            acted = R._remove_stale_socket_dir(rec, dry_run=False)
        finally:
            os.geteuid = real_geteuid
        assert flipped["done"], "test setup: the guard chain must have run"
        assert acted is None, \
            "action trusted a stale verdict instead of re-reading ownership"
        assert os.path.exists(dbdir), "dir removed despite the mid-chain swap"


def test_quarantine_sweep_refuses_a_foreign_owned_dir(monkeypatch):
    """T3b (#4136): the quarantine sweep's rmtree refuses a
    `*.reaper-stale-*` dir not owned by our euid — the marker gate is a
    plain `exists` on attacker-authorable content, so it is not provenance."""
    from tortoise import embedded_reaper as R
    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        q = base / "tmpQ.reaper-stale-1"
        q.mkdir()
        _mark_quarantine(str(q))
        sp = q / "redis.socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sp))
        s.close()  # dead socket -> would otherwise be removed
        monkeypatch.setattr(R, "_real_gettempdir", lambda: str(base))
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(base))
        monkeypatch.setattr(os, "geteuid", lambda: _foreign_euid_of(str(q)))
        removed = R._sweep_quarantine_dirs(dry_run=False)
        assert str(q) not in removed
        assert q.exists(), "quarantine sweep rmtree'd a foreign-owned dir"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_pid_cmdline_names_dir_binds_without_the_config_file(
        monkeypatch, tmp_path):
    """The socket-less provenance arm must not need the config file to still
    exist: redislite's macOS argv names `<dbdir>/redis.config`, which the
    dir's deletion removes — argv ALONE must bind, or a genuine socket-less
    orphan is stranded (a regression on the per-user-$TMPDIR platform)."""
    from tortoise import embedded_reaper as R
    dbdir = os.path.realpath(_owned_dir(tmp_path, "redislite_gone"))
    gone_cfg = os.path.join(dbdir, "redis.config")
    # Inline form (Linux daemonized re-exec): `--unixsocket <dir>/redis.socket`.
    monkeypatch.setattr(R, "_socket_dir_from_cmdline", lambda p: dbdir)
    monkeypatch.setattr(R, "_cmdline", lambda p: "redis-server --unixsocket x")
    assert R._pid_cmdline_names_dir(os.getpid(), dbdir) is True
    # Config-file argv form (macOS redislite), config file already gone.
    monkeypatch.setattr(R, "_socket_dir_from_cmdline", lambda p: None)
    monkeypatch.setattr(
        R, "_cmdline",
        lambda p: f"redis-server {gone_cfg} --loadmodule /x.so")
    assert R._pid_cmdline_names_dir(os.getpid(), dbdir) is True
    # A DIFFERENT dir named in argv must never authorize this candidate.
    assert R._pid_cmdline_names_dir(os.getpid(), str(tmp_path)) is False
    assert R._pid_cmdline_names_dir(os.getpid(), dbdir + "-other") is False


def test_socketless_binding_never_resolves_the_candidate_path(
        monkeypatch, tmp_path):
    """Adversarial-review Finding 1 (#4136, fail-open): the socket-less arm
    must compare the already-canonical `dbdir` TEXTUALLY, never re-resolve it.
    An attacker who toggles the decoy path from absent to a SYMLINK pointing
    at a directory the victim's own argv names would otherwise forge the pid
    binding and be authorized to SIGTERM the victim."""
    from tortoise import embedded_reaper as R
    victim_dir = os.path.realpath(_owned_dir(tmp_path, "redislite_victim"))
    decoy = tmp_path / "tmpEVIL"  # attacker's path, NOT canonical
    decoy.symlink_to(victim_dir, target_is_directory=True)
    monkeypatch.setattr(R, "_socket_dir_from_cmdline", lambda p: victim_dir)
    monkeypatch.setattr(R, "_cmdline", lambda p: "redis-server --unixsocket x")
    # Resolving the decoy would land on victim_dir and forge the binding.
    assert R._pid_cmdline_names_dir(os.getpid(), str(decoy)) is False
    # And the refusal path must refuse the whole record (never authorize).
    refusal = R._kill_provenance_refusal(
        {"dbdir": str(decoy), "socket_path": str(decoy / "redis.socket"),
         "pid": os.getpid()})
    assert refusal is not None, "planted symlink forged the socket-less binding"


def test_run_sweep_forwards_jobs_to_reap(monkeypatch):
    """`--jobs N` must reach reap()'s parallel CLIENT LIST pre-probe.

    #4299: `_run_sweep` forwards `jobs` to discover() but called reap()
    WITHOUT it, so reap fell back to its own default (jobs=8) and the flag
    that exists to parallelize the probe pool silently did half its job.

    Mutation: delete `jobs=jobs` from the reap() call in `_run_sweep` and
    this test fails.
    """
    import tortoise.embedded_reaper as R

    captured: dict = {}

    monkeypatch.setattr(R, "discover", lambda jobs=1, **kw: [])
    monkeypatch.setattr(R, "_mark_orphan_confirmation", lambda records: None)
    monkeypatch.setattr(R, "_sweep_quarantine_dirs", lambda dry_run=False: [])

    def _fake_reap(records, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(R, "reap", _fake_reap)

    R._run_sweep(dry_run=True, batch_size=None, only_safe=True, jobs=16,
                 sweep_pid_files=False)

    assert captured.get("jobs") == 16, (
        f"jobs not forwarded to reap(): {captured.get('jobs')!r} "
        "(the flag would silently no-op)")
    # The other kwargs the caller owns must still be forwarded unchanged.
    assert captured.get("only_safe") is True
    assert captured.get("dry_run") is True


def test_reap_nonpositive_jobs_does_not_crash(monkeypatch):
    """#4438 review P2: `--jobs 0` / `--jobs -1` must not crash reap().

    `reap()` builds `ThreadPoolExecutor(max_workers=min(jobs, len(cands)))`
    for its parallel CLIENT LIST pre-probe; a non-positive `jobs` makes that
    `max_workers=0` -> `ValueError: max_workers must be greater than 0`.

    Mutation: delete the `if jobs < 1: jobs = 1` clamp in reap() and this
    raises.
    """
    import tortoise.embedded_reaper as R

    records = [
        {"classification": "candidate", "socket_path": "/nonexistent/a.sock"},
        {"classification": "candidate", "socket_path": "/nonexistent/b.sock"},
    ]
    monkeypatch.setattr(R, "_active_client_count", lambda path: None)
    for jobs in (0, -1):
        acted = R.reap(records, dry_run=True, jobs=jobs)
        assert isinstance(acted, list)


def test_run_sweep_clamps_nonpositive_jobs_to_one(monkeypatch):
    """`_run_sweep` clamps a non-positive `jobs` before reap() sees it.

    Pins the CLI `--jobs 0` / `--jobs -1` path (`_run_sweep` is the only
    caller of `reap` from main()). Mutation: delete the clamp in
    `_run_sweep` and `captured["jobs"]` is 0/-1.
    """
    import tortoise.embedded_reaper as R

    captured: dict = {}

    def _fake_reap(records, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(R, "discover", lambda jobs=1, **kw: [])
    monkeypatch.setattr(R, "_mark_orphan_confirmation", lambda records: None)
    monkeypatch.setattr(R, "_sweep_quarantine_dirs", lambda dry_run=False: [])
    monkeypatch.setattr(R, "reap", _fake_reap)

    for jobs in (0, -1):
        captured.clear()
        R._run_sweep(dry_run=True, batch_size=None, only_safe=True, jobs=jobs,
                     sweep_pid_files=False)
        assert captured.get("jobs") == 1, (
            f"non-positive jobs reached reap(): {captured.get('jobs')!r}")


# ── #4740 review 4: the end-sweep's `cleared` derivation ───────────────────
# `sweep_until_cleared` is the loop conftest's session-end sweep runs. Its
# `cleared` field is the sweep's own budget/stop-condition claim, carried for
# diagnosis — not a field the CI orphan gate decides its verdict on; review 4
# found the previous `cleared = not acted` reported True for a deadline-aborted
# sweep (`reap()` breaks on its first record and returns [], which is not proof
# the backlog is clear). These cases pin all four stop shapes.


def _scan_aware(records, complete=True):
    """A `_run_sweep`-shaped result: a list carrying `.complete`."""
    from tortoise.embedded_reaper import _ScanAwareList

    out = _ScanAwareList(records)
    out.complete = complete
    return out


def test_sweep_until_cleared_healthy_path():
    """Acting, then an empty iteration with budget remaining → cleared."""
    from tortoise.embedded_reaper import sweep_until_cleared

    responses = iter([_scan_aware([{"pid": 1}]), _scan_aware([])])
    total, cleared, exited = sweep_until_cleared(
        responses.__next__, deadline=1030.0, clock=lambda: 1000.0)
    assert (total, cleared, exited) == (1, True, 0)


def test_sweep_until_cleared_already_expired_deadline_is_not_cleared():
    """The abort the fix exists for: reap() hits an already-expired deadline
    on its first record and returns []. `not acted` must not read as clear."""
    from tortoise.embedded_reaper import sweep_until_cleared

    total, cleared, exited = sweep_until_cleared(
        lambda: _scan_aware([]), deadline=999.0, clock=lambda: 1000.0)
    assert (total, cleared, exited) == (0, False, 0)


def test_sweep_until_cleared_spent_budget_after_work_is_not_cleared():
    """The budget runs out while servers are still being acted on: the loop
    must STOP on the spent deadline (not keep iterating) and report not
    cleared. `run_one` is a bounded sequence so removing the deadline break
    shows up as a different `total`, not a hang."""
    from tortoise.embedded_reaper import sweep_until_cleared

    responses = iter([
        _scan_aware([{"pid": 1}]),
        _scan_aware([{"pid": 2}]),
        _scan_aware([]),
    ])
    total, cleared, exited = sweep_until_cleared(
        responses.__next__, deadline=1030.0, clock=lambda: 9999.0)
    assert (total, cleared, exited) == (1, False, 0)


def test_sweep_until_cleared_truncated_scan_is_not_cleared():
    """A partial discovery scan that acted on nothing proves nothing, even
    with budget remaining (`.complete` is fail-closed False)."""
    from tortoise.embedded_reaper import sweep_until_cleared

    total, cleared, exited = sweep_until_cleared(
        lambda: _scan_aware([], complete=False), deadline=1030.0,
        clock=lambda: 1000.0)
    assert (total, cleared, exited) == (0, False, 0)


def test_build_end_sweep_report_defaults_to_the_real_monotonic_clock():
    """#4740 review 10: the load-bearing `clock` default is the builder's.

    All four stop-shape cases above inject `clock=`, and production
    (`tests/conftest.py`'s `_sweep`) reaches the clock only through
    `build_end_sweep_report` with three positional args (no `clock`) — the
    builder passes its OWN `clock` explicitly into `sweep_until_cleared`. So
    the default production actually runs with is the builder's, not
    `sweep_until_cleared`'s. A default of `lambda: 0.0` makes
    `clock() < deadline` always true, so a deadline-aborted sweep reports
    `cleared=true` — reported as finished rather than exhausted, losing the
    exhausted-budget diagnostic. `cleared` is a diagnostic flag that does not
    decide the gate's verdict at any measured count. No clock is injected here.
    """
    import inspect
    import time

    from tortoise.embedded_reaper import build_end_sweep_report

    default = inspect.signature(
        build_end_sweep_report).parameters["clock"].default
    assert default is time.monotonic, (
        f"build_end_sweep_report's clock default must be the real monotonic "
        f"clock, got {default!r}"
    )
    # A deadline already in the past, with the REAL default: the empty
    # iteration is an already-expired abort, never a cleared backlog.
    report = build_end_sweep_report(
        lambda: _scan_aware([]), deadline=time.monotonic() - 1,
        probe=lambda: [])
    assert report["cleared"] is False


def test_hygiene_report_threads_cleared_verbatim():
    """#4740 review 6: the report builder must use the declared field set AND
    thread `cleared` through verbatim.

    `cleared` is a diagnostic flag that does not decide the gate's verdict at
    any measured count. This is behavioural — the real module is imported and
    called — so the AST shapes that passed the round-5 pin (a subscript store,
    a dead branch around the literal, a tuple reorder) cannot satisfy it.
    """
    from tortoise.embedded_reaper import (
        _HYGIENE_REPORT_FIELDS,
        _hygiene_report,
    )

    assert _hygiene_report(0, False, 1, 5, 0, 4, [])["cleared"] is False
    assert _hygiene_report(1, True, 13, 22, 3, 9, [])["cleared"] is True
    report = _hygiene_report(0, False, 1, 5, 0, 4, [])
    assert set(report) == set(_HYGIENE_REPORT_FIELDS)
    assert tuple(report) == _HYGIENE_REPORT_FIELDS


# ── #4740 review 9: the end-sweep COMPOSITION, pinned behaviourally ───────
# The composition — pre-sweep probe (`before`), the sweep, post-sweep probe
# (`left`), and the report built from them — used to be pinned by a static AST
# check over `tests/conftest.py`'s `_sweep` source. Eight review rounds each
# closed one syntactic bypass while the next found another (`left = max(...)`,
# then `for left in (...)`, `if (left := ...)`, `with ... as left`) — a static
# shape check cannot prove a runtime data-flow property, and each bypassed pin
# fell silent in exactly the way the pin existed to prevent. The composition
# now lives in the real `build_end_sweep_report`; these tests DRIVE it, so
# every bypass above is a wrong VALUE or a wrong call count — caught by
# behaviour, which syntax cannot reach.


def test_live_embedded_server_count_wraps_the_probe(monkeypatch):
    """`live_embedded_server_count` = len(probe), or None for a failed probe.

    The three cases are deliberately different answers: a constant return for
    either half (`return 0`, or `0` where `None` belongs) cannot satisfy 0, 3
    and None at once.
    """
    import tortoise.embedded_reaper as _R

    monkeypatch.setattr(_R, "_pgrep_redis_servers_or_none", lambda: [])
    assert _R.live_embedded_server_count() == 0
    monkeypatch.setattr(
        _R, "_pgrep_redis_servers_or_none", lambda: [111, 222, 333])
    assert _R.live_embedded_server_count() == 3
    monkeypatch.setattr(_R, "_pgrep_redis_servers_or_none", lambda: None)
    assert _R.live_embedded_server_count() is None


def test_build_end_sweep_report_reads_probe_before_and_after_the_sweep():
    """`before`/`left` are the FIRST and SECOND probe readings, in that order.

    The probe returns 5 then 3, so a swapped arrangement, a probe replaced by
    a constant, and a post-probe rebind (`left = max(probe() or 0, 1000000)`,
    or the `for`/`with`/walrus rebinding forms) each produce the wrong dict or
    the wrong call log.
    """
    from tortoise.embedded_reaper import (
        _HYGIENE_REPORT_FIELDS,
        build_end_sweep_report,
    )

    readings = iter([[11, 12, 13, 14, 15], [21, 22, 23]])
    calls = []

    def probe():
        value = next(readings)
        calls.append(value)
        return value

    responses = iter([_scan_aware([{"pid": 1}]), _scan_aware([])])
    report = build_end_sweep_report(
        responses.__next__, deadline=1030.0, probe=probe,
        clock=lambda: 1000.0,
    )
    assert [len(c) for c in calls] == [5, 3], (
        "the probe must be called exactly twice — before the sweep, then after"
    )
    assert report == {"reaped": 1, "exited": 0, "cleared": True,
                      "left": 3, "before": 5, "own_left": None,
                      "declined_left_pids": None}
    assert tuple(report) == _HYGIENE_REPORT_FIELDS


def test_build_end_sweep_report_threads_the_sweep_outcome():
    """`cleared` is the sweep's own outcome, never hardcoded or recomputed.

    An already-expired deadline makes `sweep_until_cleared` return
    `cleared=False`; a builder that hardcoded `True` (or re-derived it from
    the count after the call) greens the deadline-aborted backlog the CI gate
    exists to catch.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    report = build_end_sweep_report(
        lambda: _scan_aware([]), deadline=0.0, probe=lambda: [1, 2],
        clock=lambda: 1000.0,
    )
    assert report["reaped"] == 0
    assert report["cleared"] is False


def test_reap_counts_a_candidate_that_exited_on_its_own():
    """#6984: `exited` is MEASURED at the dead-pid branch, not derived.

    A `candidate` whose pid dies between discovery and the kill attempt is the
    natural exit the gate's accounting identity used to read as a broken sweep.
    `reap()` counts it on the acted list's `exited` attribute. A record with no
    pid is not a server and must not be counted — otherwise the identity could
    be satisfied by non-servers, weakening it.
    """
    from tortoise.embedded_reaper import reap

    dead = {"classification": "candidate", "pid": 99999999,
            "socket_path": "/tmp/nonexistent-6984-dead.sock"}
    acted = reap([dead], dry_run=False)
    assert len(acted) == 0, "a dead pid must never be acted on"
    assert acted.exited == 1, "the observed natural exit must be counted"

    no_pid = {"classification": "candidate", "pid": None,
              "socket_path": "/tmp/nonexistent-6984-nopid.sock"}
    acted_none = reap([no_pid], dry_run=False)
    assert acted_none.exited == 0, "a record with no pid is not a server"


def test_sweep_until_cleared_accumulates_observed_natural_exits():
    """#6984: `exited` sums the natural exits observed across iterations.

    A single iteration's count would drop an exit observed in an earlier
    iteration (the loop re-runs `run_one` until it acts on nothing), leaving the
    gate's identity short by exactly that many.
    """
    from tortoise.embedded_reaper import sweep_until_cleared

    first = _scan_aware([{"pid": 1}])
    first.exited = 2
    second = _scan_aware([])
    second.exited = 1
    total, cleared, exited = sweep_until_cleared(
        iter([first, second]).__next__, deadline=1030.0,
        clock=lambda: 1000.0)
    assert (total, cleared, exited) == (1, True, 3)


def test_build_end_sweep_report_threads_observed_natural_exits():
    """#6984: the gate's identity term reaches the report verbatim.

    `before` and `left` are the two probe readings; the natural-exit count the
    sweep observed sits between them. A builder that dropped it leaves the gate
    with the pre-#6984 identity and re-introduces the false red.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    empty = _scan_aware([])
    empty.exited = 4
    report = build_end_sweep_report(
        iter([empty]).__next__, deadline=1030.0,
        probe=lambda: [1, 2, 3, 4, 5, 6], clock=lambda: 1000.0)
    assert report["exited"] == 4
    assert report == {"reaped": 0, "exited": 4, "cleared": True,
                      "left": 6, "before": 6, "own_left": None,
                      "declined_left_pids": None}


# ── #8599: the vanished-before-discovery window ──────────────────────────
# The identity's OTHER unaccounted window. `exited` (#6984) can only claim a
# server the sweep SAW — alive at discovery, dead at kill time. A server alive
# at the pre-sweep probe that shuts down BEFORE `reap()` discovers anything is
# in none of `reaped`/`exited`/`left`, so the gate read the shortfall as "the
# sweep's own measurement is broken" on a run whose pytest passed. Measured
# nine times on diffs that cannot move a server's lifetime (before=4/5/10/11/
# 15/20/28/32/44, every one `pytest rc 0`; the 15 re-recorded on THIS PR at
# reaped=0, exited=0, left=14).


def test_vanished_before_discovery_accounts_for_a_self_exit_it_never_saw():
    """A server in `before` that discovery never saw and `left` no longer has.

    `before` is read before `reap()` discovers anything, so this server is in
    no bucket at all. The term must count it, or the gate reds a green run.
    """
    from tortoise.embedded_reaper import _vanished_before_discovery

    # pid 1 left before discovery; 2 and 3 were discovered, 4 is still alive.
    assert _vanished_before_discovery([1, 2, 3, 4], {2, 3}, [4]) == 1
    # Nothing vanished: every pre-sweep pid was discovered or is still there.
    assert _vanished_before_discovery([1, 2], {1, 2}, [1, 2]) == 0
    # Two vanished.
    assert _vanished_before_discovery([1, 2, 7, 8], {7}, [8]) == 2


def test_vanished_before_discovery_does_not_claim_a_discovered_lost_server():
    """THE FALSIFIABILITY PIN: a server the sweep SAW and then lost is NOT
    claimed by the vanished term.

    #6984 refused the complement `before - reaped - left` because it makes the
    identity a tautology — it holds for EVERY report, retiring the one control
    derived from the sweep's own work. `discovered_pids` is what keeps this
    term a measurement: a candidate that was alive at discovery and is in
    neither `reaped` nor `left` stays a shortfall, and the identity still
    REDs.
    """
    from tortoise.embedded_reaper import _vanished_before_discovery

    # Every pre-sweep pid was examined; one then vanished from `left` without
    # being reaped. That is a LOST server, not a self-exit, so the term must
    # report 0 and leave the shortfall for the gate.
    assert _vanished_before_discovery([1, 2], {1, 2}, [1]) == 0
    # Removing the discovery observation is the ONLY way it reads as vanished.
    assert _vanished_before_discovery([1, 2], set(), [1]) == 1


def test_vanished_before_discovery_does_not_claim_a_server_still_alive():
    """A server still alive at `left` is already counted by `left`.

    Claiming it here too would double-count, letting the term mask a genuine
    shortfall — the fail-open direction.
    """
    from tortoise.embedded_reaper import _vanished_before_discovery

    assert _vanished_before_discovery([1, 2, 3], {1}, [2, 3]) == 0


def test_vanished_before_discovery_is_unmeasured_when_a_read_is_missing():
    """Unmeasured is None, never 0 — a failed read must not report a
    confident "nothing vanished" (the #10255 review A rule, same class).
    """
    from tortoise.embedded_reaper import _vanished_before_discovery

    assert _vanished_before_discovery(None, {1}, [1]) is None
    assert _vanished_before_discovery([1], None, [1]) is None
    assert _vanished_before_discovery([1], {1}, None) is None


def test_build_end_sweep_report_folds_the_vanished_window_into_exited():
    """End-to-end on the measured CI shape: before=15, reaped=0, exited=0,
    left=14 (`pytest rc 0`) — the exact false red this PR was blocked by.

    The identity is what the gate evaluates, so it is asserted as the
    inequality rather than as a field, and the SAME call is then re-run with
    the vanished pid reported as DISCOVERED: the term must stop claiming it
    and the shortfall must come back. Without that second half the first is
    satisfied by any constant.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    pre = list(range(1, 16))
    post = list(range(2, 16))

    def report(discovered):
        sweep = _scan_aware([])
        sweep.discovered_pids = discovered
        return build_end_sweep_report(
            iter([sweep]).__next__, deadline=1030.0,
            probe=iter([pre, post]).__next__, clock=lambda: 1000.0)

    healed = report(set(range(2, 16)))
    assert (healed["before"], healed["reaped"], healed["left"]) == (15, 0, 14)
    assert healed["exited"] == 1, (
        "the one server that shut down before discovery is accounted as a "
        "natural exit it is"
    )
    assert (healed["reaped"] + healed["exited"] + healed["left"]) >= healed["before"], (
        "the gate's accounting identity must hold on this shape — it is the "
        "false red of #8599 / #10757"
    )

    lost = report(set(range(1, 16)))
    assert lost["exited"] == 0, (
        "a server discovery EXAMINED must never be claimed as vanished"
    )
    assert (lost["reaped"] + lost["exited"] + lost["left"]) < lost["before"], (
        "the identity must still be violated by a discovered-then-lost server, "
        "or the term has become the complement #6984 refused"
    )


def test_declined_pids_gone_measures_a_declined_server_against_left():
    """#11427: the THIRD window — examined, DECLINED, then gone.

    A declined candidate is in `discovered_pids` (so #8599's vanished term
    cannot claim it), is never killed (so `reaped` cannot) and is never re-read
    for liveness (so #6984's dead-pid branch cannot). Its self-shutdown was
    therefore in no bucket at all, and the gate red the run.
    """
    from tortoise.embedded_reaper import _declined_pids_gone

    # pid 7 was declined and is gone at `left`; 8 was declined and is still
    # alive there — `left` already counts 8, so claiming it would DOUBLE-count
    # and mask a genuine shortfall.
    assert _declined_pids_gone({7, 8}, [8, 9], {7, 8}) == 1
    assert _declined_pids_gone({7, 8}, [7, 8], {7, 8}) == 0
    # No declines at all is a measured 0, not an unmeasured None.
    assert _declined_pids_gone(set(), [8], {8}) == 0
    # Any observation missing = UNMEASURED, never a confident 0 (#10255 A).
    assert _declined_pids_gone(None, [8], {8}) is None
    assert _declined_pids_gone({7}, None, {7}) is None
    assert _declined_pids_gone({7}, [8], None) is None, (
        "without the pre-sweep population the declined set cannot be bounded "
        "to it, so the term is UNMEASURED rather than unbounded"
    )


def test_declined_pids_gone_is_bounded_to_the_before_population():
    """#11427 round 5 (P2, fail-open): the declined term must not claim a
    server that `before` never held.

    `declined` is accumulated over every iteration's DISCOVERY, and discovery
    sees servers the pre-sweep probe did not contain: a sibling suite's server
    started MID-sweep is discovered, and `only_safe=True` declines every live
    ephemeral candidate. If that server then shuts itself down before the
    post-sweep probe, an unbounded term claims it as one of OUR natural exits
    — and `exited` is an addend in `reaped + exited + left >= before`, so the
    claim cancels exactly one server this sweep genuinely lost. That is a
    FALSE PASS on a broken sweep, the direction the term's own docstring
    refuses.

    The sibling term `_vanished_before_discovery` is bounded to `before` by
    construction (a set difference FROM it); this one had the bound only in
    prose (#10757 P2: one population per reconciliation).
    """
    from tortoise.embedded_reaper import _declined_pids_gone

    # pid 99 appeared after the pre-sweep probe: it is not ours to claim.
    assert _declined_pids_gone({99}, [], {5}) == 0, (
        "a server `before` never held must never be claimed as our exit"
    )
    # The same disappearance, with the pid inside the measured population.
    assert _declined_pids_gone({5}, [], {5}) == 1, (
        "within the bound the term must still fire, or the fix has replaced "
        "a fail-open term with a dead one"
    )
    # Mixed: only the in-population half counts.
    assert _declined_pids_gone({5, 99}, [], {5}) == 1
    # `left` still wins inside the bound — an alive server is counted by
    # `left`, and claiming it too would double-count.
    assert _declined_pids_gone({5, 99}, [5], {5}) == 0


def test_build_end_sweep_report_folds_the_declined_window_into_exited():
    """End-to-end on the measured CI shape: before=26, reaped=0, exited=0,
    left=25 (`pytest rc 0`) — the false red this lane was dispatched for.

    The population is 26 servers all of which the sweep DECLINED (it killed
    none), one of which shut itself down. The identity is asserted as the
    inequality the gate evaluates, and the SAME shape is re-run with the pid
    NOT declined: then the shortfall must come back, or the term has become the
    complement #6984 refused.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    pre = list(range(1, 27))
    post = list(range(2, 27))

    def report(declined):
        sweep = _scan_aware([])
        sweep.discovered_pids = set(pre)
        sweep.declined_pids = declined
        sweep.exited_pids = set()
        return build_end_sweep_report(
            iter([sweep]).__next__, deadline=1030.0,
            probe=iter([pre, post]).__next__, clock=lambda: 1000.0)

    healed = report(set(pre))
    assert (healed["before"], healed["reaped"], healed["left"]) == (26, 0, 25)
    assert healed["exited"] == 1, (
        "the declined server that shut itself down is accounted as a natural "
        "exit, not read as a broken sweep"
    )
    assert (healed["reaped"] + healed["exited"] + healed["left"]) >= healed["before"], (
        "the gate's accounting identity must hold on this shape — it is the "
        "false red of #11427"
    )

    lost = report(set())
    assert lost["exited"] == 0, (
        "a server this sweep did NOT decline must never be claimed by the "
        "declined term"
    )
    assert (lost["reaped"] + lost["exited"] + lost["left"]) < lost["before"], (
        "with the same before/left and no decline, the shortfall must survive "
        "— otherwise the term is a tautology"
    )

    unmeasured = report(None)
    assert unmeasured["exited"] == 0, (
        "an un-instrumented sweep (no declined reading) must not invent the "
        "missing pid as a natural exit"
    )


def test_build_end_sweep_report_does_not_claim_a_server_that_appeared_mid_sweep():
    """#11427 round 5 (P2, fail-open) — end-to-end on the concurrent-suite shape.

    `before_pids = {5}` (ours, and this sweep is about to lose it). A sibling
    suite starts pid 99 mid-sweep, so discovery examines `{5, 99}` and declines
    99 (a live client). 99 then shuts itself down; 5 is genuinely lost. An
    unbounded declined term claims 99 as a natural exit, `exited` becomes 1 and
    `0 + 1 + 0 >= 1` PASSES — the broken sweep is never reported.

    Same shape with 99 inside `before` must still heal, or the bound has
    swallowed the term it was meant to scope.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    def report(pre, post):
        sweep = _scan_aware([])
        sweep.discovered_pids = {5, 99}
        sweep.declined_pids = {99}
        sweep.exited_pids = set()
        return build_end_sweep_report(
            iter([sweep]).__next__, deadline=1030.0,
            probe=iter([pre, post]).__next__, clock=lambda: 1000.0)

    stranger = report([5], [])
    assert (stranger["before"], stranger["reaped"], stranger["left"]) == (1, 0, 0)
    assert stranger["exited"] == 0, (
        "pid 99 was never in `before` — claiming its self-shutdown as OUR "
        "natural exit buys the gate the slack that hides the lost pid 5"
    )
    assert (stranger["reaped"] + stranger["exited"] + stranger["left"]) < stranger["before"], (
        "fail-closed: the genuine shortfall must survive, which is exactly "
        "what an unbounded declined term erased"
    )

    ours = report([5, 99], [5])
    assert ours["exited"] == 1, (
        "a declined server that WAS in `before` and is gone at `left` is "
        "still a natural exit — the bound must not disarm the #11427 term"
    )
    assert (ours["reaped"] + ours["exited"] + ours["left"]) >= ours["before"], (
        "the healed shape's identity must still hold"
    )


def test_reap_reports_the_pids_it_declined_but_not_the_ones_it_killed_or_saw_dead():
    """#11427: `declined_pids` is the sweep's OWN skip decisions, per record.

    It must be a measurement of what `reap()` decided not to touch: a record
    that was killed (here: dry-run, which takes the same action path) and one
    whose pid was already dead (#6984's observed natural exit, counted by
    `exited`) are NOT declined — claiming either would let the declined term
    launder a server this sweep was responsible for.
    """
    from tortoise.embedded_reaper import reap

    # A live pid, an unattributed/path-based server: the provenance-bearing
    # branch declines it in every mode, without any probe.
    declined_rec = {"classification": "candidate", "pid": os.getpid(),
                    "socket_path": "/tmp/nonexistent-11427-declined.sock",
                    "path_based": True}

    acted = reap([declined_rec], dry_run=True)
    assert declined_rec["pid"] in (acted.declined_pids or set()), (
        "a server the sweep declined must be recorded, or its later "
        "self-shutdown lands in no bucket at all"
    )

    dead = {"classification": "candidate", "pid": 99999999,
            "socket_path": "/tmp/nonexistent-11427-dead.sock"}
    acted_dead = reap([dead], dry_run=False)
    assert acted_dead.exited == 1
    assert 99999999 not in (acted_dead.declined_pids or set()), (
        "an OBSERVED natural exit is already counted by `exited`; counting it "
        "here too would double-count and mask a genuine shortfall"
    )


def test_reap_reports_the_PIDS_its_exited_count_names():
    """#11427 review P2: `exited` is a COUNT; the declined term is a pid SET.

    Reconciling them needs the identities, or a pid declined in one iteration
    and observed dead in a later one is claimed twice — once by `exited`'s
    #6984 branch and again by `_declined_pids_gone`. `exited_pids` is that
    reading, and without it the builder cannot cancel the overlap at all.
    """
    from tortoise.embedded_reaper import reap

    dead = {"classification": "candidate", "pid": 99999998,
            "socket_path": "/tmp/nonexistent-11427-exitpids.sock"}
    # A second, DEAD-at-discovery candidate whose pid is absent: not a server,
    # so it is counted by neither `exited` nor `exited_pids`.
    no_pid = {"classification": "candidate", "pid": None,
              "socket_path": "/tmp/nonexistent-11427-exitpids-nopid.sock"}

    acted = reap([dead, no_pid], dry_run=True)
    assert acted.exited == 1
    assert acted.exited_pids == {99999998}, (
        "the natural exit `exited` counted must be NAMED, or the report "
        "builder cannot tell it apart from a pid it also declined"
    )
    # Not measured and measured-nothing are different readings.
    from tortoise.embedded_reaper import _ScanAwareList
    assert _ScanAwareList().exited_pids is None, (
        "the class default is NOT MEASURED — an un-instrumented seam must not "
        "read as 'no exits to cancel'"
    )


def test_build_end_sweep_report_does_not_claim_a_pid_a_LATER_iteration_killed():
    """#11427: a decline superseded by a kill must not be claimed twice.

    The loop re-runs until an iteration acts on nothing, so a server declined in
    iteration 1 can be KILLED in iteration 2 once whatever blocked it goes away.
    Its disappearance is then counted by `reaped`; leaving it in the accumulated
    declined set would let the term claim the same event a second time — an
    inflated `exited` is exactly what masks a genuine shortfall (fail-open).
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    first = _scan_aware([{"pid": 5}])
    first.discovered_pids = {5, 7}
    first.declined_pids = {7}
    first.exited_pids = set()
    second = _scan_aware([{"pid": 7}])
    second.discovered_pids = {7}
    second.declined_pids = set()
    second.exited_pids = set()
    third = _scan_aware([])
    third.discovered_pids = set()
    third.declined_pids = set()
    third.exited_pids = set()

    report = build_end_sweep_report(
        iter([first, second, third]).__next__, deadline=1030.0,
        probe=iter([[5, 7], []]).__next__, clock=lambda: 1000.0)

    assert report["reaped"] == 2, (
        "both iterations acted, so the loop runs until the empty third one"
    )
    assert report["exited"] == 0, (
        "pid 7 was declined and then KILLED — `reaped` already accounts for "
        "it, so the declined term must not claim it again"
    )


def test_build_end_sweep_report_does_not_claim_an_exit_a_LATER_iteration_observed():
    """#11427 review P2: a decline superseded by an OBSERVED DEATH is not claimed
    twice either — the fail-open twin of the killed case above.

    Each `reap()` call starts with a fresh kill budget, so a server declined in
    iteration 1 (a live client) proceeds in iteration 2. The ordinary trigger
    is the one #11427 is *about*: the client goes away and redislite's
    fire-and-forget `NOSAVE` close takes the server down, so iteration 2 finds
    it DEAD at the liveness check.

    That branch (`:2746`) increments `exited` and does NOT append to `acted`,
    so cancelling only the pids an iteration ACTED on left the pid in the
    accumulated declined set — and `_declined_pids_gone` then claimed the same
    disappearance again. Measured before the fix, on this exact shape:
    `exited` 2 for ONE observed exit. `exited` is the field that makes
    `reaped + exited + left >= before` hold, so every unit of inflation buys
    the orphan gate one unit of slack over the only control it has on a broken
    sweep — the fail-open direction #11427 itself names.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    # iter 1: acts on pid 5, DECLINES pid 7 (a live client).
    first = _scan_aware([{"pid": 5}])
    first.discovered_pids = {5, 7}
    first.declined_pids = {7}
    first.exited_pids = set()
    # iter 2: pid 7 is dead at the liveness check — `exited` counts it ONCE and
    # `acted` is empty, so the loop stops here.
    second = _scan_aware([])
    second.discovered_pids = {7}
    second.declined_pids = set()
    second.exited = 1
    second.exited_pids = {7}

    report = build_end_sweep_report(
        iter([first, second]).__next__, deadline=1030.0,
        probe=iter([[5, 7], []]).__next__, clock=lambda: 1000.0)

    assert report["exited"] == 1, (
        "pid 7 was observed dead ONCE — by the #6984 liveness branch in "
        "iteration 2 — so the declined term must not also claim it from "
        "iteration 1's decline; a second unit here masks a genuine shortfall"
    )
    assert report["reaped"] + report["exited"] + report["left"] == 2, (
        "before=2 with nothing lost: the identity must hold exactly, not by "
        "an inflated `exited` absorbing the difference"
    )


def test_build_end_sweep_report_drops_the_declined_term_when_exit_pids_is_unmeasured():
    """A `declined` reading we cannot reconcile against the exits is UNMEASURED.

    The declined term cancels the pids `exited` already counted. With
    `exited_pids` absent that cancellation cannot be performed at all, so
    claiming the term would risk folding one exit in twice — the fail-open
    direction. Fail closed instead: the gate goes STRICTER (a genuine shortfall
    on this shape survives), never looser.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    sweep = _scan_aware([])
    sweep.discovered_pids = {1, 2}
    sweep.declined_pids = {2}  # present…
    # …but `exited_pids` is NOT reported, so the overlap is unknown.

    report = build_end_sweep_report(
        iter([sweep]).__next__, deadline=1030.0,
        probe=iter([[1, 2], [1]]).__next__, clock=lambda: 1000.0)

    assert report["exited"] == 0, (
        "an unreconcilable declined reading must not claim pid 2 as a natural "
        "exit — `exited` may already have counted it"
    )
    assert report["reaped"] + report["exited"] + report["left"] < report["before"], (
        "fail-closed: the shortfall survives rather than being closed by a "
        "term whose overlap with `exited` cannot be measured"
    )


def test_build_end_sweep_report_leaves_exited_alone_when_the_term_is_unmeasured():
    """An un-instrumented sweep reports UNMEASURED, not zero-vanished.

    A `run_one` that carries no `discovered_pids` (a monkeypatched seam) used
    to be indistinguishable from one that discovered nothing, which would let
    the term claim every absent pid at once.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    report = build_end_sweep_report(
        lambda: _scan_aware([]), deadline=1030.0,
        probe=iter([[1, 2, 3], [2]]).__next__, clock=lambda: 1000.0)
    assert report["exited"] == 0, (
        "without a discovery reading the vanished term is unmeasured — it "
        "must not invent the two missing pids as natural exits"
    )


def test_build_end_sweep_report_UNIONS_the_examined_pids_across_iterations():
    """The per-iteration UNION is load-bearing (#10757 review P3).

    `build_end_sweep_report` accumulates `discovered |= set(pids)` across
    iterations. OVERWRITING instead forgets what iteration 1 examined, so every
    pid that iteration already REAPED is claimed by the vanished term as a
    natural exit — the complement form #6984 refused, and it masks a
    discovered-then-lost server. Nothing pinned it: `discovered = set(pids)`
    left the whole suite green (measured).

    Iteration 1 examines pid 1 and acts on it; iteration 2 acts on nothing, so
    the loop stops. 9 was alive before the sweep, is in nothing discovery
    examined, and is gone afterwards: it is the ONE vanished server. A report
    claiming 2 here is the union having been lost.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    first = _scan_aware([{"pid": 1}], complete=True)
    first.discovered_pids = {1}
    second = _scan_aware([], complete=True)
    second.discovered_pids = set()

    report = build_end_sweep_report(
        iter([first, second]).__next__, deadline=1030.0,
        probe=iter([[1, 9], []]).__next__, clock=lambda: 1000.0)
    assert report["exited"] == 1, (
        "only pid 9 vanished: pid 1 was EXAMINED (and reaped) in iteration 1, so "
        "an exited count of 2 means the union across iterations was overwritten "
        "and the term is claiming a server this sweep itself examined"
    )


def test_reap_reports_the_candidate_pids_it_examined():
    """`reap()` carries the examined CANDIDATE pids; other classes are not
    servers (a `stale_socket` record is a dead pid's leftover directory)."""
    from tortoise.embedded_reaper import reap

    acted = reap([
        {"classification": "candidate", "pid": 99999999,
         "socket_path": "/tmp/nonexistent-8599.sock"},
        {"classification": "protected", "pid": 777,
         "socket_path": "/tmp/nonexistent-8599-protected.sock"},
        {"classification": "candidate", "pid": None,
         "socket_path": "/tmp/nonexistent-8599-nopid.sock"},
    ], dry_run=True)
    assert acted.discovered_pids == {99999999}, (
        "only the pid-bearing candidate was examined as a server; a protected "
        "record and a pid-less record are not"
    )


def test_run_sweep_reports_the_candidate_pids_the_report_builder_reads(monkeypatch):
    """⛔ THE PRODUCER `build_end_sweep_report` READS, PINNED (#10757 review P2).

    `reap()` sets `discovered_pids` on ITS own result — and `_run_sweep` builds a
    SECOND `_ScanAwareList` around `acted` ("read before the wrap below, which
    copies elements only") and sets its own, which is the object
    `build_end_sweep_report` reads through `run_one()`. The test above asserts
    `reap()`'s copy, so the PRODUCTION assignment had no pin at all: forcing
    every `_run_sweep` result to the class default `None` — the exact state of a
    deleted assignment — left 14 tests green (measured), i.e. the #8599 fix
    could be removed from production with the suite still passing.

    So this drives the real entry point and asserts the copy the builder reads.
    """
    from tortoise.embedded_reaper import _run_sweep

    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(dbdir.parent / "locks"))
        monkeypatch.setattr(
            "tortoise.embedded_reaper.discover",
            lambda jobs=1, **kw: _scan_aware([
                {"classification": "candidate", "pid": 99999990,
                 "socket_path": "/tmp/nonexistent-8599-producer.sock"},
                {"classification": "protected", "pid": 777,
                 "socket_path": "/tmp/nonexistent-8599-producer-protected.sock"},
                {"classification": "candidate", "pid": None,
                 "socket_path": "/tmp/nonexistent-8599-producer-nopid.sock"},
            ], complete=True))
        # `phase1_probe` re-classifies by probing the SOCKET, and a fabricated
        # path reads 'undetermined', so it is passed through: this test is about
        # WHICH records `_run_sweep` publishes, not about that probe's own
        # verdicts (pinned separately, #1383).
        monkeypatch.setattr(
            "tortoise.embedded_reaper.phase1_probe", lambda record: record)
        acted = _run_sweep(dry_run=True, batch_size=None, only_safe=True,
                           sweep_pid_files=False)
    assert acted.discovered_pids == {99999990}, (
        "`_run_sweep` must publish the candidate pids it examined — this is the "
        "reading `build_end_sweep_report` folds the vanished term from, and `reap()`'s "
        "identical copy is a DIFFERENT object it never sees"
    )


def test_run_sweep_publishes_the_pids_its_exited_count_names(monkeypatch):
    """⛔ THE PRODUCER `build_end_sweep_report` READS, PINNED (#11427 review P2).

    `reap()` sets `exited_pids` on ITS own result; `_run_sweep` builds a SECOND
    `_ScanAwareList` around `acted` (“read before the wrap below, which copies
    elements only”) and must carry it across — the #8599 copy this mirrors had
    no pin at all until `test_run_sweep_reports_the_candidate_pids_the_report_
    builder_reads`, and forcing its assignment to the class default left 14
    tests green. Same shape, same reason: without the carried set the builder
    cannot cancel an exit it already counted, and claims it twice.
    """
    from tortoise.embedded_reaper import _run_sweep

    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(dbdir.parent / "locks"))
        monkeypatch.setattr(
            "tortoise.embedded_reaper.discover",
            lambda jobs=1, **kw: _scan_aware([
                {"classification": "candidate", "pid": 99999997,
                 "socket_path": "/tmp/nonexistent-11427-exitpids-producer.sock"},
            ], complete=True))
        monkeypatch.setattr(
            "tortoise.embedded_reaper.phase1_probe", lambda record: record)
        acted = _run_sweep(dry_run=True, batch_size=None, only_safe=False,
                           sweep_pid_files=False)
    assert acted.exited == 1, (
        "the #6984 branch observed this candidate dead at the liveness check"
    )
    assert acted.exited_pids == {99999997}, (
        "`_run_sweep` must publish the pids its `exited` count names — this is "
        "the reading `build_end_sweep_report` cancels the declined term "
        "against, and `reap()`'s identical copy is a DIFFERENT object it "
        "never sees"
    )


def test_run_sweep_reports_discovered_pids_unmeasured_when_the_scan_was_short(monkeypatch):
    """A TRUNCATED discovery cannot say what it examined — it must read UNMEASURED.

    ⛔ THIS IS A FAIL-OPEN, NOT TIDINESS (#10757 review P2).
    `_vanished_before_discovery` can tell an ABSENT reading from a present one,
    never a SHORT one from a complete one. So a partial candidate scan — a
    bounded walk that hit `SOCKET_WALK_TIMEOUT`, or per-dir `_classify_dir`
    failures swallowed by `continue` — hands it a SUBSET; the difference then
    claims every live server the scan never reached as a natural exit, `exited`
    absorbs the whole shortfall, and the gate's own "the sweep's measurement is
    broken" red closes. Measured before the fix: the same physical facts read
    `RC=1` from a complete census and `RC=0` from a short one, and `cleared=false`
    cannot red it (#4989).

    After the fix the reading is UNMEASURED, `exited` stays exactly as observed,
    and the identity fails — which is the whole control.
    """
    from tortoise.embedded_reaper import _run_sweep, build_end_sweep_report

    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        monkeypatch.setenv("TORTOISE_INDEX_LOCK_DIR", str(dbdir.parent / "locks"))
        monkeypatch.setattr(
            "tortoise.embedded_reaper.discover",
            lambda jobs=1, **kw: _scan_aware([
                {"classification": "candidate", "pid": 99999991,
                 "socket_path": "/tmp/nonexistent-8599-short.sock"},
            ], complete=False))
        acted = _run_sweep(dry_run=True, batch_size=None, only_safe=True,
                           sweep_pid_files=False)
    assert acted.discovered_pids is None, (
        "a partial candidate scan must publish NO reading: a subset claims every "
        "unexamined live server as a natural exit and retires the identity"
    )
    assert acted.exited_pids is None, (
        "same rule for the pids `exited` names: they were observed over the "
        "SUBSET `reap()` was handed, so they are unmeasured for this report"
    )
    # …and the report leaves `exited` exactly as measured, so the gate's identity
    # still fires on the shortfall instead of being closed by the term.
    report = build_end_sweep_report(
        lambda: acted, deadline=1030.0,
        probe=iter([[1, 2, 3, 4, 5], [1, 2]]).__next__, clock=lambda: 1000.0)
    assert report["exited"] == 0, (
        "an unmeasured vanished term must not invent exits: the 3 servers missing "
        "from a short scan were never examined, so they are not observed exits"
    )
    assert report["reaped"] + report["exited"] + report["left"] < report["before"], (
        "the accounting identity must STILL FAIL here — that shortfall is the "
        "gate's own broken-measurement red, and a term that closes it is a "
        "fail-open"
    )


def test_discover_reports_a_dropped_record_as_a_TRUNCATED_census(monkeypatch):
    """⛔ A DIR THE WALK FOUND AND CLASSIFICATION REFUSED IS A HOLE, NOT A ZERO.

    #10757 review P2. `_ScanResult.complete` is the WALK's own flag, so it
    ``cannot`` see a PER-RECORD drop — an `OSError` on the socket marker, or a
    `_classify_dir` failure that the per-record isolation swallows with
    `continue`. Measured before the fix: with `_classify_dir` raising for a live
    server's dir, `discover()` returned `records=0, complete=True`, so a sweep
    whose census was a HOLE read as a sweep that found nothing; the vanished
    term then claimed that server's pid as a natural EXIT and the gate's own
    "the sweep's own measurement is broken" identity closed GREEN — the
    fail-open two doors over from the truncated-walk one.

    The flag is fail-closed at every consumer (`_run_sweep` reports
    `discovered_pids` UNMEASURED; `sweep_until_cleared` refuses to call a
    partial scan cleared), so reporting the truncation costs a diagnostic, never
    a false pass.
    """
    from tortoise.embedded_reaper import _classify_dir as real_classify
    from tortoise.embedded_reaper import discover

    with _stale_dir_env() as (dbdir, sock):  # noqa: RUF059
        target = os.path.realpath(str(dbdir))

        def refusing(d, s, **kw):
            # Only THIS fixture's dir is dropped — the host's own live servers
            # (pass 1) must still classify, or the test would be measuring the
            # box rather than the drop.
            if os.path.realpath(str(d)) == target:
                raise OSError("classification refused for the fixture dir")
            return real_classify(d, s, **kw)

        monkeypatch.setattr("tortoise.embedded_reaper._classify_dir", refusing)
        found = discover()

    assert not [r for r in found if os.path.realpath(str(r.get("dbdir", ""))) == target], (
        "the fixture's dir must be DROPPED for this to be testing a drop at all"
    )
    assert found.complete is False, (
        "a census that dropped a dir it enumerated is TRUNCATED, not empty: "
        "`complete=True` here is what let a hole read as 'the sweep found "
        "nothing', which the vanished term cannot tell from a real zero"
    )


def test_discover_reports_a_PARALLEL_classification_drop_as_a_TRUNCATED_census(
        monkeypatch):
    """The ThreadPool arm's drop is pinned too (#10757 review P3).

    With `jobs > 1` and more than one dir, classification runs through
    `pool.submit` and a failure is caught at `fut.result()`. That is a SEPARATE
    `dropped = True` arm from the serial one, and deleting it also left the suite
    green (measured).
    """
    from tortoise.embedded_reaper import _classify_dir as real_classify
    from tortoise.embedded_reaper import discover

    base = Path(tempfile.mkdtemp(prefix="tt_"))
    try:
        first, _s1 = _make_dead_pid_dir(base, name="tmp")
        _make_dead_pid_dir(base, name="tmp2")   # 2 dirs => the pool arm runs
        target = os.path.realpath(str(first))

        def refusing(d, s, **kw):
            if os.path.realpath(str(d)) == target:
                raise OSError("parallel classification refused")
            return real_classify(d, s, **kw)

        with monkeypatch_tempdir(base):
            monkeypatch.setattr(
                "tortoise.embedded_reaper._classify_dir", refusing)
            found = discover(jobs=4)
        assert not [r for r in found
                    if os.path.realpath(str(r.get("dbdir", ""))) == target], (
            "the fixture's dir must be DROPPED for this to be testing a drop"
        )
        assert found.complete is False, (
            "a per-record failure inside the THREAD POOL is the same hole as the "
            "serial one, and `dropped` of either kind must mark the census short"
        )
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ── #1005 (epic #1647 E2E-7): the ATTRIBUTED population ──────────────────
# The CI orphan gate used to compare its own HOST-WIDE pgrep count with the
# sweep's HOST-WIDE `left` and red when the counter read higher. Those are two
# populations separated by a process boundary and by time, so on a shared
# self-hosted runner (a dozen jobs in one process table) and under `pytest -n`
# (several workers per run) the counter legitimately reads higher: measured
# 9-vs-8 on a run whose pytest rc was 0, and 22-vs-14 on another. The fix is an
# attribution key — the run's own session temp roots — so the gate can tell
# "another process started it" from "this run leaked it". These tests pin the
# producer half of that contract.


def test_own_live_server_count_attributes_by_session_root():
    """A server counts for this run only when its argv carries our root.

    Attribution is by SOCKET PATH, not ancestry: a redislite server daemonizes,
    so its parent is gone by the time anyone asks. Its argv always names the
    socket (or the config file naming it) inside the temp root of the run that
    started it — which is exactly what a concurrent job's or a sibling worker's
    server does NOT carry.
    """
    from tortoise.embedded_reaper import own_live_server_count

    cmds = {
        11: ("/x/redislite/bin/redis-server /tmp/tt_ours/a/redis.conf"),
        12: "/x/redislite/bin/redis-server --unixsocket /tmp/tt_ours/b/redis.socket",
        13: "/x/redislite/bin/redis-server unixsocket:/tmp/tt_ours_c/redis.socket",
        21: "/x/redislite/bin/redis-server /tmp/tt_other/a/redis.conf",
        22: "/x/redislite/bin/redis-server --unixsocket /tmp/tt_other/b/redis.socket",
    }
    count = own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: list(cmds),
        cmdlines_of=lambda pids: {pid: cmds[pid] for pid in pids})
    assert count == 2, (
        "only the two servers under /tmp/tt_ours may be attributed to this run "
        "— /tmp/tt_ours_c is a DIFFERENT root (a prefix, not a parent), and "
        "/tmp/tt_other is another run's"
    )


def test_own_live_server_count_is_unmeasured_without_a_root_or_probe():
    """No attribution key, or a failed probe, is None — never a plausible 0.

    The gate treats an attributable 0 as "this run left nothing", so a missing
    key or a timed-out pgrep must not be readable as one: that is the same
    fail-open the `left: null` shape exists to prevent.
    """
    from tortoise.embedded_reaper import own_live_server_count

    assert own_live_server_count([]) is None
    assert own_live_server_count(["", "   "]) is None
    assert own_live_server_count(["/tmp/tt_ours"], probe=lambda: None) is None
    assert own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [1],
        cmdlines_of=lambda pids: {pid: "" for pid in pids}) == 0


def test_own_live_server_count_is_unmeasured_when_the_argv_read_fails():
    """#10255 review A/B: a FAILED argv read is None, never a confident 0.

    The docstring promised this and the code did not implement it: `cmdline_of(pid)
    or ""` collapsed "I could not read this process's argv" into "this argv
    names no root of ours", and a live pid then counted as *not ours*. That is
    the measurement race #1005 exists to remove, one layer down — `own_left` is
    read inside the loaded pytest process under `pytest -n`, while `own_now` is
    read later from the runner shell. An UNDER-read `own_left` with the server
    still alive reads as `own_now > own_left` → the gate reds a green run with a
    leak claim derived from a failed read; and if both reads fail, `0 == 0`
    PASSES a real residue.

    Since #10255 review B the read is ONE batched `ps`, so the distinction is
    "the call failed" vs "the pid was not in the result" rather than per-pid
    None — a failed call nulls the WHOLE measurement, which is the deterministic
    outcome a per-pid read could not give.

    Non-vacuity: on the pre-fix code (`cmdline_of(pid) or ""`) the None case
    returns 0 instead of None.
    """
    from tortoise.embedded_reaper import own_live_server_count

    assert own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [7], cmdlines_of=lambda pids: None
    ) is None, (
        "a failed argv read is UNMEASURED, not a count of zero"
    )
    # ONE failed call is enough: the count is not a partial credit, so it cannot
    # under-read the bound the gate compares against.
    assert own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [7, 8],
        cmdlines_of=lambda pids: None) is None, (
        "one failed batched read makes the whole count unmeasured"
    )
    # A pid ABSENT from the batched result is a COMPLETED observation of absence
    # (ps rc 1 for it: it exited between the count and the read) and is not a
    # server of ours — that must not turn a clean run into an unmeasured one.
    assert own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [9],
        cmdlines_of=lambda pids: {}) == 0, (
        "`ps` not listing a pid is a measurement of absence, not a failed "
        "probe"
    )
    # An EMPTY argv (a zombie: ps lists it with no command) is likewise a
    # completed observation that this pid names no root of ours.
    assert own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [10],
        cmdlines_of=lambda pids: {10: ""}) == 0, (
        "an empty argv names no session root, so it is not ours"
    )


def test_own_live_server_count_reads_every_argv_in_one_ps_call(monkeypatch):
    """#10255 review B: attribution must not cost one `ps` PER LIVE SERVER.

    `probe` is host-wide — it has no root filter — and the per-sweep cache does
    not cover those pids (`discover()` clears it in its `finally` and only this
    sweep's candidates are re-populated), so a per-pid reader paid a fresh 2 s
    subprocess for every live server on the host, in every pytest teardown,
    under `pytest -n` once per worker — the cost `_batch_process_info` exists to
    avoid (#1005 perf).

    Batching is also what makes the failure mode deterministic: one call either
    reads the process table or fails, instead of N independent 2 s timeouts in
    which ONE foreign server's timeout nulled our own measurement (and
    `own_left: null` with `own_now > 0` is a RED — another process's slow `ps`
    could red a run that leaked nothing).

    Non-vacuity: the pre-fix reader never called `_batch_process_info_or_none`
    at all (it called `_cmdline_or_none` once per pid), so `calls` stayed empty
    and this test errors/fails rather than passing.
    """
    from tortoise import embedded_reaper as er

    calls: list[list[int]] = []

    def fake_batch(pids):
        calls.append(list(pids))
        return {pid: {"cmdline": "redis-server /tmp/tt_ours/a/redis.conf"}
                for pid in pids}

    monkeypatch.setattr(er, "_batch_process_info_or_none", fake_batch)
    n = er.own_live_server_count(
        ["/tmp/tt_ours"], probe=lambda: [31, 32, 33, 34, 35])

    assert n == 5, n
    assert len(calls) == 1, (
        f"the pid set must be read in ONE call, not {len(calls)} — one `ps` "
        "per host-wide live server is what review B removed"
    )
    assert calls[0] == [31, 32, 33, 34, 35], calls[0]


def test_batch_cmdlines_or_none_separates_a_gone_pid_from_a_failed_probe(
        monkeypatch):
    """#10255 review B: the batched read's exit-status contract.

    `ps -p <list>` exits 1 only when NO pid in the list matched — a partially
    gone list still exits 0 and prints the survivors. So the batched reader
    must report the survivors, `{}` for a fully gone population (a COMPLETED
    measurement), and None only when `ps` itself failed. Collapsing those is how
    a failed probe re-enters the gate as "this run left nothing".
    """
    from tortoise import embedded_reaper as er

    class _Out:
        def __init__(self, rc, stdout):
            self.returncode = rc
            self.stdout = stdout

    def _reply(rc: int, stdout: str):
        return lambda *a, **k: _Out(rc, stdout)

    row = "  42  01:02  1 Mon Aug 24 02:17:56 2026 redis-server /tmp/x/a.conf"
    monkeypatch.setattr(er.subprocess, "run", _reply(0, row + "\n"))
    assert er._batch_cmdlines_or_none([42]) == {
        42: "redis-server /tmp/x/a.conf"}, er._batch_cmdlines_or_none([42])

    # Partially gone: ps exits 0 and lists only the survivor.
    monkeypatch.setattr(er.subprocess, "run", _reply(0, row + "\n"))
    assert er._batch_cmdlines_or_none([42, 43]) == {
        42: "redis-server /tmp/x/a.conf"}, (
        "a pid that exited between the count and the read is simply absent"
    )

    # Every counted pid gone: ps rc 1 — a completed measurement, NOT a failure.
    monkeypatch.setattr(er.subprocess, "run", _reply(1, ""))
    assert er._batch_cmdlines_or_none([42]) == {}, (
        "rc 1 is 'no pid matched', a measurement of absence — collapsing it "
        "into None would make a clean run unmeasured"
    )

    for rc in (2, 127):
        monkeypatch.setattr(er.subprocess, "run", _reply(rc, ""))
        assert er._batch_cmdlines_or_none([42]) is None, (
            f"ps rc={rc} is a FAILED probe: unmeasured, never 'nothing there'"
        )

    def _boom(*a, **k):
        raise er.subprocess.TimeoutExpired(cmd="ps", timeout=10)

    monkeypatch.setattr(er.subprocess, "run", _boom)
    assert er._batch_cmdlines_or_none([42]) is None, (
        "a timed-out batched `ps` is unreadable, not an empty population"
    )
    assert er._batch_cmdlines_or_none([]) == {}, (
        "an empty pid list has nothing to measure and nothing to fail"
    )


def test_cmdline_or_none_separates_a_gone_pid_from_a_failed_probe(monkeypatch):
    """#10255 review A: the distinguishing read, from ps's own exit status.

    `ps -p <pid>` exits 1 when no pid matched — a COMPLETED measurement of
    absence (measured on procps-ng 4.0.4; the procps man page documents no
    exit-status contract) — and >1 only when the probe itself failed. `_cmdline`
    must keep its historical `""`-for-both behaviour (its other callers depend
    on a string), so the distinction lives in `_cmdline_or_none`.
    """
    from tortoise import embedded_reaper as er

    class _Out:
        def __init__(self, rc, stdout):
            self.returncode = rc
            self.stdout = stdout

    # The per-sweep cache would answer before `ps` does; this test is about the
    # subprocess read, so start from an empty cache (a leaked entry from another
    # test would make the assertion vacuous).
    monkeypatch.setattr(er, "_PROC_INFO_CACHE", {})

    def _reply(rc: int, stdout: str):
        return lambda *a, **k: _Out(rc, stdout)

    for rc, stdout, expected in (
        (0, "redis-server /tmp/tt_ours/x", "redis-server /tmp/tt_ours/x"),
        (1, "", ""),
    ):
        monkeypatch.setattr(er.subprocess, "run", _reply(rc, stdout))
        assert er._cmdline_or_none(12345) == expected, (
            f"ps rc={rc} must read as {expected!r}"
        )
    for rc in (2, 127):
        monkeypatch.setattr(er.subprocess, "run", _reply(rc, ""))
        assert er._cmdline_or_none(12345) is None, (
            f"ps rc={rc} is a FAILED probe, not an empty argv"
        )

    def _boom(*a, **k):
        raise er.subprocess.TimeoutExpired(cmd="ps", timeout=2)

    monkeypatch.setattr(er.subprocess, "run", _boom)
    assert er._cmdline_or_none(12345) is None, (
        "a timed-out `ps` is unreadable — the 2 s budget is the whole "
        "hazard this distinction exists for"
    )
    # `_cmdline` keeps the historical mapping for its other callers.
    assert er._cmdline(12345) == ""


def test_end_sweep_reports_only_declined_servers_still_alive():
    from tortoise.embedded_reaper import build_end_sweep_report

    sweep = _scan_aware([])
    sweep.declined_pids = {7, 8}
    sweep.exited_pids = set()
    probes = iter([{7, 8, 9}, {8, 9}])
    report = build_end_sweep_report(
        lambda: sweep, deadline=1030.0, probe=probes.__next__,
        clock=lambda: 1000.0,
    )
    assert report["declined_left_pids"] == [8]
    assert report["exited"] == 1


def test_build_end_sweep_report_threads_the_own_probe():
    """`own_left` is the OWN-probe reading taken AFTER the post-sweep `left`.

    Order is load-bearing: `own_left` is the bound the gate compares its later
    count against, so it must be the LATEST attributed reading of the run, not
    the pre-sweep one. The call log makes a swapped or duplicated read visible.
    """
    from tortoise.embedded_reaper import build_end_sweep_report

    calls: list[str] = []

    def probe():
        calls.append("host")
        return [1, 2, 3, 4, 5, 6]

    def own_probe():
        calls.append("own")
        return 4

    report = build_end_sweep_report(
        lambda: _scan_aware([]), deadline=1030.0, probe=probe,
        clock=lambda: 1000.0, own_probe=own_probe)
    assert calls == ["host", "host", "own"], (
        "the attributed reading must come after BOTH host readings (before, "
        f"then left); got {calls}"
    )
    assert report["own_left"] == 4
    assert report["left"] == 6


def test_own_left_is_none_when_the_producer_cannot_attribute():
    """A builder with no own_probe reports None, not 0 (unmeasured ≠ none)."""
    from tortoise.embedded_reaper import build_end_sweep_report

    report = build_end_sweep_report(
        lambda: _scan_aware([]), deadline=1030.0, probe=lambda: [1, 2, 3],
        clock=lambda: 1000.0)
    assert report["own_left"] is None


def test_conftest_sweep_returns_build_end_sweep_report():
    """Reject the enumerated unpinned-report shapes at the `_sweep` call site.

    The behavioural cases above drive `embedded_reaper.build_end_sweep_report`
    in isolation, so a `_sweep` that short-circuits it — `return {report} or
    embedded_reaper.build_end_sweep_report(...)` — leaves them all green while
    the gate reads a hand-written dict. This test rejects these specific
    shapes:

    * a report-shaped `Dict` literal ANYWHERE in the fixture — in a `Return`
      or inside a lambda body (a lambda body is not a `Return`, so a local
      `build_end_sweep_report = lambda ...: {report}` rebinding would
      otherwise leave the pin green);
    * a `Return` in `_sweep` other than the single live builder call and the
      three documented early returns (`no_embedded_servers`, `skipped`,
      `error`);
    * a builder call reached through a BARE name rather than the
      `embedded_reaper` module attribute (a bare name is shadowable by a
      local rebinding, so the module attribute is the only accepted form);
    * a builder call that is statically unreachable (`if False:`);
    * a builder call whose arguments are not exactly the three positional
      ones — a `lambda: _run_sweep(...)`, the `deadline` name, and
      `embedded_reaper.live_embedded_server_pids` (a fabricated probe,
      e.g. `lambda: 999`, is a different shape and is rejected). The PID-SET
      probe is required, not the older `live_embedded_server_count`: the
      COUNT form cannot say WHICH process left the population, which is the
      whole of the #8599 disappeared-before-discovery term, and a scalar
      hands `build_end_sweep_report` an `int` where it takes `len()` of the
      PID SET it observed — so a count probe silently loses the term rather
      than failing.

    This test does not prove the call site correct in general; it rejects the
    shapes listed above (#4740).
    """
    import ast

    from tortoise.embedded_reaper import _HYGIENE_REPORT_FIELDS

    source = (
        Path(__file__).resolve().parents[1] / "tests" / "conftest.py"
    ).read_text()
    tree = ast.parse(source)
    sweep = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_sweep"
    )

    # Parent links so a Return's enclosing control flow is visible; a plain
    # `ast.walk` cannot tell whether a Return sits under `if False:`.
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(sweep):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def under_constant_false_guard(node: ast.AST) -> bool:
        """True when `node` is statically unreachable (`if False:`)."""
        cur = parents.get(node)
        while cur is not None and cur is not sweep:
            if (
                isinstance(cur, ast.If)
                and isinstance(cur.test, ast.Constant)
                and not cur.test.value
            ):
                return True
            cur = parents.get(cur)
        return False

    # The three documented early returns, keyed by the sentinel their dict
    # literal carries. A report-shaped dict reached through a name is an
    # `ast.Name`, never an `ast.Dict`, so it cannot masquerade as one of these.
    early_keys = {"no_embedded_servers", "skipped", "error"}

    def is_documented_early_return(node: ast.Return) -> bool:
        value = node.value
        if not isinstance(value, ast.Dict):
            return False
        keys = {
            k.value for k in value.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)
        }
        return len(keys) == 1 and keys <= early_keys

    returns = [n for n in ast.walk(sweep) if isinstance(n, ast.Return)]
    def is_module_builder_call(value: ast.AST) -> bool:
        """True for `embedded_reaper.build_end_sweep_report(...)`."""
        return (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "build_end_sweep_report"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "embedded_reaper"
        )

    builder_returns = [n for n in returns if is_module_builder_call(n.value)]
    assert len(builder_returns) == 1, (
        "tests/conftest.py's _sweep must contain exactly one "
        "`embedded_reaper.build_end_sweep_report(...)` call reached through "
        "the module attribute; a bare-name call (shadowable by a local "
        "rebinding), a hand-written report dict, or a short-circuit around "
        "the builder is not pinned by the behavioural tests and would leave "
        "the gate reading an unpinned report (#4740)"
    )
    builder_return = builder_returns[0]
    assert not under_constant_false_guard(builder_return), (
        "tests/conftest.py's _sweep returns "
        "embedded_reaper.build_end_sweep_report(...) from a statically "
        "unreachable branch (`if False:`): the count is satisfied by a DEAD "
        "return while the live path escapes the pin (#4740); dead return at "
        f"line {builder_return.lineno}"
    )
    call = builder_return.value
    assert isinstance(call, ast.Call)  # narrows the type for the reader
    assert len(call.args) == 3, (
        "the builder call must pass exactly 3 positional arguments — the sweep "
        "lambda, the deadline, and the live-server probe; any other arity "
        "leaves an argument unpinned (#4740)"
    )
    # #1005: exactly ONE keyword is allowed, `own_probe=` — the run-scoped
    # attribution read the gate's leak red depends on. Its shape is pinned
    # below the way the positional probe is: an un-attributing own_probe (a
    # constant, a bare name, the HOST-WIDE count) would hand the gate a
    # population this run does not own and restore the false red.
    assert [kw.arg for kw in call.keywords] == ["own_probe"], (
        "the builder call's only keyword must be `own_probe` (#1005); got "
        f"{[kw.arg for kw in call.keywords]}"
    )
    sweep_lambda, deadline_arg, probe_arg = call.args
    assert (
        isinstance(sweep_lambda, ast.Lambda)
        and isinstance(sweep_lambda.body, ast.Call)
        and isinstance(sweep_lambda.body.func, ast.Name)
        and sweep_lambda.body.func.id == "_run_sweep"
    ), (
        "argument 1 must be a `lambda: _run_sweep(...)`; a constant or a "
        "different callee hands the builder a sweep that never ran (#4740)"
    )
    assert isinstance(deadline_arg, ast.Name) and deadline_arg.id == "deadline", (
        "argument 2 must be the `deadline` name — the budget the sweep and "
        "the builder share; any other expression decouples them (#4740)"
    )
    assert (
        isinstance(probe_arg, ast.Attribute)
        and isinstance(probe_arg.value, ast.Name)
        and probe_arg.value.id == "embedded_reaper"
        and probe_arg.attr == "live_embedded_server_pids"
    ), (
        "argument 3 must be `embedded_reaper.live_embedded_server_pids` — "
        "the real probe, which returns the PID SET the report's counts and "
        "the disappeared-before-discovery term are both derived from "
        "(#8599). A fabricated probe (e.g. `lambda: 999`) hands the gate a "
        "bound the run never measured (#4740), and the COUNT form cannot "
        "name which process left the population, which is the false red "
        "#8599 removes"
    )
    own_probe = call.keywords[0].value
    assert (
        isinstance(own_probe, ast.Lambda)
        and isinstance(own_probe.body, ast.Call)
        and isinstance(own_probe.body.func, ast.Attribute)
        and own_probe.body.func.attr == "own_live_server_count"
        and isinstance(own_probe.body.func.value, ast.Name)
        and own_probe.body.func.value.id == "embedded_reaper"
        and len(own_probe.body.args) == 1
        and isinstance(own_probe.body.args[0], ast.Call)
        and isinstance(own_probe.body.args[0].func, ast.Name)
        and own_probe.body.args[0].func.id == "run_roots"
    ), (
        "`own_probe` must be `lambda: embedded_reaper.own_live_server_count("
        "run_roots())` — the run-scoped attribution probe. Anything else (the "
        "host-wide `live_embedded_server_count`, a constant, or a probe over "
        "an ad-hoc path list) gives the gate a population this run does not "
        "own, which is exactly the #1005 false red"
    )
    undocumented = [
        n for n in returns
        if n is not builder_return and not is_documented_early_return(n)
    ]
    assert undocumented == [], (
        "tests/conftest.py's _sweep must return only the single "
        "`embedded_reaper.build_end_sweep_report(...)` call or one of the "
        "three documented early returns (no_embedded_servers / skipped / "
        "error); any other return is not pinned by the behavioural tests "
        f"and would leave the gate reading an unpinned report (#4740); found "
        f"at line(s) {[n.lineno for n in undocumented]}"
    )
    fixture = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_redislite_hygiene"
    )
    hand_written = [
        n for n in ast.walk(fixture)
        if isinstance(n, ast.Dict)
        and any(
            isinstance(k, ast.Constant) and k.value in _HYGIENE_REPORT_FIELDS
            for k in n.keys
        )
    ]
    assert hand_written == [], (
        "the _redislite_hygiene fixture must not contain a report-shaped dict "
        "literal anywhere — not in a `Return` and not in a lambda body; such "
        "a literal bypasses the builder and the gate would read it unpinned "
        f"(#4740); found at line(s) {[n.lineno for n in hand_written]}"
    )


def test_conftest_closes_embedded_clients_before_the_end_sweep():
    """#1005 (epic #1647 E2E-7): the end-sweep must probe a CLIENT-CLOSED seam.

    The sweep's `left` is read during fixture teardown. While this process's
    own embedded clients are still open, every server they hold reads as a
    live-client server and `reap()` declines it — so `left` counted the
    suite's own client population (147 in the post-#4927 CI sample) while the
    workflow's post-exit probe measured the residue (5). `COUNT <= left` was
    then structurally incapable of failing on the leak it exists to catch.

    The fix is an ORDERING property of two statements in
    `_redislite_hygiene`'s session-end teardown: `close_embedded_clients()`
    (the existing idempotent seams atexit uses) must run BEFORE the
    `end_result = _sweep(...)` assignment. Source order is execution order in
    this straight-line teardown, so an index comparison over the fixture's own
    top-level statements proves the property that a value-level AST pin
    cannot: a `_sweep()` that runs first reads an inflated `left` no matter
    what it returns.

    The pin is scoped to the fixture's OWN body — a `close_embedded_clients()`
    call nested in a helper def/lambda (e.g. `_atexit_cleanup`, which runs at
    interpreter exit, long after the sweep) would satisfy a naive `ast.walk`
    line comparison while not running before the sweep at all. Calls under a
    statically-false guard are rejected too.

    Reverting the conftest call (or re-ordering it after the sweep) fails
    this test and the CI orphan gate silently loses its same-seam bound.
    """
    import ast

    source = (
        Path(__file__).resolve().parents[1] / "tests" / "conftest.py"
    ).read_text()
    tree = ast.parse(source)
    fixture = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_redislite_hygiene"
    )

    # Parent links so both the enclosing scope and the fixture's own
    # top-level statement LIST are visible to the checks below.
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(fixture):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    nested_scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

    def nested_scope(node: ast.AST) -> ast.AST | None:
        """The nearest helper scope between `node` and the fixture, if any."""
        cur = parents.get(node)
        while cur is not None and cur is not fixture:
            if isinstance(cur, nested_scopes):
                return cur
            cur = parents.get(cur)
        return None

    def under_constant_false_guard(node: ast.AST) -> bool:
        """True when `node` sits under a statically-false `if`."""
        cur = parents.get(node)
        while cur is not None and cur is not fixture:
            if (
                isinstance(cur, ast.If)
                and isinstance(cur.test, ast.Constant)
                and not cur.test.value
            ):
                return True
            cur = parents.get(cur)
        return False

    def top_level_statement(node: ast.AST) -> ast.stmt:
        """The fixture's own top-level statement containing `node`."""
        cur: ast.AST = node
        while parents.get(cur) is not fixture:
            cur = parents[cur]
        assert isinstance(cur, ast.stmt)
        return cur

    def top_level_index(node: ast.AST) -> int:
        # List.index uses identity under `==` for objects, but ast stmt
        # equality is identity, so this is exact.
        return fixture.body.index(top_level_statement(node))

    close_calls = [
        n for n in ast.walk(fixture)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "close_embedded_clients"
    ]
    assert len(close_calls) == 1, (
        "tests/conftest.py's _redislite_hygiene must call "
        "close_embedded_clients() exactly once (the session-end, "
        "before-the-sweep close); found "
        f"{len(close_calls)} call(s) — the end-sweep would otherwise probe a "
        "population that still includes this process's own clients (#1005)"
    )
    close_call = close_calls[0]
    assert nested_scope(close_call) is None, (
        "close_embedded_clients() is called inside a nested function/lambda "
        f"at line {nested_scope(close_call).lineno} — e.g. a helper that runs "
        "at interpreter exit, AFTER the end-sweep. The session-end close must "
        "be in _redislite_hygiene's own teardown body so it runs before the "
        "sweep probes `left` (#1005)"
    )
    assert not under_constant_false_guard(close_call), (
        "close_embedded_clients() sits under a statically-false `if` "
        f"(line {close_call.lineno}) — the pin would read a dead call as the "
        "live close (#1005)"
    )

    end_assigns = [
        n for n in ast.walk(fixture)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "end_result"
            for t in n.targets
        )
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Name)
        and n.value.func.id == "_sweep"
    ]
    assert len(end_assigns) == 1, (
        "tests/conftest.py's _redislite_hygiene must run its session-end sweep "
        f"as `end_result = _sweep(...)` exactly once; found {len(end_assigns)} "
        "assignment(s) — the ordering pin needs the single session-end call "
        "(#1005)"
    )
    end_assign = end_assigns[0]
    assert nested_scope(end_assign) is None, (
        "the session-end `end_result = _sweep(...)` sits inside a nested "
        "scope; the pin must compare the fixture's own statements (#1005)"
    )

    assert top_level_index(close_call) < top_level_index(end_assign), (
        "tests/conftest.py's _redislite_hygiene must call "
        "close_embedded_clients() BEFORE `end_result = _sweep(...)`: the "
        "end-sweep's `left` is read during fixture teardown, and while this "
        "process's own clients are open every server they hold is declined by "
        "reap()'s live-client gate — so `left` measures the suite's own "
        "clients, not the residue, and the gate's `COUNT <= left` comparison "
        "is not same-seam (#1005). Reorder the close before the sweep."
    )
