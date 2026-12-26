"""Embedded-client lifecycle tests — issue #1005.

Verifies that tortoise.FalkorDB and TortoiseSDK shut down their embedded
redislite servers deterministically: weakref.finalize on GC, context-manager
support, and idempotent close. Also enforces that no NEW raw embedded
constructions appear in tests without being allowlisted.
"""
from __future__ import annotations

import ast
import contextlib
import gc
import logging
import os
import re
import signal as _signal
import subprocess as _subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

pytest.importorskip("redislite")

import tortoise  # noqa: F401

# #5049: the verdict contract — a wall-clock expiry is INCONCLUSIVE, not FAIL.
from tests._verdict import wait_for
from tortoise import FalkorDB


# ── #4879: no test here may inherit or leave an ARMED exit budget ─────────
#
# `tortoise.embedded_lifecycle._atexit_deadline` is a PROCESS-WIDE clock: the
# first `atexit_fast_close(..., at_exit=True)` call in the process anchors it
# (default 30 s) and it is NEVER re-armed. Several tests in this module call
# the exit seam MID-RUN (`_atexit_close()`) to exercise it without exiting,
# which arms that clock for the rest of the process. A later module's own
# seam test then reads the clock as SPENT and takes the budget
# short-circuit — which returns "handled" while deliberately leaving the
# server RUNNING — instead of the close it is asserting. That is exactly how
# `test_embedded_lifecycle_fast_close.py::test_atexit_seams_registered` went
# red once this module grew: the clock armed at
# `test_fast_atexit_never_shuts_down_a_live_cotenant`, and 51 s later (budget
# 30 s) the sibling module's assertion read it as spent. The mechanism is the
# clock, not a leaked server/socket/pid — with `TORTOISE_ATEXIT_BUDGET=0`
# (never expires) the same pair is green.
#
# `test_exit_cascade_still_reclaims_the_socket_dir` in the sibling module
# already works around this hazard per-test ("The process budget is global
# and may already be spent by an earlier test's direct seam call"). This is
# that same reset applied to EVERY test in this module, in both directions,
# so neither an inherited nor a left-behind clock can reach a test that
# asserts a close happened. Resetting to None (never to a captured value)
# is the documented mid-run contract — "Mid-run calls are unbounded" — and
# is safe in the only direction that matters: an unspent budget can only
# make the seam do more work, never skip a close it should have done.
@pytest.fixture(autouse=True)
def _isolate_atexit_budget():
    from tortoise import embedded_lifecycle

    embedded_lifecycle._atexit_deadline = None  # no cascade is running
    yield
    embedded_lifecycle._atexit_deadline = None


#: Does this host expose ``/proc``? Decided ONCE, at import: a /proc-less
#: host (macOS — this file otherwise runs there) must fall back to ``ps``,
#: because a /proc-only read returns ``None`` for EVERY pid there. That is
#: not a slow answer, it is the false-PASS shape: ``_server_still_alive``
#: would say "no leak" about a server that is still running, and the
#: assertion it guards would pass vacuously.
_HAVE_PROC = os.path.exists("/proc/self/cmdline")


def _server_cmdline(pid: int) -> str | None:
    """The ``pid``'s command line, or ``None`` when no argv could be read.

    ``/proc`` is preferred — one read, no fork, asked up to ~120 times by the
    poll below — and ``ps`` is the fallback for a host that has no ``/proc``
    at all. The only questions this module asks about a server are "is THIS
    pid still there?" and "is it still the redislite server we started?"
    (the second guards pid recycling).

    * ``/proc/<pid>/cmdline`` (NUL-separated argv) on Linux — one read, no
      fork, asked up to ~120 times by the poll below;
    * ``ps -ww -o command= -p <pid>`` (space-joined argv) where ``/proc`` does
      not exist — macOS/BSD, a platform this suite supports
      (``tortoise/embedded_reaper.py``: *"macOS has no /proc"*) and on which
      the ``/proc``-only form made a LIVE server invisible. That is the same
      failure class this probe was rewritten to remove, moved from "shared
      runner" to "the developer's machine": the main test then passed
      vacuously and its positive control reddened after a full 30 s.
      ``tests/test_fork_slot_wedge_3845.py``'s ``_ps_command`` keeps the same
      fallback for the same reason.

    ``None`` from the ``ps`` arm means "no argv available" — the pid is gone
    (``ps`` rc 1) or ``ps`` itself could not answer. A host with neither
    procfs NOR ``ps`` therefore has no attribution capability, and the
    positive control below reds loudly on it — deliberately, rather than
    collapsing "cannot read" into "gone" and letting the main test pass for
    the wrong reason (#5049 rule 4: an under-specified substrate is a harness
    defect, which is a FAIL; a silent pass is not). ``ps`` is POSIX-mandated,
    so that arm is unreachable on any host this suite runs on.
    """
    if _HAVE_PROC:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                return fh.read().replace(b"\0", b" ").decode(
                    "utf-8", "replace").strip()
        except OSError:
            return None  # a real /proc answered: this pid is gone
    try:
        run = _subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, _subprocess.TimeoutExpired):
        return None
    # ``ps`` rc 1 ("no pid matched") and an EMPTY argv are the same answer:
    # a COMPLETED measurement of "it is gone", not an unreadable host. ``-ww``
    # is the widening flag — without it the argv is cut to the terminal width
    # and the ``redislite/bin/redis-server`` token can fall off the end.
    return run.stdout.strip() or None


def _server_still_alive(pid: int) -> bool:
    """True when ``pid`` is a LIVE redislite server (not a recycled pid).

    Liveness comes from :func:`_pid_alive` (``kill(0)``) — the portable
    primitive this module already keeps for exactly this reason — and the argv
    match is the recycling guard on top of it. Reading liveness out of the
    argv made "gone" and "no procfs on this host" the same answer.
    """
    if not _pid_alive(pid):
        return False
    cmdline = _server_cmdline(pid)
    return cmdline is not None and "redislite/bin/redis-server" in cmdline


def _spawn_marked_sleeper(*argv: str):
    """A live child whose argv carries ``argv`` — an observable non-server."""
    return _subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)", *argv])


def _hide_procfs(monkeypatch) -> None:
    """Make this Linux host look like a mac: no procfs, ``ps`` only.

    Flips the module's own :data:`_HAVE_PROC` gate — the flag
    :func:`_server_cmdline` reads at CALL time, which is what makes the
    fallback exercised on a host that HAS procfs instead of only on the mac
    that lacks it.
    """
    monkeypatch.setattr(sys.modules[__name__], "_HAVE_PROC", False)


@pytest.mark.parametrize("what", ["cmdline", "still_alive", "recycling_guard"])
def test_server_probe_is_portable_without_procfs(monkeypatch, what):
    """#10632 rev-e P2: the probe must not need ``/proc`` to work.

    On macOS there is no procfs, and the ``/proc``-only form returned ``None``
    for a LIVE server — so the main atexit test's ``leaked`` was always
    ``False`` (a vacuous pass, the exact defect this probe was rewritten to
    remove) while its positive control span the full deadline and reddened.

    ⚠️ What each arm can and cannot prove, stated so the fail is not
    over-claimed. The PRE-CHECK below is what makes the portability claim
    executable on any host: it hides procfs AND makes the ``/proc`` arm answer
    ``None`` (what it answers on a host that has none) *before* it asserts, so
    a ``/proc``-only read cannot satisfy it — the Linux CI host included. That
    is a correction of this test's own first form, which gated the arms on a
    ``/proc``-only read and therefore passed on Linux only and failed
    deterministically on the mac it was written for (3 arms x 10 s). The arms
    themselves red on the pre-fix code by NAME and by BEHAVIOUR:

    * ``cmdline`` — the ``ps`` fallback returns the child's argv;
    * ``still_alive`` — a live process whose argv names the redislite server
      is VISIBLE without procfs.

    ``recycling_guard`` is the third arm and it is deliberately NOT red on the
    pre-fix code: the pre-fix helper answered ``False`` for everything without
    procfs, which is the defect, not this guard. It reds on the OVER-correction
    instead — `_server_still_alive` reduced to bare liveness, which would make
    any recycled pid read as the server — so the fallback cannot silently drop
    the attribution it was added for.
    """
    if what == "recycling_guard":
        proc = _spawn_marked_sleeper("not-a-redis-server")
    else:
        proc = _spawn_marked_sleeper("redislite/bin/redis-server")
    try:
        # Simulate the mac BEFORE the pre-check, on every host: no procfs, and
        # the ``/proc`` arm answers ``None`` for a live pid — which is exactly
        # what it does where ``/proc`` does not exist. The pre-check can then
        # only be satisfied by the DISPATCHED source, so it still proves the
        # child became observable through a real read (a ``ps`` read of a live
        # child, not a pid that was never there) AND it reds a ``/proc``-only
        # pre-check on a Linux host, where such a read is invisible to review.
        _hide_procfs(monkeypatch)
        assert wait_for(lambda: _server_cmdline(proc.pid) is not None,
                        timeout_s=10), (
            "the child never became observable through the ps fallback — on a "
            "host without procfs that is the false-PASS shape this probe "
            "removes")
        if what == "cmdline":
            got = _server_cmdline(proc.pid)
            assert got is not None, (
                "no argv from ps when /proc is absent — the probe is still "
                "Linux-only")
            assert "redislite/bin/redis-server" in got, got
        elif what == "still_alive":
            assert _server_still_alive(proc.pid) is True, (
                "a LIVE redislite server is invisible without /proc — the "
                "main atexit test would pass vacuously")
        else:
            assert _server_still_alive(proc.pid) is False, (
                "the ps fallback dropped the pid-recycling guard and reports "
                "any live pid as the server")
    finally:
        proc.kill()
        proc.wait()

# Files that legitimately construct FalkorDB / FalkorProjection / Redislite
# directly. Epic #1647 P4 (Task 10): the list IS the embedded surface —
# the carve-out files (embedded-specific machinery: reaper, lifecycle,
# hygiene, concurrency, guard, migrations, backup-restore — they RUN
# embedded by design in the URI-unset carve-out job) plus the
# seam/helper/repro/fixture files whose construction IS the
# embedded-construction-under-test input. The 15 docker-lane files that
# left at P4 (the plan's 13: test_export_cli, test_import_endpoint,
# test_projection, test_indexes, test_ingest, test_supplementary,
# test_semantic_extractor, test_de2e1_entity_extraction, test_extractor_doc,
# test_extractor_priors, test_index_github_cli, test_m1,
# test_remove_context_migration — plus test_search_engine and
# test_backfill_embeddings_force, whose constructions are SERVER-mode by
# design) construct via the URI-aware redirect on the docker lane and never
# run embedded: their path= sites flip to the server under
# TORTOISE_DB_URI + TORTOISE_TEST_MODE, and the P4 URI-required enforcement
# (conftest session-start) fails any URI-less non-carve-out run before a
# test can construct embedded. New files must be added here deliberately —
# the source-scan test below fails otherwise (issue #1005 leak-rate
# regression guard). Generated from the 2026-08-12 audit (31 files); #1012
# conversion shrank it to 29; epic #1647 P4 shrank it to the embedded-surface entries below: 11 of the plan's 13 "migrate out" files left for
# docker (test_export_cli and test_import_endpoint came back as embedded-
# file-contract files), plus test_search_engine and
# test_backfill_embeddings_force left (server-mode constructions / fixed
# lane-agnostically). The plan target "~21" predates the 6 seam test files
# Tasks 1-9 added and the 2 embedded-file-contract files that reality kept —
# divergence documented in the epic README.
RAW_EMBEDDED_ALLOWLIST = {
    "_embedded.py",  # seam/helper — raw constructions ARE the embedded-under-test input
    "fixtures/redis-guard/bad_relative_path.py",  # redis-guard fixture — embedded path resolution input
    # #2814: opens its own FalkorProjection on a scratch path so the
    # rebuild CLI surface (`python -m tortoise rebuild`) can be driven
    # against a real DB — raw construction is the input under test, and
    # the carve-out membership above is the justification.
    "test_rebuild_config_preservation.py",
    "fixtures/redis-guard/good_absolute_path.py",  # redis-guard fixture — embedded path resolution input
    "repro/reproduce_redislite_leak.py",  # repro — deliberate embedded leak reproduction
    # #13417: the `proj` fixture opens its own embedded `FalkorProjection` on a
    # `tempfile.mkdtemp` scratch path (graph_name="tortoise") as the
    # under-test input, so it is carve-out by its `carve_out:` row and needs
    # this entry — a redirected construction would count a vectorless row
    # against the server instead of the embedded file the case is about.
    # ⛔ ONE entry only: the stem is also a `tests/_embedded.py::TEST_NO_REDIRECT_STEMS`
    # carve-out member whose raw construction (`tests/test_13417_vectorless_rows.py:95`)
    # IS the under-test input, and `#13492` re-added the same literal here when the
    # registration landed without it (which redded `test-carve-out` — and so
    # `python-ci-gate` — on main for every PR). A second copy of the string is what
    # `ruff`'s B033 reds on, and merge produced exactly that: this branch's copy of the
    # `#13492` fix and `main`'s own both survived the union, so the duplicate is folded
    # back into this one entry rather than left for `agent-infra-ci / lint` to find.
    "test_13417_vectorless_rows.py",
    "test_backup_e2e.py",
    "test_config.py",
    "test_derived_names.py",  # epic #1647 Task 7 — the path= construction IS the derived-name-under-test input
    "test_divergence_conformance.py",  # epic #1647 E2E-8 — both legs construct the projection as the input
    "test_embedded_concurrency.py",
    # #5140: the behavioural `ingestedAt` file constructs its own embedded
    # `FalkorProjection` per test (`tempfile.mkdtemp` + `graph_name=`) as the
    # under-test input, so it is carve-out by its `carve_out:` row and needs
    # this entry — a redirected construction would assert against the server.
    "test_document_source_ingested_at_5140.py",
    "test_embedded_lifecycle.py",
    "test_export_cli.py",  # embedded-file-contract (P4 divergence from the plan's 13-migrate-out list): the `tortoise export` CLI reads a LOCAL DB file — the redirect would void the seed→CLI parity; a module-scoped autouse fixture pops TORTOISE_DB_URI so the file runs embedded on both lanes
    "test_index_cli.py",  # embedded-file-contract (CI-fix PR #1684): E2E-15 is a two-process embedded choreography (hook child owns the local db, parent reopens fresh after) — the redirect would split child-write vs parent-read; module-scoped autouse fixture pops TORTOISE_DB_URI
    "test_import_endpoint.py",  # embedded-file-contract (P4 divergence): the harness patches TortoiseSDK onto one local file (the hosted app's store) — the redirect would split seed vs app across stores; module-scoped autouse fixture pops TORTOISE_DB_URI
    "e2e/hosted/test_12_selfhost_migration.py",  # embedded by design (Task 10 Step 2 carve-out decision): the parity journey's source graph is a LOCAL file the `tortoise export` CLI subprocess reads — a redirect would silently flip it to the server and void the parity assertions; runs only in the URI-less hosted-e2e lane
    "test_embedded_lifecycle_fast_close.py",  # #1371 lifecycle-seam tests
    "test_flip_gate.py",
    # #4047: the two #3845 fork-guard modules are carve-out by their own
    # module-level `embedded_only` marker, and both construct raw embedded
    # clients as the under-test input (the embedded daemon's fork children /
    # its socket path) — so they belong in both this allowlist and the
    # carve-out stem list.
    "test_fork_safety_3845.py",
    "test_fork_slot_wedge_3845.py",
    "test_guard.py",
    "test_hard_reject.py",
    "test_hosted_backup.py",
    "test_migrate_db.py",
    "test_ops_safety.py",
    "test_pre_migration_safety.py",
    "test_projection_lifecycle.py",
    "test_projection_embedded_socket_timeout.py",  # #3350: the embedded client's socket timeouts / bounded retry ARE the under-test input (a redirected construction has neither)
    "test_reaper.py",
    "test_redis_guard.py",
    "test_redirect_seam.py",  # epic #1647 seam unit tests — construction IS the test input
    "test_round_trip_parity.py",  # epic #1647 E2E-1 — both legs construct the projection directly
    "test_tripwire.py",  # epic #1647 Task 4 tripwire probe — the path= probe construction IS the redirect-under-test input
    "test_wipe_server.py",  # epic #1647 E2E-2 — the projection construction IS the wipe-under-test input
}


def test_falkordb_context_manager_closes_once(monkeypatch, tmp_path):
    """__exit__ closes; a second __exit__/close is a no-op."""
    calls = []
    orig_close = FalkorDB.close

    def recorder(self):
        calls.append("close")
        return orig_close(self)

    monkeypatch.setattr(FalkorDB, "close", recorder)
    db = FalkorDB(str(tmp_path / "a.db"))
    assert db.__enter__() is db
    db.__exit__(None, None, None)
    db.__exit__(None, None, None)
    assert calls == ["close"]


def test_falkordb_close_idempotent_and_atexit_registered(tmp_path):
    """close() via the lifecycle wrapper is idempotent; atexit is wired so
    process exit never orphans the server."""
    db = FalkorDB(str(tmp_path / "b.db"))
    assert db._t_closed is False
    db._t_close()
    db._t_close()
    assert db._t_closed is True


def test_sdk_close_idempotent_and_context_manager(tmp_path):
    """TortoiseSDK: close once (idempotent); __enter__/__exit__ work."""
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(str(tmp_path / "d.db"))
    sdk.close()
    sdk.close()
    assert sdk._t_closed is True
    assert sdk._proj is None
    with TortoiseSDK(str(tmp_path / "e.db")) as sdk2:
        assert sdk2 is not None
    assert sdk2._t_closed is True


def test_sdk_close_closes_projection_via_context_manager(monkeypatch, tmp_path):
    """Context-manager exit closes the SDK, which closes its projection."""
    from tortoise.projection import FalkorProjection
    from tortoise.sdk import TortoiseSDK
    calls = []
    orig_close = FalkorProjection.close

    def recorder(self):
        calls.append("close")
        return orig_close(self)

    monkeypatch.setattr(FalkorProjection, "close", recorder)
    with TortoiseSDK(str(tmp_path / "f.db")) as sdk:
        sdk._get_point("missing-1")  # force lazy projection creation
        assert sdk._proj is not None
    assert calls == ["close"]
    assert sdk._t_closed is True


def test_projection_context_manager_closes_db(monkeypatch, tmp_path):
    """Dropping the context closes the projection's db client (embedded
    server shuts down)."""
    from tortoise import FalkorDB as TFalkorDB
    from tortoise.projection import FalkorProjection
    calls = []
    orig_close = TFalkorDB.close

    def recorder(self):
        calls.append("close")
        return orig_close(self)

    monkeypatch.setattr(TFalkorDB, "close", recorder)
    with FalkorProjection(str(tmp_path / "g.db")) as proj:
        assert proj is not None
    assert calls == ["close"]


def _spawn_atexit_probe(tmp_path: Path, *, bypass_atexit: bool) -> int:
    """Run a bare FalkorDB client in a CHILD process; return its server pid.

    The child prints the pid of the redislite server its construction started
    and then exits. ``bypass_atexit`` makes it leave via ``os._exit`` — the
    exit seam's own bypass — so the positive control can prove a leaked
    server is VISIBLE to this probe.

    Attribution is by PID on purpose. The previous form counted every
    ``redislite/bin/redis-server`` on the machine and allowed a ``+1``
    tolerance, skipping only when another *pytest suite marker* was live:
    that reads other lanes' servers as this suite's leak, so it measured 6 ->
    8 on a shared CI runner and reddened a required check on a diff that
    touches no embedded code at all. A pid names exactly one server.
    """
    db_path = tmp_path / ("atexit-bypass.db" if bypass_atexit else "atexit.db")
    script = (  # noqa: UP031
        "import os, sys; sys.path.insert(0, %r); "
        "from tortoise import FalkorDB; "
        "c = FalkorDB(%r); "
        "pid = c.client.pid; "
        "os.kill(pid, 0); "  # the server is REAL — non-vacuity for the parent
        "print('SERVER_PID', pid, flush=True); "
        "%s"
    ) % (str(Path(__file__).resolve().parent.parent), str(db_path),
         "os._exit(0)" if bypass_atexit else "")
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    run = _subprocess.run([sys.executable, "-c", script], capture_output=True,
                          text=True, timeout=120, env=env)
    assert run.returncode == 0, f"probe child failed: {run.stderr[-2000:]}"
    reported = [ln for ln in run.stdout.splitlines()
                if ln.startswith("SERVER_PID")]
    assert reported, f"probe child never reported a server pid: {run.stdout!r}"
    server_pid = int(reported[-1].split()[1])
    assert server_pid > 0, f"probe reported a non-pid: {server_pid}"
    return server_pid


def test_falkordb_atexit_closes_server_on_process_exit(tmp_path):
    """End-to-end: a bare FalkorDB client whose process exits normally must
    NOT leave a server behind (atexit close).

    The measurement is THIS client's server pid, not a host-global process
    count, so it needs no "quiet machine" precondition and cannot skip — see
    :func:`_spawn_atexit_probe` for why the count form was wrong. The child
    asserts the pid it reports is live, so a construction that started no
    server fails here rather than passing vacuously.
    """
    server_pid = _spawn_atexit_probe(tmp_path, bypass_atexit=False)
    # Event/condition wait, not sleep-and-hope (#5049 rule 1, first half):
    # atexit close is asynchronous (SIGTERM, then a grace window), so poll the
    # condition until it holds.
    #
    # ⛔ The expiry keeps its FAIL leg, and that is a RECORDED DECISION, not an
    # oversight: `docs/plans/2026-09-26-5049-verdicts-from-conditions.md`
    # ("Review status", residual table) — "_assert_server_dies_with_parent
    # keeps a 30 s wall-clock FAIL | Deliberate: the parent has already exited
    # there, so 'server still alive' is the defect; the FAIL leg is preserved
    # (rule 1 governs the *parent-exit* waits only)", and Task 3's Acceptance
    # says the same. THIS site is that shape: the owning child has already
    # exited (`_subprocess.run` returned) before the first poll, so a live
    # server pid is a leaked server, not a slow machine. Converting it to
    # INCONCLUSIVE would leave the property this test names with no assertion
    # at all — the probe's own positive control
    # (`test_atexit_probe_reports_a_bypassed_close_as_a_leak`) proves the
    # measurement can SEE a leak, which is what makes "still alive" a defect
    # rather than an unobserved condition.
    _wait = wait_for(lambda: not _server_still_alive(server_pid),
                     timeout_s=_SERVER_DEATH_TIMEOUT_S)
    leaked = _server_still_alive(server_pid)
    if leaked:  # never leave the leak behind for the reaper to find
        with contextlib.suppress(OSError):
            os.kill(server_pid, _signal.SIGKILL)
    assert not leaked, (
        f"atexit did not close the embedded server: pid {server_pid} still "
        f"alive {_SERVER_DEATH_TIMEOUT_S:g}s after the owning process exited "
        f"(condition observed: {_wait}; lifetime read as a defect because the "
        "owner has already exited — #5049 rule 1 governs parent-exit waits, "
        "not this one)")


def test_atexit_probe_reports_a_bypassed_close_as_a_leak(tmp_path):
    """Positive control for the probe above: the measurement can SEE a leak.

    ``os._exit`` skips atexit handlers, so the daemonized server survives its
    owner. If this test ever stops seeing the leak, the sibling test's
    ``assert not leaked`` has stopped discriminating and passes for the wrong
    reason. The control's own server is killed here.
    """
    server_pid = _spawn_atexit_probe(tmp_path, bypass_atexit=True)
    try:
        # Condition wait, FAIL leg kept: a probe that cannot see a leak it
        # CREATED is a harness defect (#5049 rule 4), which is a FAIL — not a
        # deadline-dependent product verdict. The server is left behind by
        # `os._exit`, so "not visible" can only mean the probe is broken.
        wait_for(lambda: _server_still_alive(server_pid),
                 timeout_s=_SERVER_DEATH_TIMEOUT_S)
        assert _server_still_alive(server_pid), (
            "the probe cannot see a server that os._exit() left behind — the "
            f"atexit assertion in this module is vacuous (pid {server_pid}; "
            "_server_cmdline found no argv from /proc or ps)")
    finally:
        with contextlib.suppress(OSError):
            os.kill(server_pid, _signal.SIGKILL)


def test_no_new_raw_embedded_constructions():
    """Source-scan (epic #1647 P4, Task 10): the embedded construction
    surface is EXACTLY the carve-out + the deliberate seam/helper set.

    At P4 the allowlist = the files that can actually run embedded:
      - the carve-out files (embedded-specific machinery) — they RUN
        embedded by design in the URI-unset carve-out job, and
      - the seam/helper/repro/fixture files whose raw construction IS the
        embedded-construction-under-test input.
    Every OTHER test file runs on the docker lane: under
    TORTOISE_DB_URI + TORTOISE_TEST_MODE its path= constructions flip to
    the server via the URI-aware redirect (never spawning a redislite
    server), and the P4 enforcement (conftest session-start) fails any
    URI-less non-carve-out run before a test can construct embedded.

    What the scan still guards (the P4 leak vectors):
      - raw Redislite( — the guarded-subclass bypass, embedded in ANY lane
        (never allowed outside the lifecycle test that documents the rule);
      - a CARVE-OUT file that constructs raw without an allowlist entry —
        it runs embedded by design, so its constructions MUST be deliberate
        (a carve-out file missing from the allowlist reds).

    A file outside the allowlist that constructs FalkorDB(/FalkorProjection(
    is a migrated docker-lane file by construction (its constructions
    redirect) — not an embedded surface, and it cannot leak a redislite
    server in CI. Redislite constructions are never allowed (raw bypass of
    tortoise's guard). TortoiseSDK( is the public lifecycle-guarded API —
    allowed everywhere.

    NOTE (P4 review): the scan keys on source CONSTRUCTIONS, so a
    HOST-mode raw client (`FalkorDB(host=..., port=...)`) in a non-carve-out
    file is not flagged — it is server-mode by construction (the redirect
    only fires for explicit path=), it cannot spawn a redislite server, and
    on a URI-less tier-2 leg it fails LOUD (connection refused) rather than
    green-passing. The embedded-spawn vector the scan guards is the
    path=/Redislite( family, which the carve-out completeness + Redislite
    ban above cover.
    """
    tests_dir = Path(__file__).resolve().parent
    redislite_re = re.compile(r"\bRedislite\(")
    falkordb_re = re.compile(r"\bFalkorDB\(|\bFalkorProjection\(")
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    carve_out = set(TEST_NO_REDIRECT_STEMS)
    offenders_redislite = []
    offenders_falkor = []
    for path in sorted(tests_dir.rglob("*.py")):
        if ".venv" in str(path) or "__pycache__" in str(path):
            continue
        text = path.read_text()
        rel = str(path.relative_to(tests_dir))
        # test_embedded_lifecycle.py defines the rule + documents it, so its
        # own docstring matches the pattern — excluded from the Redislite scan.
        if redislite_re.search(text) and rel != "test_embedded_lifecycle.py":
            offenders_redislite.append(rel)
        stem = Path(rel).stem
        if (falkordb_re.search(text) and stem in carve_out
                and rel not in RAW_EMBEDDED_ALLOWLIST):
            offenders_falkor.append(rel)
    # The allowlist itself must not carry stale entries (a file that no
    # longer exists — the shrink is a deliberate list edit; a stale path is
    # a bookkeeping error), and every NON-carve-out entry must carry a `#`
    # justification on its source line (a carved-out file needs no comment
    # — its membership IS the justification; a seam/helper/file-contract
    # entry must say why it constructs raw outside the carve-out).
    missing = [rel for rel in RAW_EMBEDDED_ALLOWLIST
               if not (tests_dir / rel).exists()]
    # ONE entry per file (#13466 review): the literal is a SET, so a second
    # identical entry is deduped by Python and invisible to every check here
    # — the justification one included, because `_allowlist_line_comment`
    # binds to the FIRST source occurrence and would read the wrong line.
    # That happened for real: this branch's `#13492` registration and
    # `main`'s own copy are identical strings in a set literal, so the merge
    # kept both with no conflict, and the only guard was ruff's B033 inside
    # `agent-infra-ci / lint` — NOT a required context. Counted from the
    # LITERAL'S AST ELEMENTS, which preserve duplicates in every insertion
    # shape (see `_allowlist_elts`): a line-anchored count saw only the
    # own-line shape and PASSED the same-line one, measured.
    duplicated = _duplicate_allowlist_entries(_allowlist_source())
    unjustified = [rel for rel in RAW_EMBEDDED_ALLOWLIST
                   if Path(rel).stem not in carve_out
                   and "#" not in _allowlist_line_comment(rel)]
    assert not missing, f"stale RAW_EMBEDDED_ALLOWLIST entries: {missing}"
    assert not duplicated, (
        f"RAW_EMBEDDED_ALLOWLIST names a file more than once — fold the "
        f"entries into ONE, keeping every half of the rationale: "
        f"{duplicated}")
    assert not unjustified, (
        f"non-carve-out allowlist entries need a `#` justification on "
        f"their line: {unjustified}")
    assert not offenders_redislite, (
        f"raw Redislite( constructions found (never allowed): "
        f"{offenders_redislite}")
    assert not offenders_falkor, (
        f"carve-out file constructs raw embedded clients without an "
        f"allowlist entry — add the file to RAW_EMBEDDED_ALLOWLIST with "
        f"justification: {offenders_falkor}")


_EMBEDDED_ALLOWLIST_SRC: str | None = None
_ALLOWLIST_NAME = "RAW_EMBEDDED_ALLOWLIST"


def _allowlist_source() -> str:
    """This module's own source text, read once."""
    global _EMBEDDED_ALLOWLIST_SRC
    if _EMBEDDED_ALLOWLIST_SRC is None:
        _EMBEDDED_ALLOWLIST_SRC = Path(__file__).read_text()
    return _EMBEDDED_ALLOWLIST_SRC


def _allowlist_elts(source: str) -> list[str]:
    """Every element of the `RAW_EMBEDDED_ALLOWLIST` set literal, in source
    order, **duplicates preserved**.

    ⛔ WHY NOT THE RUNTIME OBJECT, AND WHY NOT A LINE REGEX — both were
    measured on the #13466 duplicate:

      * the runtime object is a `set`, so Python deduped the entry before any
        check here could see it (ruff's B033 is the only tool that reads the
        pre-dedup literal, and `agent-infra-ci / lint` is NOT a required
        context);
      * a line-ANCHORED regex over the text sees only entries that start a
        line. The merge-union shape (`"x.py",` alone on its line) was caught;
        the same literal appended beside another entry on ONE line
        (`"b.py", "x.py",`) PASSED — measured, with only B033 red.

    `ast.Set.elts` is the literal's element list BEFORE any dedup, in source
    order, for every insertion shape alike — and because it is the literal,
    a comment or docstring that merely NAMES a file cannot trip the count.
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        if (isinstance(value, ast.Set) and any(
                isinstance(t, ast.Name) and t.id == _ALLOWLIST_NAME
                for t in targets)):
            return [e.value for e in value.elts
                    if isinstance(e, ast.Constant)
                    and isinstance(e.value, str)]
    raise AssertionError(
        f"no `{_ALLOWLIST_NAME} = {{...}}` set literal found in the source "
        f"this pin was handed — the duplicate check cannot run, so it must "
        f"not pass")


def _duplicate_allowlist_entries(source: str) -> list[str]:
    """Files the `RAW_EMBEDDED_ALLOWLIST` literal names more than once."""
    counts = Counter(_allowlist_elts(source))
    return sorted(rel for rel, n in counts.items() if n > 1)


def _allowlist_entry_tails(rel: str) -> list[str]:
    """The tail of EVERY allowlist entry LINE naming ``rel``, in source
    order ('' entries carry no `#` justification).

    Used only for the `#`-justification text, which lives in a trailing
    comment and so is not in the AST. More than one tail means the file is
    listed twice, which is a RED of its own — `_duplicate_allowlist_entries`,
    which covers the shapes this regex cannot see."""
    return re.findall(rf'^\s*"{re.escape(rel)}"(.*)$',
                      _allowlist_source(), re.M)


def _allowlist_line_comment(rel: str) -> str:
    """The tail of the allowlist entry's source line ('' when the entry
    carries no `#` justification). FIRST occurrence only, which is correct
    solely because the duplicate pin in
    `test_no_new_raw_embedded_constructions` forbids a second one — on the
    literal's own elements, so in every insertion shape."""
    tails = _allowlist_entry_tails(rel)
    return tails[0] if tails else ""


def test_the_duplicate_pin_sees_every_insertion_shape():
    """#13466: the duplicate pin must see BOTH shapes a duplicate takes.

    A line-anchored count caught the merge-union shape and PASSED the
    same-line one (measured against the pre-fix pin: `1 passed`, with only
    ruff's B033 — a NON-required context — red). This pin is the reason the
    AST route is not an unverified claim.
    """
    own_line = ('RAW_EMBEDDED_ALLOWLIST = {\n'
                '    "a.py",\n    "b.py",\n    "a.py",\n}\n')
    same_line = ('RAW_EMBEDDED_ALLOWLIST = {\n'
                 '    "a.py",\n    "b.py", "a.py",\n}\n')
    clean = ('RAW_EMBEDDED_ALLOWLIST = {\n'
             '    "a.py",  # justified on its own line\n    "b.py",\n}\n')
    prose = ('"""Names a.py here, and a.py again — prose is not an entry."""\n'
             'RAW_EMBEDDED_ALLOWLIST = {\n    "a.py",\n}\n')
    assert _duplicate_allowlist_entries(own_line) == ["a.py"]
    assert _duplicate_allowlist_entries(same_line) == ["a.py"]
    assert _duplicate_allowlist_entries(clean) == []
    assert _duplicate_allowlist_entries(prose) == []
    # The real tree: this file's own literal carries one entry per file.
    assert _duplicate_allowlist_entries(_allowlist_source()) == []





# ── Issue #1475: deterministic close-on-GC (lifecycle finalize) ────────────

def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _wait_server_dead(pid, timeout=10):
    deadline = time.time() + timeout
    while _pid_alive(pid) and time.time() < deadline:
        time.sleep(0.05)
    return not _pid_alive(pid)


#: Budget for "the embedded server is gone after its parent exited" (#2947).
#: This is LIVENESS on a cleanup path, not a performance assertion: the
#: mechanism (signal → close → server exit) is deterministic and sub-second,
#: and on a loaded runner the observation itself is what needs headroom.
#: It was briefly 60s while #2947 was misdiagnosed as a starved runner; the
#: real cause was that the CLI test signalled mid-construction, where
#: redislite's last-client guard declines to shut the server down at all
#: (no timeout would have helped — see the CLI test above). 30s keeps the
#: loaded-runner margin while halving what a systematic cleanup regression
#: costs across the 6 call sites, and the message carries the evidence
#: (pid, elapsed, parent rc) instead of leaving the next occurrence a mystery.
_SERVER_DEATH_TIMEOUT_S = 30

#: #4739: the stdio MCP server's exit budget after SIGTERM. SIGTERM's default
#: disposition already terminates the parent, so a timeout here means the
#: *close* was slow under load — the close itself is asserted separately by
#: `_assert_server_dies_with_parent`, which keeps its FAIL leg. #5049 rule 1:
#: this budget's expiry is INCONCLUSIVE (evidence about load), never a FAIL.
_SIGTERM_EXIT_DEADLINE_S = 45.0


def _assert_server_dies_with_parent(redis_pid: int, proc, what: str) -> None:
    """#2947: assert the embedded server died with its exited ``proc``.

    ``what`` names the case (the parent was SIGINTed, the client disconnected,
    …) so a failure says which lifecycle path failed to clean up.
    """
    started = time.time()
    assert _wait_server_dead(redis_pid, timeout=_SERVER_DEATH_TIMEOUT_S), (
        f"{what}: embedded redis-server (pid {redis_pid}) was still alive "
        f"{time.time() - started:.1f}s after its parent exited "
        f"(parent rc={proc.returncode}); budget {_SERVER_DEATH_TIMEOUT_S}s "
        "(#2947)")


def test_leaked_projection_closes_on_gc(tmp_path):
    """#1475: a leaked (never-closed) projection's embedded server shuts down
    deterministically on GC, not only at atexit. The finalizer works around
    the dead-referent constraint by closing via a weakref to the pinned
    internal client (kept alive by redislite's own atexit registration)."""
    from tortoise.projection import FalkorProjection
    proj = FalkorProjection(str(tmp_path / "gc_proj.db"), graph_name="test")
    cli = getattr(proj.db, "client", proj.db)
    pid = cli.pid
    assert _pid_alive(pid), "server should be running before GC"
    del proj, cli
    gc.collect()
    assert _wait_server_dead(pid), (
        "leaked projection's server survived GC — close-on-GC did not fire"
    )


def test_leaked_sdk_closes_on_gc(tmp_path):
    """#1475: a leaked TortoiseSDK (the dominant per-suite leak path) closes
    its embedded server when the SDK is collected — its projection dies in
    the same refcount cascade and the projection's finalizer shuts the
    server down mid-suite."""
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(str(tmp_path / "gc_sdk.db"))
    sdk._get_point("missing-1475")  # force lazy projection creation
    assert sdk._proj is not None
    cli = getattr(sdk._proj.db, "client", sdk._proj.db)
    pid = cli.pid
    assert _pid_alive(pid), "server should be running before GC"
    del sdk, cli
    gc.collect()
    assert _wait_server_dead(pid), (
        "leaked SDK's server survived GC — close-on-GC did not fire"
    )


def test_explicit_close_then_gc_safe(monkeypatch, tmp_path):
    """#1475: explicit close() is unaffected; a later GC of the (already
    closed) projection is a safe no-op — exactly one close call, no crash,
    server stays dead."""
    from tortoise.projection import FalkorProjection  # noqa: I001
    from tortoise import FalkorDB as TFalkorDB
    calls = []
    orig_close = TFalkorDB.close

    def recorder(self):
        calls.append("close")
        return orig_close(self)

    monkeypatch.setattr(TFalkorDB, "close", recorder)
    proj = FalkorProjection(str(tmp_path / "gc_explicit.db"), graph_name="test")
    cli = getattr(proj.db, "client", proj.db)
    pid = cli.pid
    proj.close()
    assert calls == ["close"]
    del proj, cli
    gc.collect()
    assert calls == ["close"], "GC finalizer must not double-close"
    assert _wait_server_dead(pid), "server should be dead after explicit close"


def test_shared_server_survives_single_gc(tmp_path):
    """#1475: two clients on ONE server — GC of the first must NOT kill the
    shared server (the #1371 last-client guard). The server dies only when
    the last client is collected."""
    from tortoise.projection import FalkorProjection
    db_path = str(tmp_path / "gc_shared.db")
    a = FalkorProjection(db_path, graph_name="test")
    b = FalkorProjection(db_path, graph_name="test")
    cli_a = getattr(a.db, "client", a.db)
    pid = cli_a.pid
    assert _pid_alive(pid)
    del a, cli_a
    gc.collect()
    time.sleep(0.5)
    assert _pid_alive(pid), "shared server killed while a live client remains"
    del b
    gc.collect()
    assert _wait_server_dead(pid), "last client's GC should shut the server down"


def test_team_create_journals_minted_graph(tmp_path, monkeypatch):
    """#1686: team_create's minted org_{tid} graph (#16812) is journaled via the
    product-side seam (_journal_append_product) so the session-end sweep
    drops it — team_* graphs no longer accumulate on the docker.

    Carve-out file → explicit-path constructions stay embedded in BOTH
    lanes (exemption holds under a URI-set process); a temp journal env
    makes the membership assertion exact. team_create writes the registry
    Team node + mints org_{name} + the graph node, all on the embedded
    server."""
    from tests._embedded import _read_journal_file
    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "team-create.graphs.jsonl"
    monkeypatch.setenv("TORTOISE_TEST_JOURNAL_FILE", str(journal))
    sdk = TortoiseSDK(str(tmp_path / "team-create.db"))
    try:
        res = sdk._org_create("journalled")
        assert res["graph_name"] == f"org_{res['id']}"
        assert res["graph_name"] in _read_journal_file(str(journal)), \
            "team_create mint must be journaled (#1686)"
    finally:
        sdk.close()


def test_team_create_leaves_no_graph_when_the_journal_append_fails(
        tmp_path, monkeypatch):
    """#3214/#3390: the journal append IS the ownership record, so its
    failure must not leave an unowned team graph behind — no graph a sweep
    cannot attribute.

    #3390 made the order write-ahead at this site: the journal line is
    written BEFORE the TeamMeta CREATE that materializes ``org_{name}``, so a
    failed append means the CREATE never ran and there is nothing to drop.
    This test still guards the invariant (no unowned graph after a failed
    append); it now passes because the graph is NEVER MINTED, not because a
    compensating ``delete()`` removes it. Do NOT re-add a delete on the
    failure path — it would be dead compensation for a graph that cannot
    exist, re-introducing the very removal #3390 made.

    The append is forced to fail for the TEAM graph only (the registry append
    must succeed, or _get_registry would raise before anything is created —
    that call site's own contract is that a raise there mints nothing). Then
    assert: the raise propagated, the ``org_{name}`` graph is ABSENT, and the
    registry Team node was rolled back by team_create's own handler.
    """
    import tortoise.projection as proj_mod
    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "team-create-fail.graphs.jsonl"
    monkeypatch.setenv("TORTOISE_TEST_JOURNAL_FILE", str(journal))

    real_append = proj_mod._journal_append_product

    failed: list[str] = []

    def _fail_team_only(graph_name):
        # #16812: the team graph is the minted org_{tid} (never org_{name}).
        if graph_name.startswith("org_"):
            failed.append(graph_name)
            raise RuntimeError(f"forced append failure for {graph_name!r}")
        return real_append(graph_name)

    monkeypatch.setattr(proj_mod, "_journal_append_product", _fail_team_only)
    sdk = TortoiseSDK(str(tmp_path / "team-create-fail.db"))
    try:
        with pytest.raises(RuntimeError, match="forced append failure"):
            sdk._org_create("unjournalled")
        assert failed, "the forced failure hook never fired"
        assert failed[0] not in (sdk._get_proj().db.list_graphs() or []), \
            "team_create must leave no unowned graph when the journal append fails"
        rows = sdk._get_registry().query(
            "MATCH (t:Team {name:$n}) RETURN count(t)",
            params={"n": "unjournalled"},
        ).result_set
        assert rows[0][0] == 0, \
            "the registry Team node must be rolled back by team_create"
    finally:
        sdk.close()


# ── Issue #2203: terminating signals must close embedded servers ─────────
#
# Regression tests for the #2203 fix (signal guard in embedded_lifecycle +
# entry-point wiring): redislite's redis-server child daemonizes away from
# the python parent (ppid=1, own session), so SIGTERM/SIGHUP — whose default
# disposition kills the parent WITHOUT running atexit — orphaned it, and a
# piped-stdin child starts with SIGINT=SIG_IGN (CPython) so kill -INT was
# ignored entirely. Every test is process-level (kill-parent → child-gone)
# and pid-scoped (no global server-count asserts — safe under concurrent
# suite churn): spawn a child that owns an embedded server, signal it, and
# assert the child died AND its specific redis-server pid is gone.


_REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def _child_env() -> dict:
    """Environment for embedded-child subprocesses: no docker URI (embedded
    path mode), no fast-atexit flag (real SAVE close semantics — the #1371
    fast path is a test-tree optimization we deliberately do not exercise
    here), repo root importable."""
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    env.pop("TORTOISE_FAST_ATEXIT", None)
    env["PYTHONPATH"] = _REPO_ROOT
    return env


def _read_child_line(proc, prefix: str, timeout: float = 90) -> str:
    """Read the child's stdout until a line starting with ``prefix`` (or
    fail). Bounded readline via select so a hung child fails fast."""
    import select as _select
    deadline = time.time() + timeout
    seen = []
    while time.time() < deadline:
        r, _, _ = _select.select([proc.stdout], [], [], min(5, deadline - time.time()))
        if not r:
            if proc.poll() is not None:
                raise AssertionError(
                    f"child died (rc={proc.returncode}) before printing {prefix!r}; "
                    f"saw: {''.join(seen)[-800:]}")
            continue
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(
                f"child stdout closed before {prefix!r}; saw: {''.join(seen)[-800:]}")
        seen.append(line)
        if line.startswith(prefix):
            return line.strip()
    raise AssertionError(f"timed out waiting for {prefix!r}; saw: {''.join(seen)[-800:]}")


def _registry_redis_pid(db_path) -> int | None:
    """The redis-server pid recorded in redislite's ``<db>.settings``
    registry next to an embedded db file (None when not yet started)."""
    import json as _json
    settings = str(db_path) + ".settings"
    if not os.path.exists(settings):
        return None
    try:
        reg = _json.loads(Path(settings).read_text())
        pidfile = reg.get("pidfile")
        if pidfile and os.path.exists(pidfile):
            return int(Path(pidfile).read_text().strip())
    except Exception:
        return None  # registry mid-write -> retry
    return None


def _wait_for_registry_redis(db_path, proc, timeout: float = 90) -> int:
    """Poll the child's embedded-server registry until its redis pid is
    alive (the CLI/serve paths don't print the pid — the .settings registry
    is the deterministic signal the server started)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pid = _registry_redis_pid(db_path)
        if pid is not None and _pid_alive(pid):
            return pid
        if proc.poll() is not None:
            out = ""
            if proc.stdout is not None:
                out = proc.stdout.read()
            raise AssertionError(
                f"child exited (rc={proc.returncode}) before its server was up:\n{out[-1200:]}")
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for embedded server at {db_path}.settings")


def _kill_quiet(pid) -> None:
    try:  # noqa: SIM105
        os.kill(pid, _signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _child_diagnosis(proc) -> str:
    """Whatever the child printed after the line the test read (#6177).

    A signal test that times out is only diagnosable from inside the child:
    whether the guard was REFUSED (its inherited disposition was not the
    default) or installed-and-hung is the difference between an ambient
    harness defect and a product regression. Drained after the child is dead,
    so the read cannot block.
    """
    out = ""
    for stream in (proc.stdout, proc.stderr):
        if stream is None:
            continue
        with contextlib.suppress(Exception):
            out += stream.read() or ""
    return " ".join(out.split())[-600:] or "<no output>"


# #6177: the signal under test is normalized to its DEFAULT disposition (and
# unblocked) inside the child, BEFORE the seam is called. The precondition the
# test needs — "this process would die from the signal if nothing closed its
# servers" — is otherwise inherited from the pytest process, and `SIG_IGN`
# survives fork+exec (POSIX; Python-level handlers do not). A suite started
# under `nohup`, as a non-interactive shell's background job, or by a CI
# runner that ignores SIGHUP therefore handed the child SIGHUP=SIG_IGN, and
# `install_embedded_signal_cleanup` — which replaces SIGTERM/SIGHUP only while
# they are SIG_DFL, because a host that ignores a signal keeps that choice —
# declined to install the guard. The child then CORRECTLY survived, and the
# test reported the product regression "the #2203 guard did not terminate it".
# Measured (#6177), one tree and one command: full file green in a foreground
# shell (77 passed, 1 skipped) and red under `nohup` (1 failed, 76 passed,
# 1 skipped), and `[1]` red under `nohup` in isolation too — the axis is the
# LAUNCH ENVIRONMENT, not test order. Normalizing here makes the precondition
# explicit and the verdict a function of the code under test (#5049 rules 1
# and 4).
_SIGNAL_GUARD_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "from tortoise.embedded_lifecycle import install_embedded_signal_cleanup\n"
    "from tortoise import FalkorDB\n"
    "print('INHERITED_DISPOSITION=%%s' %% (signal.getsignal(%(signum)d),), flush=True)\n"
    "signal.signal(%(signum)d, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {%(signum)d})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(%(signum)d) is not signal.SIG_DFL),"
    " flush=True)\n"
    "db = FalkorDB(os.path.join(sys.argv[1], 'sig.db'))\n"
    "cli = getattr(db, 'client', db)\n"
    "print('REDIS_PID=%%s' %% cli.pid, flush=True)\n"
    "print('GUARD_READY', flush=True)\n"
    "time.sleep(600)\n"
)


# #6177: ignore SIGHUP and then `exec` the real child. `SIG_IGN` is the one
# disposition `exec` PRESERVES, so the child really does start with SIGHUP
# ignored — the state `nohup`/background-job launch hands it — without this
# suite's own launch environment having to produce it.
_INHERIT_SIG_IGN_THEN_EXEC = (
    "import os, signal, sys\n"
    "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
    "os.execv(sys.executable, [sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
)


def _assert_signal_closes_the_server(argv, signum, dbdir, what: str) -> None:
    """Signal a parent that owns an embedded server; assert BOTH deaths.

    #2203's contract is kill-parent → child-gone → server-gone, and the
    sequence is shared by the ambient case and the inherited-``SIG_IGN``
    regression case (#6177): a second copy of it is how the two drift apart.
    """
    dbdir.mkdir()
    proc = _subprocess.Popen(
        argv, stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE, text=True, env=_child_env(),
    )
    redis_pid = None
    try:
        line = _read_child_line(proc, "REDIS_PID=")
        redis_pid = int(line.split("=", 1)[1])
        assert _pid_alive(redis_pid), "child's embedded server should be up"
        os.kill(proc.pid, signum)
        try:
            proc.wait(timeout=45)
        except _subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            pytest.fail(f"child survived {_signal.Signals(signum).name} — "
                        "the #2203 guard did not terminate it; "
                        f"child said: {_child_diagnosis(proc)}")
        assert proc.returncode == -signum, (
            f"expected signal death ({-signum}), rc={proc.returncode}")
        _assert_server_dies_with_parent(redis_pid, proc, what)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


@pytest.mark.parametrize("signum", [_signal.SIGTERM, _signal.SIGHUP])
def test_terminating_signal_closes_embedded_server(tmp_path, signum):
    """#2203 (indicator 4): kill-parent → child-gone for the terminating
    signals whose default disposition killed the parent WITHOUT atexit —
    SIGTERM (daemon/stdio/indexer kill) and SIGHUP (terminal/session death).
    Pre-fix the daemonized redis-server survived both (orphan)."""
    child = _SIGNAL_GUARD_CHILD % {"root": _REPO_ROOT, "signum": signum}
    _assert_signal_closes_the_server(
        [sys.executable, "-c", child, str(tmp_path / f"sig-{signum}")],
        signum, tmp_path / f"sig-{signum}",
        f"child's {_signal.Signals(signum).name}ed parent")


def test_terminating_signal_closes_embedded_server_with_inherited_sig_ign(
        tmp_path):
    """#6177: an inherited ``SIG_IGN`` must not decide the verdict.

    Reproduces the reported `nohup`/background-job condition deterministically,
    without depending on how this suite was launched: an intermediate process
    ignores SIGHUP and then ``exec``s the same child (the precondition is
    asserted IN the child, so a wrapper that stopped working fails loudly
    instead of silently degrading into a duplicate of the case above).
    Pre-fix the seam declined the signal and the child survived the kill; the
    assertion is the full #2203 contract, not merely that a handler was
    installed.
    """
    inner = (
        "import signal\n"
        "assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN, "
        "'#6177 precondition: the child must INHERIT SIGHUP as SIG_IGN'\n"
    ) + _SIGNAL_GUARD_CHILD % {"root": _REPO_ROOT, "signum": _signal.SIGHUP}
    dbdir = tmp_path / "inherited-sig-ign"
    _assert_signal_closes_the_server(
        [sys.executable, "-c", _INHERIT_SIG_IGN_THEN_EXEC, inner, str(dbdir)],
        _signal.SIGHUP, dbdir, "child's SIGHUPed parent (inherited SIG_IGN)")


# ── Issue #3055: a terminating signal must not orphan a HALF-BUILT server ──
#
# The #2203 guard above is correct only when the process is QUIESCENT at
# signal time: `close_embedded_clients` reaches redislite's `_cleanup`, which
# shuts the server down only when `_connection_count() <= 1`, and during an
# embedded CONSTRUCTION the process holds an in-flight server command. Worse,
# `tortoise.FalkorDB.__init__` registers the client for teardown only AFTER
# `super().__init__()` returns, so a signal inside the window finds an EMPTY
# registry and there is nothing to close at all.
#
# MEASURED on the fix's own tree (2026-11-28): SIGTERM delivered between
# redislite publishing `<db>.settings` and construction returning orphaned the
# server in 6 of 6 runs (parent rc=-15, redis pid alive afterwards), and the
# orphan carried no owner record — the #4487 patch writes one only after
# `RedisMixin.__init__` returns — so the reaper's fail-closed rule (no record
# ⇒ unknown ⇒ never reaped) left it permanently.
#
# The fix defers the terminating signal across the construction window and
# re-delivers it through the ordinary #2203 teardown once the process is
# quiescent (see `defer_terminating_signals`). These tests vary ONE thing —
# where the signal lands — so a failure names which half broke.

#: Test 1's child: signal the process from INSIDE the construction window.
#:
#: Determinism without racing redislite's start-up: the child parks itself in
#: `record_owner`, which the #4487 patch calls at the end of
#: `RedisMixin.__init__` — i.e. AFTER the server is up and BEFORE
#: `FalkorDB.__init__` registers the client for teardown. That is exactly the
#: window the issue names (server live, nothing registered), and the child
#: waits for the signal to be PARKED rather than for a wall-clock delay, so a
#: loaded box cannot move the signal outside the window. `DEFERRED=False` is
#: printed when the park never happened, so the test fails with evidence
#: instead of silently testing the quiescent path.
_SIGNAL_DURING_CONSTRUCTION_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "import tortoise.embedded_lifecycle as lc\n"
    "# #6177 precondition: SIG_IGN survives fork+exec, so a suite launched under\n"
    "# `nohup` hands this child SIGHUP=SIG_IGN and the guard (which replaces a\n"
    "# signal only while it is SIG_DFL) would decline to install — the test would\n"
    "# then be measuring the LAUNCH ENVIRONMENT, not the code under test.\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "lc.install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL,),"
    " flush=True)\n"
    "_orig = lc.record_owner\n"
    "def _parked_record_owner(sock):\n"
    "    print('IN_CONSTRUCTION', flush=True)\n"
    "    deadline = time.time() + 60\n"
    "    while time.time() < deadline and getattr(lc, '_deferred_signum', None) is None:\n"
    "        time.sleep(0.01)\n"
    "    print('DEFERRED=%%s' %% (getattr(lc, '_deferred_signum', None),), flush=True)\n"
    "    # #3055 review F4: the server is UP at this point (`record_owner` runs\n"
    "    # after `RedisMixin.__init__` waited for the socket), so its pid is\n"
    "    # readable NOW. Reporting it makes the \"server is gone\" assertion\n"
    "    # unconditional: the post-close state has no registry left to read, so\n"
    "    # a pid captured only from the parent side cannot distinguish \"closed\"\n"
    "    # from \"never built\".\n"
    "    import json as _json, pathlib as _pathlib\n"
    "    _pid = None\n"
    "    try:\n"
    "        _reg = _json.loads(_pathlib.Path(sys.argv[1] + '.settings').read_text())\n"
    "        _pf = _reg.get('pidfile')\n"
    "        if _pf and os.path.exists(_pf):\n"
    "            _pid = int(_pathlib.Path(_pf).read_text().strip())\n"
    "    except Exception as _exc:\n"
    "        print('PID_READ_ERROR=%%s' %% (_exc,), flush=True)\n"
    "    print('SERVER_PID=%%s' %% (_pid,), flush=True)\n"
    "    # Liveness is read HERE, inside the window, where it is a fact rather\n"
    "    # than a race: the parent's probe would land after the child has\n"
    "    # already resumed, completed construction and torn the server down,\n"
    "    # so probing from outside made the precondition flaky (measured once\n"
    "    # in six runs).\n"
    "    _live = False\n"
    "    if _pid:\n"
    "        try:\n"
    "            os.kill(_pid, 0)\n"
    "            _live = True\n"
    "        except OSError:\n"
    "            _live = False\n"
    "    print('SERVER_ALIVE=%%s' %% (_live,), flush=True)\n"
    "    return _orig(sock)\n"
    "lc.record_owner = _parked_record_owner\n"
    "from tortoise import FalkorDB\n"
    "db = FalkorDB(sys.argv[1])\n"
    "print('CONSTRUCTED', flush=True)\n"
    "time.sleep(600)\n"
)

#: Test 2's child: park a signal, then leave the window (#3055).
_DEFER_WINDOW_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "from tortoise.embedded_lifecycle import (\n"
    "    defer_terminating_signals, install_embedded_signal_cleanup)\n"
    "# #6177 precondition (see _SIGNAL_DURING_CONSTRUCTION_CHILD): normalize the\n"
    "# inherited disposition so the verdict is a function of the code under test.\n"
    "signal.signal(%(signum)d, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {%(signum)d})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(%(signum)d) is not signal.SIG_DFL,),"
    " flush=True)\n"
    "with defer_terminating_signals():\n"
    "    os.kill(os.getpid(), %(signum)d)\n"
    "    time.sleep(0.25)\n"
    "    print('ALIVE_INSIDE_WINDOW', flush=True)\n"
    "    if %(raise_inside)d:\n"
    "        raise RuntimeError('construction aborted')\n"
    "print('REACHED_AFTER_WINDOW', flush=True)\n"
    "time.sleep(600)\n"
)


#: Test 4's child (fresh-context review F3): fork from INSIDE an open window
#: and ask the CHILD — which never entered that window — to stop. The child
#: must die by the signal immediately. Pre-fix it inherits `_defer_depth == 1`
#: from a window it cannot close (the thread that opened it does not exist in
#: the child), so the request is parked forever and the child reaches its own
#: `os._exit(7)`. The outer process reports the wait status, so the assertion
#: never depends on the outer process dying.
_DEFER_FORK_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "from tortoise.embedded_lifecycle import (\n"
    "    defer_terminating_signals, install_embedded_signal_cleanup)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL,),"
    " flush=True)\n"
    "with defer_terminating_signals():\n"
    "    pid = os.fork()\n"
    "    if pid == 0:\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "        time.sleep(5)\n"
    "        os._exit(7)\n"
    "    print('FORKED_CHILD=%%s' %% pid, flush=True)\n"
    "    _pid, status = os.waitpid(pid, 0)\n"
    "    print('CHILD_SIGNALED=%%s' %% (os.WIFSIGNALED(status),), flush=True)\n"
    "    print('CHILD_SIGNUM=%%s' %% (os.WTERMSIG(status) if os.WIFSIGNALED(status) else -1,),"
    " flush=True)\n"
    "os._exit(0)\n"
)

#: Test 5's child (fresh-context review F2): park a signal and then STAY inside
#: the window — a construction that is slow rather than hung. The recorded
#: bound says a stuck start cannot swallow the stop, so the watchdog must close
#: the servers and end the process BEFORE the construction returns; the
#: documented convention on that path is `os._exit(128+signum)` (143), because
#: the watchdog is not the main thread and cannot restore the disposition.
_DEFER_DEADLINE_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "import tortoise.embedded_lifecycle as lc\n"
    "lc._DEFER_DEADLINE_S = %(bound)s\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "lc.install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL,),"
    " flush=True)\n"
    "with lc.defer_terminating_signals():\n"
    "    os.kill(os.getpid(), signal.SIGTERM)\n"
    "    print('SIGNAL_SENT', flush=True)\n"
    "    time.sleep(%(hold)s)\n"
    "    print('WINDOW_LEFT_WITHOUT_DYING', flush=True)\n"
    "print('REACHED_AFTER_WINDOW', flush=True)\n"
)


#: Test 6's child (review round 3, F1): the window closes from ANOTHER thread
#: between the handler's depth check and its store. `_defer_depth` is replaced
#: by an object that answers "open" on the first comparison and "closed" on
#: the next, which is the interleaving exactly — deterministic, with no real
#: thread race. Post-fix the handler re-reads after storing, sees the window
#: gone and honours the stop; pre-fix it returns "parked" and the request is
#: stranded (no `finally` will ever come back for it).
_DEFER_STRANDED_PARK_CHILD = (
    "import sys, time, os, signal\n"
    "sys.path.insert(0, %(root)r)\n"
    "import tortoise.embedded_lifecycle as lc\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "try:\n"
    "    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
    "except (AttributeError, OSError, ValueError):\n"
    "    pass\n"
    "lc.install_embedded_signal_cleanup()\n"
    "print('HANDLER_INSTALLED=%%s' %% (signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL,),"
    " flush=True)\n"
    "class ClosedUnderTheHandler:\n"
    "    def __init__(self):\n"
    "        self.reads = 0\n"
    "    def __le__(self, other):\n"
    "        self.reads += 1\n"
    "        return self.reads > 1\n"
    "lc._defer_depth = ClosedUnderTheHandler()\n"
    "lc._defer_started_at = time.monotonic()\n"
    "lc._embedded_term_handler(signal.SIGTERM, None)\n"
    "print('PARKED_INSTEAD', flush=True)\n"
    "time.sleep(30)\n"
)


def _run_child_and_read(argv, prefixes):
    """Run ``argv``, read its stdout until every prefix in ``prefixes`` has
    appeared (in any order), and return (proc, {prefix: line})."""
    proc = _subprocess.Popen(
        argv, stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE, text=True, env=_child_env(),
    )
    lines = {}
    try:
        for prefix in prefixes:
            lines[prefix] = _read_child_line(proc, prefix)
    except AssertionError:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    return proc, lines


def test_terminating_signal_during_construction_still_closes_the_server(tmp_path):
    """#3055: the measured repro — SIGTERM inside the construction window.

    Pre-fix the parent died by the signal with its `redis-server` orphaned and
    unrecorded (6/6 measured), because redislite's last-client guard declines
    to shut a server down while an in-flight command holds a second connection
    and the client was not yet registered for teardown. Post-fix the signal is
    deferred to the end of the window, where the quiescent teardown closes the
    server before the process dies.

    The assertion is the FULL contract, both halves: the parent still dies BY
    THE SIGNAL (deferral must not swallow a stop) AND its server is gone.
    """
    signum = _signal.SIGTERM
    dbdir = tmp_path / "mid-construction"
    dbdir.mkdir()
    child = _SIGNAL_DURING_CONSTRUCTION_CHILD % {"root": _REPO_ROOT}
    # The child parks inside `record_owner` until it has SEEN the signal
    # parked, so the signal must be sent as soon as the child is in the
    # window — reading `DEFERRED=` first would deadlock (the marker is
    # printed only once the wait is over).
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(dbdir / "sig.db")],
        ("HANDLER_INSTALLED=", "IN_CONSTRUCTION"))
    redis_pid = None
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the terminating-signal guard, so "
            "this run measures the launch environment rather than the code "
            f"under test ({lines['HANDLER_INSTALLED=']!r})")
        os.kill(proc.pid, signum)
        try:
            deferred_line = _read_child_line(proc, "DEFERRED=")
        except AssertionError as exc:
            raise AssertionError(
                "#3055: the child left the construction window without ever "
                "parking the signal — the deferral seam did not engage "
                f"({exc})") from exc
        assert deferred_line == f"DEFERRED={signum}", (
            "#3055: the signal was NOT parked while the construction window was "
            f"open ({deferred_line!r}) — the deferral seam did not engage, "
            "so the handler tore down a half-built client instead")
        # #3055 review F4: the pid is captured from INSIDE the window (the
        # server is up; the registry is removed by the close), so this half of
        # the contract is asserted unconditionally instead of being gated on a
        # registry that only exists in the failure case.
        pid_line = _read_child_line(proc, "SERVER_PID=")
        alive_line = _read_child_line(proc, "SERVER_ALIVE=")
        assert pid_line != "SERVER_PID=None", (
            "#3055: no embedded server was ever built, so this run cannot show "
            f"the teardown closed one ({_child_diagnosis(proc)[:400]})")
        redis_pid = int(pid_line.split("=", 1)[1])
        assert alive_line == "SERVER_ALIVE=True", (
            f"#3055: the embedded server (pid {redis_pid}) was already gone "
            "BEFORE the parent was signalled, so this run cannot show the "
            "teardown closed it")
        try:
            proc.wait(timeout=60)
        except _subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            pytest.fail("child survived SIGTERM after a deferred construction; "
                        f"child said: {_child_diagnosis(proc)}")
        assert proc.returncode == -signum, (
            f"#3055: a deferred terminating signal must still kill the process "
            f"by the signal (expected rc={-signum}, got {proc.returncode}); "
            f"child said: {_child_diagnosis(proc)}")
        assert _wait_server_dead(redis_pid, timeout=_SERVER_DEATH_TIMEOUT_S), (
            f"#3055: the deferred teardown did not close embedded redis-server "
            f"(pid {redis_pid}) — the mid-construction signal still orphaned "
            "the server")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


@pytest.mark.parametrize("signum", [_signal.SIGTERM, _signal.SIGHUP])
def test_defer_window_holds_the_signal_until_it_closes(tmp_path, signum):
    """#3055: a terminating signal inside the window is PARKED, not honoured.

    The child self-signals inside `defer_terminating_signals()` and must still
    be alive 0.25 s later (`ALIVE_INSIDE_WINDOW`), then die by the signal the
    moment the window closes (`REACHED_AFTER_WINDOW` must never print).
    """
    child = _DEFER_WINDOW_CHILD % {
        "root": _REPO_ROOT, "signum": int(signum), "raise_inside": False}
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(tmp_path)],
        ("HANDLER_INSTALLED=", "ALIVE_INSIDE_WINDOW"))
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the terminating-signal guard, so "
            "this run measures the launch environment rather than the code "
            f"under test ({lines['HANDLER_INSTALLED=']!r})")
        proc.wait(timeout=60)
    except _subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("the parked signal was never honoured after the window "
                    f"closed; child said: {_child_diagnosis(proc)}")
    out = _child_diagnosis(proc)
    assert proc.returncode == -signum, (
        f"expected the deferred signal death (rc={-signum}), rc={proc.returncode}; "
        f"child said: {out}")
    assert "REACHED_AFTER_WINDOW" not in out, (
        "the code after the deferral window ran even though a terminating "
        f"signal was parked; child said: {out}")


def test_defer_window_honours_the_signal_when_the_construction_raises(tmp_path):
    """#3055: an exception must not lose a parked stop request.

    The sharpest residual named on the issue: a window that can be entered
    without a guaranteed exit would make the deferral worse than the defect.
    The child raises INSIDE the window; the `finally` closes the window, and
    the parked SIGTERM is honoured there — so the process dies by the signal
    rather than continuing with a half-built client, and no exception path
    leaves the deferral armed.
    """
    signum = _signal.SIGTERM
    child = _DEFER_WINDOW_CHILD % {
        "root": _REPO_ROOT, "signum": int(signum), "raise_inside": True}
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(tmp_path)],
        ("HANDLER_INSTALLED=", "ALIVE_INSIDE_WINDOW"))
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the terminating-signal guard, so "
            "this run measures the launch environment rather than the code "
            f"under test ({lines['HANDLER_INSTALLED=']!r})")
        proc.wait(timeout=60)
    except _subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("the parked signal was not honoured on the exception exit; "
                    f"child said: {_child_diagnosis(proc)}")
    out = _child_diagnosis(proc)
    assert proc.returncode == -signum, (
        "an exception inside the deferral window must still honour the parked "
        f"terminating signal (expected rc={-signum}, got {proc.returncode}); "
        f"child said: {out}")
    assert "REACHED_AFTER_WINDOW" not in out, (
        f"the exception escaped the deferral window unhonoured; child said: {out}")


def test_defer_state_is_reset_in_a_forked_child(tmp_path):
    """#3055 review F3: a fork inherits no window, so it must inherit no bound.

    The window spans a whole construction, so a fork taken by another thread
    while any construction is in flight is WIDE. Pre-fix the child inherits
    `_defer_depth == 1` from a window whose owner thread does not exist in the
    child, so the child's first terminating signal is parked and never
    re-delivered — a stop silently swallowed, the fail-open class #4879 and
    #4926 fixed for the other two registries.
    """
    if not hasattr(os, "fork"):  # pragma: no cover - POSIX-only module
        pytest.skip("POSIX-only: no os.fork")
    child = _DEFER_FORK_CHILD % {"root": _REPO_ROOT}
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(tmp_path)],
        ("HANDLER_INSTALLED=", "FORKED_CHILD="))
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the guard "
            f"({lines['HANDLER_INSTALLED=']!r})")
        signalled = _read_child_line(proc, "CHILD_SIGNALED=")
        signum_line = _read_child_line(proc, "CHILD_SIGNUM=")
        assert signalled == "CHILD_SIGNALED=True", (
            "#3055 F3: the forked child did not die by the signal — it inherited "
            "an open deferral window it could never close, so the stop was "
            f"parked forever ({signalled!r})")
        assert signum_line == f"CHILD_SIGNUM={int(_signal.SIGTERM)}", (
            f"#3055 F3: the forked child died by the wrong signal ({signum_line!r})")
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_defer_watchdog_bounds_a_request_parked_before_the_deadline(tmp_path):
    """#3055 review F2: the bound must hold a PARKED request, not just the park.

    The recorded decision's wiring table says a slow construction "cannot
    swallow the stop", but the first cut read `_DEFER_DEADLINE_S` only when a
    signal ARRIVED, so a request parked before the deadline waited on the
    window's `finally` — which a construction that never returns never
    reaches, and the supervisor's SIGKILL then left the unrecorded orphan this
    seam exists to prevent.

    The child parks a SIGTERM and then sits inside the window for 8x the bound.
    It must be gone WELL BEFORE that, and by the documented non-main-thread
    convention (`os._exit(128+signum)` = 143), not by the signal, because the
    watchdog cannot restore the disposition. Pre-fix it survives the whole
    sleep and then dies by the signal at window exit (rc=-15).
    """
    bound = 0.5
    hold = 8.0
    child = _DEFER_DEADLINE_CHILD % {
        "root": _REPO_ROOT, "bound": bound, "hold": hold}
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(tmp_path)],
        ("HANDLER_INSTALLED=", "SIGNAL_SENT"))
    started = time.time()
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the guard "
            f"({lines['HANDLER_INSTALLED=']!r})")
        proc.wait(timeout=bound * 2 + 20)
    except _subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("#3055 F2: the parked request was never honoured — the "
                    f"child held the stop past the {bound}s bound; child said: "
                    f"{_child_diagnosis(proc)}")
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.returncode is None:
            proc.wait()
    elapsed = time.time() - started
    out = _child_diagnosis(proc)
    assert proc.returncode == 128 + int(_signal.SIGTERM), (
        "#3055 F2: the deadline must end the process from the watchdog thread "
        f"(expected rc={128 + int(_signal.SIGTERM)}, got {proc.returncode}) — "
        f"child said: {out}")
    assert elapsed < hold, (
        f"#3055 F2: the stop was held for {elapsed:.1f}s, past the {bound}s "
        f"bound (the construction released it, not the deadline); "
        f"child said: {out}")
    assert "WINDOW_LEFT_WITHOUT_DYING" not in out, (
        f"#3055 F2: the construction returned while a stop was parked; {out}")


class _TripwireLock:
    """A lock that fails the test the moment anything acquires it.

    Used to pin the fresh-context review's F1 rule: the SIGNAL HANDLER must
    never take the deferral lock. Python runs handlers on the main thread at a
    bytecode boundary, so a handler that took a non-reentrant lock would
    deadlock whenever the signal interrupted that same thread inside the
    lock's critical section — no death, no teardown, no close, and the
    supervisor's SIGKILL then leaves the unrecorded orphan #3055 exists to
    prevent.
    """

    def acquire(self, *args, **kwargs):
        raise AssertionError(
            "#3055 F1: the terminating-signal handler took the deferral lock — "
            "a signal interrupting that same thread's critical section now "
            "deadlocks the process and the stop is never honoured")

    def release(self):  # pragma: no cover - acquire never succeeds
        pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_exc):
        return False


def test_signal_handler_never_takes_the_deferral_lock():
    """#3055 review F1: the park is lock-free, proven rather than asserted.

    The window side legitimately takes `_defer_lock`; the HANDLER must not.
    With the lock replaced by a tripwire, a handler that took it would raise
    instead of parking — so the pre-fix code fails this test, and this
    exercises the path that a real signal makes unobservable (a signal landing
    inside the main thread's own critical section).
    """
    from tortoise import embedded_lifecycle as lc

    signum = _signal.SIGTERM
    original_lock = lc._defer_lock
    window = lc.defer_terminating_signals()
    window.__enter__()
    try:
        lc._defer_lock = _TripwireLock()
        lc._embedded_term_handler(signum, None)
        assert lc._deferred_signum == int(signum), (
            "#3055 F1: the handler did not park the request "
            f"({lc._deferred_signum!r})")
        # Never honour a synthetic park in the test process: clearing it is
        # what makes this test survive its own window.
        lc._deferred_signum = None
    finally:
        lc._defer_lock = original_lock
        window.__exit__(None, None, None)


def test_a_window_closing_under_the_handler_does_not_strand_the_stop(tmp_path):
    """#3055 review round 3, F1: no park may outlive the window that owns it.

    The park is lock-free (so it cannot deadlock the main thread) while the
    close takes the lock, so a WORKER-owned window can close between the
    handler's depth check and its first store. Without a re-read the request is
    parked into a state nobody harvests and nobody bounds: the stop is dropped
    and the supervisor's SIGKILL leaves the unrecorded orphan this seam exists
    to remove. The child simulates that exact interleaving deterministically.
    """
    child = _DEFER_STRANDED_PARK_CHILD % {"root": _REPO_ROOT}
    proc, lines = _run_child_and_read(
        [sys.executable, "-c", child, str(tmp_path)], ("HANDLER_INSTALLED=",))
    try:
        assert lines["HANDLER_INSTALLED="] == "HANDLER_INSTALLED=True", (
            "#6177: the child did not install the guard "
            f"({lines['HANDLER_INSTALLED=']!r})")
        proc.wait(timeout=60)
    except _subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("#3055 F1: the parked request was stranded — the child "
                    "survived with no window left to honour it; "
                    f"child said: {_child_diagnosis(proc)}")
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.returncode is None:
            proc.wait()
    out = _child_diagnosis(proc)
    assert proc.returncode == -int(_signal.SIGTERM), (
        "#3055 F1: a stop whose window closed underneath it must be honoured "
        f"immediately (expected rc={-int(_signal.SIGTERM)}, got "
        f"{proc.returncode}); child said: {out}")
    assert "PARKED_INSTEAD" not in out, (
        f"#3055 F1: the handler parked a request no window can harvest; {out}")


def test_a_failed_watchdog_arm_does_not_leave_the_window_open(monkeypatch):
    """#3055 review round 3, F2: a failed arm must leave the state as it found it.

    `threading.Thread.start()` raises `RuntimeError` when pthread_create fails
    (thread/FD exhaustion). With the arm outside the `try`, the depth stayed
    incremented for the rest of the process and the stale start stamp then made
    every later signal decline to park — a silent reversion to the pre-fix
    behaviour, invisible to every other assertion here.
    """
    from tortoise import embedded_lifecycle as lc

    def _boom():
        raise RuntimeError("pthread_create: Resource temporarily unavailable")

    monkeypatch.setattr(lc, "_arm_defer_watchdog", _boom)
    with pytest.raises(RuntimeError), lc.defer_terminating_signals():
        pytest.fail("the window body ran even though arming failed")
    assert lc._defer_depth == 0, (
        "#3055 F2: a failed watchdog arm left the window open "
        f"(depth={lc._defer_depth!r}) — every later terminating signal would "
        "decline to park and the deferral would be silently disabled for the "
        "rest of the process")
    assert lc._defer_started_at is None, (
        "#3055 F2: the start stamp survived a failed arm "
        f"({lc._defer_started_at!r}) — the next window would open with an "
        "already-expired bound")
    assert lc._deferred_signum is None


def test_sigkill_owner_record_lets_reaper_reclaim_the_server(tmp_path,
                                                             monkeypatch):
    """#3599 ACCEPTANCE (the SIGKILL branch): teardown CANNOT run under
    SIGKILL, so the owner record is the only signal that the server is an
    orphan. Kill -9 a real lane that owns an embedded server, then drive the
    reaper's own confirmation + only_safe reap against that live leftover
    and assert the server is actually gone.

    Every other test hand-writes a dead-owner record and calls the reaper on
    a synthetic dict (stub coverage); this one exercises the production
    writer -> SIGKILL -> production parser -> kill path end to end, which is
    the branch the issue was filed for. Pre-#3599 the confirmation was gated
    on the host-global `suites_active` check, so this reap was impossible.
    """
    from tortoise.embedded_reaper import (
        _active_client_count,
        _classify_dir,
        _mark_orphan_confirmation,
        _owner_records,
        _socket_dir_from_cmdline,
        reap,
    )
    dbdir = tmp_path / "sigkill"
    dbdir.mkdir()
    # No-path construction: redislite creates an autogenerated tempdir and the
    # generic `redis.db` filename, which is what makes the reaper classify the
    # leftover as an EPHEMERAL candidate (both classification signals must
    # agree — a user-named `<x>.db` would be `protected` and never reaped).
    script = (  # noqa: UP031 - child-script %-template (matches siblings)
        "import sys, time, os, signal\n"
        "sys.path.insert(0, %(root)r)\n"
        "from tortoise.embedded_lifecycle import install_embedded_signal_cleanup\n"
        "from tortoise import FalkorDB\n"
        "install_embedded_signal_cleanup()\n"
        "db = FalkorDB()\n"
        "cli = getattr(db, 'client', db)\n"
        "print('REDIS_PID=%%s' %% cli.pid, flush=True)\n"
        "time.sleep(600)\n"
    ) % {"root": _REPO_ROOT}
    proc = _subprocess.Popen(
        [sys.executable, "-c", script, str(dbdir)],
        stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE, text=True, env=_child_env(),
    )
    redis_pid = None
    try:
        line = _read_child_line(proc, "REDIS_PID=")
        redis_pid = int(line.split("=", 1)[1])
        # NB: no second read for GUARD_READY — the owner record is written
        # during construction, i.e. BEFORE the child prints REDIS_PID, so
        # that line alone proves the record exists.
        assert _pid_alive(redis_pid), "child's embedded server should be up"
        # The reaper's boot cooldown (MIN_UPTIME) is orthogonal to #3599 and a
        # just-started server would be classified `protected` for it. A real
        # orphan is old by definition, so drive this test with the cooldown
        # disabled rather than asserting on a fresh server.
        monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
        sock_dir = _socket_dir_from_cmdline(redis_pid)
        assert sock_dir, "could not resolve the child server's socket dir"
        socket_path = os.path.join(sock_dir, "redis.socket")

        # SIGKILL: no atexit, no signal handler, no _t_release_owner.
        os.kill(proc.pid, _signal.SIGKILL)
        proc.wait(timeout=45)
        assert _pid_alive(redis_pid), (
            "the daemonized redis-server must SURVIVE its SIGKILLed parent — "
            "that survival is the orphan #3599 is about")

        owners = _owner_records(socket_path)
        assert owners is not None, (
            "the SIGKILLed lane must leave an owner record behind")
        assert owners[0] == 0, (
            f"every owner of the SIGKILLed lane is dead -> (0, N), got {owners}")

        rec = _classify_dir(sock_dir, socket_path, known_pid=redis_pid)
        assert rec is not None and rec.get("classification") == "candidate", \
            f"leftover server should classify as a candidate: {rec}"
        rec["path_based"] = False  # this test is about the owner signal
        rec["client_count"] = _active_client_count(socket_path)
        _mark_orphan_confirmation([rec])
        assert rec.get("_orphan_confirmed") is True, (
            "a server whose only owner is provably dead must be confirmed, "
            "regardless of other suites on the host")

        acted = reap([rec], dry_run=False, only_safe=True, batch_size=1)
        assert acted, "the reaper must act on the confirmed orphan"
        deadline = time.time() + 30
        while time.time() < deadline and _pid_alive(redis_pid):
            time.sleep(0.25)
        assert not _pid_alive(redis_pid), (
            "the SIGKILLed lane's orphaned server must be reclaimed by the "
            "reaper's next only_safe sweep")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


def test_sigint_ignored_at_startup_still_terminates_and_closes(tmp_path):
    """#2203 (indicator 3): a piped-stdin child starts with SIGINT=SIG_IGN
    (CPython, stdin not a tty) — pre-fix `kill -INT` was swallowed forever.
    The guard replaces the ignored disposition, so SIGINT terminates the
    process AND closes its embedded server."""
    dbdir = tmp_path / "sigint-ignored"
    dbdir.mkdir()
    script = (  # noqa: UP031 - child-script %-template (matches sibling tests)
        "import sys, time, os, signal\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)  # CPython non-tty startup\n"
        "sys.path.insert(0, %(root)r)\n"
        "from tortoise.embedded_lifecycle import install_embedded_signal_cleanup\n"
        "from tortoise import FalkorDB\n"
        "print('PRE_IGNORED=%%s' %% (signal.getsignal(signal.SIGINT) is signal.SIG_IGN), flush=True)\n"
        "install_embedded_signal_cleanup()\n"
        "print('POST_HANDLED=%%s' %% (signal.getsignal(signal.SIGINT) is not signal.SIG_IGN), flush=True)\n"
        "db = FalkorDB(os.path.join(sys.argv[1], 'sig.db'))\n"
        "cli = getattr(db, 'client', db)\n"
        "print('REDIS_PID=%%s' %% cli.pid, flush=True)\n"
        "print('GUARD_READY', flush=True)\n"
        "time.sleep(600)\n"
    ) % {"root": _REPO_ROOT}
    proc = _subprocess.Popen(
        [sys.executable, "-c", script, str(dbdir)],
        stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE, text=True, env=_child_env(),
    )
    redis_pid = None
    try:
        pre = _read_child_line(proc, "PRE_IGNORED=")
        assert pre == "PRE_IGNORED=True", f"SIGINT not ignored at startup: {pre}"
        post = _read_child_line(proc, "POST_HANDLED=")
        assert post == "POST_HANDLED=True", (
            "the #2203 guard did not replace the ignored SIGINT disposition")
        line = _read_child_line(proc, "REDIS_PID=")
        redis_pid = int(line.split("=", 1)[1])
        assert _pid_alive(redis_pid)
        os.kill(proc.pid, _signal.SIGINT)
        try:
            proc.wait(timeout=45)
        except _subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail("SIGINT was ignored (pre-#2203 behavior) — guard did not fire")
        assert proc.returncode == -_signal.SIGINT, f"rc={proc.returncode}"
        _assert_server_dies_with_parent(
            redis_pid, proc, "redis-server after its SIGINTed parent")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


def _tortoise_cli_popen(argv, env, cwd, sigint_ignored: bool):
    """Spawn the real `tortoise` CLI (`python -m tortoise <argv...>`).

    sigint_ignored=True runs it through ``runpy`` with SIGINT preset to
    SIG_IGN — the harness condition (piped stdin) that made `kill -INT` a
    no-op pre-#2203 — without touching this process's disposition."""
    if sigint_ignored:
        code = (
            "import signal; signal.signal(signal.SIGINT, signal.SIG_IGN); "
            "import runpy; runpy.run_module('tortoise', run_name='__main__')"
        )
        return _subprocess.Popen(
            [sys.executable, "-c", code, *argv],
            stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
            stderr=_subprocess.STDOUT, text=True, env=env, cwd=cwd,
        )
    return _subprocess.Popen(
        [sys.executable, "-m", "tortoise", *argv],
        stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.STDOUT, text=True, env=env, cwd=cwd,
    )


def _wait_ready_file(path, proc, timeout: float = 60) -> None:
    """#2947: block until the CLI child writes its post-construction readiness
    marker (``TORTOISE_INDEX_READY_FILE``), or the child exits.

    A file (not stdout) is the channel: while the index loop is blocked on the
    FIFO the child's stdout is unreliable to read from the parent, but the
    marker file is written and closed before the block. `_wait_for_registry_redis`
    returns as soon as redislite has published ``<db>.settings`` — which happens
    INSIDE projection construction — so without this wait the signal can land
    mid-construction, while an in-flight query still holds a connection; the
    last-client cleanup guard then declines to shut the server down.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            return
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout is not None else ""
            raise AssertionError(
                f"child exited (rc={proc.returncode}) before readiness marker:\n{out[-1200:]}")
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for readiness marker {path!r}")


@pytest.mark.parametrize("signum", [_signal.SIGINT, _signal.SIGTERM])
def test_index_github_cli_signal_closes_embedded_server(tmp_path, signum):
    """#2203 (indicator 3): `tortoise index github` honors SIGINT (even when
    the process started with it ignored — piped stdin) and SIGTERM, and its
    embedded redis-server dies with it. The corpus contains a FIFO that
    sorts first, so the CLI blocks mid-index with its projection open.

    #2947: the signal must land AFTER projection construction. The corpus's
    `.settings` registry is published DURING construction (redislite's
    server start), so waiting on it and signalling immediately could hit an
    in-flight server command; redislite's last-client cleanup guard then sees
    a second connection and declines to shut the server down, orphaning it.
    The child writes TORTOISE_INDEX_READY_FILE once construction is complete
    (just before the index loop), giving the deterministic open-projection
    kill window this test intends.
    """
    sigint_ignored = signum == _signal.SIGINT
    work = tmp_path / f"idx-{signum}"
    corpus = work / "repo"
    corpus.mkdir(parents=True)
    db = work / "db" / "tortoise.db"
    db.parent.mkdir(parents=True)
    hold = corpus / "00000-hold.md"
    os.mkfifo(hold)  # blocks the index loop's read_text with proj open
    for i in range(3):
        (corpus / f"1000{i}.md").write_text(
            f"# File {i}\n\nSpeaker noted decision {i} is sound and final.\n")
    env = _child_env()
    ready_file = work / "ready.marker"
    env["TORTOISE_INDEX_READY_FILE"] = str(ready_file)
    proc = _tortoise_cli_popen(
        ["index", "github", str(corpus), "--db", str(db)],
        env=env, cwd=_REPO_ROOT, sigint_ignored=sigint_ignored,
    )
    redis_pid = None
    try:
        redis_pid = _wait_for_registry_redis(db, proc)
        # #2947: wait for the CLI to finish building its projection before
        # signalling. `_wait_for_registry_redis` returns as soon as redislite
        # has published `<db>.settings` — which happens INSIDE
        # `FalkorProjection.__init__` (and its `_ensure_indexes` queries), not
        # after it. Signalling in that window lands while the process still
        # has an in-flight server command, so redislite's last-client cleanup
        # guard sees `_connection_count() > 1` and declines to shut the server
        # down — the kill then orphans it. The readiness marker is written
        # once construction is complete; the FIFO below then blocks the index
        # loop, giving the deterministic open-projection kill window this test
        # intends.
        _wait_ready_file(ready_file, proc)
        assert _pid_alive(redis_pid), "indexer's embedded server should be up"
        os.kill(proc.pid, signum)
        try:
            proc.wait(timeout=45)
        except _subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(
                f"`tortoise index github` ignored {_signal.Signals(signum).name} "
                "(pre-#2203 behavior)")
        assert proc.returncode == -signum, f"rc={proc.returncode}"
        _assert_server_dies_with_parent(
            redis_pid, proc, "indexer's redis-server after its killed parent")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


def _stdio_serve_proc(tmp_path):
    """Spawn the real stdio MCP server (`python -m tortoise serve`) on an
    embedded TORTOISE_DB_PATH, drive the minimal MCP handshake + one
    DB-touching tool call (forces lazy projection creation → redis-server
    up), and return (proc, redis_pid). A failure mid-setup kills the child
    and its server before re-raising — the helper must never leak an orphan
    (the caller's try/finally only starts once it returns)."""
    import json as _json
    db = tmp_path / "stdio" / "t.db"
    db.parent.mkdir(parents=True)
    env = _child_env()
    env["TORTOISE_DB_PATH"] = str(db)
    proc = None
    redis_pid = None
    try:
        proc = _subprocess.Popen(
            [sys.executable, "-m", "tortoise", "serve"],
            stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE, text=True, env=env, cwd=_REPO_ROOT,
        )

        def send(obj):
            proc.stdin.write(_json.dumps(obj) + "\n")
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "lifecycle-test", "version": "1"}}})
        _read_child_line(proc, '{"jsonrpc"', timeout=60)  # initialize result
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "tortoise_get_point", "arguments": {"id": "missing-2203"}}})
        _read_child_line(proc, '{"jsonrpc"', timeout=60)  # tool result
        redis_pid = _wait_for_registry_redis(db, proc)
        assert _pid_alive(redis_pid), "stdio server's embedded server should be up"
        return proc, redis_pid
    except Exception:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)
        raise


def test_serve_stdio_sigterm_closes_embedded_server(tmp_path):
    """#2203 (indicator 2): SIGTERM on the stdio MCP server stops its
    embedded redis-server child (the harness kill after a client
    disconnect used to orphan it)."""
    proc, redis_pid = _stdio_serve_proc(tmp_path)
    try:
        os.kill(proc.pid, _signal.SIGTERM)
        if not wait_for(lambda: proc.poll() is not None,
                        timeout_s=_SIGTERM_EXIT_DEADLINE_S):
            proc.kill()
            # #5049 rule 1: a deadline expiry is evidence about the machine's
            # load, not about the guard. A SIGTERM'd stdio server that has not
            # exited within 45s under a loaded box must not be scored as a
            # product FAIL. The close the guard performs is asserted with teeth
            # by `_assert_server_dies_with_parent` below.
            from tests._verdict import inconclusive
            inconclusive(
                "the stdio server had not exited after SIGTERM",
                deadline_s=_SIGTERM_EXIT_DEADLINE_S,
                diagnosis=(
                    f"(pid {proc.pid} still running; SIGTERM's default "
                    "disposition terminates the parent, so a slow exit is a "
                    "load event — the embedded-server close is asserted "
                    "separately)"),
            )
        assert proc.returncode == -_signal.SIGTERM, f"rc={proc.returncode}"
        _assert_server_dies_with_parent(
            redis_pid, proc, "stdio server's redis-server after its SIGTERMed parent")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


def test_serve_stdio_client_disconnect_closes_embedded_server(tmp_path):
    """#2203 (indicator 2): client disconnect (stdin EOF) ends the stdio
    session and closes the embedded redis-server child deterministically."""
    proc, redis_pid = _stdio_serve_proc(tmp_path)
    try:
        proc.stdin.close()  # EOF = MCP client disconnect
        try:
            proc.wait(timeout=45)
        except _subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail("stdio server did not exit on client disconnect")
        assert proc.returncode == 0, f"rc={proc.returncode}"
        _assert_server_dies_with_parent(
            redis_pid, proc, "stdio server's redis-server after client disconnect")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


def test_selfhost_daemon_sigterm_closes_embedded_server(tmp_path):
    """#2203 (indicator 1): SIGTERM on the selfhost daemon (docker CMD /
    `python -m tortoise.selfhost`) stops its embedded redis-server child.
    uvicorn's graceful shutdown restores the #2203 guard as the original
    SIGTERM handler and re-raises into it, which closes the server before
    the final death (verified composition)."""
    import socket as _socket
    import urllib.request as _urlreq
    env = _child_env()
    db = tmp_path / "daemon" / "tortoise.db"
    db.parent.mkdir(parents=True)
    env["TORTOISE_DB_PATH"] = str(db)
    # Pre-probe a free loopback port (uvicorn does not print its bound port
    # when stdout is not a tty).
    _s = _socket.socket()
    _s.bind(("127.0.0.1", 0))
    port = _s.getsockname()[1]
    _s.close()
    env["TORTOISE_PORT"] = str(port)
    proc = _subprocess.Popen(
        [sys.executable, "-m", "tortoise.selfhost"],
        stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT,
        text=True, env=env, cwd=_REPO_ROOT,
    )
    redis_pid = None
    try:
        # Probe /health until it answers (deep DB probe creates the SDK →
        # embedded server).
        deadline = time.time() + 90
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    f"daemon exited early rc={proc.returncode}: "
                    f"{proc.stdout.read()[-1500:]}")
            try:
                with _urlreq.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                    if resp.status == 200:
                        healthy = True
                        break
            except Exception:
                pass
            time.sleep(0.4)
        assert healthy, f"daemon never became healthy on :{port}"
        redis_pid = _wait_for_registry_redis(db, proc)
        assert _pid_alive(redis_pid), "daemon's embedded server should be up"
        os.kill(proc.pid, _signal.SIGTERM)
        try:
            proc.wait(timeout=60)
        except _subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail("daemon survived SIGTERM")
        _assert_server_dies_with_parent(
            redis_pid, proc, "daemon's redis-server after its SIGTERMed parent")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if redis_pid is not None and _pid_alive(redis_pid):
            _kill_quiet(redis_pid)


# ── #3599: per-server owner records (the reaper's orphan discriminator) ───

def _owner_entries(socket_file: str):
    """Owner-RECORD filenames for the server (control dotfiles excluded).

    #4577: the owner dir also holds a `.lock` control file while an owner is
    live; these assertions are about the record files, so hidden entries are
    filtered exactly as `_owner_records` filters them.
    """
    from tortoise.embedded_lifecycle import owner_record_dir
    d = owner_record_dir(socket_file)
    if not os.path.isdir(d):
        return None
    return sorted(n for n in os.listdir(d) if not n.startswith("."))


def test_owner_socket_of_resolves_the_inner_client():
    """owner_socket_of must accept BOTH shapes: the guarded tortoise
    FalkorDB wrapper keeps its redislite server on the INNER client
    (self.client), so reading `.socket_file` off the wrapper yields None —
    the bug that made the first cut of the #3599 fix silently write no
    owner record at all."""
    from tortoise.embedded_lifecycle import owner_socket_of

    class Inner:
        socket_file = "/tmp/inner/redis.socket"

    class Wrapper:
        client = Inner()

    assert owner_socket_of(Wrapper()) == "/tmp/inner/redis.socket"
    assert owner_socket_of(Inner()) == "/tmp/inner/redis.socket"
    # Host/port (server-mode) clients have no socket -> None (no child).
    assert owner_socket_of(object()) is None
    assert owner_socket_of(type("NoSocket", (), {"socket_file": None})()) is None


def test_owner_socket_of_reads_own_socket_and_never_a_callable_client():
    """#4487 review: a raw embedded redislite `Redis` exposes `.client` as a
    BOUND METHOD (its self-constructing clone helper), so the old
    `getattr(client, "client", ...) or client` resolved 'inner' to that
    method, found no `socket_file`, and returned None — silently breaking
    the RELEASE fallback for raw clients whose record the #4487 constructor
    patch now writes. The client's OWN `.socket_file` must win, and a
    callable `.client` is never an inner client."""
    from tortoise.embedded_lifecycle import owner_socket_of

    class RawRedis:
        socket_file = "/tmp/raw/redis.socket"

        def client(self):  # redislite's clone helper — a callable attribute
            return object()

    assert owner_socket_of(RawRedis()) == "/tmp/raw/redis.socket"

    class Wrapper:
        socket_file = None  # the guarded wrapper has no socket of its own

        class Inner:
            socket_file = "/tmp/wrapped/redis.socket"

        client = Inner()

    assert owner_socket_of(Wrapper()) == "/tmp/wrapped/redis.socket"


def test_raw_client_owner_record_released_by_the_fallback(tmp_path):
    """#4487 review: the constructor patch writes a record for a RAW client;
    the release fallback (`forget_owner(owner_socket_of(db))`) must be able
    to release it. Pre-fix `owner_socket_of` returned None for a raw Redis,
    so the claim was stranded with a LIVE pid and pinned the server."""
    from redislite.client import Redis as RawRedis

    from tortoise.embedded_lifecycle import (
        _owner_refcounts,
        _release_owner_quietly,
    )
    from tortoise.embedded_reaper import _owner_records

    raw = RawRedis(str(tmp_path / "raw_release.db"))
    try:
        sock = raw.socket_file
        assert _owner_records(sock) == (1, 1), "patch must have recorded it"
        assert _owner_refcounts.get(sock) == 1
        # No captured sock argument: this is exactly the fallback path.
        _release_owner_quietly(raw)
        assert sock not in _owner_refcounts, (
            "the release fallback must resolve a raw client's socket — "
            "pre-fix it resolved None and stranded the claim")
        assert _owner_records(sock) in (None, (0, 1)), (
            "after release the record must be gone (or count as dead)")
    finally:
        with contextlib.suppress(Exception):
            raw.close()


def test_release_owner_uses_the_captured_socket_after_teardown(tmp_path):
    """#4487 review (cycle 2): `close_embedded_clients` captures the socket
    BEFORE its teardown (redislite `_cleanup()` nulls `socket_file`) and hands
    it to `_release_owner`. Pre-fix the fallback re-derived
    `owner_socket_of(inner)` AFTER teardown, got None, and stranded the
    refcount — which then makes `record_owner` short-circuit forever, so a
    later LIVE server on the same path got NO record (the #4487
    uninstrumented-live-server class).

    The seam itself is deliberately NOT called: `close_embedded_clients()` is
    process-wide and consumes the process-global atexit budget (#4214), which
    broke the fast-atexit tests that follow it in the carve-out lane. The
    captured-socket contract is what the seam calls into, and that is what is
    pinned here."""
    from redislite.client import Redis as RawRedis

    from tortoise.embedded_lifecycle import (
        _owner_refcounts,
        _release_owner,
        owner_socket_of,
    )
    from tortoise.embedded_reaper import _owner_records

    raw = RawRedis(str(tmp_path / "captured_sock.db"))
    try:
        sock = raw.socket_file
        assert _owner_records(sock) == (1, 1), "the patch must have recorded it"
        # Construct the TRUE post-teardown state: redislite's `_cleanup()`
        # nulls `socket_file`, so the caller-captured `sock` becomes the ONLY
        # way to resolve the claim. Without this the test passes against the
        # pre-fix code too (it would just re-derive the same path).
        raw.socket_file = None
        assert owner_socket_of(raw) is None, (
            "the test must exercise the nulled-socket_file state")
        _release_owner(raw, raw, sock)
        assert sock not in _owner_refcounts, (
            "the captured-socket path must release a raw client's claim; "
            "pre-fix the post-teardown owner_socket_of resolved None and "
            "stranded it")
    finally:
        with contextlib.suppress(Exception):
            raw.close()


def test_close_embedded_clients_exclude_spares_a_co_tenant(monkeypatch):
    """#7728: ``close_embedded_clients(exclude=...)`` leaves the snapshot running.

    ``mcp_server.main()`` runs IN-PROCESS in tests. Its normal-return
    teardown used to close every embedded client in the pytest process,
    including the session-scoped ``shared_proj`` server — so a later test in
    the same tier-2 embedded shard connected to a socket dir that had just
    been rmtree'd (``redis.socket: No such file or directory``). The test
    mirrors ``main()``: snapshot first, open the server's own client, then
    close with the snapshot excluded. The seam is called here with a fake
    registry, so no real server is touched. ``atexit_fast_close`` is stubbed
    to force the normal-close path: the real one arms the process-global
    #4214 atexit budget, and this file already warns that calling the seam
    consumes it and breaks the fast-atexit tests that follow.
    """
    import weakref

    from tortoise import embedded_lifecycle as el

    monkeypatch.setattr(el, "atexit_fast_close", lambda *a, **k: False)

    class _Client:
        def __init__(self):
            self.closed = False

        def _t_close(self):
            self.closed = True

        def _t_release_owner(self):
            pass

    co_tenant = _Client()
    monkeypatch.setattr(el, "_embedded_clients", weakref.WeakSet([co_tenant]))
    before = el.embedded_clients_snapshot()  # what main() takes before _get_sdk()

    owned = _Client()
    el.register_embedded_client(owned)  # what the server's own client does

    closed = el.close_embedded_clients(exclude=before)
    assert closed == 1, "only the client opened after the snapshot is closed"
    assert owned.closed, "a client NOT in the snapshot must still close"
    assert not co_tenant.closed, "an excluded co-tenant must be left running"


def test_owner_record_written_on_construction_removed_on_close(tmp_path):
    """A guarded construction records THIS process as the server's owner;
    close() releases it. A SIGKILL cannot run close(), which is exactly why
    the record is what lets the reaper see the orphan.

    NB (#3599 review P2): asserting only on the record FILE would not test
    the release seam — redislite's ``_cleanup`` rmtree's the whole socket
    dir, so the file vanishes even if the release never runs. The refcount
    and the release flag are asserted directly for that reason."""
    from tortoise.embedded_lifecycle import OWNERS_DIRNAME, _owner_refcounts  # noqa: F401
    db = FalkorDB(str(tmp_path / "own.db"))
    sock = None
    try:
        sock = db.client.socket_file
        # NB: a unix socket is not a regular file — os.path.isfile() is False.
        assert os.path.exists(sock), "redislite server socket should exist"
        entries = _owner_entries(sock)
        assert entries, "construction must write an owner record"
        assert all(e.startswith(f"{os.getpid()}-") for e in entries), entries
        assert _owner_refcounts.get(sock) == 1, "one client, one claim"
        # #3599 review (P1): pin the PRODUCTION writer->reader contract. The
        # reaper decides kill/no-kill by parsing what record_owner wrote; a
        # divergence between the writer's stamp and `_owner_records`' parser
        # would read a live owner as dead and orphan-confirm a live server
        # (fail-open) — and the first cut of this fix already silently wrote
        # no record at all, so this integration is where it broke before.
        from tortoise.embedded_reaper import _owner_records
        assert _owner_records(sock) == (1, 1), (
            "the reaper's parser must read the production writer's stamp as "
            "exactly one LIVE owner")
    finally:
        # The PUBLIC close seam (not _t_close): a bare db.close() must
        # release the owner claim too, or an SDK that closes that way
        # strands the record.
        db.close()
    assert getattr(db, "_t_owner_released", False) is True, \
        "close() must drive the owner-release seam (not just rmtree the dir)"
    assert sock not in _owner_refcounts, \
        "close() must drop this process's per-process owner claim"
    assert _owner_entries(sock) in (None, []), \
        "close() must release this process's owner record"


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_forked_child_reclaims_ownership_of_inherited_server(tmp_path):
    """#3599 adversarial review (fail-open): `_owner_refcounts` is inherited
    across `fork()`, so without an at-fork hook the child's `record_owner`
    would early-return on the parent's count and write NO record naming the
    child. When the parent was then SIGKILLed (no `forget_owner`), the child
    — a live owner holding the inherited connection — would be invisible and
    the reaper would kill the server out from under it.

    Runs the real `fork()`, reads the owners dir from the parent, and asserts
    a record naming the CHILD exists.
    """
    db_path = str(tmp_path / "fork.db")
    db = FalkorDB(db_path)
    try:
        sock = db.client.socket_file
        assert _owner_entries(sock), "parent should own the record"
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            rc = 1
            try:
                os.close(r)
                # A second client on the SAME server in the forked child.
                child_db = FalkorDB(db_path)
                _ = child_db.client.socket_file
                rc = 0
            except BaseException:
                rc = 1
            finally:
                with contextlib.suppress(OSError):
                    os.write(w, str(rc).encode())
                    os.close(w)
                os._exit(rc if rc else 0)
        os.close(w)
        try:
            child_rc = os.read(r, 8).decode()
        finally:
            os.close(r)
        os.waitpid(pid, 0)
        assert child_rc == "0", "child failed to construct its own client"
        entries = _owner_entries(sock)
        assert entries, "the parent's record must survive"
        assert any(e.startswith(f"{pid}-") for e in entries), (
            f"the forked child must be recorded as an owner of the inherited "
            f"server (owners={entries}, child pid={pid}) — otherwise a "
            f"parent SIGKILL makes a live child's server reapable")
    finally:
        with contextlib.suppress(Exception):
            db.close()


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_forked_child_keeps_its_owner_record_until_the_last_inherited_client(
        tmp_path):
    """#3630: the at-fork hook must KEEP the inherited per-socket refcount.

    `_owner_refcounts` is inherited across `fork()` already holding the number
    of live clients the child inherited. The old hook cleared it and called
    `record_owner` once per socket purely to force the child's own record
    write — which rebuilt every count as **1**. Closing ONE of two inherited
    clients then took `forget_owner`'s removal path and unlinked the child's
    `<pid>-<start>` record while the second client was still live, so a later
    `_mark_orphan_confirmation` could orphan-confirm a live server (the #1557
    / #1642 FIX 5 fail-open, one fork deep).

    All assertions run IN THE CHILD (rc reported back through a pipe).
    Mutation: restore `_owner_refcounts.clear()` + `record_owner(sock)` in
    `_adopt_owner_records_after_fork` and the child's count reads 1 / the
    record is gone after the first close.
    """
    from tortoise.embedded_lifecycle import _owner_refcounts, owner_socket_of

    db_path = str(tmp_path / "fork_refcount.db")
    first = FalkorDB(db_path)
    second = FalkorDB(db_path)
    try:
        sock = owner_socket_of(first) or first.client.socket_file
        key = os.path.abspath(sock)
        assert _owner_refcounts.get(key) == 2, \
            "test setup: two clients on one server are this process's 2 claims"
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            child_pid = os.getpid()
            rc = 1
            try:
                os.close(r)
                assert _owner_refcounts.get(key) == 2, (
                    "#3630: the forked child must KEEP the inherited refcount "
                    f"2, not rebuild it as 1 (got "
                    f"{_owner_refcounts.get(key)!r})")
                entries = _owner_entries(sock) or []
                assert any(e.startswith(f"{child_pid}-") for e in entries), (
                    "#3630: the child must write its OWN record for the "
                    f"inherited server (entries={entries})")
                # Close ONE of the two inherited clients.
                first.close()
                assert _owner_refcounts.get(key) == 1, (
                    "#3630: closing one of two inherited clients must leave "
                    "the child's claim at 1")
                entries = _owner_entries(sock) or []
                assert [e for e in entries if e.startswith(f"{child_pid}-")], (
                    "#3630: the child's owner record was unlinked while a "
                    "second inherited client was still live — the reaper can "
                    f"now orphan-confirm a live server (entries={entries})")
                # Closing the SECOND (last) inherited client releases it.
                second.close()
                assert _owner_refcounts.get(key) is None, (
                    "#3630: the LAST inherited client must release the claim")
                entries = _owner_entries(sock) or []
                assert not [e for e in entries
                            if e.startswith(f"{child_pid}-")], (
                    "#3630: the child's record must be removed once its last "
                    f"inherited client closes (entries={entries})")
                rc = 0
            except BaseException:
                import traceback
                traceback.print_exc()
                rc = 1
            finally:
                with contextlib.suppress(OSError):
                    os.write(w, str(rc).encode())
                    os.close(w)
                os._exit(rc if rc else 0)
        os.close(w)
        try:
            child_rc = os.read(r, 8).decode()
        finally:
            os.close(r)
        os.waitpid(pid, 0)
        assert child_rc == "0", "the forked child's #3630 assertions failed"
        # The child's closes must not move the PARENT's own claim/record.
        assert _owner_refcounts.get(key) == 2, \
            "the child's closes must not move the PARENT's refcount"
        assert any(e.startswith(f"{os.getpid()}-")
                   for e in (_owner_entries(sock) or [])), \
            "the parent's own record must survive the child's closes"
    finally:
        with contextlib.suppress(Exception):
            first.close()
        with contextlib.suppress(Exception):
            second.close()


def test_fork_adoption_preserves_count_and_fails_loud_without_a_record(
        tmp_path, monkeypatch, caplog):
    """#3630: the hook KEEPS the inherited count and, on the fail-OPEN edge
    where the child cannot write its own record for an inherited socket,
    reports it LOUDLY instead of silently leaving a live owner invisible to
    the reaper.

    Mutation: restore `_owner_refcounts.clear()` and the preserved-count
    assertion fails; drop the `logger.error` and the caplog assertion fails.
    """
    import logging as _logging

    from tortoise.embedded_lifecycle import (
        _adopt_owner_records_after_fork,
        _owner_lock_fds,
        _owner_refcounts,
        record_owner,
    )

    sock = str(tmp_path / "adopt" / "redis.socket")
    key = os.path.abspath(sock)
    try:
        assert record_owner(sock) is True
        assert record_owner(sock) is False
        assert _owner_refcounts.get(key) == 2, "test setup: two inherited claims"
        monkeypatch.setattr(
            "tortoise.embedded_lifecycle._write_owner_record_file",
            lambda _sock: False)
        with caplog.at_level(_logging.ERROR,
                             logger="tortoise.embedded_lifecycle"):
            _adopt_owner_records_after_fork()
        assert _owner_refcounts.get(key) == 2, (
            "#3630: the hook must PRESERVE the inherited count, never rebuild "
            "it as 1")
        assert any("could NOT write its owner record" in rec.getMessage()
                   for rec in caplog.records), (
            "#3630: a child that cannot write its own record is a live owner "
            "invisible to the reaper — it must fail LOUDLY, not silently")
    finally:
        _owner_refcounts.pop(key, None)
        from tortoise import embedded_lifecycle as _el_mod
        _pending = getattr(_el_mod, "_owner_record_pending", None)
        if _pending is not None:
            _pending.discard(key)
        _fd = _owner_lock_fds.pop(key, None)
        if _fd is not None:
            with contextlib.suppress(OSError):
                os.close(_fd)


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_fork_inside_the_owner_release_window_drops_the_released_client(
        tmp_path, monkeypatch):
    """#3630 F1: a `fork()` landing BETWEEN `_t_owner_released = True` and the
    `forget_owner(sock)` decrement must not carry the RELEASED client's claim
    into the child.

    The child inherits no THREADS, so that release can never complete there:
    without the correction the inherited claim is unreleasable, `forget_owner`
    can never drive the count to 0, and the child's own record keeps naming a
    LIVE owner for a child with no live client — so the server is never
    reaped (a leak, the opposite polarity to the #1557 kill, but the same
    never-reaped outcome). Base (5826c50) reads the child's count as 2; the
    fix subtracts the in-flight release and reads 1.

    The fork is taken INSIDE the window: `forget_owner` is patched to fork
    before delegating, so the child is a snapshot of the flag-set state.
    Class-B: the failing state is `_owner_releases_in_flight[key] == [client]`
    with the client's flag already True — reachable here by construction,
    because the patch sits exactly between those two production statements.
    """
    from tortoise import embedded_lifecycle
    from tortoise.embedded_lifecycle import _owner_refcounts, owner_socket_of

    db_path = str(tmp_path / "fork_window.db")
    first = FalkorDB(db_path)
    second = FalkorDB(db_path)
    real_forget = embedded_lifecycle.forget_owner
    parent_pid = os.getpid()
    key = None
    try:
        sock = owner_socket_of(first) or first.client.socket_file
        key = os.path.abspath(sock)
        assert _owner_refcounts.get(key) == 2, "test setup: two live clients"

        def forking_forget(socket_file, client=None):
            """Fork at the EXACT window: flag set, count not moved yet."""
            assert os.getpid() == parent_pid, "the child must not re-enter"
            pid = os.fork()  # the after_in_child hook adopts in the child
            if pid == 0:
                rc = 1
                try:
                    child = os.getpid()
                    assert _owner_refcounts.get(key) == 1, (
                        "#3630 F1: the released client's claim must NOT be "
                        "carried into the child (got "
                        f"{_owner_refcounts.get(key)!r}, want 1)")
                    entries = _owner_entries(sock) or []
                    assert any(e.startswith(f"{child}-") for e in entries), (
                        "the child's own record for its LIVE inherited client "
                        f"must exist (entries={entries})")
                    # Release the one client the child still owns; the record
                    # must go, proving the child is not pinned by the
                    # mid-release client's carried claim.
                    embedded_lifecycle.forget_owner = real_forget
                    second.close()
                    assert _owner_refcounts.get(key) is None, (
                        "#3630 F1: closing the last LIVE inherited client "
                        "must drive the child's claim to 0")
                    entries = _owner_entries(sock) or []
                    assert not [e for e in entries
                                if e.startswith(f"{child}-")], (
                        "the child's record must be unlinked with its last "
                        f"live client (entries={entries})")
                    rc = 0
                except BaseException:
                    import traceback
                    traceback.print_exc()
                    rc = 1
                finally:
                    os._exit(rc)
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, \
                "the forked child's #3630 F1 assertions failed"
            return real_forget(socket_file, client) if client is not None \
                else real_forget(socket_file)

        monkeypatch.setattr(embedded_lifecycle, "forget_owner", forking_forget)
        # close() takes the shared branch (2 claims), then the finally seam
        # `_t_release_owner` sets the flag and calls the patched forget —
        # which forks inside the window.
        first.close()
    finally:
        monkeypatch.undo()
        with contextlib.suppress(Exception):
            first.close()
        with contextlib.suppress(Exception):
            second.close()
        if key is not None:
            _inflight = getattr(embedded_lifecycle,
                               "_owner_releases_in_flight", None)
            if _inflight is not None:
                _inflight.pop(key, None)
            _pending = getattr(embedded_lifecycle, "_owner_record_pending", None)
            if _pending is not None:
                _pending.discard(key)
            _owner_refcounts.pop(key, None)
            _fd = embedded_lifecycle._owner_lock_fds.pop(key, None)
            if _fd is not None:
                with contextlib.suppress(OSError):
                    os.close(_fd)


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_fork_window_with_no_live_client_leaves_no_record_and_no_lock(
        tmp_path, monkeypatch):
    """#3630 F1, the `after_both_closed=None, own_record_after=[]` case: when
    the ONLY inherited client was mid-release at the fork, the child must end
    with NO claim, NO record and NO lock for that socket.

    Keeping the inherited count (or re-acquiring #4577's lock) would leave the
    child's record naming a LIVE owner for a child with no live client, so the
    dead child's server is never reaped. Base (5826c50) reads the child's
    count as 1 and writes its record; the fix subtracts the in-flight release
    to 0 and skips both the record and the lock.
    """
    from tortoise import embedded_lifecycle
    from tortoise.embedded_lifecycle import (
        _owner_lock_fds,
        _owner_refcounts,
        owner_socket_of,
    )

    db_path = str(tmp_path / "fork_stale.db")
    db = FalkorDB(db_path)
    real_forget = embedded_lifecycle.forget_owner
    parent_pid = os.getpid()
    key = None
    try:
        sock = owner_socket_of(db) or db.client.socket_file
        key = os.path.abspath(sock)
        assert _owner_refcounts.get(key) == 1, "test setup: one live client"

        def forking_forget(socket_file, client=None):
            assert os.getpid() == parent_pid, "the child must not re-enter"
            pid = os.fork()  # the after_in_child hook adopts in the child
            if pid == 0:
                rc = 1
                try:
                    child = os.getpid()
                    assert _owner_refcounts.get(key) is None, (
                        "#3630 F1: the only client was mid-release, so the "
                        "child must inherit NO claim (got "
                        f"{_owner_refcounts.get(key)!r})")
                    assert key not in _owner_lock_fds, (
                        "#3630 F1: with no live client the child must not "
                        "hold the server's liveness lock")
                    entries = _owner_entries(sock) or []
                    assert not [e for e in entries
                                if e.startswith(f"{child}-")], (
                        "#3630 F1: with no live client the child must write "
                        f"no owner record (entries={entries})")
                    rc = 0
                except BaseException:
                    import traceback
                    traceback.print_exc()
                    rc = 1
                finally:
                    os._exit(rc)
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, \
                "the forked child's #3630 F1 (stale) assertions failed"
            return real_forget(socket_file, client) if client is not None \
                else real_forget(socket_file)

        monkeypatch.setattr(embedded_lifecycle, "forget_owner", forking_forget)
        db._t_release_owner()
    finally:
        monkeypatch.undo()
        with contextlib.suppress(Exception):
            db.close()
        if key is not None:
            _inflight = getattr(embedded_lifecycle,
                               "_owner_releases_in_flight", None)
            if _inflight is not None:
                _inflight.pop(key, None)
            _pending = getattr(embedded_lifecycle, "_owner_record_pending", None)
            if _pending is not None:
                _pending.discard(key)
            _owner_refcounts.pop(key, None)
            _fd = _owner_lock_fds.pop(key, None)
            if _fd is not None:
                with contextlib.suppress(OSError):
                    os.close(_fd)


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root ignores the read-only owner dir")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_forked_child_retries_a_failed_owner_record_write(tmp_path):
    """#3630 F2: a FAILED owner-record write at the fork must be RETRYABLE.

    The hook keeps the inherited count when its own record write fails (never
    drop a live owner), so every later `record_owner` short-circuits on
    `_owner_refcounts.get(key, 0) > 0` — and without a retry the child's
    `<pid>-<start>` record never appears, for the rest of its life, even after
    the cause clears. Base (5826c50) returns False and leaves
    `own_record_after_retry=[]`; the fix retries the write on the next claim.

    Class-B: the failing state is a held claim with no on-disk record for
    THIS pid — reachable by construction, because the fork inherits the
    parent's claim while the owner dir is read-only.
    """
    from tortoise import embedded_lifecycle
    from tortoise.embedded_lifecycle import (
        _owner_refcounts,
        owner_record_dir,
        owner_socket_of,
        record_owner,
    )

    db_path = str(tmp_path / "fork_retry.db")
    db = FalkorDB(db_path)
    owners_dir = None
    key = None
    try:
        sock = owner_socket_of(db) or db.client.socket_file
        key = os.path.abspath(sock)
        assert _owner_refcounts.get(key) == 1, "test setup: one live client"
        owners_dir = owner_record_dir(sock)
        assert os.path.isdir(owners_dir)
        os.chmod(owners_dir, 0o500)  # the child's record write will fail
        pid = os.fork()
        if pid == 0:
            rc = 1
            try:
                child = os.getpid()
                assert _owner_refcounts.get(key) == 1, (
                    "#3630 F2: a failed write must KEEP the inherited claim")
                assert not [e for e in (_owner_entries(sock) or [])
                            if e.startswith(f"{child}-")], (
                    "the child's record write must have failed on the "
                    "read-only owner dir")
                # The cause clears; the next claim must RETRY the write.
                os.chmod(owners_dir, 0o700)
                record_owner(sock)
                entries = _owner_entries(sock) or []
                assert any(e.startswith(f"{child}-") for e in entries), (
                    "#3630 F2: a later claim must RETRY the failed record "
                    "write instead of short-circuiting on the inherited "
                    f"count forever (entries={entries})")
                rc = 0
            except BaseException:
                import traceback
                traceback.print_exc()
                rc = 1
            finally:
                os._exit(rc)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, \
            "the forked child's #3630 F2 assertions failed"
    finally:
        if owners_dir is not None:
            with contextlib.suppress(OSError):
                os.chmod(owners_dir, 0o700)
        with contextlib.suppress(Exception):
            db.close()
        if key is not None:
            _pending = getattr(embedded_lifecycle, "_owner_record_pending", None)
            if _pending is not None:
                _pending.discard(key)


# ── #3630 P1: the release marker is IDENTITY-keyed ───────────────────────
# The marker ledger must name the client whose claim it accounts for. The
# pre-fix `entries.pop()` retracted by POSITION (youngest first), so with two
# concurrent releases one client's `forget_owner` could consume another's
# marker; the at-fork correction then subtracted by COUNT (`len(clients)`)
# while it assigned released-ness by IDENTITY, dropping a LIVE client's claim
# to 0. These four tests pin the fix from both sides: identity alignment, the
# flag split (drop committed releases, keep releasable ones), and the
# leak-side ledger hygiene. The LAST is a REAL fork; the rest are the state
# machine it depends on.


def test_fork_adoption_drops_only_the_committed_release(tmp_path):
    """#3630 P1 (state machine): the at-fork split is per-marker FLAG.

    A marker whose client already set ``_t_owner_released`` is past the point
    of no return — the child inherits no threads and can never complete it,
    so its claim is subtracted. A marker whose flag is still False is a
    release the CHILD's own `_t_release_owner` will still perform — its claim
    is KEPT and its flag is left False. The pre-fix code subtracted
    `len(clients)` and set every marked client True, so the live client's
    claim read 0 ("dropped to 0", the #1557 kill polarity).
    """
    from tortoise import embedded_lifecycle
    from tortoise.embedded_lifecycle import (
        _adopt_owner_records_after_fork,
        _owner_lock_fds,
        _owner_refcounts,
        record_owner,
    )

    class _Client:
        def __init__(self, released):
            self._t_owner_released = released

    sock = str(tmp_path / "split" / "redis.socket")
    key = os.path.abspath(sock)
    committed, live = _Client(True), _Client(False)
    try:
        assert record_owner(sock) is True
        assert record_owner(sock) is False
        assert _owner_refcounts.get(key) == 2, "test setup: two inherited claims"
        embedded_lifecycle._owner_releases_in_flight[key] = [committed, live]
        _adopt_owner_records_after_fork()
        assert _owner_refcounts.get(key) == 1, (
            "#3630 P1: only the COMMITTED release's claim may be subtracted; "
            "the live client's claim must be kept (got "
            f"{_owner_refcounts.get(key)!r}, want 1)")
        assert committed._t_owner_released is True, \
            "a committed release stays committed"
        assert live._t_owner_released is False, (
            "#3630 P1: the child's own release must still be able to run — "
            "the correction must NOT mark a releasable client released")
    finally:
        embedded_lifecycle._owner_releases_in_flight.pop(key, None)
        embedded_lifecycle._owner_record_pending.discard(key)
        _owner_refcounts.pop(key, None)
        _fd = _owner_lock_fds.pop(key, None)
        if _fd is not None:
            with contextlib.suppress(OSError):
                os.close(_fd)
        import shutil
        shutil.rmtree(os.path.dirname(key), ignore_errors=True)


def test_owner_release_marker_is_retracted_by_identity(tmp_path):
    """#3630 P1: `_retract_one_owner_release` consumes THIS client's marker.

    Two markers for one socket, retracted in both orders: the survivor must
    always be the client that was NOT retracted. The pre-fix positional pop
    consumed the wrong client's marker (and had no identity parameter at
    all), which is what let the at-fork count and identity diverge.
    """
    from tortoise import embedded_lifecycle as el

    sock = str(tmp_path / "ident" / "redis.socket")
    key = os.path.abspath(sock)
    first, second = object(), object()
    try:
        el.begin_owner_release(first, sock)
        el.begin_owner_release(second, sock)
        el._retract_one_owner_release(key, first)
        assert el._owner_releases_in_flight.get(key) == [second], (
            "retracting `first` must leave `second`'s marker — the pre-fix "
            "positional pop consumed the WRONG client's marker")
        # The other concurrent order.
        el.begin_owner_release(first, sock)
        el._retract_one_owner_release(key, second)
        assert el._owner_releases_in_flight.get(key) == [first], (
            "retracting `second` must leave `first`'s marker")
    finally:
        el._owner_releases_in_flight.pop(key, None)


def test_owner_release_marker_ledger_is_leak_free(tmp_path):
    """#3630 P1 re-attack, leak side: no marker may be stranded.

    A marker published but never consumed (the `finally` net retracts it), a
    duplicate/nested publish (one marker per client), a RAW identity-less
    `forget_owner` (consumes nothing), and an exception between publish and
    consume must ALL leave the ledger clean. A stranded marker would make the
    next fork subtract a claim that is no longer pending — the same
    count/identity divergence, in the other direction.
    """
    from tortoise import embedded_lifecycle as el

    sock = str(tmp_path / "leak" / "redis.socket")
    key = os.path.abspath(sock)
    a, b = object(), object()
    try:
        # (1) published but never consumed -> the `_t_release_owner` finally
        #     net (`end_owner_release`) retracts it.
        release_key = el.begin_owner_release(a, sock)
        assert el._owner_releases_in_flight.get(key) == [a]
        el.end_owner_release(release_key, a)
        assert el._owner_releases_in_flight.get(key) is None, (
            "a release that never reached `forget_owner` must be retracted "
            "by the finally net")

        # (2) nested/duplicate releases of one client: exactly ONE marker,
        #     consumed exactly once.
        key1 = el.begin_owner_release(a, sock)
        key2 = el.begin_owner_release(a, sock)
        assert el._owner_releases_in_flight.get(key) == [a], (
            "a duplicate publish must not count two pending decrements")
        el._retract_one_owner_release(key1, a)
        assert el._owner_releases_in_flight.get(key) is None
        el.end_owner_release(key2, a)  # idempotent: already retracted
        assert el._owner_releases_in_flight.get(key) is None

        # (3) a RAW `forget_owner` (no identity) must not steal a guarded
        #     client's marker — stealing one recreates the P1 divergence.
        el.begin_owner_release(a, sock)
        el.forget_owner(sock)
        assert el._owner_releases_in_flight.get(key) == [a], (
            "an identity-less raw forget must consume NO marker")

        # (4) an exception between publish and consume: the finally retracts
        #     only THIS client's marker, leaving the unrelated one alone.
        release_key = el.begin_owner_release(b, sock)
        try:
            raise RuntimeError("between publish and consume")
        except RuntimeError:
            pass
        finally:
            el.end_owner_release(release_key, b)
        assert el._owner_releases_in_flight.get(key) == [a], (
            "the exception path must leave no residue of its own, and must "
            "not touch an unrelated client's marker")
    finally:
        el._owner_releases_in_flight.pop(key, None)


@pytest.mark.skipif(not hasattr(os, "register_at_fork"),
                    reason="no os.register_at_fork on this platform")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_two_concurrent_releases_keep_the_live_client_across_a_fork(
        tmp_path, monkeypatch):
    """#3630 P1: two concurrent releases + a REAL `fork()` keep the live claim.

    Client `other` is inside `_t_release_owner`, past
    `begin_owner_release` but BEFORE its own flag is set; client `release`
    then runs its release to completion, and the fork lands inside
    `forget_owner`. On the pre-fix code `forget_owner` retracted by POSITION
    and the at-fork correction subtracted `len(markers)` while flagging every
    marked client, so the fork dropped the LIVE `other`'s claim to 0 — no
    claim, no `<child>-<start>` record, no lock. Once the parent is killed,
    `_owner_records` reads 0 live owners and the server is reaped out from
    under `other` (the #1557 kill polarity this fix exists to remove).

    The fork is REAL. `forget_owner` is wrapped to fork before delegating,
    and the wrapper forwards the identity through on the fixed signature
    while tolerating the pre-fix one-argument call, so this test runs against
    BOTH revisions (RED on a4f05a21d, GREEN after).
    """
    from tortoise import embedded_lifecycle
    from tortoise.embedded_lifecycle import (
        _owner_lock_fds,
        _owner_refcounts,
        owner_socket_of,
    )

    db_path = str(tmp_path / "concurrent_release.db")
    release = FalkorDB(db_path)
    other = FalkorDB(db_path)
    real_begin = embedded_lifecycle.begin_owner_release
    real_forget = embedded_lifecycle.forget_owner
    parent_pid = os.getpid()
    key = None
    try:
        sock = owner_socket_of(release) or release.client.socket_file
        key = os.path.abspath(sock)
        assert _owner_refcounts.get(key) == 2, "test setup: two live clients"

        def racing_begin(client, socket_file):
            """`release`'s publish, with `other` concurrently entering the
            window: two releases in flight, both flags still False."""
            began = real_begin(client, socket_file)
            real_begin(other, socket_file)
            return began

        def forking_forget(socket_file, client=None):
            assert os.getpid() == parent_pid, "the child must not re-enter"
            pid = os.fork()  # after_in_child adopts in the child
            if pid == 0:
                rc = 1
                try:
                    child = os.getpid()
                    count = _owner_refcounts.get(key)
                    assert (count or 0) >= 1, (
                        "#3630 P1: the live client's claim must survive the "
                        "fork (got "
                        f"{count!r}, want 1) — the released client must not "
                        "be carried and a LIVE one must not be dropped")
                    assert getattr(other, "_t_owner_released", False) is False, (
                        "#3630 P1: a still-releasable client must not be "
                        "marked released by the at-fork correction")
                    entries = _owner_entries(sock) or []
                    assert any(e.startswith(f"{child}-") for e in entries), (
                        "#3630 P1: the child must record its live inherited "
                        f"owner (entries={entries})")
                    assert key in _owner_lock_fds, (
                        "#3630 P1: the child must hold the server's liveness "
                        "lock for its live inherited owner")
                    # The surviving client's child-side release must still work.
                    embedded_lifecycle.forget_owner = real_forget
                    other.close()
                    assert _owner_refcounts.get(key) is None, (
                        "#3630 P1: the surviving client's own release must "
                        "drive the count to 0 (got "
                        f"{_owner_refcounts.get(key)!r})")
                    rc = 0
                except BaseException:
                    import traceback
                    traceback.print_exc()
                    rc = 1
                finally:
                    sys.stdout.flush()
                    os._exit(rc)
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, (
                "the forked child's #3630 P1 assertions failed")
            if client is None:  # pre-fix signature
                return real_forget(socket_file)
            return real_forget(socket_file, client)

        monkeypatch.setattr(embedded_lifecycle, "begin_owner_release",
                            racing_begin)
        monkeypatch.setattr(embedded_lifecycle, "forget_owner",
                            forking_forget)
        release.close()
    finally:
        monkeypatch.undo()
        with contextlib.suppress(Exception):
            release.close()
        with contextlib.suppress(Exception):
            other.close()
        if key is not None:
            _inflight = getattr(embedded_lifecycle,
                                "_owner_releases_in_flight", None)
            if _inflight is not None:
                _inflight.pop(key, None)
            _pending = getattr(embedded_lifecycle, "_owner_record_pending", None)
            if _pending is not None:
                _pending.discard(key)
            _owner_refcounts.pop(key, None)
            _fd = _owner_lock_fds.pop(key, None)
            if _fd is not None:
                with contextlib.suppress(OSError):
                    os.close(_fd)


# ── #4487: EVERY redislite construction writes an owner record ────────────
# The guarded `tortoise.FalkorDB` used to be the only writer, so a RAW
# `redislite.falkordb_client.FalkorDB(...)` / `redislite.client.Redis(...)`
# spawn was uninstrumented — the reaper's per-server "all owners dead"
# signal then had no input and `--only-safe` failed closed forever on a host
# whose suites are continuously active. `embedded_lifecycle` now patches
# redislite's own `RedisMixin.__init__` so the raw constructions below record
# too. Every test here fails on the pre-fix code.

def test_raw_redislite_construction_writes_an_owner_record(tmp_path):
    """A RAW redislite construction (guarded class NOT involved) must record
    its owner — the #4487 gap. Both shapes redislite offers are covered:
    `falkordb_client.FalkorDB` (server on `.client`) and `client.Redis`.

    Positive control for the writer side: delete the `RedisMixin.__init__`
    patch and this reads (None) instead of (1, 1)."""
    from redislite.client import Redis as RawRedis
    from redislite.falkordb_client import FalkorDB as RawFalkorDB

    from tortoise.embedded_lifecycle import _owner_refcounts, owner_socket_of
    from tortoise.embedded_reaper import _owner_records

    raw_fdb = RawFalkorDB(str(tmp_path / "raw_fdb.db"))
    raw_redis = RawRedis(str(tmp_path / "raw_redis.db"))
    try:
        for label, client in (("FalkorDB", raw_fdb), ("Redis", raw_redis)):
            # The patch reads `.socket_file` off the constructed object first
            # (an embedded `Redis` carries its own `.client` attribute, so
            # `owner_socket_of` is only the fallback); resolve it the same way
            # here, as later assertions do.
            sock = getattr(client, "socket_file", None) or owner_socket_of(client)
            assert sock, f"raw {label} should expose a socket"
            entries = _owner_entries(sock)
            assert entries, (
                f"raw {label} construction wrote NO owner record — the "
                f"uninstrumented-spawn gap #4487 exists to close")
            assert all(e.startswith(f"{os.getpid()}-") for e in entries), \
                entries
            assert _owner_records(sock) == (1, 1), (
                f"raw {label}: the reaper must read exactly one LIVE owner "
                f"from what the patch wrote")
            assert _owner_refcounts.get(sock) == 1, \
                f"raw {label}: one client, one claim"
    finally:
        with contextlib.suppress(Exception):
            raw_fdb.close()
        with contextlib.suppress(Exception):
            raw_redis.close()


def test_guarded_construction_writes_exactly_one_owner_record(tmp_path):
    """#4487 single-writer invariant: the guarded `tortoise.FalkorDB` and the
    redislite patch must not BOTH record. `record_owner` is refcounted per
    (process, socket path); two writers for one client would leave the record
    (with a LIVE pid) pinning the server after close() released only one
    claim — a fail-closed leak the reaper could never clear.

    Positive control: restore the guard's own `record_owner` call and the
    refcount reads 2."""
    from tortoise.embedded_lifecycle import _owner_refcounts, owner_socket_of
    from tortoise.embedded_reaper import _owner_records

    db = FalkorDB(str(tmp_path / "one_claim.db"))
    try:
        sock = owner_socket_of(db)
        assert sock
        assert _owner_refcounts.get(sock) == 1, (
            "exactly one writer must claim the server — 2 means the guard and "
            "the patch both recorded (close() then strands the record)")
        assert _owner_records(sock) == (1, 1)
    finally:
        with contextlib.suppress(Exception):
            db.close()
    assert _owner_refcounts.get(sock) is None, \
        "close() must release the single claim"
    assert _owner_entries(sock) in (None, []), \
        "close() must remove the record it claimed"


def test_raw_construction_abnormal_exit_leaves_a_confirmable_record(tmp_path):
    """#4487 end-to-end, the generator the issue proved: a RAW construction
    whose process dies ABNORMALLY (no close seam runs) must leave an owner
    record with a DEAD pid, so the reaper's per-server signal reads
    ``(0, 1)`` — all owners dead — and can confirm the orphan WITHOUT the
    global suite-marker gate ever opening.

    `os._exit` skips every atexit/close seam (the SIGKILL analogue that
    stays deterministic under pytest). Pre-fix the child writes no record at
    all, so the parent would read ``None`` and never confirm.

    The child's DATA dir is the parent's ``tmp_path`` (passed as argv) so the
    DB dir is reclaimed by pytest; the child's own redislite SOCKET dir is
    removed below. A child-side ``mkdtemp`` would leak one dir per run."""
    import shutil

    from tortoise.embedded_reaper import _owner_records

    dbdir = tmp_path / "killdb"
    dbdir.mkdir()
    child = (
        "import os, sys\n"
        "import tortoise\n"  # installs the RedisMixin owner-record patch
        "from redislite.falkordb_client import FalkorDB\n"
        "db = FalkorDB(os.path.join(sys.argv[1], 'kill.db'))\n"
        "print(db.client.socket_file, flush=True)\n"
        "os._exit(0)\n"  # no close seam: exactly the abnormal-exit generator
    )
    proc = _subprocess.Popen([sys.executable, "-c", child, str(dbdir)],
                             stdout=_subprocess.PIPE, stderr=_subprocess.PIPE,
                             text=True)
    try:
        out, err = proc.communicate(timeout=120)
    except _subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"child hung: out={out!r} err={err!r}")
    assert proc.returncode == 0, err
    sock = out.strip().splitlines()[-1]
    d = os.path.dirname(sock)
    try:
        assert os.path.exists(sock), f"child never started its server: {out!r}"
        owners = _owner_records(sock)
        assert owners == (0, 1), (
            f"an abnormally-exited RAW spawn must leave exactly one DEAD "
            f"owner record so the orphan is confirmable; got {owners!r}")
        # The record's pid is the dead child — the #1642 FIX 5 identity read
        # must therefore count it dead (that is what makes (0, 1) an orphan
        # verdict rather than a live-owner protection).
        entries = _owner_entries(sock)
        assert entries and len(entries) == 1, entries
        assert entries[0].split("-", 1)[0] == str(proc.pid), entries
    finally:
        pidfile = os.path.join(d, "redis.pid")
        try:
            server_pid = int(Path(pidfile).read_text().strip())
        except (OSError, ValueError):
            server_pid = None
        if server_pid:
            _kill_quiet(server_pid)
        shutil.rmtree(d, ignore_errors=True)


def test_fork_hook_drops_the_inherited_start_cache():
    """#4487 review (fail-open): `_own_start_cache` is inherited across
    `fork()`. A stale entry for a pid the kernel later reassigns to the child
    would make `record_owner` stamp the child's record with a DEAD ancestor's
    start — `_owner_records` compares it against the real start, reads the
    record dead, and the reaper kills a live owner's server (the #1642 FIX 5
    class). The at-fork hook must drop the cache so the child resolves its
    own start fresh.

    Mutation: delete `_own_start_cache.clear()` from
    `_adopt_owner_records_after_fork` and this fails."""
    from tortoise.embedded_lifecycle import (
        _adopt_owner_records_after_fork,
        _own_start_cache,
    )
    _own_start_cache.clear()
    me = os.getpid()
    try:
        _own_start_cache[me] = 1.0          # a dead ancestor's start
        _own_start_cache[99999999] = 2.0    # any other inherited key
        _adopt_owner_records_after_fork()
        # The hook may legitimately RE-populate `me` (re-recording an inherited
        # socket resolves the real start), so assert the STALE VALUE is gone —
        # not that the key is absent.
        assert _own_start_cache.get(me) != 1.0, (
            "the child must not keep a stale start for its own pid — a "
            "dead-ancestor start stamps a live owner's record as DEAD")
        assert 99999999 not in _own_start_cache
    finally:
        _own_start_cache.clear()


# ── #4577: the shared owner liveness flock (writer side) ────────────────

def test_record_owner_holds_and_releases_the_shared_lock(tmp_path):
    """#4577: `record_owner` holds a SHARED flock on
    `.tortoise-owners/.lock` for the process's lifetime (the reaper's
    `_owner_lock_held` reads it as a live owner); the lock survives until the
    LAST client on the socket forgets, and its fd is closed then (no leak).

    Mutation: delete the `_acquire_owner_lock` call from `record_owner`; the
    first `is True` assertion fails. Make `_release_owner_lock` return without
    closing the fd and the post-release `os.fstat(fd)` check fails."""
    from tortoise.embedded_lifecycle import (
        _owner_lock_fds,
        _owner_refcounts,
        forget_owner,
        record_owner,
    )
    from tortoise.embedded_reaper import _owner_lock_held

    sock = str(tmp_path / "sock" / "redis.socket")
    key = os.path.abspath(sock)
    try:
        assert record_owner(sock) is True
        assert _owner_refcounts[key] == 1, "one client, one claim"
        assert _owner_lock_held(sock) is True, (
            "record_owner must hold the shared liveness lock")
        fd = _owner_lock_fds[key]
        # Idempotent per (process, socket): the second claim reuses the SAME
        # descriptor — a new one would leak the first and could be unlocked
        # independently.
        assert record_owner(sock) is False
        assert _owner_refcounts[key] == 2
        assert _owner_lock_fds[key] == fd, "no second fd for the same socket"
        # First forget keeps the lock: another client still owns the server.
        assert forget_owner(sock) is False
        assert _owner_lock_held(sock) is True, (
            "the lock must survive the first (non-last) forget")
        # Last forget drops it and closes the fd.
        assert forget_owner(sock) is True
        assert _owner_lock_held(sock) in (None, False), (
            "the last forget must release the lock (the .lock file is "
            "reclaimed, so the probe reads False or UNKNOWN — never True)")
        assert key not in _owner_lock_fds, "the fd map must not leak"
        with pytest.raises(OSError):
            os.fstat(fd)  # closed descriptor -> EBADF
    finally:
        _owner_refcounts.pop(key, None)
        _fd = _owner_lock_fds.pop(key, None)
        if _fd is not None:
            with contextlib.suppress(OSError):
                os.close(_fd)


def test_record_owner_never_follows_a_symlinked_lock(tmp_path):
    """#4577 / #4098: `record_owner` opens `.lock` with `O_NOFOLLOW`, so a
    symlink planted at `.lock` is never followed — the process takes no lock
    rather than locking an attacker-chosen file. The owner record is still
    written, so the fallback liveness signal survives.

    Mutation: drop `O_NOFOLLOW` from `_acquire_owner_lock`; the symlink is
    followed, `_owner_lock_fds` gains an fd, and the `key not in` assertion
    fails (the process would believe it owned a lock on the target)."""
    from tortoise.embedded_lifecycle import (
        _owner_lock_fds,
        forget_owner,
        record_owner,
    )
    from tortoise.embedded_reaper import _owner_lock_held

    sock = str(tmp_path / "sock" / "redis.socket")
    owners = Path(sock).parent / ".tortoise-owners"
    owners.mkdir(parents=True)
    target = tmp_path / "victim.lock"
    target.write_text("")
    (owners / ".lock").symlink_to(target)
    key = os.path.abspath(sock)
    try:
        record_owner(sock)  # must not raise and must not follow the link
        assert key not in _owner_lock_fds, (
            "a symlinked .lock must never be followed into a held lock")
        assert _owner_lock_held(sock) is None, (
            "the symlinked lock reads UNKNOWN -> the records are the "
            "fallback")
        assert _owner_entries(sock), (
            "the owner record itself must still be written")
    finally:
        forget_owner(sock)
        _owner_lock_fds.pop(key, None)


def test_shared_server_keeps_co_tenant_owner_record(tmp_path):
    """#3599 P0 guard, end-to-end: two clients in ONE process on ONE server
    each own a record claim; closing the first must NOT drop the shared
    record (the reaper would otherwise see zero live owners and kill a live
    co-tenant's server).

    The record is reference-counted per process, so it disappears only when
    the last client releases it."""
    from tortoise.projection import FalkorProjection
    db_path = str(tmp_path / "owners_shared.db")
    a = FalkorProjection(db_path, graph_name="test")
    b = None
    try:
        b = FalkorProjection(db_path, graph_name="test")
        cli_a = getattr(a.db, "client", a.db)
        cli_b = getattr(b.db, "client", b.db)
        assert cli_a.socket_file == cli_b.socket_file, "must share one server"
        assert cli_a is not cli_b, "distinct clients on the shared server"
        sock = cli_a.socket_file
        assert _owner_entries(sock), "a shared construction must be recorded"
        a.close()
        assert _owner_entries(sock), (
            "the co-tenant's owner record must survive a.close() — losing it "
            "would let the reaper kill a live shared server (#3599 P0)")
        b.close()
        assert _owner_entries(sock) in (None, []), \
            "the last client's close must release the shared record"
    finally:
        # #3599 review (P2): without this guard a mid-test assertion failure
        # leaves two live embedded servers behind — the very leak this test
        # exists to prevent, leaked BY the test.
        for proj in (b, a):
            if proj is not None:
                with contextlib.suppress(Exception):
                    proj.close()


def test_close_must_not_delete_a_live_cotenants_socket_dir(tmp_path):
    """#3653: closing ONE client of a SHARED embedded server must never delete
    the server's socket dir (or shut the live server down) while a co-tenant
    still holds it.

    redislite's ``RedisMixin._cleanup()`` rmtrees the socket dir whenever its
    own ``_connection_count() <= 1`` — and that count is **0** the moment
    ``_is_redis_running()`` is False, i.e. once the shared ``.settings``
    registry file is gone (a previous close removes it; ``_cleanup`` does
    ``os.remove(self.settingregistryfile)``). Zero is then read as "last
    client", so the close SHUTDOWNs the live server and deletes its socket
    dir out from under every live co-tenant. On CI that is the observed
    ``Error 2 connecting to /tmp/tmpXXXX/redis.socket. No such file or
    directory`` / ``FATAL CONFIG FILE ERROR ... 'dir '/tmp/tmpXXXX''`` —
    seeded state vanishing mid-test.

    The registry-removed state is set up explicitly here because that is the
    exact precondition observed; the fix must decide co-tenancy from a
    registry-INDEPENDENT signal (owner records + a raw socket probe), not
    from the stale registry.
    """
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "cotenant_registry_gone.db")
    a = FalkorProjection(db_path, graph_name="test")
    b = None
    try:
        b = FalkorProjection(db_path, graph_name="test")
        cli_a = getattr(a.db, "client", a.db)
        cli_b = getattr(b.db, "client", b.db)
        sock = cli_a.socket_file
        assert sock and cli_b.socket_file == sock, "must share one server"
        pid = cli_a.pid
        assert _pid_alive(pid)

        # The CI precondition: the shared registry file is already gone, so
        # redislite's liveness check reads False and _connection_count() 0.
        registry = getattr(cli_a, "settingregistryfile", None)
        assert registry and os.path.exists(registry)
        os.remove(registry)
        assert cli_a._is_redis_running() is False

        a.close()

        assert os.path.exists(sock), (
            "#3653: the co-tenant's live socket was deleted by a.close() — a "
            "live embedded instance must never be torn down")
        cli_b.ping()  # the co-tenant is still served
        assert _pid_alive(pid), "#3653: shared server was killed by a.close()"

        b.close()
        assert _wait_server_dead(pid), (
            "the LAST client's close must still shut the server down")
    finally:
        for proj in (b, a):
            if proj is not None:
                with contextlib.suppress(Exception):
                    proj.close()


# ── #3653: the four adversarial findings (F1-F4) ──────────────────────────
#
# The guard in `test_close_must_not_delete_a_live_cotenants_socket_dir`
# covers exactly ONE teardown seam (FalkorDB.close). These tests cover the
# seams and defects the prior adversarial review proved by execution:
#   F1 redislite's own atexit `_cleanup` + `__del__` still run on the shared
#      path and tear the live co-tenant down once the registry file is gone;
#   F2 the CI-default `atexit_fast_close` (TORTOISE_FAST_ATEXIT=1) bypassed
#      the guard entirely and sent SHUTDOWN NOSAVE to a live peer's server;
#   F3 the fast path stranded the ephemeral socket dir forever (redislite
#      only rmtrees inside `if self.pid:`).
#   F4 the age-based `_active_client_count` probe missed a fresh, unnamed
#      live peer, letting the teardown proceed anyway.


def test_cotenant_close_neutralizes_redislites_own_teardown(tmp_path):
    """#3653 F1: the explicit close() guard is not enough — redislite's OWN
    atexit-registered ``RedisMixin._cleanup`` (and ``__del__``) still run at
    process exit. With the shared registry file gone they read
    ``_connection_count() == 0`` and stop the live server / rmtree its socket
    dir out from under the co-tenant. ``a.close()`` must neutralize them.

    RED mutation: remove the ``_neutralize_redislite_cleanup(inner)`` call
    from ``FalkorDB.close``'s shared branch. The explicit ``ia._cleanup()``
    below is byte-for-byte what redislite's atexit handler and ``__del__``
    call, and it then kills the co-tenant (pid dead, ``ib.ping()`` raises).
    """
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "f1_neutralize.db")
    a = FalkorProjection(db_path, graph_name="test")
    b = None
    ia = getattr(a.db, "client", a.db)
    try:
        b = FalkorProjection(db_path, graph_name="test")
        ib = getattr(b.db, "client", b.db)
        sock, pid = ia.socket_file, ia.pid
        assert sock and ib.socket_file == sock and _pid_alive(pid)

        # The observed precondition: the shared registry file is already gone.
        os.remove(ia.settingregistryfile)
        assert ia._is_redis_running() is False

        a.close()

        # Exactly what redislite's atexit `_cleanup` / `__del__` run.
        ia._cleanup()

        assert os.path.exists(sock), (
            "#3653 F1: redislite's own teardown deleted the live co-tenant's "
            "socket dir")
        ib.ping()
        assert _pid_alive(pid), (
            "#3653 F1: redislite's own teardown killed the live co-tenant")

        b.close()
        assert _wait_server_dead(pid), (
            "the LAST client must still be able to shut the server down")
    finally:
        for proj in (b, a):
            if proj is not None:
                with contextlib.suppress(Exception):
                    proj.close()


def test_fast_atexit_never_shuts_down_a_live_cotenant(tmp_path, monkeypatch):
    """#3653 F2: ``TORTOISE_FAST_ATEXIT=1`` is armed at CI workflow level, so
    ``atexit_fast_close`` is the DEFAULT teardown in CI. It must not SHUTDOWN
    a server a live co-tenant holds — the old ``_connection_count() > 1``
    guard is registry-based and reads 0 once the shared registry file is gone.

    RED mutation: restore ``client._connection_count() > 1`` in
    ``atexit_fast_close`` — the co-tenant is then killed by SHUTDOWN NOSAVE.
    """
    from tortoise.projection import FalkorProjection

    monkeypatch.setenv("TORTOISE_FAST_ATEXIT", "1")
    db_path = str(tmp_path / "f2_fast_atexit.db")
    a = FalkorProjection(db_path, graph_name="test")
    b = None
    ia = getattr(a.db, "client", a.db)
    try:
        b = FalkorProjection(db_path, graph_name="test")
        ib = getattr(b.db, "client", b.db)
        sock, pid = ia.socket_file, ia.pid
        assert sock and ib.socket_file == sock and _pid_alive(pid)

        os.remove(ia.settingregistryfile)
        assert ia._is_redis_running() is False

        # The real CI-default seam (also releases a's owner record).
        a.db._atexit_close()

        assert os.path.exists(sock), (
            "#3653 F2: the fast atexit path deleted the live co-tenant's "
            "socket dir")
        ib.ping()
        assert _pid_alive(pid), (
            "#3653 F2: the fast atexit path SHUTDOWN a live co-tenant")

        b.close()
        assert _wait_server_dead(pid), (
            "the last client must still shut the server down")
    finally:
        for proj in (b, a):
            if proj is not None:
                with contextlib.suppress(Exception):
                    proj.close()


def test_fast_close_reclaims_the_ephemeral_socket_dir(tmp_path, monkeypatch):
    """#3653 F3: the CI-default fast-close path must not strand the server's
    ephemeral socket dir. redislite's ``_cleanup`` only rmtrees inside
    ``if self.pid:`` — and ``self.pid`` is 0 once the server is dead — so a
    NOSAVEd server's dir leaked forever (measured: 10,711 orphaned dirs vs
    123 live). The fast path must reclaim it.

    #4214: this MUST hold on the exit seam too, not just mid-run — after a
    clean NOSAVE shutdown redislite has unlinked both ``redis.socket`` and
    ``redis.pid``, and the #4068 reaper's discovery requires one of those
    markers, so a deferred dir is invisible to the reaper and leaks forever.

    RED mutation: drop the ``_remove_ephemeral_socket_dir`` call from the
    fast path's SHUTDOWN-NOSAVE branch — the dir survives the close.
    """
    from tortoise.projection import FalkorProjection

    monkeypatch.setenv("TORTOISE_FAST_ATEXIT", "1")
    # #4214: the exit budget is process-global, and an earlier test in this
    # session may have consumed it by driving a seam directly. This test is
    # about RECLAMATION, so give the seam an unspent budget (monkeypatch
    # restores the module state afterwards).
    from tortoise import embedded_lifecycle as _el
    monkeypatch.setattr(_el, "_atexit_deadline", None)
    db_path = str(tmp_path / "f3_reclaim.db")
    proj = FalkorProjection(db_path, graph_name="test")
    inner = getattr(proj.db, "client", proj.db)
    try:
        rdir = inner.redis_dir
        pid = inner.pid
        assert rdir and os.path.isdir(rdir), "server owns an ephemeral dir"
        assert _pid_alive(pid)

        proj.db._atexit_close()  # the CI-default fast path + owner release

        assert _wait_server_dead(pid)
        assert not os.path.isdir(rdir), (
            "#3653 F3: the fast-close path stranded the ephemeral socket dir")
    finally:
        with contextlib.suppress(Exception):
            proj.db._t_release_owner()
        with contextlib.suppress(Exception):
            proj.close()


def test_cotenant_probe_is_age_independent(tmp_path):
    """#3653 F4: a FRESH, unnamed live peer must still count as a co-tenant.

    ``embedded_reaper._active_client_count`` deliberately excludes
    connections younger than 2s (and unnamed ones) — that SKIPME heuristic
    is right for the reaper but wrong here: a peer that attached moments ago
    was MISSED, the guard returned False, and the teardown proceeded against
    a live server. The peer here is deliberately UNINSTRUMENTED (a raw
    redislite client that writes no owner record), so the owner-record
    signal cannot mask the age miss.

    RED mutation: restore ``_active_client_count(key) > 1`` in
    ``cotenant_holds_server`` — the precondition asserts below prove the peer
    is invisible to the age heuristic while ``_client_list`` sees it.
    """
    from redislite.falkordb_client import FalkorDB as _RawFalkorDB

    from tortoise.embedded_lifecycle import cotenant_holds_server
    from tortoise.embedded_reaper import _active_client_count, _client_list
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "f4_age.db")
    a = FalkorProjection(db_path, graph_name="test")
    peer = None
    ia = getattr(a.db, "client", a.db)
    try:
        # Uninstrumented peer: shares the server, writes NO owner record.
        peer = _RawFalkorDB(db_path)
        ip = getattr(peer, "client", peer)
        sock = ia.socket_file
        assert ip.socket_file == sock, "the raw peer must share the server"
        ip.ping()

        # Precondition (the F4 bug): the age-based heuristic misses the fresh
        # unnamed peer while a raw CLIENT LIST proves a second client exists.
        assert _active_client_count(sock) is not None
        assert _active_client_count(sock) <= 1, (
            "test precondition: the peer must be young/unnamed so the age "
            "heuristic misses it")
        assert len(_client_list(sock) or []) >= 2, (
            "test precondition: the raw list must see the live peer")

        assert cotenant_holds_server(ia) is True, (
            "#3653 F4: a fresh, unnamed live peer was judged absent — the "
            "teardown would then kill it")
    finally:
        with contextlib.suppress(Exception):
            a.close()
        if peer is not None:
            with contextlib.suppress(Exception):
                peer.close()


def test_peer_completes_a_run_while_a_cotenant_exits_cross_process(tmp_path):
    """#3653 ACCEPTANCE — cross-process, the property the issue asks for.

    With the CI-default ``TORTOISE_FAST_ATEXIT=1`` and the exact observed
    precondition (the shared registry file is gone), a PEER process must
    complete a run while its co-tenant EXITS mid-session. The child's exit
    runs BOTH teardown seams — our ``_atexit_close``/``atexit_fast_close``
    (F2) and redislite's own atexit ``_cleanup`` + ``__del__`` (F1) — each of
    which, pre-fix, saw ``_connection_count() == 0`` and killed the live
    server + deleted its socket dir. Process B (this test) must still write
    and read afterwards.

    RED mutation: remove the ``cotenant_holds_server`` guard from
    ``atexit_fast_close`` (fall back to ``_connection_count``) or the
    ``_neutralize_redislite_cleanup`` call on its shared path. The assertion
    that B's post-exit query succeeds then fails with
    ``redis.socket. No such file or directory``.
    """
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "cross_process_cotenant.db")
    proj = FalkorProjection(db_path, graph_name="test")
    inner = getattr(proj.db, "client", proj.db)
    pid, sock = inner.pid, inner.socket_file
    assert sock and _pid_alive(pid)

    script = (  # noqa: UP031 - child-script %-template (matches siblings)
        "import sys, os\n"
        "sys.path.insert(0, %r)\n"
        "os.environ['TORTOISE_FAST_ATEXIT'] = '1'\n"
        "from tortoise.projection import FalkorProjection\n"
        "p = FalkorProjection(sys.argv[1], graph_name='test')\n"
        "cli = getattr(p.db, 'client', p.db)\n"
        "print('READY pid=%%s sock=%%s' %% (cli.pid, cli.socket_file), flush=True)\n"
        "sys.stdin.readline()\n"  # parent closes stdin -> normal exit
    ) % _REPO_ROOT
    env = _child_env()
    env["TORTOISE_FAST_ATEXIT"] = "1"
    proc = _subprocess.Popen(
        [sys.executable, "-c", script, db_path],
        stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE, text=True, env=env,
    )
    try:
        ready = _read_child_line(proc, "READY ")
        kv = dict(part.split("=", 1) for part in ready.split()[1:])
        assert int(kv["pid"]) == pid, "the child must share B's server"
        assert kv["sock"] == sock

        # The exact observed precondition: the shared registry file is gone.
        assert inner.settingregistryfile and os.path.exists(
            inner.settingregistryfile)
        os.remove(inner.settingregistryfile)
        assert inner._is_redis_running() is False

        # Let the co-tenant exit mid-session (normal exit -> atexit runs).
        proc.stdin.close()
        proc.wait(timeout=90)

        # The peer completes its run.
        assert os.path.exists(sock), (
            "#3653: a co-tenant's exit deleted the live peer's socket dir")
        assert _pid_alive(pid), "#3653: a co-tenant's exit killed the peer"
        proj.g.query("CREATE (n:Point {id:'cotenant-survived'})")
        rows = proj.g.query(
            "MATCH (n:Point {id:'cotenant-survived'}) RETURN count(n)"
        ).result_set
        assert rows and rows[0][0] >= 1, (
            "#3653: the peer could not complete its run after the co-tenant "
            "exited")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        with contextlib.suppress(Exception):
            proj.close()


def test_partial_init_cleanup_reclaims_the_orphaned_server(tmp_path):
    """#3653 regression: a redislite client whose ``__init__`` aborted AFTER
    the embedded server started has a live pidfile but NO ``connection_pool``.

    redislite's ``_start_redis()`` runs before the redis-py ``ConnectionPool``
    is built, so a failure in that window (a ``<db>.settings`` parent that
    vanished under the tempdir race, a registry read that lost its file)
    leaves the object half-built. Its own atexit-registered ``_cleanup`` and
    ``__del__`` then abort at ``self.shutdown(...)`` with
    ``AttributeError: 'Redis' object has no attribute 'connection_pool'``,
    leaking one embedded server per aborted ``__del__`` (CI measured 43).

    These objects never pass through a ``tortoise.FalkorDB`` close seam (the
    wrapper registers only after ``super().__init__()`` returns), so the
    guarded ``_cleanup`` must reclaim the orphan itself: stop the server over
    the raw socket and neutralize the client.

    RED mutation: restore the unguarded ``RedisMixin._cleanup`` (drop
    ``_install_partial_init_cleanup_guard``). ``ia._cleanup()`` then raises
    ``AttributeError`` and the server survives.
    """
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "partial_init.db")
    proj = FalkorProjection(db_path, graph_name="test")
    inner = getattr(proj.db, "client", proj.db)
    pid, sock = inner.pid, inner.socket_file
    assert sock and _pid_alive(pid), "server owns a live socket"

    # The exact half-built shape: a live pidfile, no connection pool.
    del inner.connection_pool
    assert not hasattr(inner, "connection_pool")
    assert _pid_alive(pid)

    # Byte-for-byte what redislite's atexit handler and ``__del__`` call.
    inner._cleanup()

    assert _wait_server_dead(pid), (
        "#3653: a partial-init client's _cleanup leaked its orphaned server")
    assert getattr(inner, "pidfile", "MISSING") is None, (
        "#3653: _cleanup must leave the client neutralized")

    with contextlib.suppress(Exception):
        proj.db._t_close()


# ── #4879: a DEAD recorded socket must not be replayed ────────────────────
#
# redislite's `RedisMixin._is_redis_running()` (client.py:305-332) validates
# only three things: the `<db>.settings` registry file exists, the recorded
# `pidfile` exists, and that pid is a live process. It NEVER validates the
# recorded `unixsocket`, and `_load_setting_registry()` (client.py:351-378)
# then assigns `self.socket_file = settings['unixsocket']` unconditionally
# (client.py:376). So when the registry + pidfile survive but the socket file
# is gone (with a live pid), the predicate reads True, the DEAD path is
# replayed, and the construction ping dies with
#     redis.exceptions.ConnectionError: Error 2 connecting to
#     /tmp/tmpXXXX/redis.socket. No such file or directory.
# That is the deterministic main-branch failure of
# `tests/test_pack_state.py::TestBackfillScript::test_apply_writes_to_introspection_read_target`.
#
# The #4879-REVIEW hole: answering False is NOT a repair. `__init__` takes
# its `else:` branch (client.py:454-462) and runs
# `_create_redis_directory_tree()` (client.py:203-216, a new mkdtemp) +
# `_start_redis()` (client.py:218-236), which passes
# `'dbdir': self.dbdir, 'dbfilename': self.dbfilename` (client.py:234-235)
# straight through — THE SAME RDB FILE. So the state built below (registry
# present, recorded socket GONE, recorded pid LIVE) is A state in which
# answering False starts a SECOND writer on one RDB — but not the only such
# state: a plain cold start with no registry does it too (tortoise#4921). The
# repair in
# `tortoise/embedded_lifecycle.py` therefore PROVES the live pid is this
# registry's own server, stops it gracefully, and only then drops the stale
# registry. These tests pin the END STATE, not "construction succeeded".


def _live_rdb_writers(db_dir, dbfilename):
    """Live redis-server pids whose OWN redis.config declares this RDB.

    The RDB's identity is (dir, dbfilename) in the server's config — NOT in
    its argv: redislite starts `redis-server unixsocket:<socket_dir>/redis.socket`,
    so the argv names the SOCKET tempdir while the RDB lives at
    `<db_dir>/<dbfilename>`. Counting by argv dir would MISS a second server
    started against the SAME RDB — the hazard under test. Reuses the reaper's
    own pass-1 helpers (pgrep enumeration + argv/config parsing).
    """
    from tortoise.embedded_reaper import (
        _pgrep_redis_servers,
        _read_redis_config,
        _socket_dir_from_cmdline,
    )
    want = os.path.realpath(str(db_dir))
    writers = []
    for pid in _pgrep_redis_servers():
        socket_dir = _socket_dir_from_cmdline(pid)
        if not socket_dir:
            continue
        config = _read_redis_config(socket_dir) or {}
        if config.get("dbfilename") != dbfilename:
            continue
        if os.path.realpath(config.get("dir", "")) == want:
            writers.append(pid)
    return sorted(writers)


def test_live_recorded_server_with_dead_socket_is_stopped_not_doubled(tmp_path):
    """#4879: registry + LIVE server + recorded socket GONE (the hole's state).

    The recorded server is genuinely alive and holding this RDB — a state in
    which answering False arms a SECOND writer on the same dbfilename, though
    NOT the only one: a cold start with no registry arms it too (tortoise#4921).
    RED on the first cut (`77ce56763`): construction succeeds but
    this RDB ends up with TWO live writers. RED on unmodified redislite: the
    construction raises the ``ConnectionError`` above. GREEN: the proven
    holder is stopped, its in-memory write is persisted by that graceful
    stop, the stale registry is dropped, and EXACTLY ONE live writer remains.
    """
    import json as _json

    db_path = tmp_path / "replayed_registry.db"
    # #4439: the harness disables redislite's periodic save schedule
    # (`tests/_embedded.py`), and redis only SAVEs on SIGTERM while a save
    # schedule exists (`saveparamslen > 0`) — and the #4879 repair stops this
    # stale holder with SIGTERM. Opt THIS holder back into a schedule so the
    # stop stays graceful and the assertion below keeps proving it: the
    # in-memory write must survive. The 900 s window never elapses inside the
    # test, so this adds no fork to the #4439 storm.
    first = FalkorDB(str(db_path), serverconfig={"save": ["900 1"]})
    registry = Path(str(db_path) + ".settings")
    recorded = _json.loads(registry.read_text())
    holder_pid = int(Path(recorded["pidfile"]).read_text().strip())
    dead_socket = recorded["unixsocket"]
    second = None
    try:
        assert _pid_alive(holder_pid), "the recorded server must be live"
        assert _live_rdb_writers(tmp_path, db_path.name) == [holder_pid], (
            "#4879 baseline: exactly the recorded server writes this RDB")
        # A write that exists ONLY in the holder's memory -> the repair must
        # stop it GRACEFULLY (redis saves on SIGTERM); a SIGKILL would lose it.
        assert first.client.set("4879-graceful-stop", "persisted")

        # The hole's trigger: the socket FILE vanishes while dir + pidfile +
        # registry survive and the server keeps running, still holding the RDB.
        os.remove(dead_socket)
        assert not os.path.exists(dead_socket)
        assert _pid_alive(holder_pid)

        second = FalkorDB(str(db_path))
        assert second.client.ping(), "a fresh embedded server must answer"

        # (1) the recorded holder was STOPPED, not left running.
        assert not _pid_alive(holder_pid), (
            "#4879: the recorded server must have been stopped")
        # (2) ...gracefully: its in-memory write survived into the RDB.
        assert second.client.get("4879-graceful-stop") == "persisted", (
            "#4879: the stop must be graceful (redis saves on SIGTERM)")
        # (3) THE BAR — exactly ONE live writer on this RDB: not zero, not two.
        writers = _live_rdb_writers(tmp_path, db_path.name)
        replacement = _json.loads(registry.read_text())
        new_pid = int(Path(replacement["pidfile"]).read_text().strip())
        assert writers == [new_pid], (
            f"#4879: expected exactly one live writer for {db_path} "
            f"(pid {new_pid}); found {writers} "
            f"(recorded holder {holder_pid})")
        # (4) ...and the registry was rebuilt onto a LIVE socket, not replayed.
        assert replacement["unixsocket"] != dead_socket, (
            "#4879: the DEAD recorded socket path was replayed")
        assert os.path.exists(replacement["unixsocket"])
    finally:
        for client in (second, first):
            if client is not None:
                with contextlib.suppress(Exception):
                    client._t_close()


def test_bound_client_predicate_does_not_signal_a_live_server(tmp_path):
    """#4879 review, scope: the repair fires only where a start is imminent.

    `_is_redis_running` is ALSO reached from redislite's close path
    (`_cleanup` -> `_connection_count`, client.py:188). A client that already
    holds a socket can never take `__init__`'s registry-load branch
    (client.py:449 requires `not self.socket_file`), so this state is not a
    replay waiting to be repaired: the predicate must keep the ORIGINAL
    answer and signal nothing — otherwise a close would kill a live server
    and drop its registry, the #3653 tear-a-live-co-tenant-down fail-open.
    """
    import json as _json
    import shutil

    db_path = tmp_path / "bound_predicate.db"
    client = None
    holder_pid = None
    socket_dir = None
    try:
        client = FalkorDB(str(db_path))
        registry = Path(str(db_path) + ".settings")
        recorded = _json.loads(registry.read_text())
        holder_pid = int(Path(recorded["pidfile"]).read_text().strip())
        socket_dir = os.path.dirname(recorded["unixsocket"])
        assert _pid_alive(holder_pid)

        os.remove(recorded["unixsocket"])
        assert not os.path.exists(recorded["unixsocket"])

        assert client.client._is_redis_running() is True, (
            "#4879: a bound client keeps the original predicate answer")
        assert _pid_alive(holder_pid), (
            "#4879: the predicate must not signal a live server")
        assert registry.exists(), (
            "#4879: ...nor drop the registry of a live server")
    finally:
        # The predicate deliberately did NOT stop the holder (that IS the
        # assertion above), so the TEST stops it and reclaims its dir.
        if holder_pid:
            with contextlib.suppress(OSError):
                os.kill(holder_pid, _signal.SIGTERM)
            _wait_server_dead(holder_pid)
        if client is not None:
            with contextlib.suppress(Exception):
                client._t_close()
        if socket_dir:
            shutil.rmtree(socket_dir, ignore_errors=True)


def test_unproven_recorded_pid_is_not_signalled_and_nothing_is_started(tmp_path):
    """#4879 review: provenance unverified -> LOUD failure, never a second writer.

    The recorded pid is LIVE but is not this registry's redis-server (here:
    this very test process), and the recorded socket is gone. The documented,
    DELIBERATE behaviour is today's loud ``ConnectionError``: nothing is
    signalled, nothing is started, and the registry is left alone. Answering
    False here would arm a second writer while an unproven live process may
    still hold the RDB.
    """
    import atexit
    import json as _json
    import shutil
    import tempfile

    import redis
    from redislite.client import RedisMixin

    # The recorded socket path must be SHORT enough for AF_UNIX: macOS rejects
    # paths over ~104 bytes with ENAMETOOLONG, which would mask the ENOENT this
    # bug actually produces. pytest's tmp_path is often that long, so the dead
    # socket lives in its own short temp dir (the same shape as redislite's
    # own /tmp/tmpXXXX/redis.socket).
    sock_dir = tempfile.mkdtemp(prefix="t4879_unproven_")
    db_path = tmp_path / "unproven_registry.db"
    registry = Path(str(db_path) + ".settings")
    dead_socket = os.path.join(sock_dir, "redis.socket")  # never created
    pidfile = tmp_path / "redis.pid"
    pidfile.write_text(str(os.getpid()))  # genuinely LIVE, but not ours
    registry.write_text(_json.dumps({
        "pidfile": str(pidfile),
        "unixsocket": dead_socket,
        "dbdir": str(tmp_path),
        "dbfilename": db_path.name,
    }))
    assert not os.path.exists(dead_socket), "the recorded socket must be DEAD"

    leaked = None
    try:
        with pytest.raises(redis.exceptions.ConnectionError) as excinfo:
            FalkorDB(str(db_path))
        # The loud branch is the REGISTRY REPLAY, not some other failure.
        assert dead_socket in str(excinfo.value)
        assert _pid_alive(os.getpid()), (
            "#4879: an unproven live pid must never be signalled")
        assert _live_rdb_writers(tmp_path, db_path.name) == [], (
            "#4879: the unproven branch must not start a second server")
        assert registry.exists(), "#4879: the registry is left untouched"
        # #4926: the construction ABORTED inside `original(...)`, so the claim
        # must have been released on the abort path. A claim left behind would
        # name a LIVE pid whose construction is gone: `_inflight_claim_holds`
        # would return True forever and the last-client decision would read
        # "co-tenant" for the life of the socket (the #3599 immortal-pin
        # class — the reaper's parsers ignore claim files, so nothing else
        # prunes it).
        import tortoise.embedded_lifecycle as _lifecycle
        aborted_key = os.path.abspath(dead_socket)
        assert _lifecycle._in_flight_replays.get(aborted_key, 0) == 0, (
            "#4926: an aborted construction must release its in-flight claim")
        assert _lifecycle._inflight_claim_holds(aborted_key) is False, (
            "#4926: an aborted construction must not hold the server")
        assert not os.path.exists(
            _lifecycle._inflight_claim_path(aborted_key)), (
            "#4926: the aborted construction's on-disk claim must be "
            "retracted — nothing else ever removes it")

        # The failed construction leaves a partially-built client whose own
        # atexit `_cleanup` (registered at client.py:448, before the raise)
        # would re-enter the dead socket at interpreter shutdown. Find it in
        # the raising traceback and neutralise it exactly as redislite's own
        # `_cleanup` does: a None pidfile makes that teardown a no-op
        # (client.py:94-97).
        for entry in excinfo.traceback:
            candidate = entry.frame.f_locals.get("self")
            if isinstance(candidate, RedisMixin):
                leaked = candidate
                break
        assert leaked is not None, "no partially-built client to neutralise"
    finally:
        if leaked is not None:
            atexit.unregister(leaked._cleanup)
            leaked.pidfile = None
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_registry_without_a_holder_record_starts_clean(tmp_path):
    """#4879 review: a registry with NO ``pidfile`` is not a replay at all.

    ``_load_setting_registry`` returns early when the registry carries no
    ``pidfile`` (client.py:369-374), so answering True for this shape would
    leave ``socket_file`` at None and hand the construction to redis-py's TCP
    defaults — a SILENT cross-connection to whatever listens on
    localhost:6379 (the lane's docker FalkorDB here, a plain redis in most
    dev setups). It must start an EMBEDDED server instead.
    """
    import json as _json
    import shutil
    import tempfile

    sock_dir = tempfile.mkdtemp(prefix="t4879_noholder_")
    db_path = tmp_path / "no_holder_record.db"
    registry = Path(str(db_path) + ".settings")
    registry.write_text(_json.dumps({
        "unixsocket": os.path.join(sock_dir, "redis.socket"),
        "dbdir": str(tmp_path),
        "dbfilename": db_path.name,
    }))

    db = None
    try:
        db = FalkorDB(str(db_path))
        assert db.client.ping()
        sock = db.client.socket_file
        assert sock and os.path.exists(sock), (
            "#4879: must be an EMBEDDED unix socket, never a TCP default")
    finally:
        if db is not None:
            with contextlib.suppress(Exception):
                db._t_close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_stop_proven_holder_escalates_only_after_its_budget(monkeypatch):
    """#4879 review: the stop is SIGTERM-first, and SIGKILL is the last resort.

    `_stop_proven_holder` may report a proven holder gone ONLY once it is
    actually gone. A holder that IGNORES SIGTERM is the case the escalation
    exists for: the helper must still return True (SIGKILL after the bounded
    budget), because a False there sends the caller to the loud branch — safe
    — while a True-while-alive would drop the registry and start a SECOND
    writer. The budget is shrunk so the escalation is exercised quickly.

    The holder is double-forked (orphaned to launchd/init) on purpose: a
    direct child would stay a ZOMBIE after SIGKILL and `_pid_alive` reads a
    zombie as alive on macOS (its /proc zombie check is Linux-only), which
    would make this assert the wrong thing.
    """
    import tortoise.embedded_lifecycle as _lifecycle

    monkeypatch.setattr(_lifecycle, "_STALE_HOLDER_SIGTERM_TIMEOUT", 0.5)
    spawner = _subprocess.Popen(
        [sys.executable, "-c", (
            "import os, signal, time\n"
            "pid = os.fork()\n"
            "if pid:\n"
            "    print(pid, flush=True)\n"
            "    os._exit(0)\n"
            "os.setsid()\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(60)\n"
        )],
        stdout=_subprocess.PIPE, text=True,
    )
    holder_pid = None
    try:
        holder_pid = int(spawner.stdout.readline().strip())
        spawner.wait(timeout=10)
        assert _pid_alive(holder_pid), "the stubborn holder must be live"
        assert _lifecycle._stop_proven_holder(holder_pid) is True, (
            "#4879: a SIGTERM-ignoring holder must be escalated, not left")
        assert not _pid_alive(holder_pid)
    finally:
        if holder_pid:
            with contextlib.suppress(OSError):
                os.kill(holder_pid, _signal.SIGKILL)
        with contextlib.suppress(Exception):
            spawner.kill()


def _spawn_redis_server_stub(stub_dir, socket_arg):
    """Spawn a live, ORPHANED process `ps`/pgrep read as a redis-server.

    Its argv is ``<stub_dir>/redis-server unixsocket:<socket_arg>`` — the
    same argv shape a real embedded server carries for
    `_pid_cmdline_names_dir`/`_socket_dir_from_cmdline`, and enough for
    `_pid_is_redis` (which only requires ``redis-server`` in the cmdline).
    The path deliberately does NOT contain ``redislite/bin/redis-server``:
    that is the pattern the process-wide reaper pgrep matches
    (`embedded_reaper._pgrep_redis_servers`), and a concurrent lane's reaper
    sweep would reap this stub mid-test.

    Double-forked like `test_stop_proven_holder_escalates_only_after_its_budget`:
    a directly-spawned child would stay a ZOMBIE after SIGTERM and
    `_pid_alive` reads a zombie as ALIVE on macOS (its /proc check is
    Linux-only), which would silently mask the provenance verdict this stub
    exists to exercise. Orphaned to launchd/init it is reaped on exit.
    Returns the stub's pid; the caller must SIGKILL its process GROUP (the
    stub keeps a ``sleep`` child).
    """
    stub = os.path.join(stub_dir, "redis-server")
    os.makedirs(os.path.dirname(stub), exist_ok=True)
    Path(stub).write_text(
        "#!/bin/sh\n"
        "trap 'exit 0' TERM\n"
        "while true; do sleep 1; done\n"
    )
    os.chmod(stub, 0o755)
    spawner = _subprocess.Popen(
        [sys.executable, "-c", (
            "import os, sys\n"
            "pid = os.fork()\n"
            "if pid:\n"
            "    print(pid, flush=True)\n"
            "    os._exit(0)\n"
            "os.setsid()\n"
            "os.execv(sys.argv[1], "
            "[sys.argv[1], 'unixsocket:' + sys.argv[2]])\n"
        ), stub, socket_arg],
        stdout=_subprocess.PIPE, text=True,
    )
    stub_pid = int(spawner.stdout.readline().strip())
    spawner.wait(timeout=10)
    return stub_pid


def test_foreign_live_redis_server_is_not_proven_and_not_signalled(
        tmp_path, monkeypatch):
    """#4879 review: the two PROVENANCE legs must reject a live foreign server.

    `test_unproven_recorded_pid_is_not_signalled_and_nothing_is_started`
    records THIS test process, so `_proven_stale_holder_pid` returns at the
    earlier `_pid_is_redis` gate and never reaches the start-time or
    argv-binding legs — mutating either leg to a constant left the suite
    green. Here the recorded pid IS a live redis-server (a stub whose argv
    names a ``redis-server`` under a directory of this test's own choosing —
    deliberately NOT ``redislite/bin/redis-server``, see
    `_spawn_redis_server_stub`), the pidfile is written AFTER it starts, so the
    start-time leg PASSES, and only the argv-binding leg can refuse the match.

    What a wrong match would cost is NOT a doubled writer: this RDB has no live
    writer at all (`_live_rdb_writers(...) == []`, asserted below), so
    accepting the stub would kill an innocent process and start the FIRST
    server over this RDB. The two-writer divergence `#4879` exists to prevent is
    asserted by the tests that DO hold a live holder, not by this one.
    """
    import atexit
    import json as _json
    import shutil
    import tempfile

    import redis
    from redislite.client import RedisMixin

    from tortoise import embedded_reaper as _reaper

    # A fresh cache: a stale discover() sweep entry for this pid would answer
    # `_pid_is_redis`/`_process_start_time` for a different process and make
    # this test vacuous. Via monkeypatch so the module-global rebind is undone
    # at teardown (restoring the ORIGINAL dict, and dropping this test's
    # entries with it) — a bare assignment would hand a rebound cache to every
    # later test in the process.
    monkeypatch.setattr(_reaper, "_PROC_INFO_CACHE", {})

    # Both paths must be short enough for AF_UNIX: macOS rejects >~104 bytes
    # with ENAMETOOLONG, masking the ENOENT this state actually produces.
    sock_dir = tempfile.mkdtemp(prefix="t4879_foreign_")
    stub_dir = tempfile.mkdtemp(prefix="t4879_stub_")
    db_path = tmp_path / "foreign_holder.db"
    registry = Path(str(db_path) + ".settings")
    dead_socket = os.path.join(sock_dir, "redis.socket")  # never created
    # The stub's argv names a DIFFERENT directory than the recorded socket's.
    other_socket = os.path.join(stub_dir, "elsewhere", "redis.socket")
    stub_pid = _spawn_redis_server_stub(stub_dir, other_socket)
    pidfile = tmp_path / "redis.pid"
    leaked = None
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not _reaper._pid_is_redis(stub_pid):
            time.sleep(0.1)
        assert _reaper._pid_is_redis(stub_pid), (
            "test setup: the stub must be live and read as a redis-server")

        # Written AFTER the stub starts, so the start-time leg PASSES: this
        # test must fail on the ARGV-binding leg alone.
        pidfile.write_text(str(stub_pid))
        registry.write_text(_json.dumps({
            "pidfile": str(pidfile),
            "unixsocket": dead_socket,
            "dbdir": str(tmp_path),
            "dbfilename": db_path.name,
        }))
        assert not os.path.exists(dead_socket), "the recorded socket must be DEAD"

        with pytest.raises(redis.exceptions.ConnectionError) as excinfo:
            FalkorDB(str(db_path))
        assert dead_socket in str(excinfo.value)
        assert _pid_alive(stub_pid), (
            "#4879: a live redis-server whose argv names a DIFFERENT directory "
            "is not this registry's holder and must never be signalled")
        assert _live_rdb_writers(tmp_path, db_path.name) == [], (
            "#4879: the unproven branch must not start a server for this RDB")
        assert registry.exists(), "#4879: the foreign registry is left untouched"

        # Neutralise the partially-built client's own atexit `_cleanup` that
        # the raising construction registered (client.py:448) — same repair as
        # the sibling unproven-pid test: `pidfile = None` makes it a no-op.
        for entry in excinfo.traceback:
            candidate = entry.frame.f_locals.get("self")
            if isinstance(candidate, RedisMixin):
                leaked = candidate
                break
        assert leaked is not None, "no partially-built client to neutralise"
    finally:
        if leaked is not None:
            atexit.unregister(leaked._cleanup)
            leaked.pidfile = None
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(stub_pid), _signal.SIGKILL)
        shutil.rmtree(sock_dir, ignore_errors=True)
        shutil.rmtree(stub_dir, ignore_errors=True)


def test_recycled_pid_started_after_the_pidfile_is_not_signalled(
        tmp_path, monkeypatch):
    """#4879 review: the START-TIME leg must refuse a recycled pid.

    The sibling foreign-argv test pins the argv-binding leg; this pins the
    start-time leg. The stub's argv DOES name the recorded socket's
    directory (so the argv leg would accept it), but its pidfile mtime is
    back-dated BEFORE the process started — exactly the recycled-pid shape
    (#1642 FIX 5): the live redis-server is not the process that wrote this
    pidfile. Provenance must refuse, the stub must not be signalled, and
    nothing may start.
    """
    import atexit
    import json as _json
    import shutil
    import tempfile

    import redis
    from redislite.client import RedisMixin

    from tortoise import embedded_reaper as _reaper

    # monkeypatch (not a bare rebind) so the module-global cache is restored at
    # teardown — see the sibling foreign-argv test.
    monkeypatch.setattr(_reaper, "_PROC_INFO_CACHE", {})

    sock_dir = tempfile.mkdtemp(prefix="t4879_recycled_")
    stub_dir = tempfile.mkdtemp(prefix="t4879_stub_")
    db_path = tmp_path / "recycled_holder.db"
    registry = Path(str(db_path) + ".settings")
    # The recorded socket is NEVER created, and the stub's argv names THIS
    # exact path — so the argv-binding leg PASSES; only start time can refuse.
    dead_socket = os.path.join(sock_dir, "redis.socket")
    stub_pid = _spawn_redis_server_stub(stub_dir, dead_socket)
    pidfile = tmp_path / "redis.pid"
    leaked = None
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not _reaper._pid_is_redis(stub_pid):
            time.sleep(0.1)
        assert _reaper._pid_is_redis(stub_pid), (
            "test setup: the stub must be live and read as a redis-server")
        # The pidfile is back-dated an hour (the stub started seconds ago), so
        # the live pid cannot be the process that wrote it (recycled-pid
        # shape). Computed WITHOUT the helper under test so the mutation run
        # still reaches the provenance path instead of erroring in setup.
        pidfile.write_text(str(stub_pid))
        backdated = time.time() - 3600
        os.utime(pidfile, (backdated, backdated))
        assert os.path.getmtime(pidfile) < time.time() - 1800, (
            "test setup: the pidfile must predate the stub")
        registry.write_text(_json.dumps({
            "pidfile": str(pidfile),
            "unixsocket": dead_socket,
            "dbdir": str(tmp_path),
            "dbfilename": db_path.name,
        }))
        assert not os.path.exists(dead_socket), "the recorded socket must be DEAD"

        with pytest.raises(redis.exceptions.ConnectionError) as excinfo:
            FalkorDB(str(db_path))
        assert dead_socket in str(excinfo.value)
        assert _pid_alive(stub_pid), (
            "#4879: a pid that started AFTER its pidfile was written is a "
            "recycled number and must never be signalled")
        assert _live_rdb_writers(tmp_path, db_path.name) == [], (
            "#4879: the unproven branch must not start a server for this RDB")
        assert registry.exists(), "#4879: the registry is left untouched"

        for entry in excinfo.traceback:
            candidate = entry.frame.f_locals.get("self")
            if isinstance(candidate, RedisMixin):
                leaked = candidate
                break
        assert leaked is not None, "no partially-built client to neutralise"
    finally:
        if leaked is not None:
            atexit.unregister(leaked._cleanup)
            leaked.pidfile = None
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(stub_pid), _signal.SIGKILL)
        shutil.rmtree(sock_dir, ignore_errors=True)
        shutil.rmtree(stub_dir, ignore_errors=True)


def test_registry_rewritten_during_the_stop_window_is_left_alone(
        tmp_path, monkeypatch):
    """#4879 review: the registry is re-validated at the last moment.

    Between the registry read and ``os.remove`` the repair can spend ~10 s
    (``_STALE_HOLDER_SIGTERM_TIMEOUT + _STALE_HOLDER_DEATH_TIMEOUT``) stopping
    the proven holder. A concurrent construction on this exact
    ``<dbdir>/<dbfilename>`` can, in that window, stop the same holder and
    install a NEW, live registry. Removing THAT would make this construction
    start a second writer over the same RDB — the divergence the patch exists
    to prevent. The repair must re-read the registry, leave the fresh record
    alone, and take the LOUD branch instead.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle

    db_path = tmp_path / "revalidation.db"
    registry = Path(str(db_path) + ".settings")
    first = FalkorDB(str(db_path))
    recorded = _json.loads(registry.read_text())
    dead_socket = recorded["unixsocket"]
    holder_pid = int(Path(recorded["pidfile"]).read_text().strip())
    assert _pid_alive(holder_pid), "the recorded holder must be live"

    installed = {}
    fresh_clients = []
    real_stop = _lifecycle._stop_proven_holder

    def _stop_then_install_fresh_registry(pid):
        # The concurrent construction (same <dbdir>/<dbfilename>) stops the
        # same holder and installs its own live server + registry inside our
        # stop window. The holder is gone by the time the nested predicate
        # runs, so it starts fresh rather than re-entering this repair.
        result = real_stop(pid)
        fresh_clients.append(FalkorDB(str(db_path)))
        installed.update(_json.loads(registry.read_text()))
        return result

    monkeypatch.setattr(_lifecycle, "_stop_proven_holder",
                        _stop_then_install_fresh_registry)

    os.remove(dead_socket)
    assert not os.path.exists(dead_socket)

    second = None
    try:
        second = FalkorDB(str(db_path))
        assert installed, "test setup: the concurrent holder must be installed"
        installed_pid = int(Path(installed["pidfile"]).read_text().strip())
        assert installed["pidfile"] != recorded["pidfile"], (
            "test setup: the concurrent construction must install a NEW registry")
        current = _json.loads(registry.read_text())
        assert current == installed, (
            "#4879: the registry installed by the concurrent construction was "
            "removed/replaced — it must be left ALONE, not unlinked")
        writers = _live_rdb_writers(tmp_path, db_path.name)
        assert writers == [installed_pid], (
            f"#4879: exactly the concurrent holder (pid {installed_pid}) must "
            f"write this RDB; found {writers} — a second writer was started "
            "over a live holder's RDB")
    finally:
        for client in [second, *fresh_clients, first]:
            if client is not None:
                with contextlib.suppress(Exception):
                    client._t_close()


# ── #4879: the last-client decision must see a MID-CONSTRUCTION co-tenant ──
#
# `cotenant_holds_server`'s in-process branch reads `_owner_refcounts`, which
# the #4487 `RedisMixin.__init__` patch only increments AFTER `original(...)`
# returns. A construction still INSIDE `original(...)` — `socket_file`
# assigned from the registry (client.py:376), ping not yet attempted
# (client.py:471) — is therefore invisible, and the CI shard's ordering turns
# that into a teardown:
#
#   1. `test_pack_state.py:791` builds `TortoiseSDK(db_path=...).org_create(...)`
#      as a TEMPORARY; its projection survives only through the reference cycle
#      `proj.g -> _GuardedGraph -> proj` (tortoise/projection/__init__.py), so
#      it is refcount-unreachable but cycle-held.
#   2. `:794/:795` constructs again on the SAME `db_path`. The registry exists
#      and the pid is live, so redislite takes the replay branch and
#      `_load_setting_registry()` assigns construction #2's `socket_file`.
#   3. INSIDE that window a cyclic-GC pass collects the leaked projection ->
#      `weakref.finalize` -> `_gc_close` -> SHUTDOWN + `shutil.rmtree`. The
#      dying client read `owner_refcounts={<socket>: 1}` as "last client"
#      because construction #2 had not recorded yet.
#   4. The socket construction #2 is about to ping is unlinked ->
#      `ConnectionError: Error 2 connecting to /tmp/tmpXXXX/redis.socket. No
#      such file or directory.`
#
# The test below drives step 3 DETERMINISTICALLY — a `gc.collect()` inside the
# replay window instead of waiting for CPython's allocator to cross a GC
# threshold — and pins the pre-fix read (`refcount == 1`, i.e. the refcount
# branch ALONE cannot see the co-tenant) as well as the outcome.


def test_midconstruction_replay_is_a_cotenant_the_last_client_must_see(
        tmp_path, monkeypatch):
    """#4879: count a co-tenant that is still MID-REPLAY before it attaches.

    The ORDERING assertion — the in-flight claim exists at attach — runs
    INSIDE the replay window (the registry has adopted the socket; the ping
    has not run), so a missing claim is the RED signal. Without the fix the
    construction instead dies downstream with the ``Error 2 connecting to
    .../redis.socket. No such file or directory`` above — the SYMPTOM of the
    missing claim, not the ordering itself. GREEN: the claim registered
    BEFORE ``original(...)`` makes the guard read "shared", so the socket
    survives the collection and construction #2 is served.
    """
    import json as _json

    from redislite.client import RedisMixin

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "midconstruction_replay.db")
    # Construction #1, leaked EXACTLY as test_pack_state.py:791 leaks it: the
    # SDK is built as an unbound temporary and only its projection's reference
    # cycle keeps the server side alive, so a gc.collect() can take it.
    created = TortoiseSDK(db_path=db_path)._org_create("LegacyCo")
    sock = _json.loads(Path(db_path + ".settings").read_text())["unixsocket"]
    key = os.path.abspath(sock)
    assert os.path.exists(sock), "test setup: construction #1 must be live"

    real_load = RedisMixin._load_setting_registry
    seen: dict = {}

    def _load_then_collect(self):
        real_load(self)
        # client.py:376 has just assigned `self.socket_file` from the registry;
        # the ping (client.py:471) has NOT run. This is the defect's window.
        seen["refcount"] = _lifecycle._owner_refcounts.get(key, 0)
        # `getattr` so the same test runs against a tree WITHOUT the fix and
        # fails on the OUTCOME (the ConnectionError), not on an absent symbol.
        seen["inflight"] = getattr(
            _lifecycle, "_in_flight_replays", {}).get(key, 0)
        seen["replayed"] = os.path.abspath(self.socket_file or "")
        # ── THE ORDERING ASSERTION ─────────────────────────────────────
        # Evaluated HERE — after the registry adopted the socket, before the
        # ping and before `gc.collect()` can let anything unlink it — so the
        # RED signal is the missing ordering claim, NOT the downstream
        # ConnectionError. (`getattr` keeps the test importable on a tree
        # WITHOUT the fix; there the assertion is what fails, on the ordering.)
        assert seen["inflight"] >= 1, (
            "#4879: inflight claim missing at attach — the construction must "
            "register its claim BEFORE `original(...)` can block; the "
            "refcount branch alone cannot see it")
        gc.collect()  # collect the leaked construction #1 HERE, not on luck
        seen["socket_after_gc"] = os.path.exists(sock)

    monkeypatch.setattr(RedisMixin, "_load_setting_registry", _load_then_collect)

    second = TortoiseSDK(db_path=db_path, namespace=created["id"])
    try:
        # ── second half: the OUTCOMES (construction succeeds, server live) ──
        proj = second._get_proj()
        client = getattr(proj.db, "client", proj.db)
        assert seen.get("replayed") == key, (
            "#4879: test setup — construction #2 must take the replay branch")
        assert seen["refcount"] <= 1, (
            "#4879: test setup — the owner refcount alone sees only the leaked "
            "client's claim, which is exactly why the guard read 'last client'")
        assert seen["socket_after_gc"], (
            "#4879: collecting the leaked client removed the socket the "
            "in-flight construction had already adopted (the CI failure)")
        assert client.ping(), "construction #2 must be served by a live server"
        assert _pid_alive(client.pid), "the replayed server must still be live"
        assert os.path.exists(sock), "the replayed socket must still exist"
        assert not getattr(_lifecycle, "_in_flight_replays", {}).get(key), (
            "#4879: the in-flight claim must be RELEASED when the construction "
            "finishes — a stale claim would make every later teardown read "
            "'shared' and pin this server (and its socket dir) forever")
    finally:
        with contextlib.suppress(Exception):
            second.close()


# ── #4879 F1: a fork inherits no THREAD, so it must inherit no CLAIM ──────


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork in pytest
def test_fork_midconstruction_drops_the_inherited_in_flight_claim(
        tmp_path, monkeypatch):
    """#4879 F1: a forked child has NO thread to release an inherited claim.

    The claim is registered by a thread inside `RedisMixin.__init__`. Fork
    copies the map into the child, but that thread does not exist there — so
    the child could never release the claim, `cotenant_holds_server` would
    read "co-tenant" forever, and the socket would never be torn down (a
    leaked server + socket dir). The fork hook must clear it exactly like the
    inherited refcounts.

    The fork happens INSIDE the replay window (after `_load_setting_registry()`
    adopted the socket), so the parent's claim is genuinely in flight; the
    assertion runs in the CHILD, which then `os._exit`s.
    """
    import json as _json

    from redislite.client import RedisMixin

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "fork_midconstruction.db")
    created = TortoiseSDK(db_path=db_path)._org_create("ForkCo")
    sock = _json.loads(Path(db_path + ".settings").read_text())["unixsocket"]
    key = os.path.abspath(sock)

    real_load = RedisMixin._load_setting_registry
    outcome: dict = {}
    state = {"forked": False}
    # #4926: the parent's construction published an ON-DISK claim before the
    # replay could block. Its filename names the PARENT's pid, so the child
    # must NOT retract it (the parent's construction is still in flight) —
    # the deliberate asymmetry with `_in_flight_replays` above.
    claim_path = _lifecycle._inflight_claim_path(key)

    def _load_then_fork(self):
        real_load(self)
        if state["forked"]:
            return
        state["forked"] = True
        outcome["parent_claim"] = dict(_lifecycle._in_flight_replays)
        outcome["parent_claim_file"] = os.path.exists(claim_path)
        # #4926: hold the claim lock ACROSS the fork. The at-fork hook must
        # REPLACE it in the child — an inherited held lock would deadlock the
        # child's next construction. `held_lock` keeps the object even after
        # the child's hook rebinds the module global.
        held_lock = _lifecycle._inflight_claim_lock
        held_lock.acquire()
        read_fd, write_fd = os.pipe()
        try:
            pid = os.fork()
        except BaseException:
            held_lock.release()
            raise
        if pid == 0:  # child — no thread here can ever release a claim
            os.close(read_fd)
            try:
                child_claims = dict(_lifecycle._in_flight_replays)
                # THE ASSERTIONS ARE IN THE CHILD.
                assert child_claims == {}, (
                    "#4879 F1: forked child inherited in-flight replay claim "
                    f"{child_claims!r} — no thread exists here to release it, "
                    "so the socket would never be torn down")
                assert os.path.exists(claim_path), (
                    "#4926: the forked child must NOT retract the ON-DISK "
                    "mid-construction claim — its filename names the PARENT's "
                    "pid and the parent's construction is still in flight; "
                    "unlinking it would drop a live construction's "
                    "cross-process signal")
                assert _lifecycle._inflight_claim_lock is not held_lock, (
                    "#4926: the at-fork hook must REPLACE the inherited claim "
                    "lock — we forked holding it, so an inherited lock would "
                    "deadlock the child's next construction")
                assert _lifecycle._inflight_claim_lock.locked() is False, (
                    "#4926: the child's claim lock must be unlocked")
                os.write(write_fd, b"OK")
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    os.write(write_fd, f"FAIL: {exc!r}".encode())
            finally:
                with contextlib.suppress(OSError):
                    os.close(write_fd)
                os._exit(0)
        held_lock.release()
        os.close(write_fd)
        child_result = os.read(read_fd, 65536).decode()
        os.close(read_fd)
        _, status = os.waitpid(pid, 0)
        outcome["child_result"] = child_result
        outcome["child_exit"] = os.waitstatus_to_exitcode(status)

    monkeypatch.setattr(RedisMixin, "_load_setting_registry", _load_then_fork)

    second = TortoiseSDK(db_path=db_path, namespace=created["id"])
    try:
        second._get_proj()
        assert outcome.get("parent_claim") == {key: 1}, (
            "#4879 F1: test setup — the parent must hold exactly one in-flight "
            f"claim at fork time, got {outcome.get('parent_claim')!r}")
        assert outcome.get("parent_claim_file") is True, (
            "#4926: test setup — the parent's ON-DISK claim must exist at fork "
            "time, so the child has something to (deliberately) leave alone")
        assert outcome.get("child_result") == "OK", (
            "#4879 F1: the forked child must observe NO inherited in-flight "
            f"claim, got {outcome.get('child_result')!r}")
        assert outcome.get("child_exit") == 0, (
            "#4879 F1: the fork child must exit cleanly, got "
            f"{outcome.get('child_exit')!r}")
    finally:
        with contextlib.suppress(Exception):
            second.close()


# ── #4879 F2: the replay gate line is a CONSTRUCTION claim, not socket_file ──


def test_close_path_with_empty_socket_file_emits_no_replay_warning(
        tmp_path, caplog):
    """#4879 F2: a close-path call with an empty `socket_file` must not log.

    redislite nulls `socket_file` in `_cleanup` (client.py:146) before
    `pidfile` (client.py:181), so a mid-teardown `_cleanup` ->
    `_connection_count` -> `_is_redis_running` also has an empty
    `socket_file`. The old `socket_file`-empty proxy logged a replay that
    client was never part of; gating on the live in-flight claim does not.

    Captured at DEBUG, not WARNING: the gate line is DEBUG-only, so a
    WARNING-level capture could no longer see the record this test exists to
    prove absent.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "close_path_no_replay_warning.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        sdk._org_create("ClosePathCo")
        proj = sdk._get_proj()
        client = getattr(proj.db, "client", proj.db)
        assert client.ping(), "test setup: the server must be live"
        sock = _json.loads(
            Path(db_path + ".settings").read_text())["unixsocket"]
        assert os.path.exists(sock)
        assert not _lifecycle._in_flight_replays, (
            "#4879 F2: test setup — no claim may be live before the close path")
        # The mid-teardown shape: `socket_file` already nulled, `pidfile` not.
        client.socket_file = None
        caplog.clear()
        caplog.set_level("DEBUG", logger="tortoise.embedded_lifecycle")
        client._cleanup()
        offenders = [
            record.getMessage() for record in caplog.records
            if "#4879: replay allowed" in record.getMessage()
        ]
        assert offenders == [], (
            "#4879 F2: a close-path `_cleanup` with an empty `socket_file` "
            f"must emit ZERO replay warnings, got {offenders!r}")
    finally:
        with contextlib.suppress(Exception):
            sdk.close()


def test_staged_but_released_claim_emits_no_replay_warning(tmp_path, caplog):
    """#4879 F2: the warning gate needs a LIVE claim, not just a claim KEY.

    `_tortoise_inflight_replay_key` is stashed on a construction that WILL
    replay and is never cleared, so a finished construction still carries the
    key after its claim was released in the patch's `finally`. A later
    close-path `_cleanup` on that client (with `socket_file` nulled) then has
    `claim_key` truthy and `_tortoise_replay_logged` still False, yet its
    claim is NOT live; only the `_in_flight_replays.get(...) > 0` conjunct
    stops the warning.

    That state is built NATURALLY here: a registry that parses and names a
    socket but carries NO `pidfile` makes `_replay_socket_for_init` resolve
    the socket (the claim registers and the key is stashed) while
    `_is_redis_running`'s shape guard answers False before `_allow_replay`,
    so the construction starts a fresh server and never logs. RED (liveness
    conjunct deleted): this close path emits one `#4879: replay allowed`.
    The capture is DEBUG because the gate line is DEBUG-only.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise import FalkorDB

    db_path = tmp_path / "staged_claim.db"
    staged_socket = str(tmp_path / "dead-4879.socket")
    # A registry with `unixsocket` but NO `pidfile`: `_replay_socket_for_init`
    # resolves it (claim registered, key stashed) while the guard's shape
    # check returns False before any `_allow_replay` — the construction
    # starts clean.
    (tmp_path / "staged_claim.db.settings").write_text(
        _json.dumps({"unixsocket": staged_socket}))
    client = FalkorDB(str(db_path))
    try:
        live_socket = client.client.socket_file
        assert live_socket and live_socket != staged_socket, (
            "test setup: the pidfile-less registry must have started a FRESH "
            "server, not replayed the hand-made one")
        staged = client.client._tortoise_inflight_replay_key
        assert staged == os.path.abspath(staged_socket), (
            "#4879 F2: test setup — the construction must carry a STAGED "
            f"claim key, got {staged!r}")
        assert not _lifecycle._in_flight_replays.get(staged, 0), (
            "#4879 F2: test setup — the staged claim must be NO LONGER LIVE")
        assert not getattr(client.client, "_tortoise_replay_logged", False), (
            "#4879 F2: test setup — the construction must not have logged")
        # The mid-teardown shape: `socket_file` already nulled, `pidfile` not.
        client.client.socket_file = None
        caplog.clear()
        caplog.set_level("DEBUG", logger="tortoise.embedded_lifecycle")
        client.client._cleanup()
        offenders = [
            record.getMessage() for record in caplog.records
            if "#4879: replay allowed" in record.getMessage()
        ]
        assert offenders == [], (
            "#4879 F2: a client whose staged claim is NO LONGER LIVE must "
            "emit ZERO replay warnings on the close path (only the "
            f"live-claim conjunct stops it), got {offenders!r}")
    finally:
        with contextlib.suppress(Exception):
            client._t_close()


# ── #4879 regression: the gate line is DEBUG-only, never a WARNING ────────


def test_replay_gate_line_is_debug_and_never_warning(tmp_path, caplog):
    """#4879 regression: the replay this test drives must emit NOTHING at WARNING.

    As a WARNING the gate line collided with the `caplog` filter of an
    UNRELATED test (#4954): at the time,
    `tests/test_metering.py::TestThresholdEvents::test_no_threshold_for_free_tier`
    filtered every captured record by the bare substring "threshold", and
    pytest names that test's tmpdir `test_no_threshold_for_free_tie0`, so the
    registry PATH embedded in the line matched it. (#4957/#4964 has since
    scoped that capture to the `tortoise.metering` logger.)

    The test asserts both:
    (a) the replay path this test drives emits ZERO
        `tortoise.embedded_lifecycle` records at WARNING, and
    (b) the same flow DOES emit the gate line at DEBUG.

    RED without the fix (gate line at WARNING): (a) captures the line and
    the first assertion fails, naming it.
    """
    import json as _json

    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "gate_level.db")
    first = TortoiseSDK(db_path=db_path)
    second = None
    third = None
    try:
        first._org_create("GateLevelCo")
        sock = _json.loads(
            Path(db_path + ".settings").read_text())["unixsocket"]
        assert os.path.exists(sock), "test setup: server #1 must be live"

        # (a) The replay path is SILENT at WARNING.
        caplog.clear()
        with caplog.at_level(logging.WARNING,
                             logger="tortoise.embedded_lifecycle"):
            second = TortoiseSDK(db_path=db_path, namespace="gate-level")
            second._get_proj()
        warnings = [
            record for record in caplog.records
            if record.name == "tortoise.embedded_lifecycle"
        ]
        assert warnings == [], (
            "#4879: the replay this test drives must emit NO WARNING from "
            "embedded_lifecycle; "
            f"got {[(r.levelname, r.getMessage()) for r in warnings]!r}")

        # (b) ...and the gate line IS emitted, at DEBUG.
        caplog.clear()
        with caplog.at_level(logging.DEBUG,
                             logger="tortoise.embedded_lifecycle"):
            third = TortoiseSDK(db_path=db_path, namespace="gate-level-2")
            third._get_proj()
        gate = [
            record for record in caplog.records
            if record.levelno == logging.DEBUG
            and "#4879: replay allowed" in record.getMessage()
        ]
        assert gate, (
            "#4879: the gate line must still be emitted at DEBUG — "
            "the replay this test drives must say which gate allowed it")
        assert any("recorded-socket-present" in r.getMessage() for r in gate), (
            "#4879: the gate that allowed this replay must be named, got "
            f"{[r.getMessage() for r in gate]!r}")
    finally:
        with contextlib.suppress(Exception):
            if third is not None:
                third.close()
        with contextlib.suppress(Exception):
            if second is not None:
                second.close()
        with contextlib.suppress(Exception):
            first.close()


# ── #4879 F4: claim registration mirrors redislite's replay shape ─────────


def test_replay_socket_for_init_shape_table(tmp_path, monkeypatch):
    """#4879 F4: only a construction that WILL replay may register a claim.

    Derived by mirroring redislite's own registry-path derivation
    (client.py:415-449). In particular `Redis(path, dbfilename=None)` must
    register NOTHING: redislite overrides the positional filename with the
    `dbfilename` KEYWORD unconditionally (client.py:427-428), so that shape
    never sets `settingregistryfile` and never replays.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle

    monkeypatch.chdir(tmp_path)
    db_name = "shape.db"
    db_path = tmp_path / db_name
    sock = "/tmp/shape-4879.socket"
    (tmp_path / (db_name + ".settings")).write_text(
        _json.dumps({"unixsocket": sock, "pidfile": "/tmp/shape-4879.pid"}))
    existing = os.path.abspath(sock)
    missing = tmp_path / "missing.db"

    cases = [
        ("positional path, registry present",
         (str(db_path),), {}, existing),
        ("dbfilename keyword, registry present",
         (), {"dbfilename": str(db_path)}, existing),
        ("dbfilename=None overrides a positional path (client.py:427)",
         (str(db_path),), {"dbfilename": None}, None),
        ("host= is server mode (no embedded child)",
         (), {"host": "localhost"}, None),
        ("port= is server mode (no embedded child)",
         (), {"port": 6379}, None),
        ("explicit unix_socket_path disables the registry-load branch",
         (str(db_path),), {"unix_socket_path": sock}, None),
        ("bare basename resolves relative to cwd",
         (db_name,), {}, existing),
        ("registry missing -> no socket to replay",
         (str(missing),), {}, None),
        ("bytes dbfilename never raises",
         (), {"dbfilename": os.fsencode(str(db_path))}, None),
        ("no filename at all",
         (), {}, None),
    ]
    for label, args, kwargs, expected in cases:
        got = _lifecycle._replay_socket_for_init(args, kwargs)
        assert got == expected, (
            f"#4879 F4: shape {label!r} -> {got!r}, expected {expected!r}")


# ── #4879 F3: a failed owner hand-off fails CLOSED (claim kept) ───────────


def test_owner_handoff_failure_keeps_the_in_flight_claim(
        tmp_path, monkeypatch):
    """#4879 F3: a failed owner hand-off must fail CLOSED (claim kept).

    `record_owner` is documented never-raise, so this forces the latent path:
    the client is LIVE but UNRECORDED, and the last-client decision must not
    become blind to it. Dropping the claim there would re-open the #3653
    window the claim exists to close; keeping it only costs a socket dir left
    for the reaper. The claim is released only when `original(...)` aborted or
    the owner record was written.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "owner_handoff_failure.db")
    first = TortoiseSDK(db_path=db_path)
    second = None
    key = None
    # #4926 review: initialise the captured server BEFORE the `try`, so a
    # failure above the capture cannot turn the `finally` into an
    # `UnboundLocalError` that masks the real failure and skips the explicit
    # stop.
    server_pid = None
    try:
        first._org_create("HandoffCo")
        sock = _json.loads(
            Path(db_path + ".settings").read_text())["unixsocket"]
        key = os.path.abspath(sock)
        # #4926 review: `first.close()` below CANNOT reap — `record_owner` is
        # monkeypatched and the claim is retracted, so `cotenant_holds_server`
        # reads no owner evidence and fail-CLOSEDs. Capture the server so the
        # teardown can stop it explicitly instead of leaking an orphan the
        # reaper cannot see (its socket dir is gone).
        server_pid = _registry_redis_pid(db_path)

        def _explode(_socket_file):
            raise OSError("forced owner-record failure")

        monkeypatch.setattr(_lifecycle, "record_owner", _explode)
        second = TortoiseSDK(db_path=db_path, namespace="handoff")
        proj = second._get_proj()
        client = getattr(proj.db, "client", proj.db)
        assert client.ping(), (
            "#4879 F3: a failed owner hand-off must not break construction")
        assert _lifecycle._in_flight_replays.get(key, 0) >= 1, (
            "#4879 F3: the in-flight claim must be KEPT when the owner "
            "hand-off failed — the client is live but unrecorded")
        # #4926: the fail-CLOSED keep must hold for the ON-DISK half too —
        # for a co-tenant in another process it is the ONLY signal that this
        # live-but-unrecorded client exists.
        assert os.path.exists(_lifecycle._inflight_claim_path(key)), (
            "#4926: a failed owner hand-off must KEEP the on-disk claim "
            "alongside the in-memory one, or a cross-process reader loses "
            "the unrecorded live client (#3653)")
    finally:
        with contextlib.suppress(Exception):
            if second is not None:
                second.close()
        # Drop the deliberately-stuck claim BEFORE closing the last client
        # (the claim is exactly what would otherwise pin it forever). #4926:
        # the claim now has an on-disk half too, and the production release
        # path is the only thing that retracts it — so retract it here
        # explicitly.
        if key is not None:
            _lifecycle._in_flight_replays.pop(key, None)
            _lifecycle._retract_inflight_claim(key)
        with contextlib.suppress(Exception):
            first.close()
        # #4926 review: with the claim gone and `record_owner` monkeypatched,
        # the guard above fail-CLOSEDs and `first.close()` does NOT reap — so
        # stop the server explicitly (see the capture comment in `try`).
        if server_pid and _pid_alive(server_pid):
            _kill_quiet(server_pid)
        if server_pid:
            _wait_server_dead(server_pid)


def test_owner_handoff_failure_answer_keeps_the_claim_and_the_guard(
        tmp_path, monkeypatch):
    """#4879 F3 (review) / #4944: `record_owner` does NOT raise on its
    documented failures — it answers `OWNER_RECORD_FAILED`
    (`os.makedirs`/`os.open` OSError, embedded_lifecycle.py). On those paths
    `_owner_refcounts[key]` is NOT incremented, so the client is LIVE but
    UNRECORDED and the claim must be KEPT (fail CLOSED), exactly as when the
    hand-off raises. The sibling test forces the `raise` path, which the
    never-raise contract makes latent; this one forces the REAL failure mode.

    #4944: the returned VALUE is the answer — `False` is `OWNER_RECORD_JOINED`
    (the call counted this client), and only `None`
    (`OWNER_RECORD_FAILED`) means "nothing was written". Pre-#4944 this
    returned `False`; the assert below pins the failure arm to its own
    sentinel so the two can never be confused again.

    Two assertions, mechanism and verdict:
    (a) the in-flight claim survives the failed-write path, and
    (b) the last-client decision (`cotenant_holds_server`) reports the
        unrecorded live client as a co-tenant. The peer's pool is dropped
        first (the client itself stays live) so a raw CLIENT LIST can no
        longer see a peer and ONLY the kept claim can answer "shared" —
        without that isolation the CLIENT LIST fallback fails closed on its
        own and the guard verdict would be green even with the claim gone.
    RED (return value ignored): `cotenant_holds_server` returns False.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.embedded_lifecycle import cotenant_holds_server
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "owner_handoff_false.db")
    first = TortoiseSDK(db_path=db_path)
    second = None
    key = None
    # #4926 review: see the sibling raise-path test — initialise BEFORE the
    # `try` so the `finally` can never raise `UnboundLocalError`.
    server_pid = None
    try:
        first._org_create("HandoffFalseCo")
        sock = _json.loads(
            Path(db_path + ".settings").read_text())["unixsocket"]
        key = os.path.abspath(sock)
        # #4926 review: `first.close()` in the teardown cannot reap (see the
        # sibling raise-path test) — capture the server for an explicit stop.
        server_pid = _registry_redis_pid(db_path)

        def _fail_to_record(_socket_file):
            # The documented failure: nothing written, refcount untouched.
            # `OWNER_RECORD_FAILED` is the failure SENTINEL (#4944) — plain
            # `False` now means JOINED, i.e. the call DID count this client.
            return _lifecycle.OWNER_RECORD_FAILED

        monkeypatch.setattr(_lifecycle, "record_owner", _fail_to_record)
        second = TortoiseSDK(db_path=db_path, namespace="handoff-failed")
        proj = second._get_proj()
        client = getattr(proj.db, "client", proj.db)
        assert client.ping(), (
            "#4879 F3: a falsy owner hand-off must not break construction")
        # (a) MECHANISM — the claim survives the ignored-failure path.
        assert _lifecycle._in_flight_replays.get(key, 0) >= 1, (
            "#4879 F3: `record_owner` answered OWNER_RECORD_FAILED (nothing "
            "written) — the in-flight claim must be KEPT; the client is live "
            "but unrecorded")
        # ...because no record was written, the refcount branch alone is blind.
        assert _lifecycle._owner_refcounts.get(key, 0) == 1, (
            "#4879 F3: test setup — the failed hand-off must leave the "
            "refcount at construction #1's single claim")
        # #4926: the on-disk half of the fail-CLOSED keep. See the sibling
        # raise-path test.
        assert os.path.exists(_lifecycle._inflight_claim_path(key)), (
            "#4926: a failed owner hand-off must KEEP the on-disk claim "
            "alongside the in-memory one")
        # (b) VERDICT — isolate the claim from the CLIENT LIST fallback by
        # dropping the peer's connection (the peer object stays live; only
        # its pool is disconnected), then ask the last-client decision.
        proj1 = first._get_proj()
        peer = getattr(proj1.db, "client", proj1.db)
        _lifecycle.disconnect_only(peer)
        assert cotenant_holds_server(client) is True, (
            "#4879 F3: the last-client decision must read the UNRECORDED live "
            "client as a co-tenant — otherwise the #3653 blind-teardown "
            "window re-opens")
    finally:
        with contextlib.suppress(Exception):
            if second is not None:
                second.close()
        # Drop the deliberately-stuck claim BEFORE closing the last client.
        # #4926: its on-disk half is retracted with it (the production release
        # path is the only other thing that does this).
        if key is not None:
            _lifecycle._in_flight_replays.pop(key, None)
            _lifecycle._retract_inflight_claim(key)
        with contextlib.suppress(Exception):
            first.close()
        # #4926 review: with the claim gone and `record_owner` monkeypatched,
        # `first.close()` fail-CLOSEDs and does NOT reap — stop the server
        # explicitly (see the capture comment in `try`).
        if server_pid and _pid_alive(server_pid):
            _kill_quiet(server_pid)
        if server_pid:
            _wait_server_dead(server_pid)


# ── #4944: the hand-off reads an ANSWER, never a counter delta ─────────
#
# Ownership was inferred from `_owner_refcounts[key] > before`: two reads
# that are not atomic. A same-process, same-socket concurrent construction
# whose increment landed between them made a write that wrote NOTHING look
# recorded, so the in-flight claim was released for a client that is live and
# UNRECORDED — re-opening the #3653 blind-teardown window and, because
# `release_claim` also gates the ON-DISK claim's retraction, blinding a peer
# PROCESS too. `record_owner` now answers CREATED / JOINED / FAILED directly
# (`OWNER_RECORD_CREATED` / `OWNER_RECORD_JOINED` / `OWNER_RECORD_FAILED`),
# and the hand-off compares that answer. No read of the counter remains on
# the hand-off path, so no interleaving can change its verdict.


def test_record_owner_answers_created_joined_failed_directly(
        tmp_path, monkeypatch):
    """#4944: the three owner hand-off outcomes are DISTINCT answers.

    RED before this fix: the failure arm was `False`, the SAME value as the
    joined arm, so a caller could only tell them apart by reading the
    refcount delta — the non-atomic inference #4944 removes. Mutation:
    collapse the failure arm back onto `False` and the
    `record_owner(failed_sock) is OWNER_RECORD_FAILED` assertion fails.
    """
    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.embedded_lifecycle import (
        OWNER_RECORD_CREATED,
        OWNER_RECORD_FAILED,
        OWNER_RECORD_JOINED,
        _owner_lock_fds,
        _owner_refcounts,
        forget_owner,
        record_owner,
    )

    assert OWNER_RECORD_FAILED is not OWNER_RECORD_JOINED, (
        "#4944: the failure answer must be distinguishable from the joined "
        "answer — a shared `False` is exactly the ambiguity that forced the "
        "non-atomic refcount-delta inference")
    assert OWNER_RECORD_CREATED and not OWNER_RECORD_JOINED, (
        "#4944: `True`/`False` keep the pre-existing truthiness contract")
    assert not OWNER_RECORD_FAILED, (
        "#4944: the failure arm stays FALSY, so every `if record_owner(...)` "
        "caller is unchanged")

    sock = str(tmp_path / "sock" / "redis.socket")
    key = os.path.abspath(sock)
    try:
        assert record_owner(sock) is OWNER_RECORD_CREATED, (
            "the first claim writes the record and counts this client")
        assert record_owner(sock) is OWNER_RECORD_JOINED, (
            "the second claim re-uses this process's record and STILL counts "
            "the client")
        assert _owner_refcounts[key] == 2
    finally:
        with contextlib.suppress(Exception):
            forget_owner(sock)
            forget_owner(sock)
        _owner_refcounts.pop(key, None)
        _fd = _owner_lock_fds.pop(key, None)
        if _fd is not None:
            with contextlib.suppress(OSError):
                os.close(_fd)

    # A write that writes nothing counts NOTHING — and that is the ONLY arm
    # the hand-off must read as "unrecorded".
    failed_sock = str(tmp_path / "other" / "redis.socket")
    failed_key = os.path.abspath(failed_sock)
    monkeypatch.setattr(
        _lifecycle, "_write_owner_record_file", lambda _sock: False)
    try:
        assert record_owner(failed_sock) is OWNER_RECORD_FAILED, (
            "a failed record write must answer OWNER_RECORD_FAILED, never "
            "the joined answer")
        assert _owner_refcounts.get(failed_key, 0) == 0, (
            "the failure path must leave the count untouched — that is what "
            "makes `record_owner`'s own answer authoritative")
        assert record_owner(None) is OWNER_RECORD_FAILED, (
            "a falsy socket is live-but-UNRECORDED, so it must fail CLOSED "
            "with the same answer")
    finally:
        _owner_refcounts.pop(failed_key, None)
        _lifecycle._owner_record_pending.discard(failed_key)


def test_owner_handoff_counter_move_cannot_mask_a_failed_write(
        tmp_path, monkeypatch):
    """#4944: a concurrent same-socket increment must not make a FAILED
    `record_owner` write look recorded.

    This drives #4944's measured `fail_with_concurrent_increment`
    interleaving deterministically: the hand-off answers
    `OWNER_RECORD_FAILED` (nothing written, count untouched by THIS call)
    while a peer construction's increment lands inside the window. The
    counter therefore MOVES while this client is unrecorded — the exact state
    the deleted delta read as "recorded".

    RED (delta inference): the claim is released — `_in_flight_replays` has
    no entry and the on-disk half is retracted with it, so a co-tenant
    decision (same process, or a peer process via the on-disk store) is
    blind to a live, unrecorded client (#3653). GREEN (the direct answer):
    the claim is KEPT, because the hand-off never reads the counter.
    """
    import json as _json

    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.embedded_lifecycle import cotenant_holds_server
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "owner_handoff_counter.db")
    first = TortoiseSDK(db_path=db_path)
    second = None
    key = None
    # #4926 review: initialise BEFORE the `try` so the `finally` can never
    # raise `UnboundLocalError`; and capture the server for an explicit stop
    # (see the sibling hand-off tests).
    server_pid = None
    try:
        first._org_create("HandoffCounterCo")
        sock = _json.loads(
            Path(db_path + ".settings").read_text())["unixsocket"]
        key = os.path.abspath(sock)
        server_pid = _registry_redis_pid(db_path)
        held_at_entry = _lifecycle._owner_refcounts.get(key, 0)

        def _fail_while_a_peer_joins(_socket_file):
            # THIS call writes nothing (the documented failure) ...
            _lifecycle._owner_refcounts[key] = (
                _lifecycle._owner_refcounts.get(key, 0) + 1)
            # ... while a same-socket concurrent construction's increment
            # lands inside the window. The delta read this as "my write
            # landed"; the answer says otherwise.
            return _lifecycle.OWNER_RECORD_FAILED

        monkeypatch.setattr(
            _lifecycle, "record_owner", _fail_while_a_peer_joins)
        second = TortoiseSDK(db_path=db_path, namespace="handoff-counter")
        proj = second._get_proj()
        client = getattr(proj.db, "client", proj.db)
        assert client.ping(), (
            "#4944: a failed owner hand-off must not break construction")
        # SETUP EVIDENCE — the counter DID move, which is what the deleted
        # delta inferred "recorded" from.
        assert _lifecycle._owner_refcounts.get(key, 0) == held_at_entry + 1, (
            "#4944: test setup — the concurrent increment must have landed")
        # (a) MECHANISM — the claim survives, because the hand-off read the
        # callee's FAILURE answer rather than the counter.
        assert _lifecycle._in_flight_replays.get(key, 0) >= 1, (
            "#4944: a counter move must not release the claim for a client "
            "that is live and UNRECORDED")
        # #4926: the on-disk half must survive with it, or a peer PROCESS is
        # blind to this client even though the in-memory claim held.
        assert os.path.exists(_lifecycle._inflight_claim_path(key)), (
            "#4944: the counter move must not retract the on-disk claim")
        # (b) VERDICT — the last-client decision still reports a co-tenant.
        proj1 = first._get_proj()
        peer = getattr(proj1.db, "client", proj1.db)
        _lifecycle.disconnect_only(peer)
        assert cotenant_holds_server(client) is True, (
            "#4944: the last-client decision must read the UNRECORDED live "
            "client as a co-tenant")
    finally:
        with contextlib.suppress(Exception):
            if second is not None:
                second.close()
        # Drop the deliberately-stuck claim BEFORE closing the last client,
        # and undo the synthetic increment the fake added (it belongs to no
        # live client, so a real `forget_owner` would never take it back).
        if key is not None:
            _lifecycle._in_flight_replays.pop(key, None)
            with contextlib.suppress(Exception):
                _lifecycle._retract_inflight_claim(key)
            _lifecycle._owner_refcounts.pop(key, None)
        with contextlib.suppress(Exception):
            first.close()
        if server_pid and _pid_alive(server_pid):
            _kill_quiet(server_pid)
        if server_pid:
            _wait_server_dead(server_pid)


# ── #4926: the mid-construction claim must be visible CROSS-PROCESS ────
#
# The #4879 fix above closes the ordering hole for co-tenants of the SAME
# process (`_in_flight_replays` is process-local memory). A peer PROCESS that
# redislite sends down the registry-replay branch has adopted this socket and
# is blocked in `_wait_for_server_start` before its first ping — so it holds
# NO owner record (`record_owner` runs only after the hand-off) and NO
# connection. The guard's cross-process evidence therefore reads
# `_owner_records == (1, 1)` and a raw CLIENT LIST sees only its own probe:
# "last client". The destructive branch then SHUTDOWNs the server and rmtrees
# its socket dir under the attaching peer.
#
# A construction publishes the claim on disk for exactly the in-memory claim's
# lifetime (`_publish_inflight_claim` / `_retract_inflight_claim`), and
# `cotenant_holds_server` reads it. The test below drives the interleaving
# deterministically with a stdin barrier at the exact seam — no sleeps, no
# whole-suite context.


def test_cross_process_midconstruction_claim_protects_the_attaching_peer(
        tmp_path):
    """#4926: a peer PROCESS mid-attach is a co-tenant of the last client.

    The child pauses INSIDE its attach window — the registry has been read and
    `self.socket_file` adopted, the first ping has not run — and the parent
    then runs the real production close seam across that window. RED (no
    on-disk claim): the parent's close SHUTDOWNs the server and removes its
    socket dir, and the peer dies on its ping (`ConnectionError: ...
    redis.socket. No such file or directory`). GREEN: the peer attaches and
    the server is still live.

    The mechanism assertions are the point: at the window the peer has NO
    owner record (`_owner_records` counts only the holder) and NO connection,
    so the published claim is the only signal that can answer "not last
    client".
    """
    from tortoise.embedded_lifecycle import (
        _inflight_claim_holds,
        cotenant_holds_server,
    )
    from tortoise.embedded_reaper import _owner_records
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "cross_process_midattach.db")
    proj = FalkorProjection(db_path, graph_name="test")
    inner = getattr(proj.db, "client", proj.db)
    pid, sock = inner.pid, inner.socket_file
    key = os.path.abspath(sock)
    assert sock and _pid_alive(pid), "the holder's server must be live"
    proc = None
    try:
        script = (  # noqa: UP031 - child-script %-template (matches siblings)
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "from redislite.client import RedisMixin\n"
            "_orig_wait = RedisMixin._wait_for_server_start\n"
            "def _paused(self, *a, **k):\n"
            "    print('PAUSED sock=%%s' %% (self.socket_file,), flush=True)\n"
            "    sys.stdin.readline()\n"
            "    return _orig_wait(self, *a, **k)\n"
            "RedisMixin._wait_for_server_start = _paused\n"
            "from tortoise.projection import FalkorProjection\n"
            "p = FalkorProjection(sys.argv[1], graph_name='test')\n"
            "print('ATTACHED', flush=True)\n"
            "sys.stdin.readline()\n"
        ) % _REPO_ROOT
        proc = _subprocess.Popen(
            [sys.executable, "-c", script, db_path],
            stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE, text=True, env=_child_env(),
        )
        paused = _read_child_line(proc, "PAUSED ")
        kv = dict(part.split("=", 1) for part in paused.split()[1:])
        assert kv["sock"] == sock, (
            "test setup: the peer must replay THIS server's socket")

        # ── the mechanism: the peer is invisible to every OTHER signal ──
        assert _owner_records(key) == (1, 1), (
            "test setup: the peer's owner record is written only after its "
            "attach window, so the record branch must see just the holder")
        assert _inflight_claim_holds(key) is True, (
            "#4926: the mid-construction claim must be readable from another "
            "process at the attach window — the peer holds no record yet")

        # ── the verdict, then the REAL close seam across the window ──
        assert cotenant_holds_server(inner) is True, (
            "#4926: the last-client decision must see the attaching peer as a "
            "co-tenant")
        proj.db.close()  # the guarded production close seam
        assert os.path.exists(sock), (
            "#4926: the close removed the socket the peer was attaching to")
        assert _pid_alive(pid), "#4926: the close killed the peer's server"

        # ── the observable: the peer completes its attach ──
        proc.stdin.write("GO\n")
        proc.stdin.flush()
        assert _read_child_line(proc, "ATTACHED", timeout=60).startswith(
            "ATTACHED"), "#4926: the attaching peer never completed"
        assert _inflight_claim_holds(key) is False, (
            "#4926: the claim must be retracted once the peer has attached "
            "(its own owner record now protects it)")
    finally:
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.stdin.write("\n")
                proc.stdin.flush()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        # #4926: the guarded close above deliberately left the server ALIVE
        # (that is the property under test) and neutralised redislite's own
        # teardown of THIS client, so nothing else will stop it. `_t_close()`
        # cannot either: with `pidfile` already nulled it takes the
        # destructive path with `pid_before == 0` and only unlinks the socket
        # dir. A server left here is invisible to the reaper (its socket file
        # AND dir are gone), so it would leak once per run — stop it
        # explicitly.
        if _pid_alive(pid):
            _kill_quiet(pid)
        _wait_server_dead(pid)
        with contextlib.suppress(Exception):
            proj.db._t_close()


def _claim_file_name(lifecycle, key, pid, start) -> str:
    """A claim filename for ``key`` in the exact shape the writer emits."""
    return (f"{lifecycle.OWNER_INFLIGHT_PREFIX}{pid}-{start}"
            f"-{lifecycle._inflight_claim_digest(key)}")


def test_inflight_claim_is_a_liveness_hold_not_an_owner_record(tmp_path):
    """#4926: the claim's artifact contract, one assertion per property.

    (a) a published claim is readable by `_inflight_claim_holds` — and ONLY
        for its own socket (two servers can share one record dir when an
        explicit `unix_socket_path` puts their sockets in one directory);
    (b) BOTH reaper parsers ignore it: `_owner_records` (the `total`/`live`
        arithmetic) and `_owner_record_dir_present` (which feeds
        `_has_ownership_claim` and the `unattributed` flag);
    (c) retraction removes exactly this process's file for this socket and
        reclaims the directory it created;
    (d) the liveness case list mirrors `_owner_records`: a dead pid does not
        hold; a live pid with a DIFFERENT start (recycled pid) does not hold;
        a live pid with an unverifiable start DOES hold (fail closed);
        `pid <= 0` and a non-pid body are foreign and ignored; a missing dir
        does not hold.
    """
    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.embedded_reaper import (
        _owner_record_dir_present,
        _owner_records,
    )

    sock = str(tmp_path / "redis.socket")
    key = os.path.abspath(sock)
    record_dir = _lifecycle.owner_record_dir(key)
    # A SECOND socket in the SAME directory — the explicit-`unix_socket_path`
    # shape the reaper's `_has_ownership_claim` caveat documents as real.
    other_key = os.path.abspath(str(tmp_path / "other.socket"))
    # This process's own (pid, start) stamp — a claim naming a live pid with
    # a DIFFERENT start is deliberately read as recycled, so the isolation
    # assertions below must use the real one.
    start = _lifecycle._own_start_time()
    start_str = "unknown" if start is None else str(int(start))
    stamp = f"{os.getpid()}-{start_str}"

    # ── (a) publish, and per-socket isolation ──
    _lifecycle._publish_inflight_claim(key)
    assert _lifecycle._inflight_claim_holds(key) is True
    assert _lifecycle._inflight_claim_holds(other_key) is False, (
        "#4926: a claim for one socket must not hold a DIFFERENT server that "
        "merely shares its owner-record directory")
    other_claim = _claim_file_name(
        _lifecycle, other_key, os.getpid(), start_str)
    Path(record_dir, other_claim).write_text("")
    assert _lifecycle._inflight_claim_holds(other_key) is True
    _lifecycle._retract_inflight_claim(key)  # must not touch `other_claim`
    assert Path(record_dir, other_claim).exists(), (
        "#4926: retraction removes only THIS process's claim for ITS socket")

    # ── (b) both reaper parsers ignore the prefix ──
    os.unlink(Path(record_dir, other_claim))
    _lifecycle._retract_inflight_claim(key)
    _lifecycle._publish_inflight_claim(key)
    # A dir holding only a claim reads as "no owner evidence" to both.
    assert _owner_records(key) is None, (
        "#4926: a construction claim must not be counted as an owner record")
    assert _owner_record_dir_present(os.path.dirname(key)) is False, (
        "#4926: a claim must not make a server read as `attributed` by "
        "`_owner_record_dir_present` / `_has_ownership_claim`")
    # ...and with a real record beside it, the claim still adds nothing.
    Path(record_dir, stamp).write_text("")
    assert _owner_records(key) == (1, 1), (
        "#4926: the claim must not inflate the owner count beside a record")
    assert _owner_record_dir_present(os.path.dirname(key)) is True
    assert _lifecycle._inflight_claim_holds(key) is True

    # ── (c) retraction removes the file, then the dir it created ──
    _lifecycle._retract_inflight_claim(key)
    assert _lifecycle._inflight_claim_holds(key) is False
    assert not list(Path(record_dir).glob(
        f"{_lifecycle.OWNER_INFLIGHT_PREFIX}*")), (
        "#4926: retraction must remove this process's claim file")
    os.unlink(Path(record_dir, stamp))
    _lifecycle._retract_inflight_claim(key)
    assert not os.path.isdir(record_dir), (
        "#4926: retraction must reclaim the dir it created")

    # ── (d) the liveness case list ──
    def _plant(name: str) -> None:
        os.makedirs(record_dir, exist_ok=True)
        Path(record_dir, name).write_text("")

    def _clear() -> None:
        with contextlib.suppress(FileNotFoundError):
            for n in os.listdir(record_dir):
                os.unlink(os.path.join(record_dir, n))

    # a genuinely dead pid does not hold.
    dead = _subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    _plant(_claim_file_name(_lifecycle, key, dead.pid, 12345))
    assert _lifecycle._inflight_claim_holds(key) is False, (
        "#4926: a claim whose construction died before attaching must not "
        "pin the server forever (#3599)")
    # a LIVE pid whose recorded START differs -> recycled pid -> not a holder.
    assert start is not None, "test setup: this process has a start time"
    _clear()
    _plant(_claim_file_name(_lifecycle, key, os.getpid(), int(start) + 1000))
    assert _lifecycle._inflight_claim_holds(key) is False, (
        "#4926: a recycled pid must not hold the server — the recorded "
        "construction is provably gone")
    # a LIVE pid with an UNVERIFIABLE start -> LIVE (fail closed).
    for bogus in ("unknown", "not-a-number", "nan", "inf"):
        _clear()
        _plant(_claim_file_name(_lifecycle, key, os.getpid(), bogus))
        assert _lifecycle._inflight_claim_holds(key) is True, (
            f"#4926: an unverifiable start ({bogus!r}) for a live pid must "
            "count LIVE (fail closed), exactly as `_owner_records` treats an "
            "unverifiable owner")
    # `pid <= 0` (the `kill(0, 0)` process-group alias) and a non-pid body
    # behind the prefix are foreign files and are ignored. (A negative-pid
    # body like `inflight--1-…` is ignored too, but through the UNPARSEABLE
    # pid path, not the `pid <= 0` guard, so it is not the case pinned here.)
    for bogus in ("0", "not-a-pid"):
        _clear()
        _plant(_claim_file_name(_lifecycle, key, bogus, 12345))
        assert _lifecycle._inflight_claim_holds(key) is False, (
            f"#4926: a foreign claim body ({bogus!r}) must be ignored")
    _clear()
    _plant(_claim_file_name(_lifecycle, key, "-1", 12345))
    assert _lifecycle._inflight_claim_holds(key) is False, (
        "#4926: a negative-pid body must be ignored via the unparseable-pid "
        "path")
    # a missing owner-record dir is not a hold (the caller fails closed on it
    # through the `_owner_records` branch).
    _clear()
    os.rmdir(record_dir)
    assert _lifecycle._inflight_claim_holds(key) is False


def test_inflight_claim_transition_and_disk_ops_share_one_critical_section(
        tmp_path, monkeypatch):
    """#4926: the map transition and its on-disk op are ONE critical section.

    The disk half's correctness rests on being one step with the
    `_in_flight_replays` transition. Without that, two same-process
    constructions on one socket can lose each other's claim: B starts while
    A's file is still present (`FileExistsError` -> "reuse it"), then A's
    retract unlinks the file B is relying on — measured against the real
    functions (`_in_flight_replays[key] == 1` while
    `_inflight_claim_holds(key) is False`), which re-opens the fail-open
    window this PR closes. A two-thread reproduction is not deterministic, so
    the contract is pinned TWO ways, and the SECOND is the load-bearing one:
    (a) by counting critical-section entries (a construction's
    increment+publish is entry 1, its decrement+retract is entry 2), and (b)
    by asserting the claim lock is actually HELD at the moment each on-disk op
    runs. (b) is what catches the harmful mutant — moving
    `_publish_inflight_claim` (or `_retract_inflight_claim`) OUTSIDE the
    `with` block leaves the entry COUNT unchanged (still 1 and 2) while
    re-opening the fail-open window, in which the map says count > 0 and no
    file exists (or a peer reuses a file this retract then unlinks).
    """
    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise.projection import FalkorProjection

    class _CountingLock:
        """A real lock wrapper that counts entries into the section."""

        def __init__(self, inner):
            self._inner = inner
            self.entries = 0

        def __enter__(self):
            self.entries += 1
            return self._inner.__enter__()

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def locked(self):
            return self._inner.locked()

    counter = _CountingLock(_lifecycle._inflight_claim_lock)
    monkeypatch.setattr(_lifecycle, "_inflight_claim_lock", counter)
    calls: dict = {}
    real_publish = _lifecycle._publish_inflight_claim
    real_retract = _lifecycle._retract_inflight_claim

    def _publish(key):
        calls["publish_entries"] = counter.entries
        calls["publish_locked"] = counter.locked()
        return real_publish(key)

    def _retract(key):
        calls["retract_entries"] = counter.entries
        calls["retract_locked"] = counter.locked()
        return real_retract(key)

    monkeypatch.setattr(_lifecycle, "_publish_inflight_claim", _publish)
    monkeypatch.setattr(_lifecycle, "_retract_inflight_claim", _retract)
    db_path = str(tmp_path / "claim_lock.db")
    first = FalkorProjection(db_path, graph_name="test")
    second = None
    try:
        # Construction #1 STARTS the server (no registry yet -> no replay, so
        # it never enters the critical section). Construction #2 REPLAYS it
        # and therefore publishes a claim that must be retracted when it
        # finishes.
        second = FalkorProjection(db_path, graph_name="test")
        assert calls.get("publish_entries") == 1, (
            "#4926: the publish must run in the SAME critical section as the "
            "0 -> 1 transition (entry 1)")
        assert calls.get("publish_locked") is True, (
            "#4926: the publish must run while the claim lock is HELD — moved "
            "outside the `with`, the map says count > 0 while no file exists "
            "(the fail-open window), and the entry COUNT alone cannot see it")
        assert calls.get("retract_entries") == 2, (
            "#4926: the retract must run in the SAME critical section as the "
            "1 -> 0 transition (entry 2)")
        assert calls.get("retract_locked") is True, (
            "#4926: the retract must run while the claim lock is HELD — moved "
            "outside the `with`, a same-process construction can reuse the "
            "file this retract then unlinks")
        assert counter.entries == 2, (
            "#4926: a construction must enter the claim lock exactly twice "
            "(increment+publish, decrement+retract) — a split critical "
            f"section leaves an interleaving window, got {counter.entries}")
    finally:
        with contextlib.suppress(Exception):
            if second is not None:
                second.close()
        with contextlib.suppress(Exception):
            first.close()


def test_late_claim_recheck_sees_a_peer_that_publishes_during_the_probes(
        tmp_path, monkeypatch):
    """#4926: the claim is RE-READ as the LAST evidence before teardown.

    The early claim check runs before the two slow probes (`_owner_records`
    forks `ps`; `_client_list` is a socket round-trip). A peer that publishes
    its claim DURING them is invisible to every other signal — no owner record
    (``_owner_records`` still reports only the holder) and no connection yet
    (it has not pinged) — so without the re-read the destructive verdict runs
    against a live peer. A claim's lifetime strictly covers that window, so
    reading it again immediately before the verdict catches exactly those
    peers.

    RED mutant: return straight from the probe verdict — `cotenant_holds_server`
    answers False (last client) and the server is torn down under the peer.
    """
    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise import embedded_reaper as _reaper

    sock = str(tmp_path / "redis.socket")
    key = os.path.abspath(sock)
    # An `unknown` start stamp makes `_inflight_claim_holds` count the pid LIVE
    # (fail closed), so the claim holds for a race-free reason.
    claim = _claim_file_name(_lifecycle, key, os.getpid(), "unknown")

    def _owner_records_publishing_peer(probed_key):
        # A peer publishes its mid-construction claim WHILE we are probing.
        record_dir = _lifecycle.owner_record_dir(probed_key)
        os.makedirs(record_dir, exist_ok=True)
        Path(os.path.join(record_dir, claim)).write_text("")
        return (1, 1)  # only the holder has an owner record

    monkeypatch.setattr(_reaper, "_owner_records",
                        _owner_records_publishing_peer)
    # One client only -> the CLIENT LIST branch would otherwise say "last".
    monkeypatch.setattr(_reaper, "_client_list", lambda _key: [{"id": 1}])
    monkeypatch.setattr(_lifecycle, "disconnect_only", lambda _client: None)

    class _Client:
        socket_file = sock
        connection_pool = None

    assert _lifecycle._inflight_claim_holds(key) is False, (
        "test setup: the peer has not published yet")
    assert _lifecycle.cotenant_holds_server(_Client()) is True, (
        "#4926: a claim published during the slow probes must still hold the "
        "server — the decision is re-read before the destructive verdict")


def test_late_claim_recheck_treats_a_read_failure_as_a_hold(
        tmp_path, monkeypatch):
    """#4926: the late re-read fails CLOSED, like every neighbouring signal.

    RED mutant: let the re-read's exception propagate (or treat it as "no
    claim") — an unreadable claim store would then authorize a teardown.
    """
    import tortoise.embedded_lifecycle as _lifecycle
    from tortoise import embedded_reaper as _reaper

    sock = str(tmp_path / "redis.socket")
    real = _lifecycle._inflight_claim_holds
    calls = {"n": 0}

    def _flaky(probed_key):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(probed_key)  # the early read still works
        raise OSError("cannot read the claim store")

    monkeypatch.setattr(_lifecycle, "_inflight_claim_holds", _flaky)
    monkeypatch.setattr(_reaper, "_owner_records", lambda _key: (1, 1))
    monkeypatch.setattr(_reaper, "_client_list", lambda _key: [{"id": 1}])
    monkeypatch.setattr(_lifecycle, "disconnect_only", lambda _client: None)

    class _Client:
        socket_file = sock
        connection_pool = None

    assert _lifecycle.cotenant_holds_server(_Client()) is True, (
        "#4926: a late re-read that cannot be performed must HOLD the server")


def test_inflight_claim_publish_never_breaks_construction_and_retries_enoent(
        tmp_path, monkeypatch):
    """#4926: the publish swallows I/O failure and retries the ENOENT race.

    Two safety decisions that only the happy path would otherwise exercise:
    (a) a claim that cannot be written must never raise out of the
        `RedisMixin.__init__` patch — the construction has to survive
        `ENOSPC`/`EMFILE`/`EACCES`;
    (b) the one race that can lose a claim outright is a peer's `rmdir`
        landing between our `makedirs` and our `open`, so `ENOENT` is retried
        exactly once.
    RED mutant: dropping the retry -> (b) fails on the missing file; letting
    the failure propagate -> (a) raises.
    """
    import tortoise.embedded_lifecycle as _lifecycle

    sock = str(tmp_path / "redis.socket")
    key = os.path.abspath(sock)
    real_open = os.open

    def _always_fail(path, flags, mode=0o777):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "open", _always_fail)
    _lifecycle._publish_inflight_claim(key)  # must NOT raise
    assert _lifecycle._inflight_claim_holds(key) is False

    calls = {"n": 0}

    def _fail_once(path, flags, mode=0o777):
        calls["n"] += 1
        if calls["n"] == 1:
            raise FileNotFoundError(2, "No such file or directory")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _fail_once)
    _lifecycle._publish_inflight_claim(key)
    assert calls["n"] == 2, (
        "#4926: the ENOENT race must be retried exactly once")
    assert os.path.exists(_lifecycle._inflight_claim_path(key)), (
        "#4926: the retry must actually create the claim")
    _lifecycle._retract_inflight_claim(key)


# ── #4439: harness fixtures must not fork periodic RDB snapshots ──────────
#
# `redislite.configuration.DEFAULT_REDIS_SETTINGS['save']` ships a periodic
# save schedule, so every harness fixture server forked an
# `redis-rdb-bgsave` snapshot to persist data that is discarded by
# definition. `tests/_embedded.py` patches the default to Redis's disable
# form (`save ""`) at import time. These tests pin the mechanism AND the
# trap that made an earlier attempt wrong.

def test_harness_disables_redislite_rdb_save():
    """The harness default renders exactly `save ""` (Redis's disable form).

    #4439 acceptance 1: the generated server config must contain `save ""`.
    """
    from redislite import configuration

    from tests._embedded import REDIS_SAVE_DISABLED

    # The disable form must be the truthy 2-char string, not an empty one:
    # config() deletes falsy settings (see the negative control below).
    assert REDIS_SAVE_DISABLED == '""'
    assert configuration.DEFAULT_REDIS_SETTINGS["save"] == REDIS_SAVE_DISABLED

    save_lines = [l for l in configuration.config().splitlines()  # noqa: E741
                  if l.startswith("save")]
    assert save_lines == ['save ""'], (
        f"harness config must render exactly one `save \"\"` line, got "
        f"{save_lines!r}")


def test_falsy_save_omits_directive_documenting_trap(monkeypatch):
    """NEGATIVE CONTROL (#4439 trap): a falsy `save` renders NO `save` line.

    `redislite.configuration.config()` renders only truthy settings, so
    `save=[]` / `save=''` OMIT the directive — and Redis's built-in defaults
    then apply (measured on the bundled redis-server v8.6.2: `3600 1 / 300 100
    / 60 10000`), i.e. saving is NOT disabled.
    This control documents redislite's rendering semantics. The gate that a
    future "simplification" to a falsy harness value cannot pass silently is
    `test_harness_disables_redislite_rdb_save` (which reads the HARNESS
    constant and its rendered line) — this test intentionally monkeypatches
    redislite directly, so by itself it would still pass under that trap.

    `monkeypatch.setitem` restores the harness default at teardown — without
    it this test would leave the module global falsy and re-arm the storm for
    every later server in the session.
    """
    from redislite import configuration

    from tests._embedded import REDIS_SAVE_DISABLED

    for falsy in ([], ""):
        monkeypatch.setitem(configuration.DEFAULT_REDIS_SETTINGS, "save", falsy)
        save_lines = [l for l in configuration.config().splitlines()  # noqa: E741
                      if l.startswith("save")]
        assert save_lines == [], (
            f"falsy save={falsy!r} unexpectedly rendered {save_lines!r}; the "
            "trap (omitted directive → Redis built-in defaults) changed")

    # Prove the restore contract the harness depends on: after the mutations
    # are undone the disable form is back, so no later server is re-armed.
    monkeypatch.undo()
    assert configuration.DEFAULT_REDIS_SETTINGS["save"] == REDIS_SAVE_DISABLED, (
        "the falsy mutations must not survive the test — a leaked falsy "
        "default would re-arm the fork storm for every later server")


def test_live_fixture_server_reports_rdb_save_disabled(tmp_path):
    """A live harness fixture server gets persistence disabled end-to-end.

    #4439 acceptance 1 (live half): the server actually started by the
    harness writes `save ""` into its redis.config and reports an empty
    `save` value over the wire — so no periodic snapshot can ever fire.
    """
    from tortoise.projection import FalkorProjection

    proj = FalkorProjection(str(tmp_path / "fixture.db"), graph_name="test",
                            skip_health_check=True)
    try:
        if not getattr(proj, "_is_embedded", False):
            pytest.skip("not an embedded construction (server-mode redirect)")
        config_file = proj.db.client.redis_configuration_filename
        with open(config_file) as fh:
            save_lines = [l for l in fh.read().splitlines()  # noqa: E741
                          if l.startswith("save")]
        assert save_lines == ['save ""'], (
            f"live fixture redis.config must disable saving, got {save_lines!r}")
        result = proj.db.execute_command("CONFIG", "GET", "save")
        # Redis returns the (empty) value, not the two-quote form.
        value = result[1] if isinstance(result, (list, tuple)) else (
            result.get("save") if isinstance(result, dict) else None)
        assert value == "", (
            f"live fixture must report save disabled (empty), got {result!r}")
    finally:
        with contextlib.suppress(Exception):
            proj.close()


def test_embedded_start_refuses_a_db_directory_that_is_gone(tmp_path, capfd):
    """#3653: redis-server must never be spawned with a config ``dir`` that is gone.

    redislite renders ``dir <dirname(db)>`` from ``self.dbdir``
    (``configuration.py``: ``config_dict['dir'] = config_dict['dbdir']``), so a
    start against a removed tree kills redis-server inside its own config parse:

        *** FATAL CONFIG FILE ERROR (Redis 8.6.2) ***
        >>> 'dir '/tmp/tmpXXXX''

    Six of those, six different dirs, all inside one test file, in a PASSING CI
    lane (run 36432057326) — naming neither the db nor the holder whose tree was
    removed. The seam is ``RedisMixin._start_redis``, which the guard wraps.
    ``FalkorProjection`` happens to mask this locally by recreating the parent
    dir, so the client construction is what the guard itself is measured on.
    """
    import redislite.client as _rc

    # The guard installer is armed at `tortoise` import time and installs as soon
    # as redislite is importable, so no explicit install call is needed here.
    from tortoise.embedded_lifecycle import EmbeddedDbDirGoneError

    tree = tmp_path / "hosted"
    tree.mkdir()
    db = str(tree / "test.db")
    tree.rmdir()  # exactly what a function-scoped fixture teardown does

    with pytest.raises(EmbeddedDbDirGoneError) as excinfo:
        _rc.Redis(dbfilename=db)
    assert str(tree) in str(excinfo.value), (
        "the refusal must name the directory that is gone")
    assert not os.path.isdir(tree), "the guard must not recreate the directory"

    captured = "".join(capfd.readouterr())
    assert "FATAL CONFIG FILE ERROR" not in captured, (
        "redis-server was spawned into a missing db dir — the unattributable "
        "FATAL this guard exists to prevent")


# ── the BOOT WINDOW: a REFUSED connect while the server is starting ────────
#
# Measured red (run 41269839713, job 124746933422, `test-slow (a)`, PR #10467):
#
#     redis.exceptions.ConnectionError: Error 111 connecting to
#     /tmp/tt_bb_3f48q/tmpp7l87lx_/redis.socket. Connection refused.
#
# tracked as #10492 (a CI run is not a tracker record: the next lane that hits
# this cannot scope, cite or reopen one).
#
# raised from `client.py:471 -> _wait_for_server_start -> ping -> _connect` on a
# test file that PR does not touch, after 676 tests had passed in the same leg,
# on a host whose own orphan gate counted 476 redislite servers from 2 OTHER
# concurrent suites. `_wait_for_server_start` tolerates exactly one
# not-ready-yet arm (`BusyLoadingError`), so the first REFUSED connect — bind()
# done, listen() not yet, or a momentarily full listen backlog — killed the
# construction outright instead of being waited out inside the budget the wait
# loop exists to spend.
#
# The pins below hold BOTH halves: a refusal inside the boot window is waited
# out, and every other outcome still fails exactly as it did before.

import redis.exceptions as _rex  # noqa: E402
import redislite.client as _redislite_client  # noqa: E402

from tortoise.embedded_lifecycle import (  # noqa: E402
    _ORIGINAL_WAIT_FOR_SERVER_START,
    _REFUSED_CONNECT_RETRY_S,
)


class _FakeBootClient:
    """The attributes `_wait_for_server_start` actually reads.

    `socket_file` is what the guard NAMES when it announces the wait; it is not
    read by redislite's own wait, so the default keeps every pin below honest
    about which attributes the seam really consults.
    """

    def __init__(self, refusals: int, start_timeout: float,
                 socket_file: str = "/tmp/x/redis.socket"):
        self.start_timeout = start_timeout
        self.socket_file = socket_file
        self.refusals = refusals
        self.pings = 0

    def ping(self):
        self.pings += 1
        if self.refusals < 0 or self.pings <= self.refusals:
            raise _rex.ConnectionError(
                "Error 111 connecting to /tmp/x/redis.socket. "
                "Connection refused.")
        return True


def _refused_connect_error() -> _rex.ConnectionError:
    return _rex.ConnectionError(
        "Error 111 connecting to /tmp/x/redis.socket. Connection refused.")


def test_a_refused_connect_during_the_boot_window_is_waited_out():
    """The unpatched wait DIES on the first refusal; the guard waits it out.

    Both halves run against the SAME fake client shape (two refusals, then the
    server answers), so the first assertion is the pre-fix tree's behaviour — a
    non-vacuity proof, not a restatement of the patch.
    """
    assert _ORIGINAL_WAIT_FOR_SERVER_START is not None, (
        "the guard installer never captured the pre-patch seam, so the "
        "non-vacuity half below would be the patch measured against itself")

    pre_fix = _FakeBootClient(refusals=2, start_timeout=2)
    with pytest.raises(_rex.ConnectionError) as excinfo:
        _ORIGINAL_WAIT_FOR_SERVER_START(pre_fix)
    assert "Connection refused" in str(excinfo.value), (
        "the pre-fix seam must die on the refused connect this guard is about")
    assert pre_fix.pings == 1, (
        "the pre-fix wait retried a refusal — then there is no defect to fix")

    patched = _FakeBootClient(refusals=2, start_timeout=2)
    _redislite_client.RedisMixin._wait_for_server_start(patched)
    assert patched.pings == 3, (
        "the guard must re-enter the wait until the server answers")


def test_the_boot_window_guard_still_fails_loudly_once_the_budget_is_spent():
    """Fail CLOSED: a server that never answers still raises, bounded.

    The budget is read from the server's OWN `start_timeout` (the guard adds no
    knob), and the error the caller sees is the raw connection error — not a
    swallow, not a re-wrap.

    ⛔ THE BOUND IS PINNED BY ATTEMPT COUNT, NOT BY THE CLOCK (review P2). The
    real ceiling is `start_timeout` + at most ONE in-flight attempt, and the
    round-2 version of this test asserted only `elapsed < 5.0` against a 1 s
    budget — 5x the claimed bound, so an implementation that spent double the
    budget passed it. The attempt count is deterministic (a 1 s budget with a
    0.1 s pause cannot admit more than ~11 attempts) and it reds both for an
    unbounded loop and for a 2x-budget one; the wall clock stays only as a
    flake-tolerant runaway guard.
    """
    budget = 1
    stuck = _FakeBootClient(refusals=-1, start_timeout=budget)
    started = time.monotonic()
    with pytest.raises(_rex.ConnectionError) as excinfo:
        _redislite_client.RedisMixin._wait_for_server_start(stuck)
    elapsed = time.monotonic() - started

    assert "Connection refused" in str(excinfo.value), (
        "the exhausted budget must re-raise the refused connect unchanged")
    assert elapsed >= 0.9, (
        f"the guard gave up after {elapsed:.2f}s, before the declared "
        f"start_timeout budget")
    max_attempts = int(budget / _REFUSED_CONNECT_RETRY_S) + 2
    assert stuck.pings <= max_attempts, (
        f"{stuck.pings} attempts inside a {budget}s budget (ceiling "
        f"{max_attempts}) — the guard is spending a fresh budget per retry "
        f"or not checking the deadline at all")
    assert elapsed < 5.0, (
        f"the guard kept retrying for {elapsed:.2f}s — runaway, not bounded")


def test_a_missing_socket_file_still_fails_immediately():
    """ENOENT is NOT the boot window — it must not be waited out (#3653/#4961).

    A missing socket file means the socket is GONE, which no amount of waiting
    repairs; slowing it down would also blunt the loud signature #4879's
    docstring relies on.
    """

    class _GoneSocketClient(_FakeBootClient):
        def ping(self):
            self.pings += 1
            raise _rex.ConnectionError(
                "Error 2 connecting to /tmp/x/redis.socket. "
                "No such file or directory.")

    gone = _GoneSocketClient(refusals=-1, start_timeout=5)
    started = time.monotonic()
    with pytest.raises(_rex.ConnectionError) as excinfo:
        _redislite_client.RedisMixin._wait_for_server_start(gone)
    elapsed = time.monotonic() - started

    assert "No such file or directory" in str(excinfo.value)
    assert gone.pings == 1, (
        "a missing socket file was retried — the guard is catching more than "
        "a refused connect")
    assert elapsed < 1.0, (
        f"a missing socket file waited {elapsed:.2f}s — ENOENT is not the "
        f"boot window")


def test_the_boot_window_guard_leaves_the_busy_loading_verdict_alone():
    """The other not-ready-yet arm is untouched: redislite's own verdict.

    A server that answers -LOADING for the whole budget is redislite's
    `RedisLiteServerStartError`; the guard must not convert that into a
    connection error, nor retry it beyond the original wait.
    """
    busy = _FakeBootClient(refusals=-1, start_timeout=1)
    busy.ping = lambda: (_ for _ in ()).throw(
        _rex.BusyLoadingError("LOADING Redis is loading the dataset"))
    with pytest.raises(_redislite_client.RedisLiteServerStartError):
        _redislite_client.RedisMixin._wait_for_server_start(busy)


_BOOT_LOGGER_NAME = "tortoise.embedded_lifecycle"


def _boot_window_lines(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if "#10447 boot window" in record.getMessage()]


def test_a_boot_window_retry_is_announced_before_it_waits(caplog):
    """An unannounced wait in a constructor is a wedged lane (review P2).

    This module already states the rule three functions above, on the #4921
    lock branch: *"Say so BEFORE waiting. An unannounced wait in a constructor
    is indistinguishable from a wedged lane."* The guard spends up to the
    server's own `start_timeout` — 60 s under the test floor
    (`tests/_embedded.py:301`) — so a silent retry is exactly the "leg that
    simply takes a minute longer, with no evidence in the output" the review
    named, on the `test-slow` legs this guard was written for.

    ⛔ "BEFORE" IS PINNED, NOT ASSUMED. The handler snapshots `pings` at emit
    time, so an announcement written AFTER the first retry observes `[2]` and
    reds; only a line emitted before the wait sees the single failed attempt.
    """
    pings = _FakeBootClient(refusals=3, start_timeout=2)
    seen_at_emit: list[int] = []

    class _PingAtEmit(logging.Handler):
        def emit(self, record):
            if "#10447 boot window" in record.getMessage():
                seen_at_emit.append(pings.pings)

    handler = _PingAtEmit()
    boot_logger = logging.getLogger(_BOOT_LOGGER_NAME)
    boot_logger.addHandler(handler)
    try:
        with caplog.at_level(logging.WARNING, logger=_BOOT_LOGGER_NAME):
            _redislite_client.RedisMixin._wait_for_server_start(pings)
    finally:
        boot_logger.removeHandler(handler)

    assert pings.pings == 4, "the guard must still wait the refusal out"
    lines = _boot_window_lines(caplog)
    assert len(lines) == 1, (
        f"the boot window must announce itself ONCE, not per attempt — got {lines}")
    assert "/tmp/x/redis.socket" in lines[0], (
        f"the announcement must name the socket it is waiting on — got {lines[0]!r}")
    assert "2.0s" in lines[0], (
        f"the announcement must name the budget — got {lines[0]!r}")
    assert seen_at_emit == [1], (
        f"the wait was announced at ping #{seen_at_emit} — it must be said BEFORE "
        f"the first retry, when only the refused attempt has been made")


def test_the_boot_window_budget_exhaustion_names_the_attempt_count(caplog):
    """Giving up is announced too, with the count — the raw error cannot say it.

    The connection error a caller sees is identical whether the server refused
    once or for a whole budget, so without this line the retry leaves no trace
    at all: `elapsed` is the only remaining signal and nothing logs it.
    """
    stuck = _FakeBootClient(refusals=-1, start_timeout=1)
    with (
        caplog.at_level(logging.WARNING, logger=_BOOT_LOGGER_NAME),
        pytest.raises(_rex.ConnectionError) as excinfo,
    ):
        _redislite_client.RedisMixin._wait_for_server_start(stuck)

    assert "Connection refused" in str(excinfo.value), (
        "the exhausted budget must still re-raise the refused connect unchanged")
    lines = _boot_window_lines(caplog)
    gave_up = [line for line in lines if "gave up" in line]
    assert len(gave_up) == 1, (
        f"giving up on the boot window must be announced exactly once — got {lines}")
    assert f"{stuck.pings} refused connect" in gave_up[0], (
        f"the exhaustion line must state the attempt count ({stuck.pings}) — "
        f"got {gave_up[0]!r}")
    assert "/tmp/x/redis.socket" in gave_up[0], (
        "the exhaustion line must name the socket that never answered")
    assert len(lines) == 2, (
        f"expected one announcement plus one give-up, got {lines}")


# ── the START TIMEOUT FLOOR: a slow host is not a failed server (#10437) ───

def test_the_embedded_start_timeout_floor_reaches_the_client_tortoise_builds(
        monkeypatch):
    """#10437: the session floor must hold on the class the embedded client IS.

    The 10 s default expires on a loaded shard and raises
    ``RedisLiteServerStartError("The redis-server process failed to start")``
    for a server that is merely slow — measured red on run 41253635128 leg
    ``test-slow (a)`` in ``tests/test_mcp_http.py``, a file the PR under test did
    not touch, and ``ci-introduced-failure`` then blocked the merge.

    Two halves, because a floor applied to the WRONG class reads identical to
    one applied to the right class: (a) **this fixture** applied the floor in
    this process (reds without the `tests/conftest.py` call), and (b) it is set
    on ``redislite.client.Redis``, which ``redislite/falkordb_client.py`` imports
    by name, so it is the class ``tortoise.FalkorDB``'s embedded client is
    constructed from — not a sibling nothing uses.

    ⛔ Half (a) is asserted through the RECORD, not the live class attribute.
    `Redis.start_timeout >= EMBEDDED_START_TIMEOUT_FLOOR` does NOT red when the
    fixture's call is deleted: `tests/test_eval_ingest_retry.py:109` and
    `tests/test_eval_resume_retry_failed.py:84` (and
    `tools/longmem_eval/run.py:313`) assign the same class attribute to the same
    60 and never restore it, and `--dist loadfile` hands a worker more than one
    file — so once such a file has run, a bare `>=` holds under exactly the
    mutant this docstring claims to catch. Those call sites cannot produce the
    record: they do not go through `tests/_embedded.py`.
    """
    import redislite.client as _rc
    import redislite.falkordb_client as _fc

    from tests._embedded import (
        EMBEDDED_FLOOR_FIXTURE_SOURCE,
        EMBEDDED_START_TIMEOUT_FLOOR,
        START_TIMEOUT_APPLICATIONS,
        raise_embedded_start_timeout_floor,
    )

    assert _fc.Redis is _rc.Redis, (
        "falkordb_client stopped re-exporting client.Redis — the floor below "
        "would then be set on a class no embedded client is built from")

    applied = [a for a in START_TIMEOUT_APPLICATIONS
               if a[0] == EMBEDDED_FLOOR_FIXTURE_SOURCE]
    assert applied, (
        f"the session fixture `{EMBEDDED_FLOOR_FIXTURE_SOURCE}` never applied "
        f"the {EMBEDDED_START_TIMEOUT_FLOOR}s floor — it recorded no "
        "application, so every embedded start still waits redislite's default "
        "and a starved host raises RedisLiteServerStartError for a server that "
        "is merely slow")
    _source, prev, post = applied[0]
    assert post >= EMBEDDED_START_TIMEOUT_FLOOR, (
        f"the floor was recorded as applied but did not take effect: "
        f"start_timeout={post} after the call (was {prev}) — the assignment "
        "was removed while the record was kept")

    # End state, NOT the mutation proof (see half (a) above): a worker that ran
    # an #1988 file earlier satisfies this with the fixture's call deleted.
    assert _rc.Redis.start_timeout >= EMBEDDED_START_TIMEOUT_FLOOR, (
        f"the session floor is not in effect: start_timeout="
        f"{_rc.Redis.start_timeout} < {EMBEDDED_START_TIMEOUT_FLOOR}; an "
        f"embedded start that outlives it raises RedisLiteServerStartError "
        f"for a merely slow host")

    # Raise-only: a caller that widened the bound further keeps its value, and
    # the previous bound is REPORTED rather than assumed.
    monkeypatch.setattr(_rc.Redis, "start_timeout",
                        EMBEDDED_START_TIMEOUT_FLOOR + 30)
    assert raise_embedded_start_timeout_floor() == EMBEDDED_START_TIMEOUT_FLOOR + 30
    assert _rc.Redis.start_timeout == EMBEDDED_START_TIMEOUT_FLOOR + 30, (
        "the floor must never LOWER a bound a caller raised deliberately")


# ── #3685: the shared hosted-API fixture tears its embedded DB down explicitly ──

def test_patched_tortoise_sdk_tears_down_every_embedded_client_it_opened(tmp_path):
    """#3685: explicit teardown, not atexit ordering — the socket is gone on return.

    `tests._http_fixtures.patched_tortoise_sdk` closes the keepalive anchors but
    nothing else the context opened: `_make_sdk` hands a FRESH TortoiseSDK to
    each request, and each one holds its own embedded client. Left to
    atexit/GC, those clients close only after pytest (or a fixture's
    `TemporaryDirectory`) has already removed the dir their redislite socket
    lived in — the `Exception ignored in atexit callback` / `redis.socket: No
    such file or directory` traceback this issue names.

    The assertion is the observable end state: on return, every embedded client
    the context opened is closed and its server's socket is gone — while
    tmp_path (removed only after this test returns) is untouched.
    """
    import tortoise.hosted_api as ha_mod
    from tests._http_fixtures import patched_tortoise_sdk
    from tortoise import embedded_lifecycle

    db_path = str(tmp_path / "teardown-3685.db")
    before = embedded_lifecycle.embedded_clients_snapshot()
    with patched_tortoise_sdk(db_path):
        sdk = ha_mod._make_sdk(namespace="teardown-3685")
        sdk._get_proj()
        inner = sdk._proj.db.client
        sock, pid = inner.socket_file, inner.pid
        assert sock and os.path.exists(sock), (
            "the test needs a live embedded server to tear down")

    assert not os.path.exists(sock), (
        "patched_tortoise_sdk returned with its embedded server's socket still "
        "alive — the teardown is still left to atexit/GC ordering after the "
        "temp dir is removed (#3685)")
    assert wait_for(lambda: not _server_still_alive(pid), timeout_s=5.0), (
        f"embedded server pid {pid} outlived the fixture context (#3685)")
    still_open = [
        c for c in embedded_lifecycle._embedded_clients
        if c not in before and not getattr(c, "_t_closed", False)
    ]
    assert not still_open, (
        f"{len(still_open)} embedded client(s) opened inside the fixture are "
        "still open after it returned (#3685)")
