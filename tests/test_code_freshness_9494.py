"""#9494 — a long-lived server must report that it is serving an old module graph.

Measured 2026-10-21: four live ``tortoise.mcp_server`` processes, the oldest
started **2d 4h before** ``_ledger_record`` was added to ``tortoise/sdk.py``.
Every ``mcp__tortoise__*`` call then failed with

    cannot import name '_ledger_record' from 'tortoise.sdk'

which names a symbol that EXISTS in the repo (it was introduced by
``c975bd2be``) — so the first evidence an agent sees points at correct code and
never at the process. Nothing measured staleness: not ``tortoise_health``, not
``/health``, not a log line.

These tests pin the three halves of the fix:

1. the measurement (``code_freshness.check``) — a loaded module whose file
   changes on disk is reported, a content-identical rewrite is not, the startup
   graph is baselined AT STARTUP, and the report names the restart;
2. the health surface (``monitoring.metrics`` → ``tortoise_health``) carries the
   verdict, so the first health call can say "stale" before the first failing
   call does;
3. the boundary (``mcp_server._safe``) answers a symbol-shaped failure on a
   MEASURED-stale process with the drift and the fix — but only when the failure
   NAMES a module that actually drifted, so a real code defect, a missing extra,
   or an unrelated ``AttributeError`` keeps reading as itself.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tortoise import code_freshness

_ROOT = Path(__file__).resolve().parent.parent
_OLD = 1_600_000_000  # 2020-09-13, safely older than this process's start


@pytest.fixture(autouse=True)
def _fresh_baseline():
    """Start every test from an empty baseline so drift cannot leak between
    tests (the baseline is process-global by design — that IS the measurement —
    so isolation is the test's job)."""
    code_freshness._reset_for_tests()
    yield
    code_freshness._reset_for_tests()


def _probe_module(tmp_path, name="tortoise._freshness_probe_9494"):
    """A ``tortoise.*`` module backed by a REAL file, so ``check()`` stats it.

    A real path (not a mock) is the point: the measurement is "the file this
    process loaded no longer matches the file on disk", so the test must give it
    a file to change.
    """
    path = tmp_path / f"{name.rsplit('.', 1)[-1]}.py"
    path.write_text("VALUE = 1\n")
    module = types.ModuleType(name)
    module.__file__ = str(path)
    return module, path


def _rewrite(path, body="VALUE = 1\nEXTRA_SYMBOL = 2\n"):
    """The edit shape of a mid-flight symbol addition: content AND size change."""
    st = os.stat(path)
    path.write_text(body)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))


def _older(path):
    os.utime(path, (_OLD, _OLD))


def _subprocess_tracked(code: str) -> set[str]:
    """Run ``code`` in a FRESH interpreter and return its printed tokens.

    Fresh process on purpose: in-process, a test has already imported half the
    package, so it cannot distinguish "observed at import" from "observed by the
    first ``check()``". The child is also required to have imported THIS
    checkout — in an environment where ``tortoise`` resolves to a wheel or
    another lane's tree, every membership assertion below would be about code
    that is not this diff.
    """
    probe = (
        "import tortoise, sys\n"
        "print('TREE', tortoise.__file__)\n"
    ) + code
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", probe], cwd=str(_ROOT), env=env,
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    tokens = set(out.stdout.split())
    tree = Path(out.stdout.split("TREE", 1)[1].split()[0])
    assert Path(tree).resolve().is_relative_to(_ROOT), (
        f"the child imported {tree}, not this checkout ({_ROOT})")
    return tokens


# ── 1. the measurement ───────────────────────────────────────────────

def test_a_module_edited_after_load_is_reported_stale(tmp_path, monkeypatch):
    """The #9494 mechanism, at its smallest: load → edit → check says stale."""
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    first = code_freshness.check()
    assert first["stale"] is False, first
    assert module.__name__ in code_freshness.tracked()

    _rewrite(path)  # the mid-flight symbol addition
    second = code_freshness.check()

    assert second["stale"] is True, second
    assert [row["module"] for row in second["changed"]] == [module.__name__]
    assert second["changed"][0]["removed"] is False
    assert second["changed"][0]["disk_mtime"] > second["changed"][0]["loaded_mtime"]


def test_the_stale_report_names_the_fix_not_the_symbol(tmp_path, monkeypatch):
    """Acceptance (a)+(b): naming a symbol sends the reader into correct code.

    A stale report must name the PROCESS, which module drifted, and the restart —
    that is the whole cost the issue measured (time spent proving ``sdk.py`` was
    fine).
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)

    report = code_freshness.check()

    assert report["hint"] and "Restart the MCP server" in report["hint"]
    assert module.__name__ in report["hint"]  # names WHAT drifted
    assert report["process_started_at"].endswith("Z")  # and the age it served


def test_a_removed_file_is_drift_too(tmp_path, monkeypatch):
    """A deleted module file is the same class of drift, never a silent pass."""
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    path.unlink()

    report = code_freshness.check()

    assert report["stale"] is True
    assert report["changed"][0]["removed"] is True
    assert report["changed"][0]["disk_mtime"] is None


def test_a_content_identical_rewrite_is_not_drift_and_re_arms(tmp_path, monkeypatch):
    """``git checkout`` / ``lane_stash.py pop`` / ``git rebase`` rewrite files
    byte-identically and bump the mtime — routine in this fleet. That is NOT
    drift (the process serves exactly the repo's bytes), so it must neither
    raise the alarm nor reappear on the next call."""
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()

    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))  # mtime only

    report = code_freshness.check()
    assert report["stale"] is False, report
    assert report["mtime_only"] == 1

    again = code_freshness.check()  # re-armed: not re-reported, not re-hashed
    assert again["stale"] is False
    assert again["mtime_only"] == 0

    _rewrite(path)  # a REAL edit on top of the re-armed baseline
    assert code_freshness.check()["stale"] is True


def test_the_hot_path_stamp_buys_one_measurement_per_ttl(tmp_path, monkeypatch):
    """The cadence the MCP seam pays for: bounded cost AND bounded staleness.

    ``mcp_server._disclose_server_code`` rides EVERY successful tool reply, so it
    calls :func:`code_freshness.stamp`, not :func:`check`. Measured on CI, the
    per-call sweep took two standing fast-path budgets over their limit — the
    telemetry wrapper's incremental median (budget 0.5 ms, measured 1.695 ms) and
    the wait-bound seam's (budget 1.5 ms, measured 3.353 ms).

    Asserted as a COUNT of measurements, never a clock reading: how many sweeps N
    stamps buy is deterministic, while a timing assertion here would measure the
    host. What must stay true is the trade — one measurement per
    ``STAMP_TTL_S`` (the cost bound), and a stale process reported no later than
    one TTL after the files moved (the staleness bound).
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    measured: list[int] = []
    real_check = code_freshness.check

    def _counting_check():
        measured.append(1)
        return real_check()

    monkeypatch.setattr(code_freshness, "check", _counting_check)
    monkeypatch.setattr(code_freshness, "STAMP_TTL_S", 3_600.0)

    first = code_freshness.stamp()
    assert set(first) == set(real_check()), (
        "the hot-pass stamp must keep `check()`'s shape — one stamp, one "
        "vocabulary, whichever door serves it")
    for _ in range(50):
        assert code_freshness.stamp()["stale"] is False
    assert len(measured) == 1, (
        f"51 stamps bought {len(measured)} measurements — the per-call sweep is "
        "back on the dispatch path")

    # The MEASUREMENT stays exact: `check()` measures now, which is what the
    # pull doors (`tortoise_health`, `serve_health`) and this file rely on.
    _rewrite(path)
    assert len(measured) == 1
    assert real_check()["stale"] is True
    # ... while inside its TTL the published stamp is still the earlier verdict,
    # and past it (or on demand) the drift is reported.
    assert code_freshness.stamp()["stale"] is False
    monkeypatch.setattr(code_freshness, "STAMP_TTL_S", 0.0)
    assert code_freshness.stamp()["stale"] is True


def test_the_stamp_ages_from_the_measurement_start_not_its_finish(tmp_path,
                                                                 monkeypatch):
    """The stored entry's window is ``STAMP_TTL_S`` from the measurement start,
    NOT ``TTL + one sweep``.

    Keying the cache on when the sweep FINISHED would let a reader just inside
    the TTL receive content that was already ``TTL + duration(check())`` old — a
    wider window than the stored entry promises, and the whole justification
    for keying it on the start. Completion-keying is a one-line mutant, so this
    pins it with a fake clock rather than sleeping: the sweep is made to take 5 s
    of clock time, and the next call arrives just past the TTL measured from the
    START. Completion-keying sees a negative age there (start = finish + 5 s) and
    reuses; start-keying re-measures. Measured, not inferred.
    """
    module, _path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    class _Clock:
        """``time`` with a controllable ``monotonic``; everything else is real
        (``_iso`` needs ``gmtime``/``strftime``)."""

        def __init__(self) -> None:
            self.now = 100.0

        def monotonic(self) -> float:
            return self.now

        def __getattr__(self, item):
            return getattr(time, item)

    clock = _Clock()
    monkeypatch.setattr(code_freshness, "time", clock)
    monkeypatch.setattr(code_freshness, "STAMP_TTL_S", 1.0)

    measured: list[int] = []
    real_check = code_freshness.check

    def _slow_check():
        measured.append(1)
        clock.now += 5.0  # the sweep costs 5 s of clock time
        return real_check()

    monkeypatch.setattr(code_freshness, "check", _slow_check)

    code_freshness.stamp()  # measured at t=100, finished at t=105
    assert len(measured) == 1

    clock.now = 101.01  # just past the TTL, counted from the START
    code_freshness.stamp()
    assert len(measured) == 2, (
        "the cached report was reused after its TTL — the cache is keyed on when "
        "the sweep FINISHED, which serves content up to `TTL + one sweep` old "
        "against a promise of `TTL`")


def test_a_published_stamp_is_not_shared_with_the_next_caller(tmp_path,
                                                              monkeypatch):
    """A reused report must not be the object two replies both hold.

    Inside the TTL one report is handed to many replies, so a caller that
    appended to ``changed`` (or a transport assembling ``_meta`` in place) would
    poison every later reply in the window — including the drift rows.

    ⛔ THE MUTATION HAPPENS ON THE **REUSE** BRANCH, not on ``fresh=True``'s
    return value. ``fresh=True`` has no production caller; the reuse branch is
    ~all of the traffic, and a copy that survived only on the fresh arm would
    leave the hazard this docstring names completely uncovered by the version of
    this test that mutated the fresh object (found in review, reproduced: with
    the cache hit returning ``cached[1]`` directly and the fresh arm still
    copying, the earlier test stayed GREEN while the second caller read a
    corrupted report).
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(code_freshness, "STAMP_TTL_S", 3_600.0)

    assert code_freshness.stamp()["stale"] is False  # baseline, clean
    _rewrite(path)

    fresh = code_freshness.stamp(fresh=True)  # a caller may demand a measurement
    assert fresh["stale"] is True
    assert len(fresh["changed"]) == 1
    fresh["changed"].clear()  # mutates ITS copy ...
    fresh["stale"] = False
    assert code_freshness.stamp()["stale"] is True, (
        "the `fresh=True` caller was handed the report the cache now holds")

    hot = code_freshness.stamp()  # THE REUSE BRANCH — the overwhelmingly common path
    assert hot["stale"] is True
    hot["changed"].clear()  # ... and the same on this arm
    hot["stale"] = False

    again = code_freshness.stamp()  # a second reply, same TTL window
    assert again["stale"] is True, "the cached report was mutated by a caller"
    assert len(again["changed"]) == 1


def test_the_startup_graph_is_baselined_at_import_not_at_first_health_call():
    """The design rests on the baseline being taken when the process is young.

    Asserted in a SUBPROCESS, on the module map only: in-process, a test has
    already imported half the package, so it cannot distinguish "observed at
    import" from "observed by the first ``check()``". Measured before the fix:
    25 of the 58 modules a server loads were baselined only at first use — so an
    edit to ``tool_registry.py`` while the server ran read as clean, which is
    precisely the #9494 window.
    """
    code = (
        "import tortoise.mcp_server\n"
        "from tortoise import code_freshness as cf\n"
        # `_tracked_names` (not `tracked`) so no observe() runs here: the point
        # is what the module body recorded by itself.
        "print(chr(10).join(cf._tracked_names()))\n"
    )
    tracked = _subprocess_tracked(code)

    assert "tortoise.sdk" in tracked
    assert "tortoise.tool_registry" in tracked
    assert "tortoise.mcp_auth" in tracked


def test_the_boot_deep_observe_hashes_what_the_import_already_baselined():
    """``observe(deep=True)`` must upgrade entries the shallow import-time call
    already recorded — most importantly ``tortoise.sdk``, loaded BEFORE
    ``monitoring`` pulls ``code_freshness`` in.

    Without the upgrade the boot hash covers only the modules that arrive after
    the import, so a byte-identical rewrite of ``sdk.py`` before the first health
    call would read as unprovable drift for the process's whole life.
    """
    tracked = _subprocess_tracked(
        "import tortoise.mcp_server\n"
        "from tortoise import code_freshness as cf\n"
        "missing = [n for n, e in cf._baseline.items() if e[3] is None]\n"
        "print('UNHASHED=' + str(len(missing)))\n"
        "print('SDK_HASHED=' + str(cf._baseline['tortoise.sdk'][3] is not None))\n"
    )

    assert "UNHASHED=0" in tracked, tracked
    assert "SDK_HASHED=True" in tracked


def test_the_module_import_itself_observes_its_caller():
    """``monitoring`` imports this module at import time and MUST get a baseline
    from that import alone.

    Pinned separately from the ``mcp_server`` case above because the two calls
    cover different entrypoints: ``monitoring.serve_health`` (and any process
    that only imports ``monitoring``) has no later ``observe()``, so deleting the
    module-level call would leave its baseline to the first health call — the
    #9494 window, with a docstring claiming otherwise.

    The probe must NOT import ``code_freshness`` itself: that import would run the
    module-level ``observe()`` on the probe's own line, with everything the import
    already loaded, so every assertion below would hold even if ``monitoring`` had
    dropped its import — the mutation this test exists for would survive. Reading
    the module out of ``sys.modules`` instead makes a missing (or lazy) import in
    ``monitoring`` fail loudly here (``KeyError``) rather than one health call late.
    """
    tracked = _subprocess_tracked(
        "import tortoise.monitoring, sys\n"
        "cf = sys.modules['tortoise.code_freshness']"
        "  # KeyError unless monitoring imported it at module level\n"
        "print(chr(10).join(cf._tracked_names()))\n"
        "print('BASELINE_AT=' + str(cf._baseline_at is not None))\n"
    )

    assert "tortoise.monitoring" in tracked
    assert "tortoise.code_freshness" in tracked
    assert "tortoise.env_truthy" in tracked
    assert "BASELINE_AT=True" in tracked


def test_an_edit_dated_before_process_start_is_still_drift(tmp_path, monkeypatch):
    """Pins the per-module baseline against the naive alternative.

    A file whose mtime is OLDER than process start that changes after the
    baseline was taken must still be reported. "is the file newer than process
    start" cannot see it; "does this file differ from what I observed" can. The
    naive version would also false-alarm on a lazily imported module edited
    before its import — which is why the design is per-module.
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    _older(path)
    assert code_freshness.check()["stale"] is False

    path.write_text("VALUE = 1\nEXTRA_SYMBOL = 2\n")  # size changes, mtime stays old
    _older(path)

    report = code_freshness.check()

    assert report["stale"] is True, report
    assert report["changed"][0]["module"] == module.__name__


def test_the_real_sdk_is_tracked_and_its_row_is_repo_relative(monkeypatch):
    """The acceptance case, without touching the repository.

    Pretending ``tortoise.sdk`` was loaded a second earlier (a baseline entry,
    not an ``os.utime`` on the real file — a concurrent lane or a hard kill must
    never be able to leave the checked-out tree's mtime shifted) drives exactly
    the comparison a six-day-old server hits, and pins the row's spelling: the
    payload is served to tenants, so it must be ``tortoise/sdk.py``, never the
    host's absolute path.
    """
    code_freshness.check()  # baseline the real, loaded graph
    _pretend_sdk_drifted()

    report = code_freshness.check()

    assert report["stale"] is True, report
    row = next(r for r in report["changed"] if r["module"] == "tortoise.sdk")
    assert row["file"] == "tortoise/sdk.py"  # repo-relative: never the host path
    assert "tortoise.sdk" in report["hint"]


def test_the_report_caps_the_row_list_and_the_hint_but_not_the_count(tmp_path, monkeypatch):
    """``changed`` AND the hint are bounded (both are served per health call and
    on every ``_safe`` error) while ``changed_count`` stays truthful.

    Capping ``changed`` alone bounded nothing: the one event that raises
    ``stale`` — a ``git checkout``/rebase moving dozens of ``tortoise/*.py`` —
    is also the event that makes the list long, so the string field grew with
    it while the structured field stayed at 20 (review P2).
    """
    probes = []
    for i in range(21):
        module, path = _probe_module(tmp_path, name=f"tortoise._probe_cap_{i}")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        probes.append((module, path))
    code_freshness.check()
    for _module, path in probes:
        _rewrite(path)

    report = code_freshness.check()

    assert report["changed_count"] == 21
    assert len(report["changed"]) == 20
    # The hint names the SAME capped list and says how many it left out — never
    # the full 21 names, and never silently short of the truth.
    assert report["hint"].count("_probe_cap_") == 20
    assert "and 1 more" in report["hint"]
    assert code_freshness._MAX_LISTED == 20


def test_a_clean_process_reports_clean():
    """No drift, no alarm: the flag must not be a constant."""
    report = code_freshness.check()

    assert report["stale"] is False
    assert report["changed"] == []
    assert report["hint"] is None
    assert report["mtime_only"] == 0
    assert report["tracked"] > 0


def test_a_deferred_digest_is_reported_stale_but_marked_unverified(tmp_path, monkeypatch, caplog):
    """When the process never confirmed which bytes it loaded, a stat mismatch
    is still STALE — the failure directions are not symmetric.

    A conservative false alarm costs a restart; a false pass is the #9494 lie.
    The row says which one it is (`content_verified: False`), and the payload
    counts them, so an operator can tell "measured" from "cannot prove".
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.observe()  # SHALLOW: no digest yet
    _rewrite(path)

    report = code_freshness.check()

    assert report["stale"] is True
    assert report["changed"][0]["content_verified"] is False
    assert report["unverified"] == 1


def test_observe_never_reads_source_files(tmp_path, monkeypatch):
    """Importing this module must cost ``stat`` calls only.

    The digest is deferred to the first ``check()`` precisely because the
    observation runs on every serving entrypoint's import (this repo's startup
    graph is ~6 MB).
    """
    code_freshness._reset_for_tests()

    def _boom(_path):
        raise AssertionError("observe() read a source file")

    monkeypatch.setattr(code_freshness, "_digest", _boom)
    assert code_freshness.observe() > 0
    monkeypatch.undo()

    report = code_freshness.check()  # the digest IS established here
    assert report["stale"] is False
    with code_freshness._lock:
        assert code_freshness._baseline["tortoise.sdk"][3] is not None


def test_a_persistent_drift_is_not_re_read_on_every_check(tmp_path, monkeypatch):
    """``check()`` runs on every health probe AND on every failing tool call.

    A drifted module must cost one read, then a ``stat`` — never one multi-MB
    read per probe for the rest of the process's life.
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()  # establish digests for the clean graph
    _rewrite(path)

    reads = []
    real_digest = code_freshness._digest
    monkeypatch.setattr(code_freshness, "_digest",
                        lambda p: reads.append(p) or real_digest(p))

    assert code_freshness.check()["stale"] is True
    assert code_freshness.check()["stale"] is True
    assert code_freshness.check()["stale"] is True

    assert reads.count(str(path)) == 1, reads


def test_one_warning_per_drift_not_one_per_health_call(tmp_path, monkeypatch, caplog):
    """A six-day-old stale server is probed continuously: the log must say it
    once per drift, not once per probe."""
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)

    with caplog.at_level("WARNING", logger="tortoise.code_freshness"):
        code_freshness.check()
        code_freshness.check()
        code_freshness.check()

    records = [r for r in caplog.records if r.name == "tortoise.code_freshness"]
    assert len(records) == 1, [r.getMessage() for r in records]
    assert module.__name__ in records[0].getMessage()


def test_baseline_at_records_the_FIRST_observation_not_the_latest(tmp_path, monkeypatch):
    """``baseline_at`` is the process's baseline age; a later ``observe()`` that
    picks up a lazily imported module must not move it."""
    code_freshness.check()
    first = code_freshness._baseline_at
    assert first is not None

    late, _path = _probe_module(tmp_path, name="tortoise._probe_late_9494")
    monkeypatch.setitem(sys.modules, late.__name__, late)
    code_freshness.check()

    assert late.__name__ in code_freshness.tracked()  # the late module IS added
    assert code_freshness._baseline_at == first        # but the age does not move


def test_the_warned_set_is_bounded_and_never_gates_the_verdict(tmp_path, monkeypatch):
    """The WARNING channel is capped; the VERDICT is not.

    A process that drifts hundreds of times must not grow the set without limit —
    and, more important, hitting the cap may only suppress the log line, never
    the ``stale`` answer.
    """
    monkeypatch.setattr(code_freshness, "_WARNED_CAP", 1)
    probes = []
    for i in range(3):
        module, path = _probe_module(tmp_path, name=f"tortoise._probe_cap2_{i}")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        probes.append((module, path))
    code_freshness.check()
    for _module, path in probes:
        _rewrite(path)

    report = code_freshness.check()

    assert report["changed_count"] == 3   # the verdict is complete
    assert len(code_freshness._warned) == 1  # the log channel is capped


class _SlowSet(set):
    """A set that HESITATES inside ``__contains__``.

    The real race window between "is this drift already warned about" and "mark
    it warned" is a few bytecodes, and eight threads are staggered long before
    they reach it by the stat/hash loop — measured: 150 trials never produced a
    duplicate, i.e. a plain barrier test passes with the lock REMOVED. The delay
    makes every thread sit inside the window simultaneously, so the locked
    version still emits one record while the unlocked one emits eight.
    """

    def __contains__(self, item):
        found = super().__contains__(item)
        time.sleep(0.05)
        return found


def test_concurrent_checks_emit_one_warning(tmp_path, monkeypatch, caplog):
    """A burst of health probes must not duplicate the STALE PROCESS line — the
    invariant the guarded membership test exists to hold (``check()`` is served
    by a threaded health server and by concurrent tool calls)."""
    import threading

    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)
    monkeypatch.setattr(code_freshness, "_warned", _SlowSet())

    barrier = threading.Barrier(8)
    errors = []

    def probe():
        try:
            barrier.wait(timeout=10)
            code_freshness.check()
        except Exception as exc:  # surfaced by the errors assertion
            errors.append(exc)

    with caplog.at_level("WARNING", logger="tortoise.code_freshness"):
        threads = [threading.Thread(target=probe, daemon=True) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert errors == []
    assert not any(t.is_alive() for t in threads)  # a hung thread cannot pass
    records = [r for r in caplog.records if r.name == "tortoise.code_freshness"]
    assert len(records) == 1, [r.getMessage() for r in records]


def test_a_rewrite_inside_the_hash_window_is_never_reported_clean(tmp_path, monkeypatch):
    """The boot digest must be sampled only if the stat held ACROSS the read.

    A stat check and a separate read leave a TOCTOU window, and the writers that
    land in it are the rewrites this digest exists to recognise (``git
    checkout``, ``lane_stash.py pop``, ``git rebase``). The dangerous pair is
    "stat of A, digest of B": it *matches* on the next ``check()``, so the file
    takes the content-identical branch and the health payload answers
    ``stale: false`` while the process is still running A — the #9494 failure,
    produced by its own fix.
    """
    module, path = _probe_module(tmp_path)          # the process "loaded" A
    monkeypatch.setitem(sys.modules, module.__name__, module)
    real_digest = code_freshness._digest
    raced = []

    def racing_digest(target):
        # A rewrite lands between the caller's stat and this read.
        if Path(target) == path and not raced:
            raced.append(True)
            path.write_text("VALUE = 1\nEXTRA_SYMBOL = 9\n")
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        return real_digest(target)

    monkeypatch.setattr(code_freshness, "_digest", racing_digest)
    code_freshness.observe(deep=True)               # boot: the raced sample
    assert raced, "the race window was not entered — the test proves nothing"
    monkeypatch.undo()

    report = code_freshness.check()
    assert report["stale"] is True, report           # never a clean answer

    # And it stays stale: a bad sample must not be re-armed into a clean one.
    assert code_freshness.check()["stale"] is True


# ── 2. the health surface ────────────────────────────────────────────

class _FakeSDK:
    """Minimal SDK stub for a reachability probe with no FalkorDB (the shape
    ``tests/test_monitoring.py`` uses for the same reason)."""

    def _get_proj(self):
        proj = MagicMock()
        proj.g.query.return_value = MagicMock(result_set=[[1]])
        return proj

    # #11609: `taxonomy()` retired into the orientation container; this stub mirrors
# the call `monitoring.metrics` actually makes (`graph_overview(section='taxonomy')`).
    def graph_overview(self, section=None, **kwargs):
        return {"Point": 0}


def test_health_payload_carries_the_server_code_verdict(monkeypatch):
    """``tortoise_health`` — the first call an agent makes — can answer the
    question the fleet could not ask: is this process serving the repo?"""
    from tortoise import monitoring

    verdict = {"stale": False, "changed": [], "tracked": 3, "hint": None}
    monkeypatch.setattr(code_freshness, "check", lambda: verdict)

    payload = monitoring.metrics(sdk=_FakeSDK())

    assert payload["server_code"] == verdict


def test_health_reports_stale_without_degrading_liveness(monkeypatch):
    """A stale process is still SERVING: ``status`` is a liveness verdict about
    the graph, so it must not flip to degraded (that would turn an
    observability gap into a load-balancer outage) — the staleness rides its own
    field."""
    from tortoise import monitoring

    stale = {"stale": True, "changed": [{"module": "tortoise.sdk"}],
             "changed_count": 1, "tracked": 3, "hint": code_freshness.HINT}
    monkeypatch.setattr(code_freshness, "check", lambda: stale)

    payload = monitoring.metrics(sdk=_FakeSDK())

    assert payload["server_code"]["stale"] is True
    assert payload["status"] == "ok"


def test_tortoise_health_end_to_end_carries_the_verdict(tmp_path, monkeypatch):
    """Through the tool the fleet actually calls, drift is visible."""
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)

    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _FakeSDK())
    token = _transport_mode.set("http")
    try:
        result = mcp_server.tortoise_health()
    finally:
        _transport_mode.reset(token)

    assert result["server_code"]["stale"] is True, result
    assert module.__name__ in result["server_code"]["hint"]


# ── 3. the boundary: the error names the right thing ─────────────────

_SYMBOL_ERROR = "cannot import name '_ledger_record' from 'tortoise.sdk'"


def _call_safe(fn, monkeypatch):
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    monkeypatch.setattr(mcp_server, "_is_dev_mode", lambda: True)
    token = _transport_mode.set("stdio")
    try:
        return mcp_server._safe(fn)
    finally:
        _transport_mode.reset(token)


def _pretend_sdk_drifted():
    """Make the baseline claim ``tortoise.sdk`` was loaded from OTHER bytes.

    A baseline entry, never an ``os.utime`` on the real file: shifting the
    checked-out tree's mtime is visible to every concurrent lane for the length
    of the test and can survive a hard kill, and it would be a lie anyway — the
    content would be identical, which the measurement correctly calls NOT drift.
    A different size and digest is exactly what a symbol added six days ago
    looks like to a process that loaded the file before it.
    """
    code_freshness.check()
    with code_freshness._lock:
        path, mtime_ns, size, _blake = code_freshness._baseline["tortoise.sdk"]
        code_freshness._baseline["tortoise.sdk"] = (
            path, mtime_ns - 10**9, size + 1, "0" * 32)


def test_a_stale_process_answers_a_symbol_failure_with_the_restart(monkeypatch):
    """The exact reported failure, on a measured-stale process: the answer must
    carry the drift and the fix instead of only the symbol name."""
    _pretend_sdk_drifted()

    def boom():
        raise ImportError(_SYMBOL_ERROR, name="tortoise.sdk")

    payload = _call_safe(boom, monkeypatch)

    assert payload["stale_server"] is True, payload
    assert _SYMBOL_ERROR in payload["error"]  # the original cause is kept
    cause, _, hint = payload["error"].partition("\n\n")
    assert cause == _SYMBOL_ERROR
    # The HINT half must name the drifted module. Asserting the whole string
    # would pass on the raw exception text alone (it contains 'tortoise.sdk'),
    # pinning nothing about what `_safe` adds.
    assert "Restart the MCP server" in hint
    assert "imported tortoise.sdk at start" in hint


def test_the_restart_sentence_stands_alone_after_an_error_message(monkeypatch):
    """``HINT`` is served as a SUFFIX to an error string by ``_safe``.

    It used to say "the files above changed on disk since" — a referent that
    exists only in the health payload's ``changed`` list. After an
    ``ImportError`` there is nothing above it, so the one sentence the reader
    needs points at something they cannot see (review P2).
    """
    _pretend_sdk_drifted()

    def boom():
        raise ImportError(_SYMBOL_ERROR, name="tortoise.sdk")

    payload = _call_safe(boom, monkeypatch)

    assert " above" not in payload["error"]
    assert " above" not in code_freshness.HINT
    assert "Restart the MCP server" in payload["error"]


def test_a_clean_process_keeps_the_import_error_reading_as_a_code_defect(monkeypatch):
    """The other direction, and it matters more: a symbol miss on a FRESH process
    is a real code defect. Blaming it on staleness would be the same class of lie
    in reverse — so nothing is added."""
    def boom():
        raise ImportError(_SYMBOL_ERROR, name="tortoise.sdk")

    payload = _call_safe(boom, monkeypatch)

    assert "stale_server" not in payload
    assert payload["error"] == _SYMBOL_ERROR


def test_a_failure_naming_an_undrifted_module_is_not_relabelled(monkeypatch):
    """A stale process must not become a blanket explanation.

    With ``tortoise.sdk`` drifted, a symbol miss in a DIFFERENT module is still
    that module's own problem: attributing it to staleness would send the reader
    to a restart that cannot fix it.
    """
    _pretend_sdk_drifted()

    assert code_freshness.staleness_hint(
        ImportError("cannot import name 'X' from 'tortoise.quota'", name="tortoise.quota")
    ) is None


def test_a_missing_module_is_never_staleness(monkeypatch):
    """``ModuleNotFoundError`` is an ``ImportError``, and a stale process must not
    absorb it: a missing extra (``uv sync`` without it) is not fixed by a
    restart."""
    _pretend_sdk_drifted()

    # Names the DRIFTED module, so the generic ImportError path WOULD return a
    # hint: only the explicit exclusion keeps this None.
    exc = ModuleNotFoundError("No module named 'tortoise.sdk'", name="tortoise.sdk")
    assert code_freshness.staleness_hint(exc) is None
    assert code_freshness.staleness_hint(
        ModuleNotFoundError("No module named 'sentence_transformers'",
                            name="sentence_transformers")) is None


def test_an_unrelated_attribute_error_is_never_staleness(monkeypatch):
    """``AttributeError`` has no provenance unless it names a module — and a
    ``NoneType`` failure answered with "restart the server" would steer the
    reader away from a real bug."""
    _pretend_sdk_drifted()

    assert code_freshness.staleness_hint(
        AttributeError("'NoneType' object has no attribute 'get'")) is None
    assert code_freshness.staleness_hint(
        AttributeError("module 'tortoise.sdk' has no attribute '_ledger_record'")
    ) is not None


def test_staleness_hint_ignores_non_symbol_failures(monkeypatch):
    """Only the symbol-shaped failures the issue measured."""
    _pretend_sdk_drifted()

    assert code_freshness.staleness_hint(RuntimeError(_SYMBOL_ERROR)) is None
    assert code_freshness.staleness_hint(ImportError(_SYMBOL_ERROR, name="tortoise.sdk")) is not None
    # No usable `.name` (a hand-raised ImportError): the MESSAGE is parsed for
    # the module, so the hint still has provenance.
    assert code_freshness.staleness_hint(ImportError(_SYMBOL_ERROR)) is not None


# ── 4. the PUSH path: every successful reply says which code served it ──────
#
# Both consumers above are PULL or SYMPTOM paths. An agent that never calls
# `tortoise_health` and never meets the `ImportError` learns nothing, so a
# read-path fix stays invisible for the life of its session (#8483) and the
# failure it eventually meets reads as a code defect (#8719). These tests drive
# the REAL seam (`mcp.call_tool` IS `_wrapped_call_tool`) with a real registered
# tool, because "the stamp is on the reply" is a claim about the envelope.


@pytest.fixture
def served_tool():
    import contextlib

    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server

    def body(note: str = "") -> dict:
        return {"id": "pt_1", "note": note}

    mcp_server.mcp.add_tool(
        FunctionTool.from_function(body, name="probe_9494", description="p"))
    try:
        yield mcp_server
    finally:
        with contextlib.suppress(Exception):
            mcp_server.mcp.local_provider.remove_tool("probe_9494")


def _server_code_of(result) -> dict | None:
    return ((result.meta or {}).get("tortoise") or {}).get("server_code")


@pytest.mark.asyncio
async def test_a_stale_process_says_so_on_a_SUCCESSFUL_reply(
        served_tool, tmp_path, monkeypatch):
    """THE test #8483 asks for: the call does not have to fail to tell the truth.

    A stale server answers perfectly well — that is what makes it dangerous — so
    the reply itself must carry `stale: true`, the modules that drifted and the
    restart. Before this, `meta` was `{}` and the content said nothing (measured
    on this tree before the change).
    """
    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)

    result = await served_tool.mcp.call_tool("probe_9494", {"note": "hi"})

    stamp = _server_code_of(result)
    assert stamp is not None, "a successful reply carried no stamp at all"
    assert stamp["stale"] is True, stamp
    assert stamp["changed_count"] >= 1
    assert module.__name__ in stamp["hint"], (
        "the stamp must NAME the drifted module, not just say 'stale': " + str(stamp))
    assert "Restart" in stamp["hint"]
    # `_meta` and NOT prose: the payload contracts (`content[0]`) are untouched.
    text = "\n".join(getattr(b, "text", "") for b in (result.content or []))
    assert "stale" not in text.lower(), (
        "the disclosure must stay out of the payload the CLI/HTTP bridge parses: "
        + text)
    assert result.structured_content == {"id": "pt_1", "note": "hi"}


@pytest.mark.asyncio
async def test_a_clean_process_states_fresh_so_absence_stays_unknown(served_tool):
    """⛔ AN ABSENT STAMP IS NOT "FRESH" — it means "this process cannot say".

    A server that predates the measurement carries no `server_code` at all. If a
    measured-clean process also carried nothing, a client could not tell the two
    apart, and the fleet's rule is that an absence is not a verdict — so a clean
    process serves `stale: false` explicitly.
    """
    result = await served_tool.mcp.call_tool("probe_9494", {"note": "hi"})

    stamp = _server_code_of(result)
    assert stamp is not None, "a clean process must still state that it measured"
    assert stamp["stale"] is False
    assert stamp["hint"] is None


@pytest.mark.asyncio
async def test_stamp_never_blocks_event_loop_with_digest_or_slow_refresh(
        served_tool, tmp_path, monkeypatch):
    """#16398: a freshness sweep must never hash the package on the event loop.

    ``check()`` reads source files synchronously — a stale process re-reads
    drifted modules on the order of 2 MB each, measured 5.5 s -> a 504. The MCP
    seam is ONE event loop, so an on-loop ``stamp()`` must answer from a reused
    or stat-only report and hand the exact sweep to a single daemon thread. This
    pins both halves:

    1. the COLD call (no stamp yet) performs zero content hashes on the loop —
       including for a DRIFTED module whose baseline digest is already
       established (the branch that would otherwise re-read the module on the
       loop) — while the worker it spawns settles the exact verdict off-loop;
    2. a burst of EXPIRED stamps returns at once (never running the slow sweep on
       the loop) and gates the refresh to exactly one worker.
    """
    import asyncio
    import threading

    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    # Establish a verified baseline digest for the probe module (what boot's
    # `observe(deep=True)` does for the startup graph), THEN drift it — so the
    # cold call exercises the drifted-baselined branch, not only the
    # deferred-digest branch a shallow baseline would hit.
    code_freshness.check()
    _rewrite(path)

    loop_thread = threading.get_ident()

    async def _wait_for_refresh() -> None:
        for _ in range(3000):  # up to ~30 s
            with code_freshness._lock:
                in_flight = code_freshness._refresh_in_flight
            if not in_flight:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("background refresh did not finish")

    # ── 1. the cold call never hashes on the loop ────────────────────────
    real_digest = code_freshness._digest
    digested_on_loop: list[str] = []

    def _tracking_digest(target):
        if threading.get_ident() == loop_thread:
            digested_on_loop.append(target)
        return real_digest(target)

    monkeypatch.setattr(code_freshness, "_digest", _tracking_digest)

    result = await served_tool.mcp.call_tool("probe_9494", {"note": "cold"})
    stamp = _server_code_of(result)
    assert stamp is not None, "a cold call still carries a stamp"
    assert stamp["stale"] is True  # the drift is reported from stat alone
    assert digested_on_loop == [], (
        f"the event loop hashed {digested_on_loop} — a sweep ran on the loop")

    await _wait_for_refresh()
    with code_freshness._lock:
        assert code_freshness._last_refresh_finished is not None

    # ── 2. expired stamps return fast and gate to ONE slow worker ────────
    monkeypatch.setattr(code_freshness, "STAMP_TTL_S", 0.0)  # every cache expired

    total_checks: list[int] = []
    checks_on_loop: list[int] = []
    real_check = code_freshness.check

    def _slow_check():
        total_checks.append(1)
        if threading.get_ident() == loop_thread:
            checks_on_loop.append(1)
        time.sleep(0.2)  # the worker's sweep is slow; the loop must not wait
        return real_check()

    monkeypatch.setattr(code_freshness, "check", _slow_check)

    for _ in range(10):
        assert code_freshness.stamp()["stale"] is True  # serves the cached report
    assert checks_on_loop == [], "a stamp ran the sweep on the event loop"
    with code_freshness._lock:
        assert code_freshness._refresh_in_flight is True, (
            "the burst did not leave exactly one worker in flight")

    await _wait_for_refresh()
    assert len(total_checks) == 1, (
        f"10 expired stamps bought {len(total_checks)} sweeps — the single-flight "
        "gate is gone from the dispatch path")


@pytest.mark.asyncio
async def test_a_failed_worker_start_releases_the_single_flight_gate(
        tmp_path, monkeypatch):
    """#16398: a thread that cannot start must not strand ``_refresh_in_flight``.

    ``_bg_refresh``'s ``finally`` is the only other clearer, and it never runs
    when ``thread.start()`` raises — the gate would stay True forever and every
    later on-loop ``stamp()`` would serve the cached report with no worker to
    refresh it (and the exception would drop the reply's stamp).
    """
    import threading

    module, _path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def _no_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _no_start)

    report = code_freshness.stamp()  # on the test's event loop -> cold path
    assert report["stale"] is False
    with code_freshness._lock:
        assert code_freshness._refresh_in_flight is False, (
            "the failed thread start left the single-flight gate locked — "
            "every later stamp() would serve the cached report forever")


@pytest.mark.asyncio
async def test_a_stale_refusal_keeps_its_message_and_its_meta_exact(
        served_tool, tmp_path, monkeypatch):
    """The stamp rides SUCCESS only — the refusal already carries the drift.

    `_safe`'s stale branch puts the modules and the restart in the MESSAGE, which
    is what the caller reads. Adding `_meta` here as well would duplicate one
    fact on two channels, and it would break the wait-bound refusal's exact
    ``{tortoise_wait_bound: True}`` meta contract that four suites assert as an
    equality. Pinned so the scope is deliberate rather than re-derived later.
    """
    import contextlib

    from fastmcp.tools import FunctionTool

    from tortoise import mcp_server

    module, path = _probe_module(tmp_path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    code_freshness.check()
    _rewrite(path)

    def boom() -> dict:
        raise RuntimeError("kaboom")

    def failing() -> dict:
        return mcp_server._safe(boom)

    served_tool.mcp.add_tool(
        FunctionTool.from_function(failing, name="probe_9494_failing",
                                   description="p"))
    try:
        result = await served_tool.mcp.call_tool("probe_9494_failing", {})
    finally:
        with contextlib.suppress(Exception):
            served_tool.mcp.local_provider.remove_tool("probe_9494_failing")

    assert getattr(result, "is_error", False), "a `_safe` refusal is an error result"
    assert _server_code_of(result) is None, (
        "the refusal already names the drift in its message; the stamp is for "
        "answers that LOOK fine")


# ── 5. `mcp-status` surfaces the SERVED stamp ────────────────────────
#
# `mcp-status` runs in a process that just started, so its own baseline is fresh
# by construction: it can only learn the server's revision by ASKING. These tests
# pin both halves — that it asks, and that "could not ask" never reads as fresh.


class _FakeResult:
    def __init__(self, *, meta=None, structured=None, is_error=False):
        self.meta = meta
        self.structured_content = structured
        self.is_error = is_error
        self.content = []


class _FakeClient:
    """The two calls `probe()` makes, and the record of what it was asked.

    ⛔ `refuse_with` produces the shape a tool-level refusal ACTUALLY has:
    `raise_on_error=False` makes fastmcp return an `is_error=True` RESULT with the
    message in `content[0].text` (`fastmcp/client/mixins/tools.py`: ``if
    result.is_error and raise_on_error: raise ToolError(...)``). The first cut of
    this fake RAISED instead, which tested a branch production cannot take for a
    tool-level refusal and hid the real defect (review finding #1).
    """

    def __init__(self, *, stamp=None, meta_stamp=None, raise_on_call=None,
                 payload_only=False, refuse_with=None):
        self.calls: list[tuple[str, dict]] = []
        self._stamp = stamp
        self._meta_stamp = meta_stamp
        self._raise = raise_on_call
        self._payload_only = payload_only
        self._refuse_with = refuse_with

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def list_tools(self):
        return [types.SimpleNamespace(name="tortoise_discover_tools"),
                types.SimpleNamespace(name="tortoise_search")]

    async def call_tool(self, name, arguments=None, **kwargs):
        self.calls.append((name, arguments or {}))
        assert kwargs.get("raise_on_error") is False, (
            "a refusal must come back as a PAYLOAD, not an exception — the "
            "verdict has to be able to say 'not measured' and why")
        if self._raise is not None:
            raise self._raise
        if self._refuse_with is not None:
            refused = _FakeResult(meta={}, structured=None, is_error=True)
            refused.content = [types.SimpleNamespace(
                type="text", text=self._refuse_with)]
            return refused
        if self._payload_only:
            return _FakeResult(structured={"server_code": self._stamp})
        return _FakeResult(meta=({"tortoise": {"server_code": self._meta_stamp}}
                                 if self._meta_stamp is not None else {}))


@pytest.fixture
def _probe_client(monkeypatch):
    from tortoise import mcp_client

    def install(client):
        monkeypatch.setattr(mcp_client, "_client", lambda *_a, **_k: client)
        return client

    return install


@pytest.mark.asyncio
async def test_mcp_status_reads_stamp_from_live_v2_server(monkeypatch):
    """A removed tool can still answer in a fake client, so verify the served call."""
    from fastmcp import Client

    from tortoise import mcp_auth, mcp_selfcheck, mcp_server

    stale = {"stale": True, "changed_count": 1}
    monkeypatch.setattr(code_freshness, "stamp", lambda: stale)
    token = mcp_auth._transport_mode.set("http")
    try:
        async with Client(mcp_server.mcp) as client:
            assert await mcp_selfcheck._server_code_from(client) == stale
    finally:
        mcp_auth._transport_mode.reset(token)


def test_mcp_status_surfaces_a_stale_server_on_the_line(_probe_client):
    """The one command a stuck agent runs must be able to say it (#9494)."""
    from tortoise import mcp_selfcheck

    stale = {"stale": True, "changed_count": 2,
             "changed": [{"module": "tortoise.sdk"},
                         {"module": "tortoise.search_engine"}],
             "hint": "Restart the MCP server."}
    client = _probe_client(_FakeClient(meta_stamp=stale))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert ("tortoise_discover_tools", {"query": "graph_overview"}) in client.calls, (
        "the probe never asked the server what code it is serving")
    assert verdict.server_code == stale
    assert verdict.ok is True, "a stale server is still a loadable one"
    line = verdict.line()
    assert "SERVER CODE IS STALE" in line, line
    assert "tortoise.sdk" in line and "tortoise.search_engine" in line
    assert "restart" in line.lower()


def test_mcp_status_reads_the_payload_channel_when_meta_is_absent(_probe_client):
    """The probe also accepts a stamp returned directly in the payload.

    An absent metadata channel must not discard an explicit payload stamp.
    """
    from tortoise import mcp_selfcheck

    stale = {"stale": True, "changed_count": 1,
             "changed": [{"module": "tortoise.vector_write"}],
             "hint": "Restart the MCP server."}
    _probe_client(_FakeClient(stamp=stale, payload_only=True))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.server_code == stale
    assert "tortoise.vector_write" in verdict.line()


def test_mcp_status_never_greens_a_stamp_it_could_not_read(_probe_client):
    """⛔ THE FAIL-OPEN THIS TEST EXISTS TO PREVENT: "could not ask" is not "fresh".

    A tool-level refusal arrives as an `is_error` RESULT, not an exception, so the
    reason must be built from the server's OWN message — otherwise every real
    refusal reads as "the server predates the measurement", which is a false
    explanation that leaves the operator nothing to act on (review finding #1).

    The remedy names `graphs:read`, not `graphs:write`: `tortoise_discover_tools` is
    `risk="read"` in the registry (`writes=False`), so a read-only key can read
    this stamp — telling an operator to over-provision would be an actionable and
    wrong third part (review finding #2).
    """
    from tortoise import mcp_selfcheck

    refusal = "Key lacks a graph data scope (graphs:read) for tool tortoise_discover_tools."
    _probe_client(_FakeClient(refuse_with=refusal))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.status == mcp_selfcheck.OK
    assert verdict.server_code is None
    assert refusal in verdict.server_code_reason, (
        "the reason must carry the SERVER's own message, not a guess: "
        + verdict.server_code_reason)
    # ⛔ THE BRANCH'S OWN SENTENCE, not merely `graphs:read`: the quoted server text
    # contains that word too, so a DEAD branch still satisfied the loose assertion
    # (review finding, round 3 — verified by patching `_authz_scope_leads` to return
    # a never-matching lead and watching every assertion stay true).
    assert "the stamp needs a key carrying a graph data scope" in (
        verdict.server_code_reason), verdict.server_code_reason
    assert "graphs:read" in verdict.server_code_reason
    assert "graphs:write" not in verdict.server_code_reason, (
        "health is `read` risk — over-provisioning is not the fix")
    line = verdict.line()
    assert "NOT measured" in line, line
    assert "STALE" not in line


def test_a_transport_failure_while_reading_the_stamp_is_not_measured(_probe_client):
    """The other arm: the call itself fails (transport), which DOES raise.

    Kept separate from the refusal test above because the two arrive by different
    mechanisms and the first cut conflated them — one branch can only be reached by
    a raise, the other only by a result.
    """
    from tortoise import mcp_selfcheck

    _probe_client(_FakeClient(raise_on_call=RuntimeError("connection lost")))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.ok is True, "a stamp failure must not fail the probe"
    assert verdict.server_code is None
    assert "connection lost" in verdict.server_code_reason
    assert "NOT measured" in verdict.line()


def test_mcp_status_says_not_measured_when_the_server_has_no_stamp(_probe_client):
    """A server that answers without a stamp is UNMEASURED, not clean."""
    from tortoise import mcp_selfcheck

    _probe_client(_FakeClient(meta_stamp=None))  # `{}` — no stamp anywhere

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.ok is True
    assert verdict.server_code is None
    assert "NOT a fresh verdict" in verdict.server_code_reason
    assert "NOT measured" in verdict.line()


def test_the_json_surface_carries_the_stamp_and_its_reason(monkeypatch, capsys):
    """`--json` is what a script reads: the stamp must not live only in prose."""
    from tortoise import __main__ as cli
    from tortoise import mcp_selfcheck

    verdict = mcp_selfcheck.Verdict(
        status=mcp_selfcheck.OK, detail="live call succeeded — 27 tools registered",
        server_code={"stale": True, "changed_count": 1,
                     "changed": [{"module": "tortoise.sdk"}], "hint": "restart"},
        tier=mcp_selfcheck.TIER_EAGER)
    monkeypatch.setattr(mcp_selfcheck, "check", lambda *a, **k: verdict)

    code = cli._cmd_mcp_status(types.SimpleNamespace(
        harness="pi", dir=".", json=True, offline=False))

    import json as _json
    payload = _json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["server_code"]["stale"] is True
    assert payload["server_code_reason"] == ""

    verdict.server_code = None
    verdict.server_code_reason = "`tortoise_discover_tools` was refused — re-run with a key that has graphs:write"
    cli._cmd_mcp_status(types.SimpleNamespace(
        harness="pi", dir=".", json=True, offline=False))
    payload = _json.loads(capsys.readouterr().out)
    assert payload["server_code"] is None
    assert "graphs:write" in payload["server_code_reason"]


def test_a_shapeless_stamp_is_unmeasured_never_fresh():
    """⛔ THE GREEN WITH NO CLAUSE AT ALL (review finding #3).

    `_stamp_from_payload` serves servers of UNKNOWN shape — that is the whole
    reason it has three branches — and one of them accepted a bare dict, so
    ``{"result": {"server_code": {}}}`` became ``server_code={}``. `line()` then
    found no `stale` key and no `None`, so it printed a PLAIN GREEN: on the wire a
    fresh server and a shapeless payload were indistinguishable. Every branch now
    applies the same test (a dict carrying `stale`), and `_server_code_fields`
    re-checks it, so a shape nobody can read is UNMEASURED — with a reason.
    """
    from tortoise import mcp_selfcheck

    for payload in ({"result": {"server_code": {}}},
                    {"result": {"server_code": {"tracked": 3}}},
                    {"server_code": {}},
                    {}):
        assert mcp_selfcheck._stamp_from_payload(payload) is None, payload
        fields = mcp_selfcheck._server_code_fields(payload.get("server_code"))
        assert fields["server_code"] is None, payload
        assert fields["server_code_reason"], payload
        verdict = mcp_selfcheck.Verdict(
            status=mcp_selfcheck.OK, detail="live call succeeded", **fields)
        assert "NOT measured" in verdict.line(), payload


def test_the_stamp_does_not_rebuild_or_re_serialize_the_payload(served_tool):
    """The stamp must MUTATE the envelope, not reconstruct it (review finding #4).

    `ToolResult(...)` re-serializes `structured_content` through pydantic — measured
    **2.0 ms** per dispatch on a 270 KB payload (vs **0.007 ms** for `model_copy`),
    on the event loop, for every successful call — and it rebuilds as the BASE
    class, silently dropping a subclass such as SEP-2322's
    `InputRequiredToolResult`. Object IDENTITY is the assertion because it is the
    property that distinguishes the two implementations: a rebuild cannot preserve
    it.
    """
    import asyncio

    async def _drive():
        return await served_tool.mcp.call_tool("probe_9494", {"note": "hi"})

    result = asyncio.run(_drive())
    before = result.structured_content
    stamped = served_tool._disclose_server_code(result)

    assert stamped.structured_content is before, (
        "the payload object was rebuilt — see the model_copy note in "
        "`_disclose_server_code`")
    assert type(stamped) is type(result)
    assert _server_code_of(stamped) is not None
    # and the untampered value still round-trips
    assert stamped.structured_content == {"id": "pt_1", "note": "hi"}


def test_a_refusal_that_is_not_about_scope_does_not_get_the_scope_remedy(_probe_client):
    """⛔ A FIXABLE THIRD PART THAT CANNOT FIX THIS IS WORSE THAN NONE (#10183).

    The dominant refusal in the state `mcp-status` is run to diagnose is NOT an
    authz one: the server's own wait bound (`mcp_auth._TRANSPORT_WAIT_BOUND_S`, 10 s)
    fires BEFORE this call's 20 s bound, so a wedged server answers with the
    wait-bound refusal. Appending "provision `graphs:read`" to it sends the operator
    to over-provision for a wedged process — the same defect as round 1's "the
    server predates the measurement", one cause over (review finding, round 2).
    """
    from tortoise import mcp_auth, mcp_selfcheck

    _probe_client(_FakeClient(refuse_with=mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.server_code is None
    reason = verdict.server_code_reason
    assert mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE.strip()[:40] in reason, (
        "the server's own message must survive: " + reason)
    assert "graphs:read" not in reason, (
        "a scope remedy cannot fix a wedged server: " + reason)
    assert "NOT measured" in verdict.line()


def test_the_timeout_sentence_is_reachable_at_all(_probe_client):
    """The bound's own message must be reachable (review finding, round 2).

    fastmcp raises `MCPError | Request 'tools/call' timed out` on the client
    timeout — NOT `TimeoutError` — so a separate `except TimeoutError` arm is
    unreachable and the sentence that exists to say "the server may be wedged"
    never printed. Detected by text here so both shapes reach it.
    """
    from tortoise import mcp_selfcheck

    class _MCPErrorLike(Exception):
        pass

    _probe_client(_FakeClient(
        raise_on_call=_MCPErrorLike("Request 'tools/call' timed out")))

    verdict = mcp_selfcheck.probe(url="http://127.0.0.1:9/mcp", token="tt_x")

    assert verdict.server_code is None
    assert "did not answer within" in verdict.server_code_reason
    assert "wedged" in verdict.server_code_reason
    assert "NOT measured" in verdict.line()


def test_the_named_stamp_channel_wins_over_a_lookalike_top_level_field():
    """`server_code` is the stamp's ADDRESS; the whole payload is only a candidate.

    If the health payload ever grows its own top-level `stale` (graph data has a
    live staleness concept), the heuristic must not win over the stamp — it would
    print a plain green over `server_code.stale: true`.
    """
    from tortoise import mcp_selfcheck

    payload = {"stale": False,  # a hypothetical graph-data field
               "server_code": {"stale": True, "changed_count": 1,
                               "changed": [{"module": "tortoise.sdk"}], "hint": "restart"}}

    stamp = mcp_selfcheck._stamp_from_payload(payload)

    assert stamp is payload["server_code"], stamp


def test_the_scope_classifier_cannot_drift_from_the_mcp_auth_leads():
    """The leads are the PRODUCER's, not a re-spelling.

    If `mcp_auth` renames a lead, the scope branch would go unreachable while the
    quoted server text still contained `graphs:read` — invisible to every assertion
    that reads the message. Pinned against the constants themselves, so a rename is
    a red here rather than a silent wrong remedy in the field.
    """
    from tortoise import mcp_auth, mcp_selfcheck

    assert mcp_selfcheck._authz_scope_leads() == (
        mcp_auth._REFUSAL_AUTHZ_READ_SCOPE_LEAD,
        mcp_auth._REFUSAL_AUTHZ_WRITE_SCOPE_LEAD)


def test_a_renamed_lead_warns_instead_of_failing_silently(monkeypatch):
    """A stale COPY must be visible, not absorbed (review finding, round 3).

    The fallback strings are correct only until `mcp_auth` moves; a bare
    `except Exception` swallowed exactly that drift with no error, no log and no red.
    The two causes are now separated: `ImportError` is the documented reason for the
    fallback (quiet), `AttributeError` is drift (a warning).
    """
    from tortoise import mcp_auth, mcp_selfcheck

    monkeypatch.delattr(mcp_auth, "_REFUSAL_AUTHZ_READ_SCOPE_LEAD")

    with pytest.warns(UserWarning, match="will drift"):
        leads = mcp_selfcheck._authz_scope_leads()

    # the fallback still classifies (so the branch survives the rename), and the
    # warning above is what makes the copy's staleness findable
    assert leads == ("Key lacks a graph data scope (graphs:read) for tool ",
                     "Key lacks graphs:write scope for tool ")
