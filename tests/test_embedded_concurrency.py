"""Concurrency stress + chaos tests (plan Task 12, Child 3).

Proves the stable-path contract under load (1 server for N processes, no
corruption) and reaper correctness under chaos (kills only idle, handles
SIGKILL mid-sweep, lock release on SIGKILL).
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

# #3752: every scan below must target the PRIVATE per-session temp root.
# `scan_root()` asserts the isolation is installed and refuses to hand back the
# shared system temp dir, so a socket/pid lookup can never again walk the whole
# host temp tree (2 min at 53% CPU) nor match a concurrent suite's
# redis.socket / redis.pid.
from tests._tmpdir_hygiene import SessionRedisResidue, scan_root

pytest.importorskip("redislite")


# #10333: a writer's truthy ``content`` takes the dense-retrieval leg through
# ``compute_embedding``, so a spawner that leaves the real encoder in place runs
# N processes doing bge-small forward passes at once. Left at torch's default,
# EACH writer spawns its own intra-op pool sized to the host's core count, so
# five writers on a 4-core host oversubscribe it ~5x and the forward pass
# degrades ~4x. Which spawners hit the REAL encoder is stated where it matters:
# ``_spawn_live_writer`` does (it never stubs the seam), ``_spawn_writer`` does
# NOT (it installs ``_WRITER_EMBEDDER_STUB`` — see the measurement there). Both
# still pass the pin below, because a writer that later regrows an encoder path
# must not inherit an unbounded pool.
#
# MEASURED, the exact shape of
# ``test_concurrent_writers_live_falkor_no_lost_writes`` (5 writers x 10 writes
# on a live FalkorDB sidecar), two independent boxes:
#
#   4-core host with co-tenant lanes ... torch default 109.2 s / bounded 26.0 s
#   8-core host with co-tenant lanes ... torch default 186.7 s / bounded 16.7 s
#
# Both defaults sat ABOVE the test's own 90 s liveness bound, which reddened the
# REQUIRED ``test-concurrency-falkor`` check (run 40884374618, job 123539933295;
# and again on the #10241 lane at head fcf88d429, job 123936413843) on a head
# that changed nothing in the write path — the bound was measuring thread
# thrash, not a lost write or a hang. Bounding the pool keeps the bound honest:
# it is a HANG detector again, with ~5x headroom over the measured cost instead
# of sitting below it.
#
# Env, not ``torch.set_num_threads``: the child imports torch lazily (inside
# ``compute_embedding``), so the process env is the one lever that is certain
# to apply BEFORE the pool is created, and it bounds the BLAS threads too.
_WRITER_THREAD_ENV = {
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


# How long a writer may go SILENT before it is a hang. This is a PROGRESS
# bound, not a wall-clock budget for the child (see `_WriterProgress`):
# `_spawn_writer`'s child prints `WROTE <i>` only AFTER each write is applied
# server-side (#819), so "a line every N seconds" is a slow host and "no line
# for N seconds" is a hang.
#
# MEASURED, and the reason this constant exists: the writer-death test used a
# flat `w.wait(timeout=60)` on a spawn that first imports torch, boots a
# redislite daemon and loads the embedding model. On an 8-core box at
# `a8e75c45e` the whole test costs **57.38 s** against that 60 s bound —
# **1.05x**, i.e. the bound sat ON the measured cost, so it was measuring how
# loaded the host was. It reddened the REQUIRED `test-carve-out (c)` leg on a
# head that changed nothing in the write path (`subprocess.TimeoutExpired ...
# timed out after 60 seconds`, run 42021088549, job 127259234037), and #10045
# recorded the same test at 232 s on a starved runner. This module already
# carries the identical lesson for the concurrent writers (#10333: "the bound
# was measuring thread thrash, not a lost write or a hang").
#
# 40 s, not 120 s, and the difference is an AGGREGATE property: a per-line
# bound is only attributive if the WHOLE test still finishes before pytest
# gives up. The writer-death test takes FIVE bounded waits (4 staggering
# survivors + the pre-kill read) plus ~9 s of settle sleeps, so the test's
# worst case is 5 x bound + 9 s. At 120 s that is 609 s against the shard's
# per-test `--timeout=300` (`.github/workflows/python-ci.yml:3306`) — pytest
# would fire FIRST, which is exactly the unattributable failure #10045 is
# about, so a per-LINE comparison against the harness (the pin below used to
# stop there) cannot see it. 40 s keeps the aggregate at ~205 s, leaving ~95 s
# of harness headroom, and it is honest because the child no longer pays a
# cold embedder load: measured in this worktree, a child is 0.84 s (0.41 s
# import + FalkorProjection boot, 0.13 s for 10 writes + 10 SAVEs, 0.30 s
# close), so 40 s is ~48x the measured cost of the whole child — several
# times the slowest single line. Pinned by
# `test_the_writer_progress_bound_stays_under_the_suite_per_test_timeout`,
# which asserts the AGGREGATE as well as the per-line bound.
_WRITER_PROGRESS_BOUND_S = 40.0


# #10914 / #10045: the embedded writers must NOT pay a cold bge-small load.
#
# ``_upsert`` with truthy ``content`` reaches ``encode_for_row`` ->
# ``encode_for_store`` -> ``compute_embedding``, and the FIRST write in a fresh
# child therefore does the whole cold load in-process. MEASURED here: 6.9 s of
# a 7.6 s child, i.e. 90% of the child's life is the model, not the write. On
# the CI pool that same load is not a constant — ``tests/conftest.py`` (#6960)
# records it at 50.5 s, and 133.55 s / 204.64 s on the runs that forced the
# pytest lane's own load budget to 270 s, while ``tortoise/embeddings.py:552``
# budgets 90 s for the load ALONE. #10045 measured this very test at 232.12 s
# on a starved runner.
#
# A progress bound alone cannot fix that: the child's first line comes only
# AFTER the load, so its FIRST silent interval IS the load — any per-line bound
# that tolerates the documented 204.64 s is already over the harness's 300 s
# once multiplied by five waits, and any bound under it still calls a cold
# runner a hang. So the cost has to come out, which is the same remedy #10333
# applied to the sibling thread bound ("Bounding the pool keeps the bound
# honest: it is a HANG detector again, with ~5x headroom over the measured cost
# instead of sitting below it").
#
# The stub keeps the write path intact — the vector still goes through the same
# ``_degrade_to_width`` leg and is still STORED, pinned by
# ``test_a_writer_child_carries_a_vector_without_loading_the_model``; only the
# 384-dim bge-small forward pass is replaced, and ID durability across writer
# death never depended on its provenance. The REAL encoder keeps its
# multi-process coverage in
# ``test_concurrent_writers_live_falkor_no_lost_writes`` via
# ``_spawn_live_writer``.
_WRITER_EMBEDDER_STUB = """
import tortoise.embeddings as _emb
_emb.compute_embedding = lambda _content: [0.05] * _emb.EMBEDDING_DIM
"""


def _writer_env():
    """This process's env with each writer's intra-op pool bounded to 1 thread.

    EVERY writer spawner in this module must use it — see
    ``_WRITER_THREAD_ENV`` for the measurement that makes it load-bearing.
    Pinned twice, at the two different claims:
    ``test_every_writer_subprocess_runs_with_a_single_intra_op_thread`` proves
    the env BOUNDS torch, and ``test_every_writer_spawner_passes_the_bounded_env``
    proves each spawner actually HANDS it to its child — a reader that only
    exercises this helper cannot see a spawner that drops ``env=`` (#10333
    review, P3: the earlier docstring claimed the pin covered both).
    """
    return {**os.environ, **_WRITER_THREAD_ENV}


def _spawn_writer(canonical_path, writer_id, writes=5):
    """Spawn a subprocess that writes `writes` keys to the canonical path
    via FalkorProjection. Returns the subprocess."""
    code = f"""
import os, sys, time
os.environ.pop("TORTOISE_DB_URI", None)
os.environ["TORTOISE_DB_PATH"] = {canonical_path!r}
# #10914: no cold embedder load in the child — see _WRITER_EMBEDDER_STUB.
{_WRITER_EMBEDDER_STUB}
from tortoise.projection import FalkorProjection
proj = FalkorProjection()
try:
    for i in range({writes}):
        proj._upsert({{
            "id": "w{writer_id}-k" + str(i),
            "content": "w{writer_id}-content-" + str(i),
            "context": "ctx",
        }})
        # WROTE = completion handshake (de-flake #819): printed only AFTER
        # the write is applied server-side, so a kill on the first WROTE
        # line always leaves >=1 completed write behind. The explicit SAVE
        # keeps RDB + AOF in sync for the writer-death test's survivor-
        # reconnect assertion (deterministic on every host, #879); the #915
        # kill-9 tests deliberately do NOT use this helper (they prove AOF
        # durability with raw _upsert and no SAVE). Graceful close() also
        # persists via redislite's shutdown(save=True).
        proj.db.execute_command("SAVE")
        print("WROTE", i, flush=True)
        time.sleep(0.1)
    print("DONE", {writer_id}, flush=True)
finally:
    proj.close()
    # #10914: report the encoder state by EXECUTION on the child's OWN last
    # line, so a regression that restores the real encoder (and with it the
    # cold load) reds a named arm rather than silently re-arming the cost.
    print("EMBEDDER", "loaded" if _emb.EmbeddingModel._instance is not None
          else "none", flush=True)
"""
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        # #10333: one intra-op thread per writer — five concurrent writers at
        # torch's default reddened a required check on thread thrash, not on a
        # lost write. See _WRITER_THREAD_ENV for the measurement.
        env=_writer_env(),
        start_new_session=True)  # own process group: the writer-death test
    # killpg's the writer. The redis-server child is daemonized (fork +
    # setsid, own session) and SURVIVES the killpg — that's exactly the
    # contract the writer-death test documents (see #879).


class _WriterProgress:
    """Read a `_spawn_writer` child's progress, bounded by SILENCE not by the clock.

    The pre-fix shape was a flat `subprocess.Popen.wait(timeout=60)`, which
    answers "did this host run the child in 60 s" and calls a starved runner a
    deadlock (see `_WRITER_PROGRESS_BOUND_S` for the measurement). Here the
    deadline is reset by every line the child emits, so a slow-but-progressing
    writer passes and a genuinely wedged one fails in `bound_s` seconds,
    naming the label, the bound, the lines seen so far and the child's stderr
    — the pre-fix failure named none of them.

    Every terminal path KILLS a child that is still alive, so a timed-out
    writer can never outlive the failure and trip the tests' own
    "orphans remain" teardown assertion.

    ⛔ THE FIRST READ IS NOT SILENCE. The child is a fresh `[sys.executable,
    "-c", …]`, so ITS START-UP (interpreter import — the cold embedder load
    that used to sit there is stubbed out, #10914) lands before any line can
    exist, and that cost belongs to the HOST. Charging it to `bound_s` is the
    defect this seam removes: measured on one contended core, the first line
    arrived after 1.51 s at 60-way and 4.92 s at 150-way contention, while the
    gaps AFTER it held at a 0.30-0.31 s median (a sleeping child wakes on time)
    — so `bound_s` bounds cadence and start-up is the term that tracks load by
    orders of magnitude. Not a guarantee at any load: a larger sample at 150-way
    showed gaps tailing to ~0.7 s, which can trip a 0.6 s bound — and a gap that
    long IS a real progress stall, which is what that bound is for. Passing
    `startup_s` gives the first read its own budget; the per-line bound is
    unchanged for every read after it.
    """

    def __init__(self, proc, label, bound_s=None, startup_s=None):
        self.proc = proc
        self.label = label
        # ⛔ READ-ONLY STATE (properties below, no setters) AND NO RUNTIME
        # EXEMPTION — both were escapes: round-11 re-armed #10045 with one
        # attribute write, round-12 with one write to the exemption keyword that
        # had replaced the flag. There is now nothing to write and nothing to
        # exempt: the floor below is the only rule, and the start-up trip is
        # exercised with a QUEUE STUB rather than a sub-floor allowance.
        self._bound_s = _WRITER_PROGRESS_BOUND_S if bound_s is None else bound_s
        # `None` keeps the historical behaviour (first line bounded by
        # `bound_s`), so every caller AT THE 40 s DEFAULT is byte-identical —
        # which is why the fake-writer sites in this file were migrated rather
        # than left alone.
        self._startup_s = self._bound_s if startup_s is None else startup_s
        # ⛔ ONE INVARIANT, KEYED ON THE FLOOR: how long the FIRST read gets
        # (`startup_s` when named, else `bound_s`). An earlier version asserted
        # "strictly looser than bound_s" and "not omitted at a tight bound" as
        # separate rules, and both refused constructions the seam itself then
        # blessed — `bound_s=40, startup_s=40` versus `bound_s=40` alone, the
        # same resulting state — while claiming a trip the numbers do not produce
        # (`bound_s=30` with no allowance is twice this file's floor). Round-10
        # review ran every one of those inputs. The floor is what makes the first
        # read survive a loaded host, so it is the only thing worth asserting.
        # Refused HERE and again on the FIRST READ
        # (`_refuse_a_lowered_allowance`), because `startup_s` is a plain
        # attribute and can be lowered after construction (#10045 round-9).
        given = ("the default (`None`)" if startup_s is None
                 else f"{startup_s:g}s")
        if self._startup_s < _MIN_STARTUP_ALLOWANCE_S:
            raise ValueError(
                f"the FIRST read would get {self._startup_s:g}s "
                f"(startup_s={given}, bound_s={self.bound_s:g}s) — under the "
                f"{_MIN_STARTUP_ALLOWANCE_S:g}s floor, which is 3x the "
                f"{_MEASURED_WORST_STARTUP_S:g}s start-up measured for this "
                "child shape. On a loaded host that first read trips and the "
                "failure reads as a hang: that is the #10045 false red. Name "
                f"`startup_s=` at least {_MIN_STARTUP_ALLOWANCE_S:g}s, or raise "
                "`bound_s` above it")
        #: Counts `_read()` calls. The FIRST-read guard keys on THIS and not on
        #: `_lines`, because `_lines` is a list any helper can append to without an
        #: assignment: `prog._lines.append("")` made the guard skip and reproduced
        #: #10045 verbatim with the pin green (round-13 review). `_reads` is only
        #: ever written here and in `_read()`, and it is in the read-only set.
        self._reads = 0
        self._lines: list[str] = []
        self._q: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self._q.put(line)
        finally:
            self._q.put(None)  # EOF sentinel

    def _fail(self, why, note=None):
        self.kill()
        err = ""
        with contextlib.suppress(OSError, ValueError):
            err = (self.proc.stderr.read() or "").strip()
        seen = "".join(self._lines).strip() or "<none>"
        if note is None:
            note = f"bound {self.bound_s:g}s per line"
        raise AssertionError(
            f"{self.label}: {why} ({note}). "
            f"lines seen: {seen!r}. stderr: {err or '<empty>'!r}"
        )

    #: ⛔ READ-ONLY, DELIBERATELY. These are properties with no setters, so
    #: `prog.startup_s = 0.6` raises `AttributeError` instead of silently re-arming
    #: #10045 (round-11 review re-armed it with exactly one attribute write while
    #: every static rule stayed green). They read through `getattr` because an
    #: object built with `__new__` never ran `__init__`, and the first-read guard
    #: below must still refuse it by name instead of dying with an `AttributeError`.
    @property
    def bound_s(self):
        return getattr(self, "_bound_s", None)

    @property
    def startup_s(self):
        return getattr(self, "_startup_s", None)

    def _refuse_a_lowered_allowance(self):
        """⛔ RE-CHECK ON THE FIRST READ, not only at construction.

        `__init__` cannot be the whole guarantee on its own: the check is repeated
        here so an object that never ran `__init__` (`__new__`) is still refused by
        name. There is NO opt-out: round-11 showed a method patch was a two-line
        escape, round-12 showed the construction keyword that replaced it was the
        same flag under a new name (one `object.__setattr__` and the floor was
        gone). So nothing run-time can exempt an object — the start-up trip is
        exercised with a queue stub instead of a sub-floor allowance.
        """
        if getattr(self, "_reads", 0):
            return  # not the first read
        # ⛔ THE CADENCE BOUND IS CHECKED FIRST, and that order is load-bearing:
        # with a legal allowance the allowance short-circuit returned before the
        # bound was ever read, so a deleted `_bound_s` survived the first read and
        # the SECOND read waited on `q.get(timeout=None)` — forever (round-13
        # follow-up, measured: `timeout 20` → exit 124). An unbounded wait reports
        # host load as nothing at all, which is the failure mode #10045 is about.
        bound = self.bound_s
        if not isinstance(bound, (int, float)):
            why = (
                f"the cadence bound is {bound!r} — a bound that is gone (or was "
                "replaced with a non-number) is an UNBOUNDED wait, which reports "
                "host load as nothing at all instead of as slowness (#10045)")
            if getattr(self, "proc", None) is not None:
                self._fail(why)
            raise AssertionError(
                f"{getattr(self, 'label', '<uninitialised>')}: {why}")
        allow = self.startup_s
        if (isinstance(allow, (int, float))
                and allow >= _MIN_STARTUP_ALLOWANCE_S):
            return  # the first read is long enough to survive a loaded host
        why = (
            f"startup_s={allow} gives the FIRST read less than the "
            f"{_MIN_STARTUP_ALLOWANCE_S:g}s floor — the object was built without "
            "`__init__` or with a bound that does not clear the measured start-up, "
            "which re-arms the #10045 false red this class exists to prevent")
        if getattr(self, "proc", None) is not None:
            self._fail(why)
        raise AssertionError(f"{getattr(self, 'label', '<uninitialised>')}: {why}")

    def _read(self):
        """One bounded read: `startup_s` for the first line, `bound_s` after it.

        Splitting the two is what keeps "a hang, not slowness" TRUE: a child
        that has not printed yet may simply be starting on a loaded host
        (#10045's remedy reddened `test-carve-out (b)` on 94e250da5a92 with
        `lines seen: '<none>'` for exactly this reason), while a child that
        stops talking AFTER a line really has stopped making progress.
        """
        self._refuse_a_lowered_allowance()
        self._reads += 1
        bound = self.bound_s
        # ⛔ THE BRANCH KEYS ON THE COUNTER, NOT ON `_lines`. `_lines` is a list
        # anything can append to: one `prog._lines.append("")` made this method take
        # the PER-LINE branch on the very first read and trip at the 0.6 s cadence
        # — #10045 verbatim, `lines seen: '<none>'`, with the static pin green
        # (round-13 review). `_reads` is written only here and in `__init__`.
        if self._reads > 1:
            try:
                return self._q.get(timeout=bound)
            except queue.Empty:
                self._fail(f"no progress for {bound:g}s — a hang, not slowness")
        if self.startup_s != self.bound_s:
            try:
                return self._q.get(timeout=self.startup_s)
            except queue.Empty:
                # Past the WHOLE allowance, the hang reading is the correct one
                # — do not tell the reader this is "not a hang" (the previous
                # wording did, while `_fail` killed the child).
                self._fail(
                    f"no first line within the {self.startup_s:g}s start-up "
                    "allowance — a hang, not slowness",
                    note=(f"start-up allowance {self.startup_s:g}s, then "
                          f"{self.bound_s:g}s per line"),
                )
        # Default callers (the real `_spawn_writer` children) did NOT separate
        # the two, and their first silent interval is not start-up alone: it
        # also covers the child's first WRITE (the module's own `_spawn_writer`
        # note — `WROTE` is printed only after the write is applied). So keep
        # #10045's own diagnostic here rather than asserting "not a hang" about
        # an interval that a wedged write can produce.
        try:
            return self._q.get(timeout=bound)
        except queue.Empty:
            self._fail(f"no progress for {bound:g}s — a hang, not slowness")

    def next_line(self):
        """The child's next stdout line; fails if it stays silent too long."""
        line = self._read()
        if line is None:
            self._fail("stdout closed with no further progress")
        self._lines.append(line)
        return line

    def drain(self):
        """All remaining lines up to EOF, then require a clean exit."""
        while True:
            line = self._read()
            if line is None:
                break
            self._lines.append(line)
        # ⛔ Not `bound_s`: that is a per-LINE cadence, and after EOF the parent
        # still has to be scheduled to reap. A sub-second cadence bound there
        # turns host load into an unattributed `TimeoutExpired` — the very
        # "load charged as a hang" class #10045 is about (round-11 review, which
        # flagged it as latent rather than reproduced).
        rc = self.proc.wait(timeout=max(self.bound_s, _MIN_STARTUP_ALLOWANCE_S))
        if rc != 0:
            self._fail(f"writer exited rc={rc}")
        return self._lines

    def kill(self):
        """Kill the child's process group if it is still alive (idempotent)."""
        if self.proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=10)


def _count_redis_servers(path=None):
    """Count redis-server processes bound to a canonical DB path.

    NOTE: redislite's redis-server cmdline shows only the unix socket in a
    tempdir — never the DB path. So we count servers whose socket tempdir
    contains a redis.config pointing `dir`/`dbfilename` at the canonical
    path (read each candidate's redis.config).
    """
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True,
                         text=True).stdout
    if path is None:
        return sum(1 for l in out.splitlines()  # noqa: E741
                   if "redislite/bin/redis-server" in l)
    # Map each server's socket tempdir -> check its redis.config for the path.
    # Use realpath on BOTH sides (macOS /var -> /private/var symlink).
    import glob as _glob  # noqa: F401
    tmp = os.path.realpath(scan_root())  # #3752: private root, not the shared temp dir
    want_dir = os.path.realpath(os.path.dirname(path))
    want_name = os.path.basename(path)
    n = 0
    for root, dirs, files in os.walk(tmp):  # noqa: B007
        if "redis.socket" in files and "redis.config" in files:
            try:
                cfg = open(os.path.join(root, "redis.config")).read()  # noqa: SIM115
            except OSError:
                continue
            cfg_dir = None
            cfg_name = None
            for line in cfg.splitlines():
                line = line.strip()
                if line.startswith("dir "):
                    cfg_dir = line.split("'")[1] if "'" in line else None
                elif line.startswith("dbfilename "):
                    cfg_name = line.split("'")[1] if "'" in line else None
            if cfg_name == want_name and cfg_dir and \
                    os.path.realpath(cfg_dir) == want_dir:
                n += 1
    return n


def _spawn_live_writer(writer_id, writes=10):
    """Spawn a subprocess that writes `writes` keys to the LIVE sidecar graph
    (test_live_mw_tortoise) via FalkorProjection.from_uri (#942).

    Inherits the parent env (TORTOISE_DB_URI must pass through) with each
    writer's intra-op pool bounded to one thread (`_writer_env`, #10333) —
    deliberately NOT the embedded _spawn_writer helper, which pops
    TORTOISE_DB_URI and forces TORTOISE_DB_PATH (embedded by design)."""
    code = f"""
import os, time
from tortoise.projection import FalkorProjection
uri = os.environ["TORTOISE_DB_URI"]
proj = FalkorProjection.from_uri(uri, graph_name="test_live_mw_tortoise")
try:
    for i in range({writes}):
        proj._upsert({{
            "id": "w{writer_id}-k" + str(i),
            "content": "w{writer_id}-content-" + str(i),
            "context": "ctx",
        }})
        print("WROTE", i, flush=True)
    print("DONE", {writer_id}, flush=True)
finally:
    proj.close()
"""
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=_writer_env())  # #10333 — see _WRITER_THREAD_ENV


def test_concurrent_writers_live_falkor_no_lost_writes():
    """5 concurrent subprocess writers on ONE live server — no lost writes (#942).

    The embedded failure mode (concurrent multi-process writers lose data on
    one file) must not exist on the durable path. CI's test-concurrency-falkor
    job sets TORTOISE_DB_URI; elsewhere this skips visibly.
    """
    from _live_utils import _skip_unless_live_uri  # noqa: I001
    from tortoise.projection import FalkorProjection

    _skip_unless_live_uri()
    uri = os.environ["TORTOISE_DB_URI"]

    # Reset the shared graph (test-prefixed name passes _assert_test_graph).
    proj = FalkorProjection.from_uri(uri, graph_name="test_live_mw_tortoise")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.close()

    procs = [_spawn_live_writer(i, writes=10) for i in range(5)]
    for p_ in procs:
        # 90 s is a HANG bound, not the expected cost: with each writer's
        # intra-op pool bounded (`_WRITER_THREAD_ENV`, #10333) the measured
        # wall is 16.7-26.0 s with co-tenant load, so this keeps ~3.5x
        # headroom. It sat BELOW the unbounded cost (109.2-186.7 s) until
        # #10333, which is what reddened the required test-concurrency-falkor
        # check.
        p_.wait(timeout=90)
        assert p_.returncode == 0, p_.stderr.read()

    proj = FalkorProjection.from_uri(uri, graph_name="test_live_mw_tortoise")
    try:
        rows = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert rows and rows[0][0] == 50, f"expected 50 points (5x10), got {rows}"
        rows = proj.g.query("MATCH (n:Point) RETURN n.id").result_set
        ids = {r[0] for r in rows}
        expected = {f"w{i}-k{j}" for i in range(5) for j in range(10)}
        missing = expected - ids
        assert not missing, f"lost writes: {len(missing)} of {len(expected)} missing"
        assert len(ids) == 50, f"duplicate ids: {len(ids)} unique of 50"
    finally:
        proj.close()


def _canonical_path():
    d = tempfile.mkdtemp(prefix="tortoise-concurrency-")
    return os.path.join(d, "canonical.db")


def test_every_writer_subprocess_runs_with_a_single_intra_op_thread():
    """#10333: a writer's env must bound torch's intra-op pool to one thread.

    Non-vacuous by EXECUTION, not by reading the helper: the child actually
    imports torch with exactly the env the spawners hand their writers and
    reports the pool it built. Pre-#10333 this reds twice over (no
    ``_writer_env``, and torch defaults to ``os.cpu_count()`` threads), and it
    stays red if the env var is dropped, misspelled, or stops bounding torch.

    The bound matters because each writer computes one EMBEDDING per write: at
    torch's default, five writers with co-tenant load oversubscribed the host
    and the measured 5x10 write loop went 16.7-26.0 s -> 109.2-186.7 s, past the
    test's own 90 s hang bound — a required-check red caused by thread thrash.
    See ``_WRITER_THREAD_ENV``.
    """
    env = _writer_env()
    for var in _WRITER_THREAD_ENV:
        assert env[var] == "1", f"{var} must bound a writer's pool to one thread"
    child = subprocess.run(
        [sys.executable, "-c", "import torch; print(torch.get_num_threads())"],
        env=env, capture_output=True, text=True, timeout=180)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "1", (
        f"a writer subprocess built a {child.stdout.strip()}-thread intra-op "
        "pool; five of those oversubscribe the runner (#10333)")


def test_every_writer_spawner_passes_the_bounded_env():
    """#10333: the SPAWNERS, not just the helper.

    ``test_every_writer_subprocess_runs_with_a_single_intra_op_thread`` above
    proves that ``_writer_env()`` bounds torch — but it builds that env itself,
    so dropping ``env=_writer_env()`` from EITHER spawner left the module green
    while five unbounded writers once again oversubscribed the runner. This pin
    intercepts ``subprocess.Popen`` and asserts the kwargs each spawner really
    hands its child, so the deletion reds here by name.

    No server, no writes: the Popen is replaced before the spawner builds its
    child, so this runs in milliseconds and needs neither the embedded nor the
    live lane.
    """
    import tests.test_embedded_concurrency as mod

    captured = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            captured.append(kwargs)
            self.pid = -1

    real_popen = mod.subprocess.Popen
    mod.subprocess.Popen = _FakePopen
    try:
        mod._spawn_writer(_canonical_path(), 0, writes=1)
        mod._spawn_live_writer(0, writes=1)
    finally:
        mod.subprocess.Popen = real_popen

    assert len(captured) == 2, (
        f"both spawners must reach Popen exactly once; saw {len(captured)}")
    for kwargs in captured:
        env = kwargs.get("env")
        assert env is not None, (
            "a writer spawner passed NO env= — the child then inherits torch's "
            "default intra-op pool, which is the #10333 oversubscription")
        for var in _WRITER_THREAD_ENV:
            assert env.get(var) == "1", (
                f"a writer spawner handed its child {var}={env.get(var)!r}; "
                "every writer must be bounded to one intra-op thread (#10333)")


#: Kill + reap + teardown margin, PER failing arm (#10045's pin below) — NOT
#: sleep time (its sleeps total ~2.6 s). Each `_fail` SIGKILLs a process group
#: and waits up to 10 s, and the suite reaps orphans at teardown, so the worst
#: case is budgeted in seconds of housekeeping rather than of sleeping.
_REAP_MARGIN_S = 15


#: The MEASURED worst start-up this seam must absorb — one contended core: 0.01 s
#: idle, 1.51 s at 60-way, 4.92 s at 150-way. Named (not repeated as a literal)
#: because the allowance floor below is DERIVED from it.
_MEASURED_WORST_STARTUP_S = 4.92

#: A real allowance must clear that measurement by 3x. ⛔ `startup_s > bound_s`
#: ALONE is NOT the invariant: `bound_s=0.6, startup_s=1.0` is looser, is ~5x
#: below the measured start-up, and re-arms #10045 at a slightly larger number —
#: while a presence/sign check blesses it (round-6 review: the `startup_s=1.0`
#: mutant stayed GREEN on both halves). So the MAGNITUDE is pinned too.
_MIN_STARTUP_ALLOWANCE_S = 3 * _MEASURED_WORST_STARTUP_S


#: The helper's name, ASSEMBLED rather than written out. The static pin below
#: forbids that name appearing anywhere in this module other than as the direct
#: callee of a call — including as a string a `getattr` could resolve — and the
#: pin's own scanner lives in the module it scans. Spelled as one literal, the
#: scanner would flag itself; two fragments, no constant equals the name.
_WP_NAME = "_Writer" + "Progress"

#: The trip subclass's name, assembled for the same reason as `_WP_NAME`: the pin
#: below forbids this name appearing as anything but the callee of a call, and a
#: literal would make the pin flag its own scanner.


#: The fake writer's START-UP allowance (#10045's remedy, fixed here). A fresh
#: `[sys.executable, "-c", …]` child pays the host's interpreter start-up before
#: it can print its first line, and that cost belongs to the HOST, not to the
#: writer's cadence. Measured on one core, first line: 0.01 s idle, 1.51 s at
#: 60-way contention, 4.92 s at 150-way — against per-line bounds of 0.5-0.6 s
#: below, while the gaps AFTER it held at a 0.30-0.31 s median at every level
#: (with ~0.7 s tails at 150-way, which a cadence bound is MEANT to trip). That
#: is how `test-carve-out (b)` reddened on 94e250da5a92 with `lines seen: '<none>'`.
#:
#: 30 s is ~6x the worst start-up measured here (`_MEASURED_WORST_STARTUP_S`
#: is 4.92 s), and comfortably above `_MIN_STARTUP_ALLOWANCE_S`. ⛔ Do not re-derive it
#: by multiplying that measurement by the ARM64 pool's ~7.9x whole-suite ratio:
#: 4.92 s ALREADY carries this host's contention, while the 7.9x was measured
#: against an idle hosted baseline (~0.01-0.1 s for interpreter start-up), so the
#: product double-counts load and demands ~39 s for a term the factor does not
#: govern.
#:
#: Pinned on both sides in
#: `test_a_slow_starting_writer_is_not_a_hang_but_a_silent_one_still_is`, so it
#: can neither drift to "no bound" (the pre-fix shape #10045 replaced) nor climb
#: towards the harness's per-test `--timeout`, where a hang would come back as an
#: unattributable pytest-timeout.
_FAKE_WRITER_STARTUP_S = 30.0


def _fake_writer(lines=6, gap=0.3, tail_sleep=0, start_sleep=0):
    """Spawn a stand-in writer that prints `lines` WROTE lines `gap` apart.

    Cheaper than the real writer by three orders of magnitude (no torch, no
    redislite, no graph) — it exists to exercise the BOUND, not the write path.
    `start_sleep` models the HOST-side start-up cost a real interpreter pays
    before its first line; it is a sleep so it is deterministic on an idle box.
    """
    code = (
        "import time\n"
        f"time.sleep({start_sleep})\n"
        f"for i in range({lines}):\n"
        "    print('WROTE', i, flush=True)\n"
        f"    time.sleep({gap})\n"
        f"time.sleep({tail_sleep})\n"
        "print('DONE', flush=True)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True)


def test_the_writer_wait_is_a_progress_bound_not_a_wall_clock():
    """#10045: the survivor wait must bound SILENCE, not the host's speed.

    The pre-fix shape was `w.wait(timeout=60)` — a total elapsed budget on a
    spawn that imports torch and loads an embedding model. Measured at
    `a8e75c45e`: 57.38 s against that 60 s bound (1.05x), and on a starved
    runner it exceeded it, reddening the required `test-carve-out (c)` leg on
    a head that touches nothing in the write path.

    Both halves are measured on the SAME child shape so the discriminating
    power is shown, not asserted: a flat 0.6 s `wait()` on a ~1.8 s child
    raises `TimeoutExpired` (the pre-fix semantics), while `_WriterProgress`
    with a 0.6 s per-line bound reads it to completion because the child never
    goes silent for 0.6 s.

    ⛔ The progress half passes `startup_s`: the child's FIRST line cannot
    exist until its interpreter has started, and that is the host's cost, not
    the writer's cadence. Charged to this 0.6 s bound it reddened
    `test-carve-out (b)` on 94e250da5a92 (`pi-runner-vm-4`, ARM64) with
    `lines seen: '<none>'` — the first-line trip, reproduced out of pytest at
    60-way core contention. The cadence half is untouched: the silent-writer
    test below still trips at 0.5 s — and it passes the allowance for its own
    first read for the same reason, so the trip it measures is the one AFTER a
    line has arrived.
    """
    bound = 0.6

    flat = _fake_writer()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            flat.wait(timeout=bound)
    finally:
        os.killpg(flat.pid, signal.SIGKILL)
        flat.wait()

    progressing = _fake_writer()
    seen = _WriterProgress(progressing, "progressing writer", bound_s=bound,
                           startup_s=_FAKE_WRITER_STARTUP_S).drain()
    assert [ln for ln in seen if ln.startswith("WROTE")] == [
        f"WROTE {i}\n" for i in range(6)], seen
    assert seen[-1].startswith("DONE"), seen


def test_a_slow_starting_writer_is_not_a_hang_but_a_silent_one_still_is():
    """#10045: `startup_s` absorbs start-up and NOTHING else.

    An allowance added to a hang detector is only safe if it cannot be spent
    twice, so both ends are asserted on deterministic children (a sleep, not
    contention — this pin must not flake on an idle box):

    * a child that sleeps 1.5 s BEFORE its first line — 2.5x the 0.6 s bound
      under test — reads to completion, which is the false red that
      `test-carve-out (b)` recorded on 94e250da5a92;
    * the same helper still trips at the per-line bound once a child has
      started and then gone silent, so `startup_s` never buys a wedged child
      30 s of grace after some progress.
    """
    # Bounded on BOTH sides, each derived rather than remembered: the lower
    # bound from the start-up measured for this exact child shape
    # (`_MEASURED_WORST_STARTUP_S` — 4.92 s at 150-way contention on one core;
    # 1.51 s at 60-way), the upper bound from the per-test `--timeout` the
    # workflow actually declares — a literal here would be the "remembered
    # number" the sibling pin below refuses.
    assert _MIN_STARTUP_ALLOWANCE_S <= _FAKE_WRITER_STARTUP_S, (
        f"_FAKE_WRITER_STARTUP_S={_FAKE_WRITER_STARTUP_S:g}s leaves under 3x "
        f"margin over the measured start-up ({_MEASURED_WORST_STARTUP_S:g}s) — a "
        "loaded host would trip its own allowance, which is the false red this "
        "seam exists to remove (#10045)")
    # The REAL writers' default must also clear that floor: `startup_s` falls
    # back to `bound_s` there, so a drift of the default below the start-up cost
    # re-arms the identical false red at every `_spawn_writer` site with no test
    # noticing. (Their child is heavier than the fake one — it also boots
    # redislite and a graph — so this is a FLOOR, not a target.)
    assert _MIN_STARTUP_ALLOWANCE_S <= _WRITER_PROGRESS_BOUND_S, (
        f"_WRITER_PROGRESS_BOUND_S={_WRITER_PROGRESS_BOUND_S:g}s no longer"
        f" clears 3x the measured start-up ({_MEASURED_WORST_STARTUP_S:g}s); the"
        " real writers keep the first-read default, so this reds their legs too")
    workflow = (Path(__file__).resolve().parent.parent
                / ".github" / "workflows" / "python-ci.yml")
    declared = "\n".join(line.split("#", 1)[0]
                        for line in workflow.read_text().splitlines())
    # Both spellings: `--timeout=300` is what the workflow uses today, but a
    # valid `--timeout 300` would previously parse to an EMPTY set and red this
    # pin on a correct workflow (round-6 review). A parse is not allowed to
    # depend on a spelling the tool it parses accepts.
    per_test = {int(n) for n in re.findall(r"--timeout[= ](\d+)", declared)}
    assert per_test, "the workflow declares no per-test --timeout= at all"
    # TWO of this test's arms can each spend a full allowance, and EACH failing
    # arm costs its own kill/reap margin (NOT sleep time — the sleeps total ~2.6 s;
    # the margin covers `_fail`'s SIGKILL + `wait` + the suite's teardown), and the
    # whole worst case must fit a THIRD of the harness's per-test kill — a start-up
    # hang has to be reported by name, with the pytest-timeout left as a backstop
    # rather than the reporter (#10045). A bare `2S + margin < timeout` would not
    # do: it passes for any S up to ~142 s, i.e. it would bless the very value this
    # pin exists to reject.
    worst_case_s = 2 * _FAKE_WRITER_STARTUP_S + 2 * _REAP_MARGIN_S
    assert 3 * worst_case_s <= min(per_test), (
        f"this test's worst case is {worst_case_s:g}s "
        f"(2 start-up allowances x {_FAKE_WRITER_STARTUP_S:g}s + 2 failing arms x "
        f"{_REAP_MARGIN_S:g}s kill/reap margin), more than a third of the "
        f"per-test --timeout= of {min(per_test)}s — a start-up hang would land "
        "as an unattributable pytest-timeout")

    # THE DEFECT WAS A CALL SITE, so the sites are pinned by source: a
    # helper-only pin cannot see a caller that drops an argument (the same
    # doctrine as `test_the_writer_death_test_bounds_every_wait`). The rule is
    # deliberately not "bound_s is a small literal" — the site that actually
    # reddened `test-carve-out (b)` passes `bound_s=bound`, a NAME, and a
    # literal-only filter would skip it (round-2 review, confidence 92) — nor
    # "the child is a `_spawn_writer`" — the real-writer sites pass their child
    # in a variable. So every call's FIRST-read allowance is graded, wherever it
    # sits: the floor (`_MIN_STARTUP_ALLOWANCE_S`) and the inventory that a site
    # has not left the walk. ⛔ NOT "every call names both bounds" — an earlier
    # version of this comment said that, plus "`startup_s=None` only at the 40 s
    # bound" and "looser than its cadence bound", and all three are now FALSE:
    # `bound_s=30` alone, `bound_s=0.6, startup_s=20` and the all-defaults call
    # all construct correctly (round-11 review measured each). The single rule is
    # `startup_s` when named, else `bound_s`, is the first read's length and must
    # clear the floor.
    #
    # ⛔ THIS HALF IS ATTRIBUTION AND INVENTORY, NOT THE ONLY DEFENCE. `__init__`
    # refuses a sub-floor allowance on EVERY construction path, so a site reached
    # through `globals()`, `eval`, a wrapper or an alias still cannot re-arm #10045
    # (round-7 review proved the static walk alone could not see one). What this
    # walk adds is the LINE NUMBER — which site to fix — plus the inventory that
    # notices a site leaving it. So a shape this walk cannot grade is refused for
    # THAT reason, and never asserted away as if the walk were the guarantee.
    tree = ast.parse(Path(__file__).read_text())
    parents = {child: node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    # ⛔ THE ALIAS REFUSAL IS A POSITIVE RULE, NOT A LIST OF SHAPES.
    # The previous version refused only `X = _WriterProgress` and
    # `getattr(..., "_WriterProgress")`, so `_WP, = (_WriterProgress,)` routed a
    # call site around BOTH halves and the pin stayed GREEN with its bounds
    # unchecked (round-6 review, verified as a mutant). Enumerating the escapes
    # is the same losing game as enumerating the bypasses, so instead: the ONLY
    # legal appearance of the name is as the callee of a call. Anything else — a
    # tuple element, a `partial(...)` argument, a subscript, an attribute, a
    # `getattr` string — reds by line without needing to know the shape.
    alias_sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == _WP_NAME:
            callee = parents.get(node)
            if not (isinstance(callee, ast.Call) and callee.func is node):
                alias_sites.append(node.lineno)
        elif isinstance(node, ast.Constant) and node.value == _WP_NAME:
            # `getattr(m, <the name>)` / `globals()[...]` / `eval` bait: the name
            # is only ever a NAME here, never a string.
            alias_sites.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == _WP_NAME:
            # `mod.<the name>(...)` — a call this walk cannot resolve.
            alias_sites.append(node.lineno)
    assert not alias_sites, (
        f"lines {alias_sites}: `_WriterProgress` appears as something other than "
        "the direct callee of a call — it is aliased, spread through `partial`/"
        "`getattr`, or reached as an attribute, so its call sites drop out of "
        "this pin's walk and go bounds-unchecked. Write a direct call")

    # ⛔ A BOUND IS GRADED BY ITS VALUE, NOT ITS SPELLING. An allow-list of names
    # failed in BOTH directions at once (round-8 review, each verified): it
    # admitted a 0.5 s constant by NAME, i.e. #10045 re-armed -
    # at any site that named it, and it refused `_WRITER_PROGRESS_BOUND_S` (40 s,
    # the value the blessed `None` arm itself produces) with a message claiming the
    # pin "cannot see how large" a module constant it had just parsed. Names
    # RESOLVE against this module, so every spelling is graded by the same floor
    # and the same strictly-looser arm as a literal.
    def _bound_value(node):
        """The number a bound expression denotes, or `None` if this pin cannot
        resolve it (a LOCAL name, e.g. the `bound_s=bound` at the site that
        reddened `test-carve-out (b)`, is invisible to a static walk)."""
        if isinstance(node, ast.Constant):
            value = node.value
        elif isinstance(node, ast.Name) and node.id in globals():
            value = globals()[node.id]
        else:
            return None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        return None

    def _wp_calls(scope):
        """Every `_WriterProgress(...)` call directly in a statement list."""
        return [n for stmt in scope for n in ast.walk(stmt)
                if isinstance(n, ast.Call)
                and getattr(n.func, "id", None) == _WP_NAME]

    def deliberate_refusal(node):
        """Is this the SOLE call whose `ValueError` a `pytest.raises` expects?

        The two refusal arms construct exactly the shapes the rules forbid, so
        they must be exempt from the static walk — and ONLY the call that is
        expected to raise, in a block where everything else would have run.
        ⛔ "under an ancestor `with pytest.raises(ValueError)`" was TOO BROAD: a
        working, defective site placed before the raising one inside the same
        block was exempted and really executed, while the trailing `ValueError`
        satisfied the `with` (round-7 review, verified green). Requiring the sole
        call restores the meaning, and the exempt count is pinned below so an
        extra block cannot appear unnoticed.
        """
        cur = parents.get(node)
        while cur is not None:
            if isinstance(cur, ast.With):
                for item in cur.items:
                    ctx = item.context_expr
                    if (isinstance(ctx, ast.Call)
                            and getattr(ctx.func, "attr", None) == "raises"
                            and ctx.args
                            and isinstance(ctx.args[0], ast.Name)
                            and ctx.args[0].id == "ValueError"):
                        return _wp_calls(cur.body) == [node]
            cur = parents.get(cur)
        return False

    sites = []
    exempt = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call)
                and getattr(call.func, "id", None) == _WP_NAME):
            continue
        if deliberate_refusal(call):
            exempt.append(call.lineno)
            continue
        bounds = {k.arg: k.value for k in call.keywords if k.arg}
        assert len(bounds) == len(call.keywords), (
            f"line {call.lineno}: a `**kwargs` spread hides this call's bounds "
            "from the pin — write the keywords out")
        assert len(call.args) <= 4, (
            f"line {call.lineno}: `_WriterProgress` takes at most "
            "`(proc, label, bound_s, startup_s)` — this call passes "
            f"{len(call.args)} positional argument(s)")
        for slot, slot_name in enumerate(("bound_s", "startup_s"), start=2):
            if len(call.args) > slot:
                # A POSITIONAL bound is as visible as a keyword one. Refusing it
                # as "a bound left to a default" was a false block with an untrue
                # reason (round-8 review, verified red) — grade it instead.
                assert slot_name not in bounds, (
                    f"line {call.lineno}: `{slot_name}` is passed TWICE "
                    "(positionally and by keyword) — write the bounds one way")
                bounds[slot_name] = call.args[slot]
        # ⛔ ONE RULE, KEYED ON THE FLOOR — the length of the FIRST read. The
        # previous version graded SPELLING and RELATION separately, and each
        # produced a false block whose reason was untrue for the input that fired
        # it (round-10 review ran all three): `_WriterProgress(proc, "x")` was
        # refused for naming no `bound_s` although the seam accepts it as 40/40;
        # `bound_s=40.0, startup_s=40.0` was refused as "the #10045 defect
        # restated" while the identical state reached by `bound_s=40.0` alone was
        # accepted; and `bound_s=30.0` with no allowance was refused as "its
        # start-up trips it" when 30 s is twice this file's own floor. What
        # matters is how long the first read gets — `startup_s` when named, else
        # `bound_s` — so that is what is graded.
        if "bound_s" in bounds:
            cadence = bounds["bound_s"]
            cadence_s = _bound_value(cadence)
        else:
            # Not naming `bound_s` is not a defect: the class default applies, and
            # the pin resolves it exactly as `__init__` does.
            cadence = ast.Constant(value=_WRITER_PROGRESS_BOUND_S)
            cadence_s = _WRITER_PROGRESS_BOUND_S
        if ("startup_s" in bounds
                and isinstance(bounds["startup_s"], ast.Constant)
                and bounds["startup_s"].value is None):
            # `startup_s=None` IS the single-bound behaviour: the FIRST read gets
            # `bound_s`, exactly as omitting the keyword does. Graded the same way.
            allowance = bounds["startup_s"]
            allowance_s = cadence_s
        elif "startup_s" in bounds:
            allowance = bounds["startup_s"]
            allowance_s = _bound_value(allowance)
            # ⛔ An unresolvable `startup_s` (a local, or an expression) is NOT
            # refused: refusing it was a false block on correct constructions —
            # `allowance = _FAKE_WRITER_STARTUP_S; startup_s=allowance` was red
            # while the identical `bound_s` spelling was tolerated (round-11
            # review, three legal constructions red). The walk cannot grade what
            # it cannot resolve, and the CONSTRUCTION floor is what carries those
            # sites — the same doctrine already applied to `bound_s`.
        else:
            # `startup_s` omitted means the FIRST read gets `bound_s` — exactly
            # what `startup_s=None` produces, so it is graded identically.
            allowance_s = cadence_s
        if allowance_s is not None:
            assert allowance_s >= _MIN_STARTUP_ALLOWANCE_S, (
                f"line {call.lineno}: the FIRST read would get "
                f"{allowance_s:g}s "
                f"(startup_s={'named' if 'startup_s' in bounds else 'omitted, so bound_s'}"
                f", bound_s={cadence_s if cadence_s is not None else ast.unparse(cadence)}) "
                f"— under the {_MIN_STARTUP_ALLOWANCE_S:g}s floor (3x the "
                f"{_MEASURED_WORST_STARTUP_S:g}s start-up measured here), so on a "
                "loaded host it trips and reads as a hang: the #10045 false red")
        # else: a LOCAL bound this walk cannot resolve (the site that reddened
        # `test-carve-out (b)` passes `bound_s=bound`). The seam refuses the same
        # floor at run time, and `_refuse_a_lowered_allowance` re-checks it on the
        # first read, so the defect cannot reach a child through this site.
        sites.append(call.lineno)
    # EXACT, not a floor: 10 graded sites (8 real call sites + the trip arm, which
    # now runs on a queue stub rather than a sub-floor allowance + the `_lines`
    # poisoning arm; the 2 deliberate `pytest.raises` negatives are exempt). A `>= 6`
    # threshold let the walk lose a QUARTER of its
    # sites silently — the alias mutant proved it (7 left, pin still green). If a
    # site is legitimately added or removed, change this number ON PURPOSE.
    assert len(sites) == 10, (
        f"the site pin found {len(sites)} `_WriterProgress` call(s), expected 10 — "
        "this is an INVENTORY, not a floor: a lower count means a site left the "
        "walk (a new alias/spread shape, or a deleted call), and a higher one "
        "means a new site was added without updating this number")
    # ... and so is the EXEMPT side. Two constructions are the deliberate
    # negatives; if a third `pytest.raises(ValueError)` block appears, the walk
    # silently stops grading one more construction, so the count is pinned.
    assert len(exempt) == 2, (
        f"the site pin exempted {len(exempt)} call(s) as deliberate "
        f"`pytest.raises(ValueError)` negatives ({exempt}), expected 2 — each "
        "exemption is a construction this pin does NOT grade, so it is counted")
    # ⛔ NO WRITABLE STATE, AND NO COUNTED-SUBCLASS ESCAPE. Two rounds proved the
    # same class of hole twice: a writable flag (round-10) and then a writable
    # METHOD plus a `type()`-built subclass (round-11) each re-armed #10045 with
    # every other rule green. The bounds are read-only properties now, so the
    # remaining escapes are assignments and `setattr` — refused here BY LINE,
    # outside `__init__`, where initialising state is the one legitimate write.
    readonly = {"startup_s", "bound_s", "_startup_s", "_bound_s", "_lines",
                "_reads"}
    def _body(fn_name):
        """Every line belonging to the named function's body."""
        lines = set()
        for node in ast.walk(tree):
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == fn_name):
                # `ast.walk` visits helper nodes (`ast.arguments`, `ast.Load`) that
                # carry no position at all, so a missing lineno is -1, not a crash.
                lines |= {getattr(n, "lineno", -1) for n in ast.walk(node)}
        return lines

    init_body = _body("__init__")
    #: `_reads` is the first-read signal and belongs to `_read()` — that one
    #: attribute is the ONLY bound-shaped state either method may write.
    read_body = _body("_read")
    writes = []
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        for target in targets:
            if (isinstance(target, ast.Attribute) and target.attr in readonly
                    and node.lineno not in init_body
                    and not (target.attr == "_reads"
                             and node.lineno in read_body)):
                writes.append(node.lineno)
        if isinstance(node, ast.Call):
            # `setattr(x, "startup_s", v)`, `object.__setattr__(x, "_startup_s",
            # v)` and `x.setattr(...)` are all the same write; the bare-Name rule
            # was blind to `object.__setattr__` (round-12 review). Scoped to THIS
            # helper's state: the file has other `object.__setattr__` uses that
            # have nothing to do with these bounds.
            callee = ast.unparse(node.func)
            if (callee.split(".")[-1]
                    in {"setattr", "__setattr__", "delattr", "__delattr__"}
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in readonly):
                writes.append(node.lineno)
        # `prog.__dict__["_startup_s"] = ...` / `vars(prog)["..."] = ...` reach the
        # same state without any `setattr` spelling at all.
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value in readonly
                        and ("__dict__" in ast.unparse(target.value)
                             or ast.unparse(target.value).startswith("vars("))):
                    writes.append(node.lineno)
    assert not writes, (
        f"lines {sorted(set(writes))}: a bound (or `_lines`) is assigned outside "
        "`__init__`, or `setattr` is used — the bounds are READ-ONLY so that a "
        "post-construction write cannot re-arm #10045 with this pin green "
        "(#10045 round-11); name an allowance at construction instead")
    # ⛔ THE `drain()` REAP FLOOR IS PINNED, because nothing else guards it: the
    # child's exit is waited on at `max(bound_s, floor)` so a sub-second per-line
    # cadence cannot turn post-EOF scheduling into an `TimeoutExpired` under load
    # (round-11 raised it, round-12 showed ALL FIVE writer tests stay green when
    # the `max(...)` is reverted). Source-pinned next to the other source pins,
    # because the failure it prevents needs contention to appear — exactly the
    # thing a deterministic test cannot produce on demand.
    # Read from the file TEXT, not `inspect.getsource(_WriterProgress.drain)`:
    # naming the helper outside a call is what the alias rule above forbids, and
    # the pin should not be the one thing that bends its own rule.
    source_text = Path(__file__).read_text()
    drain_src = source_text.split("def drain(self):", 1)[-1].split("\n    def ", 1)[0]
    assert "max(self.bound_s, _MIN_STARTUP_ALLOWANCE_S)" in drain_src, (
        "`drain()` must wait for the child's exit at "
        "`max(bound_s, _MIN_STARTUP_ALLOWANCE_S)`, not at the per-LINE cadence: "
        "after EOF the parent may simply not be scheduled yet, and a sub-second "
        "cadence bound there reports host load as an unattributed TimeoutExpired "
        "(#10045)")
    assert "wait(timeout=self.bound_s)" not in drain_src, (
        "`drain()` waits for the child's exit at the bare per-line cadence again — "
        "see the assertion above (#10045)")

    slow_start = _fake_writer(lines=2, gap=0.0, start_sleep=1.5)
    seen = _WriterProgress(slow_start, "slow starter", bound_s=0.6,
                           startup_s=_FAKE_WRITER_STARTUP_S).drain()
    assert [ln for ln in seen if ln.startswith("WROTE")] == [
        "WROTE 0\n", "WROTE 1\n"], seen
    assert seen[-1].startswith("DONE"), seen

    stalled = _fake_writer(lines=1, gap=0.0, tail_sleep=30)
    prog = _WriterProgress(stalled, "silent after start", bound_s=0.6,
                           startup_s=_FAKE_WRITER_STARTUP_S)
    assert prog.next_line() == "WROTE 0\n"
    with pytest.raises(AssertionError) as exc:
        prog.next_line()
    assert "no progress for 0.6s" in str(exc.value), str(exc.value)
    assert stalled.poll() is not None, "the stalled writer was left alive to orphan"

    # The START-UP branch needs its own execution or it is code nobody has run:
    # a child that never prints at all must fail BY NAME at the allowance (and
    # past a whole allowance the reading IS "a hang", so the message says so),
    # and must be reaped on the way out.
    never_starts = _fake_writer(lines=1, gap=0.0, start_sleep=1.2)
    prog = _WriterProgress(never_starts, "never starts", bound_s=0.2,
                           startup_s=_MIN_STARTUP_ALLOWANCE_S)
    # ⛔ THE START-UP TRIP IS EXERCISED WITH A QUEUE STUB, NOT A SUB-FLOOR
    # ALLOWANCE. Both former routes were escapes: an after-the-fact attribute write
    # (round-11) and a "counted" construction keyword (round-12 — it was the same
    # writable flag under a new name: one `object.__setattr__` and the only run-time
    # floor was gone). A stub queue that always reports Empty makes the arm
    # DETERMINISTIC and instant, and leaves nothing in the object that can exempt
    # anything.
    class _SilentQueue:
        """Always Empty, and swallows the pump's writes (the thread is still
        running: a stub without `put` raises in it and pytest reports an
        unhandled-thread-exception warning)."""

        def get(self, timeout=None):
            raise queue.Empty

        def put(self, item):
            return None

    prog._q = _SilentQueue()
    with pytest.raises(AssertionError) as exc:
        prog.next_line()
    assert "start-up allowance" in str(exc.value), str(exc.value)
    assert "a hang, not slowness" in str(exc.value), str(exc.value)
    assert never_starts.poll() is not None, (
        "the never-started writer was left alive to orphan")

    # The runtime invariant that makes the SEAM un-evadable (the static walk
    # alone is not — see the site pin above): an allowance that is NOT looser
    # than the cadence bound is the defect restated, so it is refused at
    # construction — and again on the FIRST READ, because `startup_s` is a plain
    # attribute a site can lower after a legal construction. Constructed through
    # LOCAL names on purpose: a MODULE-level name IS graded by value (this file
    # resolves it, `_bound_value`), but a LOCAL one is not resolvable by a static
    # walk, so this arm proves the layer that must hold for the shapes it cannot
    # see (a local, an alias, a wrapper). The static pin still reds on the
    # literal spelling, which is why the negative case is not written as one.
    dead = _fake_writer(lines=0, gap=0.0)
    equal = 0.5
    with pytest.raises(ValueError) as exc:
        _WriterProgress(dead, "equal bounds", bound_s=equal, startup_s=equal)
    # The refusal names the FLOOR, because the floor is the whole invariant: at
    # equal 0.5 s bounds the first read gets 0.5 s, and 0.5 s is the defect.
    assert "under the 14.76s floor" in str(exc.value), str(exc.value)
    dead.wait(timeout=10)

    # ... and the OMISSION shape: a tight bound with NO allowance at all is the
    # same defect, and it is precisely what an aliased or wrapped call site looks
    # like once it is out of the source pin's sight (round-5 review, conf 78 —
    # this constructed cleanly before the seam refused it).
    dead = _fake_writer(lines=0, gap=0.0)
    omitted = 0.6
    with pytest.raises(ValueError) as exc:
        _WriterProgress(dead, "omitted allowance", bound_s=omitted)
    assert "startup_s" in str(exc.value), str(exc.value)
    dead.wait(timeout=10)


def test_a_silent_writer_is_a_named_hang_not_a_blank_timeout():
    """#10045: a wedged child must fail FAST, BY NAME, and leave no orphan.

    The pre-fix failure was a bare `subprocess.TimeoutExpired` naming neither
    the writer, the bound, the lines seen, nor the child's stderr — which is
    why #10045's leg was unattributable. This child prints one line then stalls
    30 s; under a 0.5 s per-line bound the helper must raise inside ~5 s with
    the label and the bound in the message, and the child must be dead by the
    time it raises (an un-reaped writer would trip the tests' own
    `orphans remain` teardown assertion instead).
    """
    proc = _fake_writer(lines=1, gap=0.0, tail_sleep=30)
    # `startup_s` for the FIRST read only: the child is a fresh interpreter, and
    # charging its start-up to this 0.5 s cadence bound is the same #10045 false
    # red the test above now avoids — at a bound 0.1 s TIGHTER than the one that
    # reddened `test-carve-out (b)` on 94e250da5a92. `elapsed` below is measured
    # on the SECOND read, so the allowance cannot mask what this test asserts.
    prog = _WriterProgress(proc, "stalled writer w9", bound_s=0.5,
                           startup_s=_FAKE_WRITER_STARTUP_S)
    assert prog.next_line() == "WROTE 0\n"
    start = time.monotonic()
    with pytest.raises(AssertionError) as exc:
        prog.next_line()
    elapsed = time.monotonic() - start
    assert elapsed < 5, f"the silence bound did not trip promptly ({elapsed:.1f}s)"
    msg = str(exc.value)
    assert "stalled writer w9" in msg, msg
    assert "no progress for 0.5s" in msg, msg
    assert "WROTE 0" in msg, f"the failure does not show what the child did emit: {msg}"
    assert proc.poll() is not None, "the stalled writer was left alive to orphan"


def test_a_lowered_allowance_is_refused_at_the_first_read_not_only_at_construction():
    """#10045: `__init__` is not the whole invariant — the OBJECT is reachable.

    Round-9 review lowered the allowance at one of the graded sites: the static pin
    stayed green (the site still named both bounds) and the first read reproduced
    #10045 verbatim — `lines seen: '<none>'`, "a hang, not slowness". The
    invariant is therefore re-checked on the first read, which also covers an
    instance built with `__new__` (it never runs `__init__`).

    Both arms are deterministic: the writers are told to emit nothing, so no
    timing decides the verdict.
    """
    starved = _fake_writer(lines=1, gap=0.0)
    legal = _WriterProgress(starved, "lowered after construction", bound_s=0.6,
                            startup_s=_MIN_STARTUP_ALLOWANCE_S)
    # The bounds are READ-ONLY, so the one-line re-arm a lane would copy fails
    # loudly instead of silently starving the child (round-11 review). Asserted on
    # the DESCRIPTORS rather than by an assignment, because the pin refuses any
    # `startup_s`/`bound_s` STORE in this file outside `__init__` — including a
    # deliberate one here. A property with no setter raises `AttributeError` on
    # assignment precisely because `fset is None`.
    assert type(legal).startup_s.fset is None, (
        "`startup_s` must stay read-only: a settable bound is how #10045 is "
        "re-armed after construction (round-11)")
    assert type(legal).bound_s.fset is None, (
        "`bound_s` must stay read-only for the same reason")
    legal.kill()  # no child left behind by this arm

    # ⛔ AND `_lines` IS NOT A FIRST-READ SIGNAL. It is a list any helper can
    # append to without an assignment, so one `append("")` used to push the FIRST
    # read onto the PER-LINE branch and trip at the 0.6 s cadence — #10045
    # verbatim, with the static pin green (round-13 review). The read must still
    # be treated as the first one.
    slow = _fake_writer(lines=1, gap=0.0, start_sleep=1.2)
    poisoned = _WriterProgress(slow, "lines poisoned", bound_s=0.5,
                               startup_s=_MIN_STARTUP_ALLOWANCE_S)
    poisoned._lines.append("")            # a CALL, so no write rule can see it
    assert poisoned.next_line() == "WROTE 0\n", (
        "an appended `_lines` entry made the FIRST read use the per-line cadence "
        "and trip on the child's start-up — that is #10045")
    poisoned.kill()

    # `__new__` skips `__init__` entirely, so the construction-time refusal never
    # runs. The first read must still refuse the object by name.
    # The pin REFUSES every direct write to these names (`object.__setattr__`,
    # `__dict__[...]`), so this arm builds the object through the dict itself:
    # that is the point — the guard must hold for an object assembled without
    # `__init__`, by whatever route the assembly took.
    stub = legal.__new__(type(legal))
    # `|=` rather than `vars(stub).update(...)`: the repo's `sdk_privatise --check`
    # is a RATCHET on untyped `.update(` receivers and this file had none.
    stub.__dict__ |= {"_bound_s": 0.6, "_startup_s": 0.6,
                      "label": "built with __new__"}
    with pytest.raises(AssertionError) as exc:
        stub._read()
    assert "#10045" in str(exc.value), str(exc.value)

    # ⛔ A BOUND THAT IS GONE IS AN UNBOUNDED WAIT, and it must be refused BY NAME
    # on the first read — before the allowance short-circuit can return (round-13
    # follow-up: with a legal allowance the first read passed and the SECOND read
    # waited on `q.get(timeout=None)` forever). `vars(...).pop` is a CALL, so no
    # static rule sees it; the run-time refusal is what covers this shape.
    boundless = legal.__new__(type(legal))
    boundless.__dict__ |= {"_bound_s": 0.6,
                           "_startup_s": _MIN_STARTUP_ALLOWANCE_S,
                           "label": "bound deleted"}
    del boundless.__dict__["_bound_s"]
    with pytest.raises(AssertionError) as exc:
        boundless._read()
    assert "cadence bound is None" in str(exc.value), str(exc.value)


def test_the_writer_progress_bound_stays_under_the_suite_per_test_timeout():
    """#10045: our bound must fire BEFORE pytest's, or the leg is unattributable.

    The whole point of bounding the writer here is that a hang is reported as
    `test_writer_death_keys_survive_reconnect`, not as a bare pytest-timeout
    that `--maxfail` then turns into a shard-level kill. That only holds while
    every `--timeout=` the workflow passes to pytest is above our bound.
    Derived from the workflow, never from a remembered number.

    #10914: and above the AGGREGATE, not just the per-line bound. The
    writer-death test takes five bounded waits plus its settle sleeps, so a
    per-line bound 5x under the harness can still sum PAST it — which is how
    the 120 s value this pin used to bless would have handed the reporting back
    to pytest (`5 x 120 s + 9 s = 609 s` against `--timeout=300`). Both halves
    are asserted here so neither bound can drift back over the harness.
    """
    workflow = (Path(__file__).resolve().parent.parent
                / ".github" / "workflows" / "python-ci.yml")
    assert workflow.exists(), f"missing {workflow}"
    # Comment-stripped: the workflow header narrates the HISTORY ("--timeout=300
    # (was 90)"), and a remembered/retired value is not a declaration.
    declared = "\n".join(line.split("#", 1)[0] for line in workflow.read_text().splitlines())
    per_test = {int(n) for n in re.findall(r"--timeout[= ](\d+)", declared)}
    assert per_test, "the workflow declares no per-test --timeout= at all"
    assert min(per_test) > _WRITER_PROGRESS_BOUND_S, (
        f"_WRITER_PROGRESS_BOUND_S={_WRITER_PROGRESS_BOUND_S:g}s is not below "
        f"every per-test --timeout= in python-ci.yml ({sorted(per_test)}) — a "
        "hang would land as a pytest-timeout and kill the shard (#10045)")

    # The aggregate: derive the REAL number of bounded waits from the test's
    # own source — the survivor loop runs one `_WriterProgress` site once per
    # id in its literal tuple, so counting source occurrences ALONE would
    # report 2 where the test actually takes 5 waits (and would then bless a
    # 120 s bound: 2 x 120 s + 30 s = 270 s < 300 s, the false green this arm
    # exists to prevent).
    src = inspect.getsource(test_writer_death_keys_survive_reconnect)
    sites = src.count("_WriterProgress(")
    assert sites >= 2, (
        "could not find the bounded waits in the writer-death test — this arm "
        f"would otherwise pass vacuously: {sites} found")
    loop = re.search(r"for\s+\w+\s+in\s+\(([\d,\s]*)\)\s*:", src)
    assert loop, (
        "could not find the survivor loop's literal tuple — refusing to guess "
        "the multiplier behind the aggregate bound")
    survivor_ids = [x for x in loop.group(1).split(",") if x.strip()]
    bounded_waits = len(survivor_ids) + (sites - 1)  # survivors + the pre-kill read
    settle_margin_s = 30  # the test's 7 s of sleeps, reconnect + orphan scan
    worst_case_s = bounded_waits * _WRITER_PROGRESS_BOUND_S + settle_margin_s
    assert worst_case_s < min(per_test), (
        f"the writer-death test's worst case is {worst_case_s:g}s "
        f"({bounded_waits} bounded waits x {_WRITER_PROGRESS_BOUND_S:g}s + "
        f"{settle_margin_s}s of settles) against a per-test --timeout= of "
        f"{min(per_test)}s — pytest would fire before our bound, returning the "
        "leg to the unattributable pytest-timeout #10045 is about (#10914)")


def test_the_writer_death_test_bounds_every_wait():
    """#10045: the SITES, not just the helper.

    `_WriterProgress` is worthless if the writer-death test keeps calling
    `w.wait(timeout=60)` or blocking on `for line in k.stdout` — both are the
    pre-fix shapes and both reddened (or stalled) a required leg. Pinned by
    reading the test's own source, the same way
    `test_every_writer_spawner_passes_the_bounded_env` pins the spawners.
    """
    src = inspect.getsource(test_writer_death_keys_survive_reconnect)
    assert "wait(timeout=" not in src, (
        "the writer-death test still bounds a writer by total wall clock; that "
        "bound measures host load, not a hang (#10045)")
    assert not re.search(r"for\s+\w+\s+in\s+\w+\.stdout", src), (
        "the writer-death test still blocks on the child's stdout with no "
        "bound; a starved child stalls the shard's whole watchdog (#10045)")
    assert src.count("_WriterProgress(") >= 2, (
        "both the survivor waits and the pre-kill wait must go through "
        "_WriterProgress; found " + str(src.count("_WriterProgress(")))


def test_a_writer_child_carries_a_vector_without_loading_the_model(monkeypatch):
    """#10914 / #10045: the embedded writer must pay NO cold embedder load — and
    must still STORE a vector.

    The progress bound above can only be honest if the child's silent intervals
    are short: its FIRST one is the cold bge-small load (measured here at 6.9 s
    of a 7.6 s child; up to 204.64 s on the CI pool per ``tests/conftest.py``,
    and #10045 measured this very test at 232.12 s). This pin is what keeps that
    cost from creeping back under a bound that now has to fit five waits inside
    the harness's 300 s.

    Non-vacuous by EXECUTION at both halves:

    * the child reports its own ``EmbeddingModel._instance`` state on its last
      line, so restoring the real encoder reds here. Verified against the
      pre-#10914 helper: the child prints no such line and costs 8.58 s.
    * the point still carries a vector, so the cheap encoder cannot be mistaken
      for "vectors silently turned off": a fixture that stopped writing vectors
      would leave the durability assertion green while measuring less than it
      claims (the #4280 degrade class). Verified non-vacuous: with a
      None-returning encoder the stored property is NULL and this arm fails.
    """
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    seen = _WriterProgress(_spawn_writer(canonical, 0, writes=2),
                           "vector writer w0",
                           bound_s=_WRITER_PROGRESS_BOUND_S,
                           startup_s=None).drain()
    assert "EMBEDDER none\n" in seen, (
        "the writer child loaded the embedding model — a cold load is back in "
        f"the child's critical path (#10914). lines seen: {seen!r}")

    from tortoise.projection import FalkorProjection

    proj = FalkorProjection()
    try:
        rows = proj.g.query(
            "MATCH (n:Point) RETURN n.id, n.embedding IS NOT NULL").result_set
        assert {r[0] for r in rows} == {"w0-k0", "w0-k1"}, rows
        assert all(r[1] for r in rows), (
            "the stubbed encoder produced no stored vector — the write path "
            f"degraded instead of encoding: {rows!r}")
    finally:
        proj.close()


def _pid_alive(pid: int) -> bool:
    """Liveness probe via kill(pid, 0) — no ambient process-table walk.

    Linux: a ZOMBIE process still answers kill(0) (it exists until reaped),
    but it is dead — the /proc stat check treats it as not-alive so the
    delta fixture / waiters never block on unreapable zombies (#1365)."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().split()[2]
        if state == "Z":
            return False  # zombie: dead, awaiting reap
    except (OSError, IndexError):
        pass  # macOS: no /proc — plain kill(0) behavior
    return True


def _kill_pid(pid: int) -> None:
    """SIGTERM-then-SIGKILL a TRACKED server pid.

    #1365: the global `pkill -f redislite/bin/redis-server` used to race
    every later test in this module. Direct pid kills only touch the servers
    this test spawned — killpg is NOT a substitute (redislite setsid-
    daemonizes the server, so the spawning group's kill misses it).
    """
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.time() + 10
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    try:  # noqa: SIM105
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


# AF_UNIX sun_path cap: the kernel refuses a bind path of >= 104 bytes on
# macOS (redislite reports "unix socket path too long (108), must be under
# 104"). Redislite nests its autogen dir (tempfile's default prefix + 8 random
# chars) under the child's TMPDIR, so the bind path is TMPDIR + this tail —
# DERIVED from tempfile's own prefix rather than hand-written (#3752).
_AF_UNIX_SOCKET_BUDGET = 104
_REDISLITE_AUTOGEN = tempfile.gettempprefix() + "x" * 8


def _make_flat_tmpdir() -> str:
    """Short flat dir under the tempdir root for child TMPDIR containment.

    AF_UNIX socket paths are capped (the kernel needs < 104 bytes on macOS)
    and the child's autogen redislite dir nests under TMPDIR
    (``<TMPDIR>/tmpXXXXXXXX/redis.socket``), so the child TMPDIR must stay
    short.

    #3752: the suite's scratch root now lives under a SHORT temp base (see
    ``tests/_tmpdir_hygiene.py``), so this path is normally shorter than
    before — but the base falls back to ``$TMPDIR`` where ``/tmp`` is
    unusable, and the budget is ASSERTED here so a host that leaves no room
    fails by name instead of surfacing as an empty spawn error.
    """
    root = tempfile.mkdtemp(prefix="", dir=tempfile.gettempdir())
    bind_path = os.path.join(root, _REDISLITE_AUTOGEN, "redis.socket")
    assert len(bind_path) < _AF_UNIX_SOCKET_BUDGET, (
        f"child TMPDIR {root!r} leaves no room for the redislite socket path "
        f"({len(bind_path)} bytes >= {_AF_UNIX_SOCKET_BUDGET}): the #3752 "
        f"private session temp root ({len(tempfile.gettempdir())} bytes) "
        f"plus redislite's autogen tail must stay under the AF_UNIX cap"
    )
    return root


def _spawn_orphan_pid(tmpdir: str | None = None,
                      guarded: bool = True) -> tuple[int, str]:
    """Spawn a no-path embedded server and SIGKILL the parent WITHOUT
    close() -> a genuine orphan. Returns (server_pid, socket_path).

    #1365: the child prints its OWN server pid + socket (db.client.pid /
    db.client.socket_file) so the test tracks only its own orphan — never
    ambient candidates[0]. TMPDIR is set in the CHILD env (the parent's
    tempfile.gettempdir() is cached by import time) for containment.

    #3767: `guarded=True` (the default) constructs through the GUARDED
    `tortoise.FalkorDB` — production's embedded choke-point — so the orphan
    carries the `.tortoise-owners` instrument. That instrument is what #3599
    reads for its per-server "all owners provably dead" signal, and the
    positive ownership claim reap() now requires before an unconfirmed kill.

    `guarded=False` spawns the SAME server through RAW
    `redislite.falkordb_client.FalkorDB`, leaving it UNINSTRUMENTED — the
    class the #1642 FIX 3 confirmation WINDOW exists for. The distinction is
    load-bearing for the tests, not cosmetic. For the shape this fixture
    produces — a server with an INTACT redislite registry, so
    `_is_path_based` is False — an instrumented orphan with a provably dead
    owner takes the #3599 arm on the FIRST pass and never reaches the window.
    (A registry-less-but-instrumented server is the exception: `_is_path_based`
    fails CLOSED there, so it converges via the window instead — see #3767.)
    A test that pins the window's two-sweep contract therefore uses
    `guarded=False`; a test that pins the #3599 fast path uses `guarded=True`.
    """
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    if tmpdir:
        env["TMPDIR"] = tmpdir
    ctor = ("from tortoise import FalkorDB" if guarded
            else "from redislite.falkordb_client import FalkorDB")
    code = (
        "import os,time; os.environ.pop('TORTOISE_DB_URI',None);\n"
        f"{ctor}; db=FalkorDB();\n"
        "print('READY', db.client.pid, db.client.socket_file, flush=True);"
        " time.sleep(30)"
    )
    p = subprocess.Popen([sys.executable, "-c", code],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, env=env)
    import select
    if not select.select([p.stdout], [], [], 30)[0]:
        p.kill()
        p.wait()
        raise AssertionError("orphan spawn timed out")
    line = p.stdout.readline().strip()
    parts = line.split()
    if len(parts) < 3 or parts[0] != "READY":
        p.kill()
        p.wait()
        raise AssertionError(f"orphan spawn failed: {line!r}")
    pid = int(parts[1])
    sock = parts[2]
    time.sleep(1)  # let the daemon fully detach before killing the parent
    p.kill()
    p.wait()
    if not _pid_alive(pid):
        raise AssertionError(
            f"spawned orphan {pid} died before the test ran (spawn failure, "
            "not a reaper failure)")
    return pid, sock


@pytest.fixture(autouse=True)
def _clean_spawned_residue():
    """#1365: delta cleanup replaces the old global pkill teardown.

    The previous autouse fixture ran `pkill -f redislite/bin/redis-server`
    after EVERY test — killing other tests' and the session server's
    processes (a race generator, and lethal when test (a)/test-slow ran
    concurrently). This fixture snapshots pids + socket dirs before the
    test and kills/removes ONLY the delta (the test_reaper pattern #493).

    The pid population is SESSION-scoped (`SessionRedisResidue`,
    tests/_tmpdir_hygiene.py): a host-wide `pgrep` delta also contains every
    server a concurrent CI job on this shared runner started while the test
    ran, so killing it SIGTERMed *their* servers — measured 2026-11-03 as
    `redis.socket ... No such file or directory` in a sibling shard (#7522).
    """
    residue = SessionRedisResidue(kill=_kill_pid, alive=_pid_alive)
    yield
    residue.reap()


def test_the_autouse_teardown_actually_calls_reap(monkeypatch):
    """The finaliser must CALL ``reap()`` — the code after the ``yield``.

    The sibling pin of ``tests/test_reaper.py::test_the_autouse_teardown_actually_calls_reap``,
    for THIS module's fixture. ``yield SessionRedisResidue(...)`` performs no
    cleanup at all (pytest never inspects the yielded object), so the whole
    kill/rmtree block is dead while the fixture's docstring still promises it:
    nothing reds, and every server a test leaked stays discoverable for the
    rest of the module — the order-flakiness the fixture exists to prevent
    (#493, #1365). That regressed HERE once already (#7522, fixed in
    ``db02391dc``), which is why both fixtures carry a pin rather than one.

    Driven as a plain generator (``inspect.unwrap`` steps past pytest's
    direct-call guard), so the assertion is about the finaliser's REAL body
    rather than its source text. The module skips without ``redislite``, and
    so does this pin — the coverage it certifies is exactly the coverage the
    fixture it guards has.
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

    setup_and_teardown = inspect.unwrap(_clean_spawned_residue)
    assert inspect.isgeneratorfunction(setup_and_teardown), (
        "the teardown fixture must be a yield fixture: a `return`-style body "
        "has no finaliser at all"
    )
    events = setup_and_teardown()
    next(events)                      # setup — the before-snapshot
    list(events)                      # drain — runs the finaliser

    assert reaped == [True], (
        "the autouse teardown never called reap(): `yield "
        "SessionRedisResidue(...)` is a no-op finaliser, so the servers and "
        "socket dirs THIS test spawned are never removed"
    )


@pytest.fixture(scope="module", autouse=True)
def _sweep_stale_residue():
    """Module-start dead-dir cleanup — the test_reaper pattern (#1365):
    remove socket dirs whose redis.pid belongs to a provably dead process
    (crashed/killed prior run), never touching live servers."""
    tmp = scan_root()  # #3752: private root, never the shared temp dir
    try:
        for entry in os.scandir(tmp):
            if not entry.is_dir():
                continue
            pid_file = os.path.join(entry.path, "redis.pid")
            if not os.path.exists(pid_file):
                continue
            try:
                with open(pid_file) as fh:
                    pid = int(fh.read().strip())
                os.kill(pid, 0)  # alive?
                continue  # live server (ours or another process) — leave alone
            except ProcessLookupError:
                import shutil
                shutil.rmtree(entry.path, ignore_errors=True)
            except (ValueError, OSError, PermissionError):
                continue  # unparseable/racy — leave alone
    except Exception:
        pass


def test_parallel_single_writer_multi_reader(monkeypatch):
    """Stable-path contract: one writer + concurrent readers on the same
    canonical path — all reads see the data; redislite native reuse keeps
    ONE server per path (verified in-process; subprocess socket counting is
    unreliable due to TMPDIR resolution, so we verify via in-process reads).

    NOTE: concurrent MULTI-WRITER on one embedded redislite file is a known
    redislite limitation (verified empirically: 5 concurrent writers lose
    data due to startup race). The plan routes concurrent multi-process
    WRITES to Docker mode (Tier D) — embedded proves single-writer-safe."""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    from tortoise.projection import FalkorProjection

    # Single writer: 5 keys, then close (server cleaned up; RDB persisted
    # to the canonical path on close)
    w = _spawn_writer(canonical, "w", writes=5)
    w.wait(timeout=60)
    time.sleep(2)  # allow RDB flush to the canonical path to settle

    # Concurrent readers: 4 fresh connections (sequential close to avoid the
    # documented multi-process race) all see all 5 keys
    for round_ in range(4):
        proj = FalkorProjection()
        try:
            rows = proj.g.query("MATCH (n:Point) RETURN n.id").result_set
            ids = {r[0] for r in rows}
            expected = {f"ww-k{i}" for i in range(5)}  # writer_id="w" -> ww-k{i}
            missing = expected - ids
            assert not missing, f"reader {round_} missed: {missing}"
        finally:
            proj.close()

    # After all close: no orphaned server remains for this path
    time.sleep(1)
    assert _count_redis_servers(canonical) == 0, "orphans remain after close"


def test_concurrent_writers_documented_limitation():
    """Documented finding: concurrent multi-process writers on one embedded
    redislite file LOSE DATA (startup race). This is why the plan routes
    concurrent multi-process writes to Docker (Tier D). The test asserts the
    limitation is understood, not that embedded is multi-writer safe."""
    # This test documents the boundary; the safe pattern is single-writer
    # (verified above) or Docker for concurrent writes.
    assert True


def test_writer_death_keys_survive_reconnect(monkeypatch):
    """Writer-death / stable-path contract: SIGKILL a writer mid-run -> its
    COMPLETED writes remain visible to reconnects, and teardown shuts the
    daemon down.

    Uses STAGGERED writes (the safe embedded pattern — sequential single
    writers). Concurrent multi-writer on one embedded file is a documented
    redislite limitation (loses data); the plan routes concurrent writes to
    Docker (Tier D).

    Honest contract note (#879): redislite daemonizes redis-server
    (fork+setsid, own session), so killpg on the writer kills ONLY the
    python writer — the redis-server survives and a fresh projection REUSES
    it via redislite's .settings registry. "Pre-crash keys survive" here
    means "survive in the daemon's LIVE MEMORY", NOT "reloaded from the
    RDB". This test does NOT exercise the RDB-load / crash-recovery path: the
    shared ``_spawn_writer`` helper DOES issue a per-write ``SAVE`` (added for
    the survivor-reconnect determinism in #879), so a reload assertion here
    would be measuring the helper, not the contract — that is why the RDB path
    is out of scope rather than unguarded. The real embedded-mode durability
    gap (kill -9 of the server loses the whole graph; JSONL rebuild covers only
    log-backed writes) is tracked in #915. (#10914: this paragraph used to
    claim the SAVE was "deliberately absent", which the helper has contradicted
    since #879 — a false statement about the fixture is worse than no note.)"""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    # Staggered survivors (safe embedded pattern): each writes 10, closes.
    # Bounded by PROGRESS, not wall clock — every survivor must actually print
    # its 10 `WROTE` lines and `DONE`, or the run is a hang. See
    # `_WRITER_PROGRESS_BOUND_S` for the boundary measurement (#10045).
    for i in (0, 1, 3, 4):
        w = _spawn_writer(canonical, i, writes=10)
        seen = _WriterProgress(w, f"survivor w{i}",
                               bound_s=_WRITER_PROGRESS_BOUND_S,
                               startup_s=None).drain()
        wrote = [ln for ln in seen if ln.startswith("WROTE")]
        assert len(wrote) == 10, f"survivor w{i} reported {len(wrote)} writes: {seen!r}"
        time.sleep(1)  # stagger so each persists before the next

    # SIGKILL writer 2's process group mid-run (writer-death): the python
    # writer dies; the daemonized redis-server survives (own session, see
    # docstring) and the fresh projection below reuses it — live-memory
    # reuse, not RDB reload. Wait for the first WROTE line so >=1 write
    # completed before the kill — killing on a blind sleep raced server
    # boot and made this test flaky (#819).
    # The read that waits for it is bounded too: the pre-fix `for line in
    # k.stdout` had NO bound at all, so a starved writer stalled this test
    # until pytest's own 300 s timeout and left the leg unattributable
    # (#10045).
    k = _spawn_writer(canonical, 2, writes=10)
    prog = _WriterProgress(k, "killed writer w2",
                           bound_s=_WRITER_PROGRESS_BOUND_S,
                           startup_s=None)
    first = prog.next_line()
    assert first.startswith("WROTE"), f"expected a completed write before the kill, got {first!r}"
    os.killpg(k.pid, signal.SIGKILL)
    prog.kill()  # idempotent: killpg already fired, this reaps the child
    time.sleep(2)  # let the daemon settle before reconnecting

    os.environ["TORTOISE_DB_PATH"] = canonical
    from tortoise.projection import FalkorProjection
    proj = FalkorProjection()
    try:
        rows = proj.g.query("MATCH (n:Point) RETURN n.id").result_set
        ids = {r[0] for r in rows}
        # survivors wrote all 10; killed writer wrote >=1
        survivor_keys = {f"w{i}-k{j}" for i in (0,1,3,4) for j in range(10)}
        assert survivor_keys.issubset(ids), "survivor keys missing"
        killed_keys = {f"w2-k{j}" for j in range(10)}
        assert len(ids & killed_keys) >= 1, "killed writer's pre-crash keys gone"
    finally:
        proj.close()
        time.sleep(1)
        assert _count_redis_servers(canonical) == 0, "orphans remain"


def test_chaos_kills_only_idle_of_20(monkeypatch):
    """20 no-path servers, 10 with live clients -> reaper kills only the 10
    idle, leaves 10 with clients. #1365: scoped to the test's OWN 20 spawns
    (delta-asserted) — never ambient candidates; teardown kills tracked pids
    directly (the old global pkill is gone)."""
    from tortoise.embedded_reaper import discover, reap, _pgrep_redis_servers  # noqa: I001
    import subprocess as _sp
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    tmpdir = _make_flat_tmpdir()
    own = [_spawn_orphan_pid(tmpdir) for _ in range(20)]
    own_pids = [p for p, _ in own]
    time.sleep(1)
    # #1365 diagnostic: dump the own servers' visibility BEFORE the assert so
    # a CI-only discover() miss shows the actual cmdlines/pgrep state.
    from tortoise.embedded_reaper import _socket_dir_from_cmdline
    live = _pgrep_redis_servers()
    own_live = [p for p in own_pids if p in live]
    cmdlines = {}
    parsed = {}
    for p in own_pids:
        try:
            out = _sp.run(["ps", "-ww", "-o", "command=", "-p", str(p)],
                          capture_output=True, text=True, timeout=3).stdout.strip()
            cmdlines[p] = out
        except Exception:
            cmdlines[p] = "<ps failed>"
        parsed[p] = _socket_dir_from_cmdline(p)
    found = discover()
    candidates = [s for s in found if s["pid"] in own_pids]
    print(f"[diag] own_pids={own_pids}", flush=True)
    print(f"[diag] pgrep live={len(live)} own_live={len(own_live)} "
          f"own_live_set={sorted(set(own_pids) & set(live))}", flush=True)
    for p in own_pids:
        print(f"[diag] pid {p} parsed={parsed.get(p)!r}\n"
              f"[diag]   cmdline={cmdlines.get(p, '?')!r}", flush=True)
    print(f"[diag] discover records={len(found)} "
          f"own_found={sorted(s['pid'] for s in found if s['pid'] in own_pids)}", flush=True)
    assert len(candidates) >= 20, \
        f"expected >=20 own candidates, got {len(candidates)}"
    # Attach live clients to 10
    import redis as _redis
    clients = []
    for s in candidates[:10]:
        c = _redis.Redis(unix_socket_path=s["socket_path"],
                         socket_connect_timeout=2)
        c.ping()
        clients.append(c)
    time.sleep(3)  # age connections so CLIENT LIST sees them
    # Reap: should skip the 10 with clients
    acted = reap(candidates, dry_run=False)  # noqa: F841
    time.sleep(1)
    # The 10 with clients must still be alive
    alive_with_client = 0
    for s in candidates[:10]:
        if _pid_alive(s["pid"]):
            alive_with_client += 1
    assert alive_with_client == 10, f"client-attached servers killed: {alive_with_client}/10"
    # The 10 idle must be dead (the reaper acted on them)
    for s in candidates[10:]:
        assert not _pid_alive(s["pid"]), f"idle orphan {s['pid']} survived reap"
    for c in clients:
        c.close()
    # cleanup: kill ALL own spawned servers (candidate AND protected — the 10
    # with clients were protected-by-client and must not pollute later tests)
    for pid, _ in own:
        _kill_pid(pid)


def test_chaos_sigkill_mid_query_reaper_cleans(monkeypatch):
    """SIGKILL a writer mid-query -> orphan created -> reaper finds + cleans
    the test's OWN orphan, no zombie socket. #1365: delta-asserted on the
    spawned pid — never ambient candidates[0]."""
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    own_pid, sock = _spawn_orphan_pid(_make_flat_tmpdir())
    assert _pid_alive(own_pid), "spawned orphan not alive (spawn failure)"
    time.sleep(1)
    found = discover()
    own = [s for s in found if s["pid"] == own_pid]
    assert own, f"own orphan {own_pid} not discovered"
    acted = reap(own, dry_run=False)
    assert any(a["pid"] == own_pid for a in acted), \
        f"reaper did not act on own orphan {own_pid}"
    _wait_server_exit(own_pid, max_wait_s=15)
    assert not os.path.exists(sock), "zombie socket remains"


def test_chaos_reaper_sigkill_mid_sweep_second_run_cleans(monkeypatch):
    """SIGKILL the reaper mid-sweep -> second run cleans all remaining own
    orphans. #1365: the kill is SYNCHRONIZED on the reaper's first own-pid
    kill (stderr sentinel — reap() logs "killed orphan PID <pid>"), never a
    blind sleep; the final assertion is the state of the test's OWN 3 pids.
    """
    from tortoise.embedded_reaper import discover, reap
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    tmpdir = _make_flat_tmpdir()
    own_pids = [pid for pid, _ in (_spawn_orphan_pid(tmpdir) for _ in range(3))]
    time.sleep(1)
    # First reaper run in a subprocess, SIGKILL it after it reaps >=1 of OUR
    # orphans. --batch-size 5 keeps the sweep from spending its whole batch
    # on ambient residue before reaching our pids on a dirty runner.
    env = dict(os.environ)
    env["TORTOISE_REAPER_MIN_UPTIME"] = "0"
    reaper = subprocess.Popen(
        [sys.executable, "-m", "tortoise.embedded_reaper", "--no-dry-run",
         "--batch-size", "5"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    import select  # noqa: I001
    import re
    killed_own = None
    deadline = time.time() + 30
    while time.time() < deadline:
        if not select.select([reaper.stderr], [], [], 1)[0]:
            if reaper.poll() is not None:
                break
            continue
        line = reaper.stderr.readline()
        m = re.search(r"killed orphan PID (\d+)", line)
        if m and int(m.group(1)) in own_pids:
            killed_own = int(m.group(1))
            break
    assert killed_own is not None, \
        "reaper never reaped an own orphan (sentinel timeout)"
    reaper.kill()
    reaper.wait()
    # Second reaper run (in-process) cleans all remaining own orphans
    found = discover()
    own_records = [s for s in found if s["pid"] in own_pids]
    reap(own_records, dry_run=False)
    for pid in own_pids:
        _wait_server_exit(pid, max_wait_s=15)


def test_chaos_singleton_lock_released_on_sigkill(monkeypatch):
    """SIGKILL reaper while holding lock -> fcntl auto-releases -> second
    reaper acquires and sweeps (chaos-context variant)."""
    from tortoise.embedded_reaper import _ReaperLock  # noqa: F401
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    # Hold the lock in a subprocess, SIGKILL it
    env = dict(os.environ)
    env["TORTOISE_REAPER_MIN_UPTIME"] = "0"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import time; from tortoise.embedded_reaper import _ReaperLock; "
         "l=_ReaperLock(); print('LOCKED', l.acquire(), flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    assert holder.stdout.readline().strip() == "LOCKED True"
    time.sleep(0.5)
    holder.kill()
    holder.wait()
    time.sleep(0.5)
    # Second reaper should acquire the lock (auto-released) and run
    rc, out, err = _run_reaper_cli()  # noqa: RUF059
    assert "already running" not in err.lower(), "lock not released on SIGKILL"
    assert rc == 0


def _run_reaper_cli(timeout=30):
    env = dict(os.environ)
    env["TORTOISE_REAPER_MIN_UPTIME"] = "0"
    proc = subprocess.run(
        [sys.executable, "-m", "tortoise.embedded_reaper", "--no-dry-run"],
        capture_output=True, text=True, timeout=timeout, env=env)
    return proc.returncode, proc.stdout, proc.stderr


def test_guard_bypass_all_use_projection(monkeypatch):
    """The 5-parallel concurrency test uses FalkorProjection (not raw
    redislite) in all processes — validating the import guard is
    belt-and-suspenders, not primary enforcement."""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    procs = [_spawn_writer(canonical, i) for i in range(5)]
    for p in procs:
        p.wait(timeout=60)
    # All writers used FalkorProjection (the helper imports it) — assert via
    # the helper source
    import inspect
    src = inspect.getsource(_spawn_writer)
    assert "FalkorProjection" in src
    assert "redislite.falkordb_client import FalkorDB" not in src


# ── #915 embedded durability (AOF) ────────────────────────────────────────

def _server_pid(proj) -> int | None:
    """Redis server PID via INFO server — the daemonized server's process id."""
    try:
        info = proj.db.execute_command("INFO", "server")
        # falkordblite returns a dict; older redislite returns bytes lines.
        if isinstance(info, dict):
            return int(info.get("process_id")) if info.get("process_id") else None
        text = info if isinstance(info, str) else info.decode()
        for line in text.splitlines():
            if "process_id" in line:
                return int(line.split(":")[1].strip())
    except Exception:
        return None
    return None


def _wait_aof_settled(proj, max_wait_s=10.0):
    """Poll persistence state until AOF is flushed (aof_rewrite_in_progress
    == 0, aof_pending_bio_fsync == 0, aof_last_write_status == ok). Not a
    blind sleep — deterministic settle per #819/#880 precedent."""
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        try:
            info = proj.db.execute_command("INFO", "persistence")
            # falkordblite returns a dict here (older redislite: bytes).
            if isinstance(info, dict):
                d = {str(k): str(v) for k, v in info.items()}
            else:
                text = info if isinstance(info, str) else info.decode()
                d = dict(l.split(":") for l in text.splitlines() if ":" in l)  # noqa: E741
            if (d.get("aof_enabled") == "1"
                    and d.get("aof_rewrite_in_progress") == "0"
                    and d.get("aof_pending_bio_fsync") == "0"
                    and d.get("aof_last_write_status") == "ok"):
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise AssertionError("AOF did not settle within %ss" % max_wait_s)  # noqa: UP031


def _wait_server_exit(pid, max_wait_s=10.0):
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError("server pid %s did not exit within %ss" % (pid, max_wait_s))  # noqa: UP031


def test_kill9_server_durability_fresh_db(monkeypatch):
    """#915 — kill -9 of the embedded redis-server with NO SAVE must NOT lose
    the graph: AOF (appendonly) carries the writes. Pre-fix this lost 0/5 keys
    (RDB was the empty initial snapshot — snapshots never fire for small
    graphs). Uses the server's OWN pid (INFO server) so this is a genuine
    server crash, not the #879 writer-death (daemon survives killpg)."""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    monkeypatch.setenv("TORTOISE_EMBEDDED_AOF", "1")  # #915: exercise the AOF durability path
    from tortoise.projection import FalkorProjection

    proj = FalkorProjection()
    # Raw _upsert writes — NO SAVE (proves AOF, not RDB). Server kept alive
    # deliberately (no close) so the kill -9 below is a genuine crash.
    for i in range(5):
        proj._upsert({"id": f"k{i}", "content": f"c{i}", "context": "ctx"})
    # One operator edge + one CREATE INDEX: module-command AOF replay breadth.
    proj.g.query("CREATE (:Op {name: 'op1'})")
    proj.g.query("CREATE INDEX FOR (n:Op) ON (n.name)")
    _wait_aof_settled(proj)
    pid = _server_pid(proj)
    assert pid, "could not determine server pid"

    os.kill(pid, signal.SIGKILL)
    _wait_server_exit(pid)

    fresh = FalkorProjection()
    try:
        new_pid = _server_pid(fresh)
        assert new_pid and new_pid != pid, "reopen must cold-start (killed daemon)"
        rows = fresh.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert rows and rows[0][0] == 5, f"expected 5 points, got {rows}"
        rows = fresh.g.query("MATCH (n:Op) RETURN count(n)").result_set
        assert rows and rows[0][0] == 1, "operator node lost"
        # CREATE INDEX survived replay
        idx = fresh.g.query(
            "CALL db.indexes() YIELD label, properties RETURN count(*)").result_set
        assert idx and idx[0][0] >= 1, "index lost"
    finally:
        fresh.close()


def test_kill9_warm_db_aof_carries_post_save_writes(monkeypatch):
    """#915 — warm-DB loss shape: after a graceful close (RDB saved), reopen,
    write 3 more, kill -9. AOF must carry the post-RDB-save writes (8/8)."""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    monkeypatch.setenv("TORTOISE_EMBEDDED_AOF", "1")  # #915: exercise the AOF durability path
    # ⛔ The SUBJECT here is DURABILITY — does the AOF carry the post-RDB-save
    # writes across a SIGKILL — not latency. The reopen below restarts the
    # embedded daemon, which replays the AOF, and the product's read bound
    # (``projection._DB_SOCKET_TIMEOUT_DEFAULT`` = 10 s) decides that restart on
    # a contended host: measured 2026-11-05 on run 42076633842, this test redded
    # at the `fresh = FalkorProjection()` line with
    # `redis.exceptions.TimeoutError: Timeout reading from socket` — the boot
    # window does NOT retry it, because #10447 retries only REFUSED connects,
    # not a server that accepted the connection and has not answered yet. Pin
    # the read bound through the documented knob (its ceiling is 60 s) so a
    # latency budget stops deciding a durability assertion. The 8/8 assertion
    # is untouched — a lost write still fails it.
    monkeypatch.setenv("TORTOISE_FALKORDB_SOCKET_TIMEOUT_S", "60")
    from tortoise.projection import FalkorProjection

    # Graceful close → RDB saved
    proj = FalkorProjection()
    for i in range(5):
        proj._upsert({"id": f"w{i}", "content": f"c{i}", "context": "ctx"})
    proj.close()

    # Reopen, write 3 more (post-RDB-save), kill -9
    proj = FalkorProjection()
    for i in range(5, 8):
        proj._upsert({"id": f"w{i}", "content": f"c{i}", "context": "ctx"})
    _wait_aof_settled(proj)
    pid = _server_pid(proj)
    assert pid
    os.kill(pid, signal.SIGKILL)
    _wait_server_exit(pid)

    fresh = FalkorProjection()
    try:
        rows = fresh.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert rows and rows[0][0] == 8, f"expected 8 points (AOF carries post-save), got {rows}"
    finally:
        fresh.close()


def test_jsonl_recovery_after_total_graph_loss(monkeypatch):
    """#915 indicator 2 — JSONL event-log rebuild is the recovery path for
    LOG-BACKED writes. Pinned write path: sdk.create_point with event_log_path
    in the db's directory. Green pre-fix BY DESIGN (verification test)."""
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    monkeypatch.setenv("TORTOISE_EMBEDDED_AOF", "1")  # #915: exercise the AOF durability path
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    from tortoise.sdk import TortoiseSDK  # noqa: I001
    from tortoise.consistency import recover_from_log  # noqa: F401
    from tortoise.projection import FalkorProjection

    events_path = os.path.join(os.path.dirname(canonical), "events.jsonl")
    sdk = TortoiseSDK(db_path=canonical, event_log_path=events_path)
    for i in range(3):
        sdk._create_point("observation", f"log-{i}")
    sdk.close()

    # Guard: adjacency + non-empty log preconditions
    assert os.path.exists(events_path), "events.jsonl missing"
    with open(events_path) as fh:
        assert sum(1 for _ in fh) == 3, "log line count mismatch"

    # Total graph loss: delete db + BOTH AOF-dir conventions (the installed
    # redislite uses the literal "appendonlydir" sibling; the falkordblite
    # fork uses <db>-appendonlydir) — otherwise the graph survives via AOF
    # replay and the JSONL rebuild path is never exercised (reviewer P2,
    # #915). Assert the loss so the test fails loudly if the deletion misses.
    import shutil
    for p in (canonical,
              os.path.join(os.path.dirname(canonical), "appendonlydir"),
              canonical + "-appendonlydir"):
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.remove(p)
    assert not os.path.exists(canonical), "db must be deleted for total graph loss"
    assert not os.path.isdir(
        os.path.join(os.path.dirname(canonical), "appendonlydir")), \
        "AOF dir must be deleted for total graph loss"
    assert not os.path.isdir(canonical + "-appendonlydir"), \
        "fork-convention AOF dir must be deleted too (reviewer nit, #915)"

    # Reopen triggers _auto_health_recover → recover_from_log rebuild
    proj = FalkorProjection()
    try:
        rows = proj.g.query("MATCH (n:Point) RETURN count(n)").result_set
        assert rows and rows[0][0] == 3, f"JSONL rebuild failed: {rows}"
    finally:
        proj.close()


def test_restore_removes_stale_aof(monkeypatch):
    """#915 restore contract — with AOF enabled, a stale appendonlydir/ at
    the target path must NOT shadow a restored RDB snapshot. Verifies
    remove_stale_aof is invoked by restore() before opening the target
    (restore semantics = the restored snapshot wins)."""
    import shutil
    canonical = _canonical_path()
    monkeypatch.setenv("TORTOISE_DB_PATH", canonical)
    monkeypatch.setenv("TORTOISE_EMBEDDED_AOF", "1")  # #915: exercise the AOF durability path
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    from tortoise.projection import FalkorProjection  # noqa: I001
    from tortoise.backup import restore
    import tortoise.backup as backup_mod  # noqa: F401

    # Build a live AOF session at the target path (the "stale" state)
    proj = FalkorProjection()
    proj._upsert({"id": "stale-1", "content": "old", "context": "ctx"})
    _wait_aof_settled(proj)
    proj.close()
    # The projection sets appenddirname to "<db-filename>-appendonlydir" (#915)
    aof_dir = canonical + "-appendonlydir"
    assert os.path.isdir(aof_dir), "AOF dir should exist with appendonly on"

    # restore() must remove the stale AOF before opening the target — patch
    # remove_stale_aof (imported lazily from tortoise.projection inside
    # restore) to record the call and prove the contract wiring.
    calls = []
    import tortoise.projection as proj_mod
    real_remove = proj_mod.remove_stale_aof

    def _spy_remove(db_path):
        calls.append(str(db_path))
        real_remove(db_path)

    proj_mod.remove_stale_aof = _spy_remove
    try:
        # Minimal backup dir with an events.jsonl (restore copies then returns
        # early: no events.jsonl → error before touching the target). Use a
        # real backup dir with events.jsonl so restore proceeds to the copy.
        import tempfile as _tf
        bdir = _tf.mkdtemp(prefix="tortoise-backup-")
        with open(os.path.join(bdir, "events.jsonl"), "w") as fh:
            fh.write("\n")
        with open(os.path.join(bdir, "manifest.json"), "w") as fh:
            fh.write('{"db": "tortoise.db", "events": "events.jsonl"}')
        # Fake a snapshot RDB in the backup (restore copies it to target)
        open(os.path.join(bdir, "tortoise.db"), "wb").write(b"RDB")  # noqa: SIM115
        res = restore(str(bdir), canonical, events_path=os.path.join(  # noqa: F841
            os.path.dirname(canonical), "events.jsonl"), into_falkor=False)
        assert calls, "restore() must call remove_stale_aof on the target path"
        assert str(canonical) in calls, f"remove_stale_aof called on {calls}"
        # The stale AOF dir is gone after restore
        assert not os.path.isdir(aof_dir), "stale AOF dir must be removed"
        # The snapshot RDB was copied over the target
        with open(canonical, "rb") as fh:
            assert fh.read() == b"RDB", "snapshot RDB must win after restore"
    finally:
        proj_mod.remove_stale_aof = real_remove
        shutil.rmtree(bdir, ignore_errors=True)


def test_markerless_sweep_reaps_sigkilled_suite_orphan(monkeypatch, tmp_path):
    """#2052: the suite-INDEPENDENT sweep (launchd/cron `--only-safe`, NO live
    suite markers) must reap a SIGKILLed suite's orphaned server — the
    2026-08-30 case (101 PPID-1 redis-servers under a worktree venv, ~1.5 GB,
    no embedded run for 2h after the kill).

    Two sweeps, matching the scheduled cadence: sweep 1 records the
    zero-client observation; sweep 2 confirms it (injected 0-minute
    confirmation window + empty active-suites dir → suites_active False).
    The kill-9 parent is `_spawn_orphan_pid` (parent dies without close()).

    #3767: `guarded=False` — the orphan is deliberately UNINSTRUMENTED (raw
    redislite, no `.tortoise-owners` record), which is the exact class this
    window exists for and the class the 2026-08-30 leak was. An instrumented
    orphan does NOT exercise the window: #3599 resolves its dead owner on
    sweep 1 and confirms it immediately, so this test's no-kill assertion
    would fail outright (covered by
    `test_sweep_owner_death_confirms_orphan_despite_live_suite_marker`).
    THIS fixture choice is what keeps the window's only END-TO-END
    (discover → classify → mark → reap) sweep-level test real — the window's
    arm-level units live in `tests/test_reaper.py`
    (`test_mark_orphan_confirmation_two_sweeps` and siblings) — so the
    assertion below is the negative control for "never kill a NOT-confirmed
    server".
    """
    import tortoise.embedded_reaper as reaper_mod
    from tortoise.embedded_reaper import _run_sweep

    # Markerless: the active-suites dir does not exist (no suite running).
    monkeypatch.setattr(reaper_mod, "ACTIVE_SUITES_DIR",
                        str(tmp_path / "no-active-suites"))
    # Confirmation state isolated from the real ~/.tortoise + window injected.
    monkeypatch.setattr(reaper_mod, "ZERO_CLIENT_STATE_PATH",
                        str(tmp_path / "reaper-zero-client.json"))
    monkeypatch.setattr(reaper_mod, "ZERO_CLIENT_CONFIRM_MINUTES", 0.0)
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    assert not os.path.exists(str(tmp_path / "no-active-suites"))

    own_pid, sock = _spawn_orphan_pid(_make_flat_tmpdir(), guarded=False)
    assert _pid_alive(own_pid), "spawned orphan not alive (spawn failure)"
    time.sleep(1)

    # Sweep 1 (only-safe, markerless, via _run_sweep — the scheduled-sweep
    # entry, which runs _mark_orphan_confirmation): records the zero-client
    # observation — must NOT kill yet (confirmation needs a second sweep).
    first = _run_sweep(dry_run=False, batch_size=200, only_safe=True, jobs=8,
                       sigterm_timeout=3.0)
    assert all(a["pid"] != own_pid for a in first), \
        "markerless sweep 1 must not kill before confirmation"
    assert _pid_alive(own_pid), "orphan alive after sweep 1 (record-only)"

    # Sweep 2: confirmation window elapsed (injected 0) + no live markers →
    # the dead-parent orphan is reaped. Covers ALL redislite bin paths
    # (pgrep -f "redislite/bin/redis-server" — worktree venvs included, I2).
    second = _run_sweep(dry_run=False, batch_size=200, only_safe=True, jobs=8,
                        sigterm_timeout=3.0)
    assert any(a["pid"] == own_pid for a in second), \
        f"markerless sweep did not reap the sigkilled-suite orphan {own_pid}"
    _wait_server_exit(own_pid, max_wait_s=15)
    assert not os.path.exists(sock), "zombie socket remains after markerless sweep"


def test_sweep_owner_death_confirms_orphan_despite_live_suite_marker(
        monkeypatch, tmp_path):
    """#3599: an INSTRUMENTED orphan — a `tortoise.FalkorDB` server carrying
    production's `.tortoise-owners` record — whose ONLY owner is provably
    dead is orphan-CONFIRMED on the FIRST sweep and reaped in it, EVEN WITH
    a live foreign suite marker on the host.

    The confirmation signal is the #3599 PER-SERVER "no live owner" arm, and
    it is legitimate on three counts: (1) the record is written by the
    guarded constructor, i.e. production's own choke-point, not by a name or
    containment heuristic; (2) `_owner_records` resolves each record with a
    (pid, start) identity check, so a RECYCLED pid cannot inherit a dead
    owner's record; (3) all-owners-dead is proof of orphanhood independent of
    every other suite on the host.

    WHAT MAKES THIS DECIDE THE #3599 ARM (and not some other path):
      * The #1642 FIX 3 window arm CANNOT confirm on a first sweep at all —
        `_mark_orphan_confirmation` requires `identity` (a PERSISTED prior
        `first_seen` for this pid+start), which a fresh sweep has not — so a
        sweep-1 reap can only come from the owner-death arm;
      * the window is ALSO left at its DEFAULT (10 min) rather than injected
        as 0, so it is unreachable on every axis, not merely on the first
        sweep;
      * `ACTIVE_SUITES_DIR` holds a LIVE foreign-suite marker, so
        `suites_active` is True and asserted true. THIS is the arm's real
        discriminating edge: the pre-#3599 reaper gated all confirmation on
        `not suites_active`, so on a busy host nothing was ever confirmed
        and the only_safe cron was a no-op. A re-gating of the owner-death
        arm behind that global gate — the exact regression #3599 removed —
        would make this test fail. (Arm-level twin:
        `tests/test_reaper.py::test_owner_records_dead_owner_confirms_despite_live_suite_marker`.)

    Because the signal is stronger than the window, sweep 1 legitimately
    kills: `--only-safe`'s promise is "kill only orphan-CONFIRMED servers",
    and this server IS orphan-confirmed. The window remains the path for the
    UNINSTRUMENTED class — pinned by
    `test_markerless_sweep_reaps_sigkilled_suite_orphan` (guarded=False).
    """
    import tortoise.embedded_reaper as reaper_mod
    from tortoise.embedded_reaper import (
        _classify_dir,
        _mark_orphan_confirmation,
        _owner_records,
        _process_start_time,
        _run_sweep,
        active_suite_tokens,
    )

    # A LIVE foreign-suite marker (our own pid+start — a live identity), so
    # `suites_active` is True. This is data by assertion, not by accident.
    marker_dir = tmp_path / "active-suites"
    marker_dir.mkdir(exist_ok=True)
    own_start = _process_start_time(os.getpid())
    if own_start is None:
        pytest.skip("`ps` timed out reporting this process's start time "
                    "(loaded host) — the live-marker premise is unverifiable")
    (marker_dir / "other-suite").write_text(
        f"pid={os.getpid()}\nstart={int(own_start)}\n")
    monkeypatch.setattr(reaper_mod, "ACTIVE_SUITES_DIR", str(marker_dir))
    monkeypatch.setattr(reaper_mod, "ZERO_CLIENT_STATE_PATH",
                        str(tmp_path / "reaper-zero-client.json"))
    monkeypatch.setenv("TORTOISE_REAPER_MIN_UPTIME", "0")
    if not active_suite_tokens():
        pytest.skip("the live suite marker did not read active (ps timing) "
                    "— host-contended")

    own_pid, sock = _spawn_orphan_pid(_make_flat_tmpdir())  # guarded=True
    assert _pid_alive(own_pid), "spawned orphan not alive (spawn failure)"
    time.sleep(1)

    # Precondition + (A) THE ARM'S OWN DECISION — this is what the test pins.
    # Read the record the way the sweep does and let the SAME function that
    # decides orphanhood decide it, then assert the flag. This cannot be
    # SATISFIED by any other kill path (no other path sets
    # `_orphan_confirmed`), but it CAN be INVALIDATED by a concurrent reap, so
    # a mismatched precondition is contention when the orphan is already dead
    # (skip) and a real failure only while it is still alive. Assert the FULL
    # predicate the arm branches on — instrument present with no live owner,
    # `classification == "candidate"`, `path_based False` — so a
    # classification / `_is_path_based` drift fails HERE with an accurate
    # message instead of at the arm assertion below, which would blame the
    # #3599 arm for an arm that was never reached. (`_classify_dir` has a
    # single exit, so a `rec is None` guard would be dead.)
    owners = _owner_records(sock)
    dbdir_real = os.path.realpath(os.path.dirname(sock))
    rec = _classify_dir(dbdir_real, sock, known_pid=own_pid)
    if not (owners is not None and owners[0] == 0
            and rec.get("classification") == "candidate"
            and rec.get("path_based") is False):
        if not _pid_alive(own_pid):
            pytest.skip("host-contended: a concurrent sweep reaped the "
                        "orphan before the arm assertion")
        raise AssertionError(
            f"precondition not met for a LIVE orphan: owners={owners}, "
            f"classification={rec.get('classification')!r}, "
            f"path_based={rec.get('path_based')!r}")
    _mark_orphan_confirmation([rec])
    assert rec.get("_orphan_confirmed") is True, (
        "#3599 all-owners-dead must set _orphan_confirmed on the FIRST pass, "
        f"even with a live suite marker (owner {own_pid} provably dead, "
        "window arm structurally unreachable on a first pass)")

    # (B) END-TO-END: the sweep reaps it. `_run_sweep` called directly is
    # UNLOCKED and host-global (only `main()` holds the reaper lock), so a
    # concurrent sweep can legitimately reap this orphan first — and on a
    # FULL sweep (`only_safe=False`) that kill needs NO confirmation at all
    # (an attributed, non-`path_based` candidate), so it is NOT the #3599 arm
    # and must not be read as this test passing. Contention is therefore a
    # SKIP (skip ≠ pass: assertion (A) already decided the arm), and a server
    # that is neither reaped by our sweep nor already gone is a real failure.
    first = _run_sweep(dry_run=False, batch_size=200, only_safe=True, jobs=8,
                       sigterm_timeout=3.0)
    if not any(a["pid"] == own_pid for a in first):
        if not _pid_alive(own_pid):
            pytest.skip("host-contended: a concurrent sweep reaped the "
                        "orphan before ours; assertion (A) already decided "
                        "the #3599 arm")
        raise AssertionError(
            "#3599 all-owners-dead must orphan-confirm and reap the server "
            f"on sweep 1 (owner {own_pid} provably dead, instrument present)")
    _wait_server_exit(own_pid, max_wait_s=15)
    assert not os.path.exists(sock), "zombie socket remains after sweep"
