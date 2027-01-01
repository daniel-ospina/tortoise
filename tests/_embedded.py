"""Centralized session-shared embedded construction (#1012).

All `FalkorProjection(` / `FalkorDB(` construction for converted test files
lives HERE so those files contain zero raw constructions — one session-scoped
projection (ONE redislite server) serves the whole suite instead of one
server per test (the recurring #1005 leak driver).

Hermeticity comes from per-test `wipe()`, not per-test fresh paths — the
same pattern the shared_embedded_db users (test_ranking.py,
test_session_semantic_search.py) already follow.

Not converted here (deliberately): raw-layer tests whose construction IS the
test input (guard, hard-reject, reaper, chaos, lifecycle-close, config path
resolution, migrations, backup restore, flip-gate script integration) — see
RAW_EMBEDDED_ALLOWLIST in test_embedded_lifecycle.py.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import shutil
import tempfile
import threading
from typing import Any

import pytest

from tortoise.config import is_db_uri
from tortoise.env_truthy import is_truthy  # #4097: the declared truthy contract
from tortoise.graph_delete_guard import graph_exists, safe_graph_delete
from tortoise.projection import FalkorProjection

# #13205: the TENANT-graph family is DECLARED ONCE, in the composer that strips
# it (`tortoise/sdk.py::bare_tenant_id`). This file CONSUMES it (as
# `_PRODUCT_GRAPH_PREFIXES` below) instead of restating the tuple: a second
# declaration could drift from the composer in the fail-OPEN direction — the
# sweep deletes every graph the family names, so a copy that kept a spelling
# the composer had dropped would delete a family nothing mints any more.
from tortoise.sdk import _TENANT_GRAPH_PREFIXES

# ── #4439: no RDB snapshot storm from ephemeral harness fixtures ──────────
#
# redislite ships a periodic save schedule in
# `DEFAULT_REDIS_SETTINGS['save']` (900 1 / 300 100 / 60 200 / 15 1000), so
# EVERY server it starts is CONFIGURED to fork an `redis-rdb-bgsave` snapshot
# on those triggers. A short-lived fixture that writes little never reaches
# one (which is why small-graph RDB snapshots are known not to fire — see
# `tortoise/projection/__init__.py`); the servers that DO reach the triggers
# are the long-lived fixtures — the leaked #4299 population and the
# session-scoped shared projection — whose data is discarded by definition.
# On a loaded box holding hundreds of them that fork storm is the single
# largest CPU consumer (#4439). A harness fixture never needs an automatic
# snapshot:
# explicit `SAVE`/`BGSAVE`, a graceful explicit `close()` (redislite's
# `shutdown(save=True)`), and the AOF path (`TORTOISE_EMBEDDED_AOF=1`) are the
# persistence contracts the suite actually asserts. (Interpreter-exit teardown
# is `SHUTDOWN NOSAVE` when `TORTOISE_FAST_ATEXIT=1`, as conftest sets — see
# `tortoise/embedded_lifecycle.py` — so it never relied on the schedule either.)
#
# Scope of the relief: this changes the schedule for servers constructed AFTER
# the patch. Already-running leaked servers (#4299) keep their old schedule and
# keep forking until reaped — this is the "leak at source" arm, not an instant
# drop in the measured population.
#
# The patch is applied HERE, at module import — `tests/conftest.py` imports
# this module before any server is constructed — so it covers every
# in-process construction, including module-import-time ones.
#
# ⛔ TRAP (do not "simplify" this to `[]` or `''`):
# `redislite.configuration.config()` renders only TRUTHY settings
# (`if config_dict[key]: ... else: del config_dict[key]`). A falsy value
# therefore OMITS the `save` directive entirely, and Redis then applies its
# BUILT-IN defaults (measured on the bundled redis-server v8.6.2:
# `3600 1 300 100 60 10000`) — the storm continues while the change LOOKS
# correct. The value must be truthy AND equal to Redis's
# disable form: the two-character string `""`, which `config_line` renders
# as `save ""`. `tests/test_embedded_lifecycle.py` pins both halves.
#
# ⛔ SCOPE (do not "fix" this in product code): `tortoise.FalkorDB` subclasses
# redislite's client and serves genuinely durable embedded user databases too.
# Disabling persistence there would change PRODUCT durability semantics for
# every user of embedded mode, not just test-fixture behaviour — a real
# embedded graph must keep its automatic snapshot in production. This is a
# TEST-HARNESS patch only; `tortoise/__init__.py` is deliberately untouched.
# (The patch is process-global WITHIN a test session, so an in-process
# `tortoise.FalkorDB(path)` built by a test also gets the fixture schedule.
# That is deliberate: every durability assertion in the suite drives an
# explicit `SAVE`/`BGSAVE` or a graceful `close()`, and no test depends on a
# periodic snapshot — pinned by the embedded carve-out lane.)
#
# ⛔ DECISION CONTRADICTION (reconciled, not ignored): the closed #3827 plan doc
# (docs/plans/2026-09-17-3827-embedded-lane-evidence-producer.md, D19) recorded
# that the embedded lane RETAINS a save fork source — `CONFIG GET save`
# non-empty (redislite default) — and `tools/embedded_evidence.py` carries a
# `save-child-slot` fork-cause class keyed on it. #4439 (the owner-filed issue
# this patch implements) deliberately supersedes D19's live-axis premise for
# HARNESS FIXTURES: `CONFIG GET save` is now empty there and `save-child-slot`
# is unreachable on the embedded lane. D19's enforcing file
# (tests/test_embedded_save_tripwire.py) was never committed and #3827 is
# closed, so nothing is red — but any future tripwire must assert the DISABLED
# form, not the redislite default.
#
# Residual (tracked, not absorbed): servers spawned by a test's own SUBPROCESS
# (`python -c '... FalkorDB() ...'`) do not import this module and keep the
# default schedule — follow-up issue #4497. Such a spawn exits long before
# `900 1`'s 900 s window and writes at most a handful of keys (the
# reaper/lifecycle ones write nothing; the concurrency writer spawns write a
# few), so no change-count or time trigger is reached; the fork cost is
# produced by the long-lived in-process fixtures this patch covers. Servers
# constructed with an explicit `serverconfig={'save': ...}` keep that explicit
# value (`settings()` applies kwargs over the default).
REDIS_SAVE_DISABLED = '""'


def _disable_redislite_rdb_save() -> None:
    """Set redislite's default save schedule to Redis's disable form (#4439).

    Idempotent and non-raising: redislite absent means no embedded servers
    exist, so there is nothing to damp.
    """
    try:
        from redislite import configuration
    except Exception:  # pragma: no cover - redislite absent
        return
    configuration.DEFAULT_REDIS_SETTINGS["save"] = REDIS_SAVE_DISABLED


_disable_redislite_rdb_save()

# #4096: session-scoped test trees created by fixtures in this module and in
# tests/conftest.py — and one created at conftest IMPORT time (the #4071
# embedded-lane guard, which cannot be a fixture: it must be in place before
# test-module bodies run at collection). They are reclaimed by
# `conftest.py::_reclaim_session_tmpdirs`,
# which `_redislite_hygiene` declares as a dependency so pytest's reverse-order
# teardown runs it LAST — after `_redislite_hygiene` / `_server_graph_hygiene` have
# used the socket/pid evidence inside these trees. A local `rmtree` in the shared
# fixture's own finalizer would run first, destroy that evidence, and could orphan
# a live redislite server (the #4068/#1005 class).
SESSION_TMPDIRS: list[str] = []

# The pytest-LOADED ``tests/conftest.py`` module, published by conftest at
# import time. It must be HANDED OVER, never looked up: pytest loads
# ``tests/conftest.py`` as the top-level module ``conftest``, and every
# ``__init__``-less conftest in the tree shares that bare ``sys.modules`` key —
# so a nested one (``tests/e2e/auth/conftest.py``) TAKES THE KEY OVER, and the
# loaded instance is then left in NO ``sys.modules`` entry at all (measured
# 2026-10-06: after collecting ``tests/e2e/**`` the only ``conftest.py`` module
# in ``sys.modules`` is the nested one). A scan therefore scans the wrong set —
# which is why conftest publishes itself here instead.
LOADED_CONFTEST: Any = None


def register_session_tmpdir(path: str) -> None:
    """Register a session-scoped test tree for end-of-session reclamation."""
    SESSION_TMPDIRS.append(path)


def reclaim_tmpdirs(dirs: list[str]) -> int:
    """rmtree each tree in ``dirs`` (best-effort) and return the count.

    Split out from the session reclaimer so the removal primitive is unit-
    testable without draining the live ``SESSION_TMPDIRS`` registry mid-session.
    """
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)
    return len(dirs)


def drain_session_tmpdirs() -> int:
    """Drain + reclaim ``SESSION_TMPDIRS`` (the session reclaimer's body).

    Split from the fixture so the drain-and-clear behaviour is unit-testable
    without driving a session-scoped pytest fixture.
    """
    dirs, SESSION_TMPDIRS[:] = list(SESSION_TMPDIRS), []
    return reclaim_tmpdirs(dirs)


# ── #3546: ONE process-wide embedded construction lock ────────────────────
# Consolidated here from the two per-file copies that #3511 installed
# (`tests/test_import_endpoint.py`, `tests/test_export_delete.py`). The
# invariant is PROCESS-wide while each copy was a module-scoped lock OBJECT —
# two independent RLocks cannot serialize against each other, so every other
# file that constructs an embedded projection without a prior construction on
# its pinned path stayed exposed. `tests/test_invites_http.py` was one of
# them: its `client` fixture enters `TestClient(app)` (arming the lifespan's
# `tortoise-health-probe` constructor) before the `reg` fixture constructs the
# seeder's projection, both on the same fresh temp db_path.
#
# The race (redislite `RedisMixin.__init__`): a NEW redis-server daemon is
# started whenever `<db>.settings` is absent (or its recorded pid is dead).
# Two constructions that interleave BEFORE either calls
# `_save_setting_registry()` both take the fresh-start branch, each spawning a
# daemon in its own tempdir; the LATER writer silently owns the registry, and
# the loser's writes become invisible to every later opener. It surfaces as a
# seed that reads back empty — e.g. a seeded Membership that an owner/admin
# gate cannot see, so POST /v1/invites 403s instead of reaching its 402/200
# branch (test_invites_http), or an import that looks like it wiped the graph
# (`assert [] == ['old-0']`, test_import_endpoint #3505).
#
# Scope of the guarantee (this is NOT a global single-writer guarantee): the
# lock serializes only IN-PROCESS `FalkorProjection.__init__` calls; two paths
# stay outside it and can still add or remove a registry entry — (1) a
# construction that raises inside `_start_redis()` (RedisLiteException /
# RedisLiteServerStartError) after its daemon spawned but before
# `_save_setting_registry()`, leaving an unregistered orphan; and (2)
# redislite's `_cleanup()` last-client branch, which removes `<db>.settings`
# and shuts the daemon down from `__del__`/atexit on any thread. Callers that
# need more than the lock must therefore ALSO verify visibility at seed time
# (the named `SeedVisibilityError` guard in test_import_endpoint's
# `_seed_live_graph` is the reference shape).
#
# Two further classes sit outside the lock BY CONSTRUCTION — they are limits,
# not coverage gaps to close here: (3) a construction made at test-module
# IMPORT time, because the fixture installs at first test SETUP, after
# collection has already imported every module; and (4) a raw redislite
# `FalkorDB(path)` client, which never calls `FalkorProjection.__init__` — the
# raw-layer files that build clients directly (RAW_EMBEDDED_ALLOWLIST in
# test_embedded_lifecycle.py) do so because the construction IS their test
# input. Subprocess constructions are likewise outside an IN-PROCESS lock.
# A test that monkeypatches `FalkorProjection.__init__` itself (e.g.
# test_pipeline_cli) replaces this wrapper for that test's duration; those
# seams are function-scoped and single-threaded.
#
# Blast radius of the critical section: it spans the WHOLE `__init__`,
# including redislite's blocking `subprocess.call` server start and the
# post-start `_auto_health_recover()` / `_ensure_indexes()` work. A wedged
# embedded start therefore stalls every in-process constructor, not just its
# own thread. That wait is bounded by redislite's socket-wait `start_timeout`,
# but NOT by any timeout on a hung `redis-server` binary — accepted
# deliberately: a hung start is a louder failure than a silent second daemon.
EMBEDDED_CONSTRUCTION_LOCK = threading.RLock()


def serialize_embedded_construction(monkeypatch) -> None:
    """Install THE process-wide `FalkorProjection.__init__` wrapper (#3546).

    Called exactly once, by the session-scoped autouse
    `_serialize_embedded_construction` fixture in `tests/conftest.py` — never
    per file. Files must NOT install their own copy: a second lock object
    cannot serialize against this one, which is the defect #3546 names.

    `monkeypatch` is a `pytest.MonkeyPatch` instance owned by the caller (the
    session fixture cannot use the function-scoped `monkeypatch` fixture), so
    the caller controls undo. Idempotent: re-wrapping an already-wrapped
    `__init__` is a no-op, so a duplicate install can never stack a redundant
    critical section.
    """
    prev = FalkorProjection.__init__
    if getattr(prev, "_tortoise_construction_serialized", False):
        return

    def _serialized_proj_init(self, *args, **kwargs):
        # `return` forwarded deliberately: `__init__` must return None, so it
        # is inert today, but it stays correct if this wrapper is ever reused
        # for a factory or `__new__` (where dropping the result is a bug).
        with EMBEDDED_CONSTRUCTION_LOCK:
            return prev(self, *args, **kwargs)

    _serialized_proj_init._tortoise_construction_serialized = True
    monkeypatch.setattr(FalkorProjection, "__init__", _serialized_proj_init)


# ── #10437: the embedded start wait is a LOAD bound, not a fixed 10 s ─────
#
# redislite waits `RedisMixin.start_timeout` (upstream default 10 s) for the
# daemonized `redis-server` to create its unix socket and then raises
# `RedisLiteServerStartError("The redis-server process failed to start")` —
# even when the start has simply been SLOW, because `subprocess.call` already
# returned 0 and the server is running. So that message cannot distinguish
# "dead" from "starved", and a shard that treats it as a product verdict
# fails a test whose premise was never established (#5049: a wall-clock expiry
# is evidence about machine load, not about the property under test).
#
# MEASURED on the box that hosts the self-hosted runner (`pi-runner-x64-1`,
# machine `cmux`), 2026-11-01: one embedded start is ~0.16-0.26 s at 4-way
# concurrency and ~1.4 s cold, so the default bound is only 4-8x a quiet-host
# start. The shards run 4 xdist workers BESIDE other CI jobs and the fleet's
# own sessions, so the tail of that distribution reaches 10 s.
#
# COST of leaving it at the default, measured: run 41253635128, leg
# `test-slow (a)` redded
# `tests/test_mcp_http.py::TestToolCallAdmissionBoundary::test_each_rejected_member_is_named[None-member0]`
# on exactly this error — a file no part of that PR touched — and
# `ci-introduced-failure` then blocked the merge, because main's FAILURE-ONLY
# baseline cannot certify an id it never ran. The same host condition had
# already redded the open-health path: #10437's own `_probe_error` chain exists
# because a store redislite had just spawned produced a 2 x 10 s socket
# TIMEOUT that read as corruption.
#
# Lifting the bound for the TEST SESSION is the shape #1988 already settled on
# in three places — `tests/test_eval_ingest_retry.py:109`,
# `tests/test_eval_resume_retry_failed.py:84` and `tools/longmem_eval/run.py:313`
# each set 60 — so this is not a new policy, it is the single place that stops a
# fourth copy being needed and covers every file that spawns an embedded server.
# It is NOT a product change: `tortoise/` keeps redislite's default in
# production, so a real deployment's start timeout is untouched.
#
# The wait stays BOUNDED — a genuinely hung `redis-server` still raises, one
# longer bound later. That is the property `EMBEDDED_CONSTRUCTION_LOCK`'s
# blast-radius note above records as deliberate ("a hung start is a louder
# failure than a silent second daemon"). It also does not weaken the guard in
# `tortoise/embedded_lifecycle.py`: a start refused there refuses before any
# socket wait begins.
EMBEDDED_START_TIMEOUT_FLOOR = 60

# The `source` the session fixture passes, in ONE place so the fixture that
# applies the floor and the test that attests it cannot drift apart.
EMBEDDED_FLOOR_FIXTURE_SOURCE = "tests/conftest.py::_embedded_start_timeout_floor"

# Every call `raise_embedded_start_timeout_floor` made, in order, as
# `(source, prev, post)`.
#
# ⛔ A RECORD is what makes "the session fixture applied the floor"
# ATTRIBUTABLE; the live class attribute does NOT, and that is measured rather
# than feared. The three #1988 call sites above each assign
# `Redis.start_timeout = 60` themselves and never restore it, so once any file
# that spawns an embedded server has run in this process `Redis.start_timeout >=
# 60` is already TRUE — and stays true with this module's assignment deleted.
# `--dist loadfile` hands a worker more than one file, so that ordering happens
# in a real run: a bare `>=` assertion is green under the very mutant it claims
# to catch. `post` is read BACK from the class after the assignment, so deleting
# the assignment while keeping the append still reds the pin.
# Pinned by
# `tests/test_embedded_lifecycle.py::test_the_embedded_start_timeout_floor_reaches_the_client_tortoise_builds`.
START_TIMEOUT_APPLICATIONS: list[tuple[str, float, float]] = []


def raise_embedded_start_timeout_floor(source: str = "direct") -> float:
    """#10437: lift redislite's socket-wait bound for this test process.

    Returns the bound in effect BEFORE the call, so a caller (and its test) can
    see what changed. RAISE-ONLY: a bound already above the floor is kept — the
    floor is a minimum for a loaded host, never a cap for a caller that
    deliberately widened it further.

    ``source`` names the caller and is recorded with the bound before and after
    the assignment (see ``START_TIMEOUT_APPLICATIONS``): attribution, not
    bookkeeping, because the three #1988 call sites set the same value and a
    caller cannot be told apart from them by the number alone.

    Set on `redislite.client.Redis`, which is the class this package's embedded
    client is built from: `redislite/falkordb_client.py` does
    ``from .client import Redis``, so `falkordb_client.Redis is client.Redis`
    (measured, and pinned by
    `tests/test_embedded_lifecycle.py::test_the_embedded_start_timeout_floor_reaches_the_client_tortoise_builds`).
    Setting it on the CLASS is what redislite reads at ``__init__`` time, so no
    per-instance plumbing is needed; a client that already exists keeps its
    own bound, which is why this runs in a session fixture BEFORE any
    construction rather than lazily.
    """
    try:
        from redislite.client import Redis
    except Exception:  # redislite absent — nothing to widen, nothing to claim
        return 0
    prev = getattr(Redis, "start_timeout", 0)
    if prev < EMBEDDED_START_TIMEOUT_FLOOR:
        Redis.start_timeout = EMBEDDED_START_TIMEOUT_FLOOR
    START_TIMEOUT_APPLICATIONS.append(
        (source, prev, getattr(Redis, "start_timeout", 0)))
    return prev


# ── Epic #1686: worker-thread probe ───────────────────────────────────────
def _worker_stem_embedded_probe(results: list, path: str) -> None:
    """#1686 probe: report (inherited_stem, is_embedded, graph_name) from a
    WORKER thread. Lives in tests/_embedded.py so the frame sniff skips it
    (basename does not start with test_) — the construction resolves via the
    INHERITED stem (conftest hook + patched Thread.start), not the frame
    path. The target function must be called directly as the Thread target
    (a lambda/closure wrapper would introduce a test_ frame below it)."""
    from tortoise.projection import _inherited_test_stem
    stem = _inherited_test_stem()
    proj = FalkorProjection(path, skip_health_check=True)
    try:
        results.append((stem, proj._is_embedded, proj.graph_name))
    finally:
        proj.close()

# Epic #1647 (plan-review P0-1): in-repo carve-out exemption list — the
# caller TEST-MODULE stems exempted from the URI-aware redirect via
# TORTOISE_TEST_NO_REDIRECT (conftest exports it from this constant so the
# product-side redirect reads the list without importing tests/). Exemption
# keys on the CALLER test module (frame-identified by _caller_test_stem),
# NEVER on the DB-file basename. The list is wired in Task 5; empty in P1
# (URI unset everywhere → the redirect is dormant).
# Task 5 (D-2/H1): the 7 half-b carve-out TEST-MODULE stems (the 6 from
# cycle 1 + test_smoke_embedded, cycle-2 P1-1a — tests/bench rides the P2
# flip via the push_extra distribution, so its URI job must keep the file
# embedded). Exempting the CALLER TEST MODULE means the carve-out files'
# constructions stay embedded under the P2 job-level URI — their embedded-
# specific assertions never flip to the server lane. The 3 busy-error tests
# are NOT here: they keep running embedded via the embedded_only marker
# (D-2=A), a separate mechanism from this redirect exemption.
# Task 9 (P3): expanded to the FULL 17-file carve-out set (cycle-3 P2-12:
# the old "16" undercounts — 7 Task-5 stems + 10 additions; fixtures/
# redis-guard/* are subprocess scripts, not test modules, and
# test_smoke_embedded is already one of the 7). At P3 the 17 files run in
# the DEDICATED URI-unset carve-out job (E2E-4); the exemption stays
# load-bearing for the P4 post-merge-validation full-tests/ run (Task 10
# Step 1a) and any tier-2/other docker surface that selects a carve-out
# file — its embedded-specific assertions must never flip to the server
# lane. (Post-P3 reconciliations grew the set past 17 — graph-integrity,
# eval_* and longmem stems below are each dated additions.)
TEST_NO_REDIRECT_STEMS: tuple[str, ...] = (
    # #13417: the counter/backfill loop drives real DERIVED-entity folds and the
    # backfill against its OWN embedded `FalkorProjection` per test
    # (`tempfile.mkdtemp` + `graph_name=`), so a URI-set lane would redirect that
    # construction into the shared container and grade a graph shared with every
    # other run — the measured shape recorded on #5084. Mirrors the ``carve_out``
    # row in ``config/ci-surfaces.yml``; a stem in only one of the two is the
    # silent hole ``test_carve_out_mirrors_test_no_redirect_stems`` catches.
    "test_13417_vectorless_rows",
    # #13447: the DB-free half of the derive-and-encode seam's proof — a lambda stands in for
    # `compute_embedding`, so nothing on that file needs a connection, a graph or a model.
    # Mirrors the ``carve_out`` row in ``config/ci-surfaces.yml``; a stem in only one of the
    # two is the silent hole ``test_carve_out_mirrors_test_no_redirect_stems`` catches.
    "test_13447_derived_embedding_seam",
    # #4921: the construct-lock pin builds TWO real embedded servers (one per
    # arm) under a forced check-then-act interleave and skips under the docker
    # redirect. Its stem is already in config/ci-surfaces.yml's carve-out list,
    # so it must ALSO be here: these two registries mirror, and a stem in only
    # one is the silent hole test_ci_selection.py::
    # test_carve_out_mirrors_test_no_redirect_stems exists to catch (carve-out
    # routing without redirect exemption flips its embedded constructions to
    # the server lane on an out-of-band URI run).
    "test_4921_construct_lock",
    # #9209: the suite's `sdk_with_journal` fixture asserts `proj._is_embedded`
    # (and counts real nodes on that embedded projection), and the module is
    # `pytest.mark.embedded_only`. Without this exemption a URI-set session
    # redirects the fixture's explicit `db_path` construction to the server,
    # `_is_embedded` is False, and 42 of its 70 cases ERROR on the fixture
    # assertion (MEASURED at the pre-fix head: `28 passed, 42 errors`) — the
    # opposite of the `#9209` docstring's claim that an explicit path alone
    # keeps the construction embedded. Mirrors the ``carve_out`` row in
    # ``config/ci-surfaces.yml``; a stem in only one of the two is the silent
    # hole ``test_carve_out_mirrors_test_no_redirect_stems`` catches.
    "test_9209_handle_non_cypher_wipe",
    # #9639: the x86_64 runner installer's invariants are subprocess-only (temp base dir, stub
    # `gh`, no network, no graph), so there is nothing to redirect — but the stem must still be
    # here: `carve_out` and this tuple are one set in two homes, and a stem in only one is the
    # silent hole `test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems` catches.
    "test_ci_runner_x64_install",
    # #9018: the RUNNER TOOL CONTRACT's probe is subprocess-only (a stub binary, a locally built
    # tarball, no network, no graph, nothing imported from the package), so there is nothing to
    # redirect — but the stem must still be here: `carve_out` and this tuple are one set in two
    # homes, and a stem in only one is the silent hole
    # `test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems` catches.
    "test_runner_tool_contract",
    # #15267 A: the fork-PR pool guard parses `.github/workflows` with PyYAML only — no subprocess,
    # no network, no graph, nothing imported from the package — so there is nothing to redirect,
    # but the stem must still be here: `carve_out` and this tuple are one set in two homes, and a
    # stem in only one is the silent hole
    # `test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems` catches.
    "test_fork_pr_pool_guard",
    # #8488: the in-process Okapi BM25 lexical arm — module-level
    # ``pytest.mark.embedded_only`` (its subject is the embedded lane and the
    # shipped read's own fusion), so it is exempt from the docker redirect and
    # routed to the URI-unset carve-out job.
    "test_bm25_lexical_8488",
    # #10122: the Point `name` advisory + the FTS-gap evidence — module-level
    # ``pytest.mark.embedded_only`` (the lane the defect was measured on), so it
    # is exempt from the docker redirect and routed to the URI-unset carve-out
    # job. Mirrors the ``carve_out:`` row in ``config/ci-surfaces.yml``; a stem
    # in only one of the two is the silent hole
    # ``test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems``
    # catches.
    "test_10122_point_name_not_indexed",
    # #5140: the behavioural `ingestedAt` file constructs its own embedded
    # `FalkorProjection` per test (`tempfile.mkdtemp` + `graph_name=`), so the
    # construction IS the under-test input — a URI-set run would discard the
    # path and assert against the server lane. Mirrors the `carve_out:` row in
    # `config/ci-surfaces.yml`; a stem in only one of the two is the silent
    # hole `test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems`
    # catches.
    "test_document_source_ingested_at_5140",
    "test_backup_e2e",
    "test_config",
    "test_embedded_concurrency",
    # #2879: the embedded AOF durability drift pin measures an on-disk
    # `<db>-appendonlydir` artifact — under the docker redirect it would
    # construct against the server and see none (the opt-in half reds).
    "test_embedded_durability_claim",
    "test_embedded_lifecycle",
    "test_embedded_lifecycle_fast_close",
    "test_eval_ingest_retry",
    "test_eval_resume_retry_failed",
    "test_eval_extraction_health",
    # #2573-restored bge cache + the P3 lane flip red'd the longmem eval
    # harness on the docker lane: its D2-D4 vector-leg tests assert
    # embedded-FalkorDBLite-only semantics (no_embeddings guard, plain-list
    # poisoning of vec.euclideanDistance, brute-force deadline timeout) that
    # the server HNSW branch can't produce. The module is a 100% embedded
    # eval harness (_fresh_sdk(tmp_path) only, zero docker-gated tests) —
    # same family as the eval_* carve-outs above.
    "test_longmem_runner",
    "test_flip_gate",
    "test_graph_integrity_gate",
    "test_guard",
    "test_hard_reject",
    # #4047: the two #3845 fork-guard files carry a module-level
    # ``pytestmark = pytest.mark.embedded_only`` — their SUBJECT is the embedded
    # daemon (the module-fork wedge lives inside the bundled redis-server, and
    # both the producer and the mitigation are embedded-daemon internals), so
    # embedded-only is the honest classification and they must not be
    # reclassified onto the server lane. They were registered on the docker
    # api/core surfaces but ABSENT from this list and from
    # ``config/ci-surfaces.yml`` ``carve_out``: a full selection COLLECTED them
    # and every test SKIPPED via the embedded_only hook — a permanently green,
    # permanently unexecuted gate on main. Registered here and in ``carve_out``
    # so the URI-unset carve-out job runs them on every full selection.
    "test_fork_safety_3845",
    "test_fork_slot_wedge_3845",
    # #9189 (§17.2): the record↔cache observer's journal-backed arm builds a
    # FRESH embedded projection (``tests._embedded.fresh_embedded_proj``) and
    # binds a journal to it — §17.1's refusal arm exists only on the embedded
    # lane, so under a URI-set lane the construction is redirected, the arm is
    # gone, and the test would either skip (the permanently-green hole #4047
    # names) or assert nothing. Registered here and in ``config/ci-surfaces.yml``
    # ``carve_out`` so the URI-unset carve-out job runs it on every full
    # selection.
    "test_record_reconcile_trigger",
    # #3663: asserts PRODUCTION graph-name scoping (`org_{org_id}`) on the
    # MCP ``tortoise_list_graphs`` HTTP filter, the namespace probe and its
    # opener — which is only possible BECAUSE this stem is exempt. Without the
    # exemption the redirect (the ``FalkorProjection.__init__`` block) would
    # rename every path-built graph to a per-path ``test_*`` name, so under a
    # server URI no production name would exist: the probe's ``own=True`` and
    # the listing filter would assert FAIL, and the opener would return None.
    # A hard RED, never a false pass. Same carve-out rationale as
    # test_hosted_backup.
    "test_cross_tenant_read_isolation",
    "test_hosted_backup",
    "test_migrate_db",
    "test_ops_safety",
    "test_per_session_census",
    # #4028: the surface half asserts embedded brute-force floor semantics
    # (the docker sig-A vector branch returns no absolute similarity, so the
    # floor cannot be applied there) — it must construct a real embedded
    # store, not a redirected server graph.
    "test_precision_leak_4028",
    "test_pre_migration_safety",
    # #3350: the embedded lane's socket timeout / retry-bound assertions are
    # embedded-only (a redirected construction would run against the docker
    # server, where none of them mean anything).
    "test_projection_embedded_socket_timeout",
    "test_projection_lifecycle",
    # #10502: two pins read `/proc/<pid>/comm`/`cmdline` from a REAL child, so they
    # `skipif` off-Linux — a `sys.platform` gate that REGISTERS the file in
    # `tests/test_markers.py::PLATFORM_GATED_TESTS`. A registered file must be
    # executed by the lane owning `platform-gated.txt` (the URI-unset carve-out)
    # or the registry is observed by nothing (#4215). Nothing here constructs an
    # embedded store, so the stem's job is routing + redirect exemption, exactly
    # as for #9639/#9018 above. Mirrors `carve_out:` and the `expected` set in
    # `test_no_redirect_stems_registry_exact` — the three-way mirror.
    "test_reap_redislite_orphans",
    "test_reaper",
    "test_reaper_orphan",
    # #2814: authoritative-config durability across rebuild_all — the wipe is
    # embedded-only in practice (the bulk-wipe guard refuses non-test graphs in
    # server mode), so its survival pins must never flip to the server lane.
    "test_rebuild_config_preservation",
    # #2792: per-graph pipelines — the state pins build a real embedded store and
    # drive the `EntityMutated` journal + `rebuild_all` replay, so the carve-out
    # is load-bearing (a URI-set lane would redirect the construction). Mirror of
    # the `carve_out:` entry in config/ci-surfaces.yml.
    "test_pipeline_2792",
    # #7852 W1: the Layer-2 `semantics` write path resolves the direction from the
    # declared meaning and records the basis as `direction_basis`. The fixture
    # builds `TortoiseSDK(<tmpfile>)` and drives the real `rebuild_all` replay, so
    # the carve-out is load-bearing — a URI-set lane would redirect the
    # construction to the server and the embedded replay would be gone. Mirror of
    # the `carve_out:` entry in config/ci-surfaces.yml; the two registries are one
    # set in two homes (tests/test_ci_selection.py::
    # test_carve_out_mirrors_test_no_redirect_stems).
    "test_semantics_write_path_7852",
    # #11083: the per-pack relation census's `written` column, measured over a real
    # store. The fixture builds `TortoiseSDK(<tmpfile>)` and reads the graph back
    # off that store, so a URI-set lane would redirect the construction and the
    # read-back assertions would be gone. Mirror of the `carve_out:` entry in
    # config/ci-surfaces.yml; the two registries are one set in two homes
    # (tests/test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems).
    "test_pack_logic_writeprobe_11083",
    # #7852 v3.25: the four-value direction STORAGE vocabulary. The fixture builds
    # `TortoiseSDK(<tmpfile>)` and reads EP message state off the live graph, so a
    # URI-set lane would redirect the construction to the server and the embedded
    # assertions would be gone. Mirror of the `carve_out:` entry in
    # config/ci-surfaces.yml; the two registries are one set in two homes
    # (tests/test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems).
    "test_direction_storage_7852",
    # #9963: the MECHANISM leg of the #7852 triple at the `create_operator` write
    # door — the write's `op_type` is compared to the mechanism its declared
    # meaning (or the pack relation it names) DECLARES, warning without
    # blocking (#1934). The fixture builds `TortoiseSDK(<tmpfile>)` and reads
    # the stored `op_type` back off the graph, so a URI-set lane would redirect
    # the construction to the server and the embedded assertions would be gone.
    # Mirror of the `carve_out:` entry in config/ci-surfaces.yml; the two
    # registries are one set in two homes
    # (tests/test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems).
    "test_mechanism_write_path_9963",
    # #12067: the closed mechanism set's own write-door pins — the module builds
    # `TortoiseSDK(db_path=<tmp_path>/mech.db)` and reads the stored mechanism
    # back off that graph, so a URI-set lane would discard the path and grade a
    # server this test never seeded. The `sdk` fixture in the file has no
    # `embedded_only` marker, so the `carve_out:` routing alone is NOT enough
    # protection: this entry is the redirect exemption that keeps it embedded
    # when it is executed with an out-of-band URI. Mirror of the `carve_out:`
    # entry in config/ci-surfaces.yml; the two registries are one set in two
    # homes (tests/test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems).
    "test_12067_three_mechanisms",
    # #3590 round-5 review F3: the minted-identity acceptance pins. The `sdk`
    # fixture builds `TortoiseSDK(<tmp_path>/t.db, event_log_path=…)` BY DB PATH
    # and its tests drive `rebuild_all(...)` against that store, so a URI-set
    # lane would discard the path, connect the construction to the server, and
    # the `rebuild == live` property this file exists to prove would never be
    # measured. ⛔ NO test count is stated here on purpose (#9876 review P3):
    # the file is re-derived at every revision — this sentence quoted "four of
    # its nine" while the file held 21 tests, the same drift the
    # `config/ci-surfaces.yml` durations row for this file already guards
    # against. `pytest --collect-only` is the authority; a comment is not. The
    # file carries NO module-level `embedded_only`
    # marker, so the load-bearing reason is the REDIRECT, not a skip (the #7852
    # W1 shape). Mirror of the `carve_out:` entry in config/ci-surfaces.yml and
    # of the declaration in
    # tests/test_markers.py::test_no_redirect_stems_registry_exact — the three
    # are one set in three homes (`test_ci_selection.py::
    # test_carve_out_mirrors_test_no_redirect_stems` pins the first two).
    "test_3590_minted_identity_acceptance",
    # #6871: the operator's INPUT set (idx=0 source, idx>=1 targets), the source
    # edge being EP's factor source slot, and the canonical evidence read never
    # surfacing a point as its own supporter. The fixture builds
    # `TortoiseSDK(<tmpfile>)`, so a URI-set lane would redirect the construction
    # to the server and the embedded graph under test would be gone. Mirror of
    # the `carve_out:` entry in config/ci-surfaces.yml; the two registries are one
    # set in two homes (tests/test_ci_selection.py::
    # test_carve_out_mirrors_test_no_redirect_stems).
    "test_6871_operator_input_set",
    # lane L5 (#5097) gate item 2: the fixture builds `TortoiseSDK(<tmpfile>)` and
    # drives `proj.rebuild(...)`, so a URI-set lane would redirect the
    # construction to the server and the embedded replay under test would be
    # gone. Registered with the ``carve_out`` list in config/ci-surfaces.yml (the
    # two are one set in two homes; tests/test_ci_selection.py pins the
    # equality).
    "test_5097_capture_source_replay",
    # #9350: the capture provenance stamp's journal carrier. The fixtures build
    # `TortoiseSDK(<tmpfile>)` and drive BOTH replay engines (`rebuild()` and
    # `rebuild_all()`) against that embedded store, so a URI-set lane would
    # redirect the construction to the server and the embedded replay this file
    # exists to prove would never happen. Registered in all three homes
    # (config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and the
    # test_markers declaration) — the pin reding on the addition is the pin
    # working as designed.
    "test_9350_capture_provenance_journalled",
    # #9451: the capture's ingest instant on a PRE-EXISTING `session:<id>` stub.
    # The fixture builds `TortoiseSDK(<tmpfile>)` by db path and drives BOTH
    # replay engines against that embedded store, so a URI-set lane would discard
    # the path, connect the construction to the server, and the embedded replay
    # this file exists to prove would never happen. Registered in all three homes
    # (config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and the
    # test_markers declaration) — the pin reding on the addition is the pin
    # working as designed.
    "test_9451_pre_existing_stub_ingest_instant",
    "test_redis_guard",
    "test_resume_gate_parity",
    "test_smoke_embedded",
    # #3644: the version-window pins construct embedded stores by db-path and
    # assert the writer's window semantics (the transition record's
    # `validFrom`/`previousValidTo`, legacy replay, the stub writer). A
    # redirected construction would run against the server and certify a lane
    # the file does not target. Registered with the ``carve_out`` list in
    # config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality) — PR #8016 code-review
    # ISSUE 2: the file was carve-out-labelled but absent from both.
    "test_source_version_window_3644",
    # #4524: the vecf32 overwrite-seam guards assert the EMBEDDED engine's
    # silent vecf32-overwrite behaviour (the server lane lands the same write),
    # so they must construct a real embedded store — a redirected construction
    # would run against the server and certify nothing. Registered with the
    # carve_out list in config/ci-surfaces.yml (the two are one set in two
    # homes; tests/test_ci_selection.py pins the equality).
    "test_vecf32_overwrite_seams_4524",
    # #4520 residual: the module-level `embedded_only` plain-list embedding
    # guard asserts the EMBEDDED engine's type flip (`Vectorf32` -> `List` on a
    # bare `+=` embedding write) and the seam that fixes it, so it must
    # construct a real embedded store — a redirected construction would run
    # against the server and certify nothing. Registered with the carve_out
    # list in config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality).
    "test_update_point_derived_embedding_4520",
    # #8316: the module-level `embedded_only` guard for the VERBATIM
    # (caller-supplied) embedding's dense read asserts the EMBEDDED store's
    # plain-`List` shape and the read seam that tolerates it, so it must
    # construct a real embedded store — a redirected construction would run
    # against the server and certify nothing. Registered with the carve_out
    # list in config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality).
    "test_verbatim_embedding_read_8316",
    # #8430 / #8419: the embedding BOUNDARY. `embedded_only` and it drives a REAL
    # embedded store (a wrong-width / non-numeric stored `List` for the read seam;
    # `_upsert_document` for the composed document vector), so a URI-set lane would
    # redirect the construction onto the server and certify nothing. Registered with
    # the carve_out list in config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality).
    "test_embedding_boundary_8419_8430",
    # #5148: `test_sdk_emit_event_survives_unreachable_seam` is `embedded_only`
    # (it constructs a real embedded store), so it is a permanently green,
    # permanently unexecuted gate on main unless this stem is routed to the
    # URI-unset carve-out job — the #4047/#4524 shape. Registered with the
    # ``carve_out`` list in config/ci-surfaces.yml (the two are one set in two
    # homes; tests/test_ci_selection.py pins the equality).
    "test_write_path_unreachable_seam_5148",
    # #4521: the `_revise_point` guard asserts the EMBEDDED engine's stored type
    # for a revised Point (the server lane lands the same write), so it must
    # construct a real embedded store — a redirected construction would run
    # against the server and certify nothing. Registered with the ``carve_out``
    # list in config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality).
    "test_4521_revise_point_embedding",
    # CLI-extraction lane (#9915): `TestWriterContract` executes the real
    # writer script against the real in-repo SDK on per-test `TORTOISE_DB_PATH`
    # embedded stores in namespace `cliex-contract` — a non-guard-passing
    # namespace, so a URI-set run would redirect those constructions onto the
    # shared `tortoise_test_matrix` instance (the #5084 cross-lane pollution
    # class) and certify a lane the suite does not target. Registered with the
    # ``carve_out`` list in config/ci-surfaces.yml (the two are one set in two
    # homes; tests/test_ci_selection.py pins the equality) and DECLARED in
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_cli_extraction",
    # #8099 (epic #2080 W4 phase 2; the why half of #2081's indicator 2): the
    # dream-cycle precompute of why-blocks and the push path that reads them.
    # Every case builds a PATH-built store (`TortoiseSDK(<tmpdir>/test.db)`) and
    # asserts on it — `_fresh_sdk` even wipes it — and the module carries
    # module-level `pytestmark = pytest.mark.embedded_only`, so the exemption's
    # load-bearing reason is the SKIP *and* the REDIRECT: an explicit `db_path`
    # alone does NOT win (the #9209 finding), so a URI-set lane would point the
    # wipe and the snapshot counts at a shared server graph. Registered with the
    # ``carve_out`` list in config/ci-surfaces.yml (the two are one set in two
    # homes; tests/test_ci_selection.py pins the equality) and DECLARED in
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_why_snapshot_8099",
    # #10121: the recency-tie pins build per-test embedded `TortoiseSDK(<tmpfile>)`
    # stores and read the tie ORDER back off them (the sweep, the id-less
    # `:Object`/legacy-id regressions), so the module is `embedded_only` and a
    # URI-set lane would either skip every case or redirect the construction to
    # the shared server — the #4047/#4524 shape. Registered with the
    # ``carve_out`` list in config/ci-surfaces.yml (the two are one set in two
    # homes; tests/test_ci_selection.py pins the equality) and DECLARED in
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_10121_recency_tie",
    # #13224: the cold-embedder WRITE BOUND. Every case builds its own
    # `TortoiseSDK(<tmp_path>)` path store and reads the `Subject` row (and its
    # `embedding IS NOT NULL` shape) back off it, and the end-to-end arm drives
    # `tests.test_hosted_api.client` — whose registry is seeded EMBEDDED. A URI-set
    # lane would redirect those constructions onto the shared server and grade a graph
    # the test never seeded, so the file is a carve-out member. Registered with the
    # ``carve_out`` list in config/ci-surfaces.yml (the two are one set in two homes;
    # tests/test_ci_selection.py pins the equality) and DECLARED in
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_13224_cold_embedder_write_bound",
    # #13528: the READ-side twin — a read must not spend its budget acquiring the
    # embedder (`EmbeddingModel.await_read_ready_reason`). Every case builds a
    # `TortoiseSDK(<tmp_path>)` path store, so the load-bearing reason is the
    # REDIRECT: a URI-set lane would discard the path and grade a graph this file
    # never seeded. Registered in all THREE homes — config/ci-surfaces.yml
    # `carve_out:`, TEST_NO_REDIRECT_STEMS and
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_13528_read_never_blocks_on_embedder",
    # #14853: the search door's supersede-order proof builds its OWN embedded SDK
    # per test (`tempfile.mkdtemp` + `TortoiseSDK(<that db_path>, …)`,
    # `tests/test_14853_search_door.py::_sdk`), so a URI-set lane would discard the
    # path and redirect the construction into the shared container — grading a graph
    # shared with every other run, the measured shape recorded on #5084. The module
    # also carries module-level `pytestmark = pytest.mark.embedded_only`, so it needs
    # the ROUTE as well as the redirect exemption. That PR registered its `core` row
    # and its `slow_files` timing weight but NEITHER carve-out home, so a full
    # selection collected the module, skipped every case, reported green and red the
    # `test_markers` pin — the pin doing its job. Registered in all THREE homes —
    # config/ci-surfaces.yml `carve_out:`, this tuple, and
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_14853_search_door",
    # #16682 (Wave 3C.1): per-test embedded `TortoiseSDK(db_path=…)` stores in a
    # non-guard-passing namespace (`team-w3c1`); a URI-set lane would discard the
    # path and redirect those constructions onto the shared server graph (#5084
    # class). Registered in all THREE homes — config/ci-surfaces.yml `carve_out:`,
    # this tuple, and tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_16682_canonical_drift",
    # #17489: canonical drift live-writer/normalization suite uses embedded
    # `TortoiseSDK(db_path=…)` stores in namespace `team-17489`; registered in
    # config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_17489_canonical_drift_live",
    # #17545 (AD-6i / AD-5): symmetric drift evidence + deferred reconcile /
    # attention surfaces use per-test embedded stores; registered in all THREE
    # homes (config/ci-surfaces.yml `carve_out:`, this tuple, and
    # tests/test_markers.py::test_no_redirect_stems_registry_exact).
    "test_17545_reconcile_attention",
    # #16978: per-test embedded `TortoiseSDK(db_path=…)` stores under a fixed
    # `team-16978` namespace; a URI-set lane would redirect those constructions
    # onto the shared server graph (#5084 class). Registered in all THREE homes —
    # config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and
    # tests/test_markers.py::test_no_redirect_stems_registry_exact.
    "test_16978_session_ep_visibility",
)

_HAS_FALKOR: bool | None = None


def _uri_set_supported() -> bool:
    """Epic #1647: True when a supported TORTOISE_DB_URI is set.

    The seam-fixture URI branch predicate (plan-review P2-16): under a
    supported URI the redirect flips embedded constructions to the server,
    so the fixtures construct server-mode directly and has_falkor()
    short-circuits (the embedded probe would redirect, mint a test graph on
    the server, and misreport backend availability).
    """
    return is_db_uri(os.environ.get("TORTOISE_DB_URI"))


def has_falkor() -> bool:
    """Runtime probe: is embedded FalkorDBLite usable on this machine?

    Mirrors the historical per-file probes (issue #82 — redislite interprets
    some paths as hostnames → idna UnicodeEncodeError). Centralized so
    converted files do not construct a raw client just to probe.

    Epic #1647 (P2-16): under a supported TORTOISE_DB_URI the probe is
    SKIPPED and True is returned immediately — the probe would construct a
    projection, which would redirect (calling test frame + URI + TEST_MODE)
    and mint a derived test_<stem>_<hash> graph on the server while
    misreporting backend availability. Under URI the server IS the backend,
    so skip_if_no_falkor() returns False and migrated files never
    vacuous-return.
    """
    global _HAS_FALKOR
    if _uri_set_supported():
        return True
    if _HAS_FALKOR is None:
        try:
            from redislite.falkordb_client import FalkorDB  # noqa: F401
            tmpdir = tempfile.mkdtemp(prefix="tortoise_probe_")
            try:
                db_path = os.path.join(tmpdir, "probe.db")
                proj = FalkorProjection(db_path, graph_name="test")
                proj.close()
            finally:
                # #4096: reclaim the probe tree even if construction/close raises
                # — one per process before _HAS_FALKOR caches, and the reaper
                # never reaps a .db-only tree.
                shutil.rmtree(tmpdir, ignore_errors=True)
            _HAS_FALKOR = True
        except Exception:
            _HAS_FALKOR = False
    return _HAS_FALKOR


def skip_if_no_falkor() -> bool:
    """DEPRECATED (epic #1647 Task 9, P3): True when embedded FalkorDBLite
    is unavailable.

    Historical semantics: callers returned early on True (the vacuous-pass
    behavior). Task 9 retires the vacuous early-return from migrated files —
    callers now use a VISIBLE `pytest.skip("embedded FalkorDBLite
    unavailable ...")` (guard-exempt reason family) or fail-fast. Under a
    supported TORTOISE_DB_URI the probe short-circuits False (P2-16: the
    server IS the backend; the embedded probe would redirect and mint a
    server graph), so migrated docker-lane files never skip. Kept for
    back-compat with the remaining embedded-lane callers.
    """
    return not has_falkor()


def wipe(proj) -> None:
    """Wipe every graph in the shared embedded DB (hermeticity per test).

    EMBEDDED-ONLY: refuses to run against a server-mode (Docker/cloud)
    projection — this helper targets the session-shared TEST server, never a
    live registry. The shared DB serves multiple graphs
    (registry_control_plane, team_*), not just the projection's default, so
    ALL graphs are cleared. _GuardedGraph's test-graph assertion is NOT
    consulted here (raw db handle; and it returns early for embedded mode) —
    the embedded guard below is the actual protection.
    """
    if not getattr(proj, "_is_embedded", False):
        raise RuntimeError(
            "wipe() is for the session-shared EMBEDDED test server only — "
            "refusing to wipe a server-mode projection"
        )
    try:
        graphs = list(proj.db.list_graphs())
    except Exception:
        graphs = []  # list_graphs unknown on this backend — fall back below
    if not graphs:
        # list_graphs failure would silently narrow the wipe; the embedded
        # backend enumerates graphs reliably, so fall back to the projection
        # default and let the next test's exact-set assertions surface any
        # leak loudly.
        graphs = [getattr(proj, "_graph_name", "test")]
    for g in graphs:
        try:
            # #2961: presence-gated. A blind DETACH against a name a
            # concurrent session just dropped RE-CREATES it as an
            # AOF-invisible phantom; safe_graph_delete checks presence inside
            # the cross-process lock. detach-only (drop=False) — wipe() clears
            # contents, it does not drop the graph.
            # Review P2: wipe() is deliberately best-effort (it swallows
            # errors) so a refusal must NOT raise — but it must not be SILENT
            # either, or stale contents leak into the next test unnoticed.
            if not safe_graph_delete(proj.db, g, detach=True, drop=False) \
                    and graph_exists(proj.db, g):
                logging.getLogger(__name__).warning(
                    "wipe(): the graph-delete guard REFUSED to clear %r — the "
                    "cross-process lock is unavailable; contents survive", g)
        except Exception:
            pass


# ── Epic #1647 Task 2: session journal + wipe_server + _wipe_or ───────────
# The session journal (FILE = single source of truth) records every graph
# name this session mints — the per-test wipe delta (created-since-last-wipe)
# and the session-end/stale/atexit drop sets both derive from it. The FILE
# journal is written by (a) the tests-side _journal_append (raw-client/test
# sites), (b) the product-side writer (_journal_append_product — the redirect
# + frame-gated from_uri seam, file-only), so the FILE is the ONLY structure
# any sweep reads (cycle-8 P1-2); the in-memory _JOURNAL is tests-side only.
_JOURNAL: list[str] = []
_WIPED_UP_TO = 0
_JOURNAL_FILE: str = os.environ.get("TORTOISE_TEST_JOURNAL_FILE", "") or ""

# ── Epic #1647 Task 4 (P2): session backend-identity record ────────────────
class BackendIdentity:
    """Which backend this session actually ran on (epic #1647 E2E-6).

    Recorded by the conftest session-start tripwire (_assert_backend_identity)
    so other conftest machinery (skip-guard wiring, manifest generation, the
    Task 5 embedded_only marker hook) can read the lane without re-probing.
    backend: "server" when the tripwire's redirect-traversing probe ran in
    server mode; "embedded" on URI-less sessions. uri: the TORTOISE_DB_URI
    the session ran with ("" on the embedded lane).
    """
    __slots__ = ("backend", "uri")

    def __init__(self, backend: str = "embedded", uri: str = ""):
        self.backend = backend
        self.uri = uri


BACKEND_IDENTITY = BackendIdentity()


# ── Epic #1647 Task 10 (P4, plan-review P1-9): URI-required enforcement ──
# Default pytest requires TORTOISE_DB_URI: at P4 the embedded lane is the
# carve-out ONLY. A URI-less run that is not the carve-out is the pre-epic
# shape — migrated files would construct embedded and green-pass on the
# wrong backend (the exact vacuous class the epic exists to kill). The
# dedicated carve-out job, the tier-2 URI-less PR legs, and the e2e
# surfaces (welcome/legal/hosted — they boot embedded selfhost daemons and
# need no server) opt in via TORTOISE_TEST_CARVE_OUT=1. Lives HERE (not
# conftest) for the same reason as _embedded_only_skip: an import via
# `tests.conftest` re-executes conftest's top-level code mid-session.
def _carve_out_opted_in() -> bool:
    """The ``TORTOISE_TEST_CARVE_OUT`` opt-in, through the declared contract.

    #4097: truthy spellings (1/true/yes/on) now opt in; unset/blank/falsy/garbage
    do not. Previously only the exact string ``"1"`` did, so ``=true`` — what a
    human or a CI author naturally writes — silently failed the URI gate. The
    opt-in permits a URI-less embedded run; it deletes nothing.
    """
    return is_truthy(os.environ.get("TORTOISE_TEST_CARVE_OUT"))


def _assert_p4_uri_required() -> None:
    """Epic #1647 Task 10 Step 1a (plan-review P1-9): fail the session when
    TORTOISE_DB_URI is unset UNLESS TORTOISE_TEST_CARVE_OUT=1 is set.

    The URI gate is `_uri_set_supported()` (is_db_uri — the seam/redirect's
    own predicate family): a set-but-unsupported value (postgres://, a bare
    path) would never redirect, so a "URI-set" session with one would run
    migrated files embedded and green-pass on the wrong backend (the exact
    vacuous class the enforcement exists to kill; symmetric with the E2E-6
    tripwire's EXPECT_URI handling). CARVE_OUT=1 is the explicit opt-in for
    the URI-less embedded shapes (carve-out job, tier-2 legs, e2e surfaces).

    The named helper (called by the conftest session-start fixture) so
    test_markers.py can pin the contract without importing tests.conftest
    (which would re-execute conftest's top-level code)."""
    if _uri_set_supported():
        return
    if _carve_out_opted_in():
        return
    pytest.fail(
        "default pytest requires TORTOISE_DB_URI (epic #1647 P4); run the "
        "carve-out with TORTOISE_TEST_CARVE_OUT=1")


# ── #6073: the wedged-runtime tripwire ────────────────────────────────────
# A set TORTOISE_DB_URI is a CONFIGURATION fact, never a liveness one:
# `_assert_p4_uri_required` above proves a URI is configured and cannot tell
# a healthy runtime from a wedged one. The wedge (#6073, now recurring
# fleet-wide) still ACCEPTS the TCP connection and then never answers, so
# every test in a docker-lane file dies on its own socket timeout and the run
# reads like a diff regression. This probe converts that into ONE unmistakable
# session failure instead.
#
# It must be a ROUND TRIP, because every cheap check passes while the runtime
# is wedged: the TCP connect succeeds, the unix socket connects, and
# `orb status` reports Running (#6073).
_DB_PROBE_TIMEOUT_S = 5.0
_DB_PROBE_ATTEMPTS = 2


def _probe_configured_db(timeout_s: float, attempts: int) -> str | None:
    """PING the configured URI to learn whether the runtime is up.

    ``None`` unless the runtime matches a failure signature: bytes back, or a
    connection that succeeded and then broke, both mean "not the wedge".
    Otherwise ``"silent"`` (connected, then no reply ever came),
    ``"unreachable"`` (the connect did not succeed — refused, DNS failure, or
    a blackholed host that timed out), or ``"malformed"`` (non-numeric port).

    ANY bytes back count as alive, even a rejection: a server answering
    ``-NOAUTH`` is up, and calling that a wedge would send the reader after
    the wrong root. So the probe sends an UNAUTHENTICATED PING — the password
    is never submitted as a credential nor logged. The URI is still read from
    the environment and parsed for host/port.

    RAW SOCKET, deliberately: ``settimeout`` on a bare socket is honoured per
    operation, whereas a client library's connect handshake is several round
    trips and each pays the same timeout again, so a client-based probe's
    effective bound is a multiple of the value configured. The bound is pinned
    by ``test_probe_reports_silence_as_the_wedge``.
    """
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(os.environ.get("TORTOISE_DB_URI", ""))
    host = parsed.hostname or "localhost"
    try:
        port = parsed.port or 6379
    except ValueError:
        # A non-numeric port. Never let this reach the tracer: the
        # ValueError's pytest locals render the ParseResult, which carries
        # the URI's password. Same credential class as #3039.
        return "malformed"
    last = "unreachable"
    for _ in range(max(1, attempts)):
        sock = socket.socket()
        sock.settimeout(timeout_s)
        try:
            sock.connect((host, port))
        except OSError:
            last = "unreachable"
            with contextlib.suppress(Exception):
                sock.close()
            continue
        try:
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            sock.recv(64)
            return None  # bytes back (PONG, -NOAUTH, ... ) → the runtime is up
        except TimeoutError:
            # MUST precede OSError: TimeoutError subclasses it. Connected,
            # then silence — the wedge.
            last = "silent"
        except OSError:
            # connect() already succeeded, so something IS accepting; a
            # broken pipe is not the wedge signature.
            return None
        finally:
            with contextlib.suppress(Exception):
                sock.close()
    return last


def _sanitize_timeout(value: object) -> float:
    """Coerce a probe timeout, falling back on anything unusable.

    A non-positive value is the dangerous case rather than mere noise:
    ``settimeout(0)`` is NON-BLOCKING, so a wedged server would be reported as
    merely unreachable — the wrong-root diagnosis this probe exists to prevent
    — and a negative one makes Python raise at session start.
    """
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return _DB_PROBE_TIMEOUT_S
    if not math.isfinite(seconds) or seconds <= 0:
        return _DB_PROBE_TIMEOUT_S
    return seconds


def _probe_timeout_s() -> float:
    """Probe timeout, overridable via TORTOISE_TEST_DB_PROBE_TIMEOUT_S.

    Anything unusable falls back to the default rather than raising or being
    passed through: this runs at session start, where a ValueError would mask
    the very diagnostic it exists to print.
    """
    raw = os.environ.get("TORTOISE_TEST_DB_PROBE_TIMEOUT_S")
    return _DB_PROBE_TIMEOUT_S if not raw else _sanitize_timeout(raw)


def _configured_db_where() -> str | None:
    """``'host:port'`` for the configured URI, or ``None`` on a bad port.

    Returns ONLY the safe projection, so a caller that can fail does not hold
    the raw URI (#3039).
    """
    from urllib.parse import urlparse

    parsed = urlparse(os.environ.get("TORTOISE_DB_URI", ""))
    try:
        port = parsed.port or 6379
    except ValueError:
        return None
    return f"{parsed.hostname or 'localhost'}:{port}"


def _assert_configured_db_answers(
    *, will_connect: bool, timeout_s: float | None = None
) -> None:
    """#6073: fail the session loudly when the configured DB never answers.

    ``will_connect`` is the CALLER's answer to "will this session actually
    connect to the configured URI?". The probe must not run for a target the
    session refuses (that refusal is the more precise diagnosis), nor skip one
    the session accepts (the wedge would resurface as a bare client timeout).

    The caller owns that policy rather than this module recomputing it, for two
    reasons: `tests/conftest.py` already owns the locality/override decision,
    so there is only ONE gate and the two cannot diverge; and this module is
    inside the #4097 env-read scan surface, where a new raw read of
    `TORTOISE_TEST_ALLOW_REMOTE` would red the frozen ledger — a contract change
    that needs its own recorded decision, not a drive-by.

    Still inert unless a supported URI is set, so the embedded and carve-out
    lanes do no network I/O here.
    """
    if not _uri_set_supported() or not will_connect:
        return
    effective = (
        _probe_timeout_s() if timeout_s is None else _sanitize_timeout(timeout_s)
    )
    reason = _probe_configured_db(effective, _DB_PROBE_ATTEMPTS)
    if reason is None:
        return
    # NOTE: this frame deliberately never binds the URI or its ParseResult.
    # `--showlocals` renders every local of every traceback frame, so a raw
    # URI held here would leak the password the message is careful not to
    # print. `where` is the credential-free projection (#3039).
    where = _configured_db_where()
    if reason == "malformed" or where is None:
        pytest.fail(
            "TORTOISE_DB_URI has a malformed port; expected "
            "scheme://user:pass@host:PORT/graph. The URI is not echoed here "
            "because it may carry a credential. THIS IS NOT YOUR DIFF."
        )
    if reason == "silent":
        # The message states what was MEASURED and names the leading
        # candidate. It deliberately does not assert that the runtime is
        # wedged: a healthy-but-busy server (a long GRAPH.QUERY, SAVE or AOF
        # rewrite on a runtime the whole fleet shares) can also exceed the
        # window, and a wrong "restart it" verdict is the failure this whole
        # issue is about — a false red read as a real one.
        pytest.fail(
            f"the DB runtime at {where} did not answer a PING: the "
            f"connection was ACCEPTED and no reply came within "
            f"{effective:.1f}s (tried {_DB_PROBE_ATTEMPTS} times). "
            f"Every test below would fail on its own socket timeout, so "
            f"THIS IS NOT YOUR DIFF. If the shared docker/OrbStack runtime "
            f"is hung — `docker ps` and `docker version` hanging is the "
            f"companion symptom — see #6073. If it is merely busy, raise "
            f"TORTOISE_TEST_DB_PROBE_TIMEOUT_S and re-run. A port check "
            f"passes here; so does `orb status`."
        )
    pytest.fail(
        f"no TORTOISE_DB_URI database could be reached at {where} "
        f"(connection refused, unresolvable, or timed out). The URI is "
        f"CONFIGURED but nothing answered — start the database (or unset "
        f"TORTOISE_DB_URI to run the embedded/carve-out lane). THIS IS NOT "
        f"YOUR DIFF."
    )


# ── Epic #1647 Task 5 (D-2=A): the embedded_only marker hook ──────────────
def _embedded_only_skip(request: pytest.FixtureRequest) -> None:
    """D-2 skip hook for the `embedded_only` marker (epic #1647 Task 5).

    The 3 busy-error tests (test_audit (d) case, TestBackfillScript's
    dry-run test, test_index_directory E2E-9) keep running EMBEDDED because
    real FalkorDB's busy-error semantics differ — under a supported
    TORTOISE_DB_URI (the server lane) they SKIP VISIBLY with the
    embedded-only reason; on the embedded lane (URI unset) the marker is
    inert. Named + importable so test_markers.py pins the exact skip
    contract (cycle-5 P2-12): a visible skip whose reason carries
    "embedded-only" and never the "FalkorDB" substring (Task 3's skip-guard
    trip). Lives HERE (not conftest) so imports resolve through the cached
    tests._embedded module — a `from tests.conftest import` re-executes
    conftest's top-level code mid-session (pytest loads it as the top-level
    `conftest` module; the namespace-package tests.conftest import is a
    SECOND instance that overwrites TORTOISE_TEST_SESSION and re-points the
    journal — review P0). The lane gate is the seam predicate
    _uri_set_supported() (is_db_uri — the redirect's own gate family,
    P2-16): a set-but-unsupported URI keeps the marker inert (the redirect
    would not fire either).
    """
    if not _uri_set_supported():
        return  # embedded lane — the marker is inert
    if request.node.get_closest_marker("embedded_only") is None:
        return
    pytest.skip(
        "embedded-only: busy-error semantics are embedded-specific — the "
        "server lane has no cross-process busy concept (epic #1647 D-2)")

_GRAPH_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]+")


def _journal_file() -> str:
    """Resolve the current journal file path (cycle-5 P2-15).

    The module attribute wins when set (tests monkeypatch `_JOURNAL_FILE` to
    drive the REAL file journal); unpatched sessions fall back to the env var
    exported by conftest at import (cycle-4 P2-9: resolved before any test
    module import so product-side module-import appends fire). Empty string
    (no test session) → appenders no-op, never fail.
    """
    if _JOURNAL_FILE:
        return _JOURNAL_FILE
    return os.environ.get("TORTOISE_TEST_JOURNAL_FILE", "") or ""


def _read_journal_file(path: str) -> list[str]:
    """Tolerant line parser (cycle-4 P2-3 / cycle-7 P2-8).

    The journal is one graph name per line, written with per-append
    open/write/close atomicity. The reader:
      - drops a final fragment lacking a trailing newline (a killed writer's
        torn write — the appender always writes name + "\n"),
      - stops at the first syntactically unparseable line (all prior lines
        honored),
      - treats a FIRST-LINE poison as an EMPTY journal and deletes the file
        (poison-file guard, mirroring the marker hygiene).
    """
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError:
        return []
    if not text:
        return []
    if not text.endswith("\n"):
        # A killed writer's torn final fragment (the appender always writes
        # name + "\n") is dropped BEFORE parsing — all prior complete lines
        # are honored (cycle-4 P2-3: a truncated final line is dropped, the
        # rest honored).
        text = text.rsplit("\n", 1)[0]
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # trailing newline
    if not lines:
        return []  # empty or torn-only journal
    names: list[str] = []
    for line in lines:
        if not line:
            break  # empty embedded line → unparseable boundary
        if not _GRAPH_NAME_RE.fullmatch(line) or len(line) > 256:
            break  # unparseable line — truncate, honor prior lines
        names.append(line)
    if not names and not _GRAPH_NAME_RE.fullmatch(lines[0]):
        # first line unparseable → poison file → empty + delete
        try:  # noqa: SIM105
            os.remove(path)
        except OSError:
            pass
    return names


def _read_journal() -> list[str]:
    """The FILE journal's contents (the single source of truth)."""
    return _read_journal_file(_journal_file())


def _read_wiped_cursor() -> int:
    """The persisted wipe cursor (sidecar `{_JOURNAL_FILE}.cursor`, cycle-7
    P1-4). Absent/unreadable sidecar → 0 (re-wipe from the journal start —
    correct, just not O(delta))."""
    path = _journal_file() + ".cursor"
    if not path or path == ".cursor":
        return 0
    try:
        with open(path) as fh:
            return int(fh.read().strip() or "0")
    except (OSError, ValueError):
        return 0


def _write_wiped_cursor(n: int) -> None:
    """Persist the wipe cursor. Best-effort — a lost cursor re-wipes more
    (correct); never fail a wipe over bookkeeping."""
    path = _journal_file() + ".cursor"
    if not path or path == ".cursor":
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(str(n))
    except OSError:
        pass


def _journal_append(name: str) -> None:
    """Tests-side journal appender: in-memory delta (tests-side only) PLUS
    the FILE journal — the single source of truth (cycle-7 P1-4 / cycle-8
    P1-2). The file is written directly through the same path resolution as
    the reader so a patched `_JOURNAL_FILE` is honored (cycle-5 P2-15: the
    wiring tests drive the REAL file journal). The product-side writer
    (tortoise.projection._journal_append_product) covers product seams
    (redirect/from_uri); in a normal session both write the same file.

    Failure policy (#3214): the journal write is the OWNERSHIP CONTRACT — a
    minted graph that cannot be journaled is UNOWNED, invisible to every live
    peer's scope=None sweep, which may therefore delete it. An OSError
    therefore RAISES (it used to be a silent no-op at DEBUG) so the session
    stops at the first unowned mint; the no-journal-path no-op is unchanged.
    """
    _JOURNAL.append(name)
    path = _journal_file()
    if not path:
        return
    try:
        # cycle-7 P1-1: the parent dir may not exist (fresh ACTIVE_SUITES_DIR)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(name + "\n")
    except OSError as e:
        # #3214: the journal write is the OWNERSHIP CONTRACT, not hygiene
        # bookkeeping. A minted graph that cannot be journaled is UNOWNED:
        # every live peer's scope=None sweep finds no record of it and may
        # delete it — the cross-session flake #3074 exists to stop. The old
        # policy (a silent no-op logged at DEBUG) left that state invisible
        # for the whole session. This RAISES so the session stops at the first
        # unowned mint instead of letting the shared server accumulate graphs
        # a peer sweep may destroy. "Treat as protected" is NOT an option: a
        # peer's only ownership channel IS this file, and this write is what
        # failed — there is nothing cross-process to fall back to (in-process,
        # the session may always sweep its own graphs).
        raise RuntimeError(
            f"session journal append failed for {name!r} ({path!r}): {e!r} — "
            f"the graph is minted but UNOWNED: a live peer's scope=None "
            f"sweep has no record of it and may delete it (#3214). Stopping "
            f"at the first mint whose ownership could not be recorded; the "
            f"caller must drop any graph it already created (see #3390 for "
            f"the write-ahead fix)."
        ) from e


def _created_since_last_wipe() -> set[str]:
    """The session's created-since-last-wipe delta (cycle-4 P0-1/P2-10).

    journal[cursor:] — the FILE journal is the source of truth, NOT the
    in-memory `_JOURNAL` (product-side redirect/from_uri mints are file-only,
    cycle-7 P1-4). The cursor is persisted as `{_JOURNAL_FILE}.cursor` and
    advanced by `_wipe_or` after each successful wipe (cycle-4 P2-10).
    """
    names = _read_journal()
    return set(names[_read_wiped_cursor():])


# Graph-name families the session sweep OWNS — the only names it may
# DETACH + GRAPH.DELETE. Anything else found in the journal is preserved
# (#7795): a non-owned name means a test drove product code with a shared
# path (e.g. `doctor --db docker://…/tortoise`).
#
# `team_`/`org_` are OWNED here because the JOURNAL is the ownership record
# for a product-side mint (`_journal_append_product` — the hosted org_create
# sites, #1686/#3543): a journaled product-namespace graph is demonstrably
# ours because every site journals only a graph that call itself MINTED —
# `register_user` mints a fresh `_short_id()`, `_eager_provision_org_graph`
# returns before journaling when a `TeamMeta` already exists, and
# `provision_tenant` existence-guards the append the same way (#7795 P2-3).
# `org_` is the CURRENT spelling (#3543 rename); `team_` is retained
# for graphs minted before it. Omitting `org_` is worse than a leak — the
# name takes the `preserved` branch, `failed` stays empty, so the journal is
# STILL removed below and the ownership record that could later reclaim it
# is destroyed (no sweep nor `wipe_server`'s filter can attribute it again).
#
# ⚠️ DIVERGENCE (#7795 review P2) — do NOT "dedupe" this set against the
# journal-BLIND copies: `_SERVER_WIPE_PREFIXES` below,
# `test_derived_names.test_from_uri_sites_resolve_test_prefixed`, and
# `test_pre_migration_safety._docker_projection_target`.
# CITE SYMBOLS — a line-number pointer re-stales on every rebase (#7795 P2-2).
# Those carry ONLY the `_SERVER_WIPE_PREFIXES` value BY DESIGN: their input is
# GRAPH.LIST (the whole server, no ownership attribution), and a shared/dev
# docker legitimately holds real tenant `team_*`/`org_*` graphs — adding a
# product prefix there would make the last-suite-standing global sweep wipe
# every tenant graph on the server. This set is safe ONLY because its input
# is the journal (an ownership record).
#
# ── Graph-name ownership vocabulary (#3634) ────────────────────────────────
# ONE declaration. Each set states its INPUT, because that is what makes it
# safe: a prefix is not ownership; a journal record is.
#   input: the JOURNAL (an ownership record). May include product families —
#   and the TENANT half of it is COMPOSED from the composer's own list rather
#   than restated, so this set cannot keep a spelling `_TENANT_GRAPH_PREFIXES`
#   has dropped (a leftover spelling here would let the journal pass authorise
#   a family the composer no longer mints).
_SWEEP_OWNED_PREFIXES = ("test_", "tortoise_test", *_TENANT_GRAPH_PREFIXES)
#   input: GRAPH.LIST (no attribution). Deliberately a SUBSET (#7795).
_SERVER_WIPE_PREFIXES = ("test_", "tortoise_test")
#   input: opt-in via `_sweep_team_strays`; these are REAL tenant graphs (the
#   product's own mint namespace — `org_` current since the #3543 rename,
#   `team_` retained for graphs minted before it).
#
# ⛔ ONE declaration, and it is NOT here (see the import above): the family is
# stated by the composer that strips it, `tortoise/sdk.py::bare_tenant_id`
# (#13205). This name is an ALIAS, kept because the sweep's own prose and its
# opt-in predicate read better as "the product's graphs" than as the composer's
# spelling list — and registered as such, so the drift guard still demands a
# reason for every member of the family.
#
# ⚠️ THE COUPLING RUNS IN THE EXPENSIVE DIRECTION, and it is stated here because
# it cannot be stated at the constant without shifting every pinned cite below
# it: `_TENANT_GRAPH_PREFIXES` was a STRIPPER's list ("never to mint a name",
# `sdk.py`), and it now also authorises an IRREVERSIBLE delete family — this
# set gates `_sweep_team_strays`, an opt-in `DETACH DELETE` + `GRAPH.DELETE`.
# So widening the composer's list does not merely strip one more prefix; it
# widens what a sweep is permitted to destroy. That is a deliberate acceptance
# (one declaration beats two that can drift), and it is recorded here rather
# than left to be discovered: an editor of `sdk.py::_TENANT_GRAPH_PREFIXES` is
# editing a delete gate too. ⚠️ Add a prefix only for a family the composer
# STRIPS — mint status is NOT the test for membership: `team_` is strip-only
# (`sdk.py` mints `org_` and only `org_`, post-#3543) and it must stay, because
# pre-#3543 graphs are still named that way and a sweep that dropped it could
# never reclaim them.
_PRODUCT_GRAPH_PREFIXES = _TENANT_GRAPH_PREFIXES
#   input: GRAPH.LIST, OPT-IN ONLY. THE #3634 CENSUS COHORT, as recorded on
#   issue #3634: each entry below is a name verified present in that census,
#   except `registry_test_` — the ONE deliberate stem (723 census names, so a
#   stem is required there — the epic CI-3 cohort). Reach is therefore bounded
#   to the cohort PLUS any future name that extends one of its prefixes
#   (`startswith`, so `v10fix_c1` also approves `v10fix_c10`), and several
#   entries are themselves prefixes of longer census names (`ttm_a1` of
#   `ttm_a1_fresh1/2`, `review_rw_probe` of `review_rw_probe2`). ADDING A STEM
#   HERE IS A SAFETY DECISION, not a convenience: every entry authorises an
#   irreversible DETACH DELETE + GRAPH.DELETE, so widen only with a census
#   name in hand.
_LEGACY_RESIDUE_PREFIXES = (
    "registry_test_",                # the epic CI-3 cohort — 723 census names
    "v10fix_c0", "v10fix_c1", "v10fix_c2", "v10fix_c3", "v10fix_c4",
    "v10fix_c5", "v10fix_c6", "v10fix_c7", "v10fix_c8", "v10fix_c9",
    "v10_smoke",
    "ttm_a1", "ttm_a1_fresh1", "ttm_a1_fresh2", "ttm_a3",
    "ttm_batch1", "ttm_batch2", "ttm_batch3", "ttm_batch4", "ttm_wave2",
    "review_rw_probe",               # covers review_rw_probe2 too
    "askshape_b6_live_1_33760_21",
    "legbudget_25979_txrx",
    "tt4524_probe",
    "probe_d10_doc_fts",
)
#
# `_DIVERGENCE_REGISTER` ties every NAMED prefix constant on the declared
# surface (`tests/_embedded.py`, `tortoise/sdk.py`,
# `tortoise/projection/__init__.py`, `tests/_live_utils.py`) to its rationale BY
# OBJECT IDENTITY — tests/test_graph_name_ownership.py asserts the ties and
# fails on an unregistered named constant. Anonymous prefix LITERALS are out of
# the scanner's scope; they are governed by the DIVERGENCE comment above.
# An OFF-SURFACE consumer of the vocabulary does neither: it IMPORTS
# `_SERVER_WIPE_PREFIXES` from here rather than restating it, so a narrowing of
# this set narrows every consumer with it (`tests/_live_utils.py::drop_test_graph`
# is the first, #8746 — its gate is an irreversible GRAPH.DELETE, not a sweep).
_DIVERGENCE_REGISTER = {
    "_SWEEP_OWNED_PREFIXES": {"set": _SWEEP_OWNED_PREFIXES,
                              "reason": "the canonical journal-ownership declaration (#7795)."},
    "_SERVER_WIPE_PREFIXES": {"set": _SERVER_WIPE_PREFIXES,
                              "reason": "#7795 fail-closed: GRAPH.LIST has no attribution."},
    "_PRODUCT_GRAPH_PREFIXES": {"set": _PRODUCT_GRAPH_PREFIXES,
                                "reason": "real tenant graphs; opt-in via _sweep_team_strays."},
    "_TENANT_GRAPH_PREFIXES": {"set": _TENANT_GRAPH_PREFIXES,
                               "reason": ("#13205: the composer's own list "
                                          "(`sdk.bare_tenant_id`) — the ONE "
                                          "declaration; `_PRODUCT_GRAPH_PREFIXES` "
                                          "is its alias, so the sweep and the "
                                          "composer cannot drift.")},
    "_LEGACY_RESIDUE_PREFIXES": {"set": _LEGACY_RESIDUE_PREFIXES,
                                 "reason": "#3634 journal-blind residue; opt-in only via _sweep_legacy_strays."},
}


def owns_by_ownership_record(name: object) -> bool:
    """The JOURNAL path's predicate — the only one that may authorise a delete
    from an ownership record (#7795). Mirrors the gate `_sweep_drop` applies:
    a non-``str`` name is never owned."""
    return isinstance(name, str) and name.startswith(_SWEEP_OWNED_PREFIXES)


def is_legacy_residue(name: object, *, default_graph: str | None) -> bool:
    """The GRAPH.LIST residue predicate (#3634). Opt-in only.

    Deny-safe: a non-``str``, the literal production graph name ``tortoise``,
    the URI default graph, anything the ownership record covers, and any
    ``tortoise_restored*`` snapshot are all refused.

    The ``tortoise`` and ``tortoise_restored*`` refusals mirror the production
    guard ``TortoiseSDK.test_guard`` (``tortoise/sdk.py``), which blocks
    destructive teardowns on BOTH spellings. This predicate must refuse at
    least that set: its caller performs an irreversible DETACH DELETE +
    GRAPH.DELETE on the names it approves. The ``name: object`` annotation is
    deliberate — ``isinstance(name, str)`` is part of the tested contract, so a
    non-``str`` is refused rather than coerced."""
    if not isinstance(name, str):
        return False
    if name == "tortoise":
        return False
    if name.startswith("tortoise_restored"):
        return False
    if default_graph is not None and name == default_graph:
        return False
    if owns_by_ownership_record(name):
        return False
    return name.startswith(_LEGACY_RESIDUE_PREFIXES)


def _uri_default_graph_name() -> str | None:
    """The URI-path default graph name, or None when no URI is set
    (cycle-6 P2-12). `from_uri(uri)` without an explicit graph_name resolves
    the URI path (`parsed.path.lstrip('/') or "tortoise"`) — a SHARED graph
    every session uses. Per-test scopes must NEVER include it (it is swept
    only at session-end by the last suite standing)."""
    uri = os.environ.get("TORTOISE_DB_URI")
    if not uri:
        return None
    from urllib.parse import urlparse
    return urlparse(uri).path.lstrip("/") or "tortoise"


#: Suffix of the sidecar that records WHICH INSTANCE a session journal's
#: graph names live on. Written once, next to the journal, by the code that
#: resolves the journal path (``tests/conftest.py``) — the only place that
#: knows the session's target at import time.
JOURNAL_INSTANCE_SUFFIX = ".instance"


def _uri_instance_key(uri: str | None) -> str | None:
    """``host:port`` for the instance *uri* targets, or None when it has none.

    The identity a journal is bound to. Port resolution mirrors
    ``FalkorProjection.from_uri`` (a portless loopback URI IS ``16379``), and
    ``localhost`` is folded onto ``127.0.0.1`` so the two spellings of the SAME
    instance cannot read as a mismatch (the fleet uses both: the docker lane's
    docs say ``localhost``, the canonical address is IPv4-pinned).

    Returning None (embedded/path/non-URI) is deliberate: such a session has no
    server instance, so it must not be bound to one.
    """
    if not uri:
        return None
    from urllib.parse import urlparse
    try:
        parsed = urlparse(uri)
        port = parsed.port
    except ValueError:
        return None          # malformed port — binds to nothing, never guesses
    if not parsed.scheme or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if host == "localhost":
        host = "127.0.0.1"
    # `host:port` alone does not identify a SERVER when a non-default daemon is
    # in play: `127.0.0.1:16390` exists on EVERY docker daemon, so a journal
    # minted against daemon A's lane container would read as a MATCH to daemon
    # B's — the wrong-instance consumption this key exists to prevent. The
    # variable is folded in raw (not resolved) because writer and reader both
    # come through here, so only a CHANGE of it matters, and a change is exactly
    # the case where matching would be wrong.
    daemon = _canonical_docker_host()
    return f"{host}:{port or 16379}" + (f"@{daemon}" if daemon else "")


#: Spellings of "the default daemon". Folding them to "" matters because the key
#: is written by one lane and read by another: a lane that exports the default
#: socket explicitly would otherwise write journals no peer could ever match,
#: stranding them forever (a journal has no age prune — see `_stale_sweep`).
_DEFAULT_DOCKER_HOSTS = frozenset({
    "", "unix:///var/run/docker.sock", "unix:///var/run/docker.sock/",
    "unix:/var/run/docker.sock", "npipe:////./pipe/docker_engine",
})


def _canonical_docker_host() -> str:
    """`DOCKER_HOST` foldable to "" when it names the DEFAULT daemon."""
    raw = os.environ.get("DOCKER_HOST", "").strip()
    return "" if raw in _DEFAULT_DOCKER_HOSTS else raw


def _journal_instance(journal_file: str) -> str | None:
    """The instance key recorded beside *journal_file*.

    THREE states, and they must not collapse into two, because the caller uses
    the answer to decide an IRREVERSIBLE action (consuming the only ownership
    record a set of graphs has):

    * ``None`` — no sidecar at all: the journal predates the binding. LEGACY,
      and swept the pre-fix way.
    * ``""`` — a sidecar exists but its content is unusable (empty/torn). We
      cannot say which instance these graphs are on, so this is a MISMATCH, and
      a mismatch SKIPS. Reading it as ``None`` (legacy) would consume the
      journal against whatever instance happens to be sweeping — which is
      exactly the pre-fix defect, re-entered through a torn write.
      Who produces one: a sidecar this process may not READ (see the OSError
      arm below), one written by an older build, or one a crash left behind.
      The current writer cannot: `_bind_journal_instance` writes
      ``<path>.tmp`` and ``os.replace``s it, so a partial write is never
      visible at the final path.
    * ``"host:port"`` — bound; compare it to the sweep's target.
    """
    path = journal_file + JOURNAL_INSTANCE_SUFFIX
    try:
        with open(path) as fh:
            key = fh.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        # Exists but cannot be read (EACCES, EISDIR, ...). "Cannot tell" is not
        # "legacy": nothing may be consumed on the strength of a failed read.
        return ""
    return key or ""


def _bind_journal_instance(journal_file: str, uri: str | None) -> bool:
    """Record WHICH instance *journal_file*'s graph names live on.

    Called by ``tests/conftest.py`` at import, where the session's target is
    known. Best-effort by design: an unwritable sidecar leaves the journal
    UNBOUND, which keeps the pre-fix sweep behaviour instead of refusing every
    sweep (hygiene never fails the suite). Returns True when a binding was
    written, so a caller (or a test) can tell "could not bind" from "bound".
    """
    key = _uri_instance_key(uri)
    if not key:
        return False
    path = journal_file + JOURNAL_INSTANCE_SUFFIX
    tmp = path + ".tmp"
    try:
        # The parent dir may not exist yet: this runs at conftest IMPORT, and on
        # a fresh host (a new TMPDIR, CI's per-job temp root, the #3752
        # redirect) NOTHING has created ACTIVE_SUITES_DIR — the journal itself
        # is created later, by `_journal_append`, which makes the dir for this
        # same reason (cycle-7 P1-1). Without this line the bind silently
        # fails on exactly the sessions whose journals most need a binding.
        os.makedirs(os.path.dirname(journal_file) or ".", exist_ok=True)
        # Write-then-rename: a partially written sidecar must never be visible
        # (see `_journal_instance` — a torn one reads as "unusable", and an
        # unusable binding skips a journal for the rest of its life).
        with open(tmp, "w") as fh:
            fh.write(key + "\n")
        os.replace(tmp, path)
    except OSError:
        try:  # noqa: SIM105
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _projection_host(proj) -> str | None:
    """Resolve the projection's server host (cycle-3 P0-1).

    Reads the host recorded on the projection by Task 1 (`proj._host`); the
    connection_pool fallback covers pre-seam constructions (redis-py 8.1.0
    keeps host in `connection_pool.connection_kwargs['host']` — the raw
    client has no `.host`)."""
    host = getattr(proj, "_host", None)
    if host is None:
        _conn = getattr(proj.db, "connection", None)
        _pool = getattr(_conn, "connection_pool", None) if _conn else None
        host = (_pool.connection_kwargs.get("host") if _pool else None) \
            or getattr(_conn, "_host", None)
    return host


def _live_peer_session_graphs() -> set[str]:
    """Graph names journaled by a LIVE session OTHER than this process.

    #3074: test graphs are server-GLOBAL names (the redirect derives
    ``test_<stem>_<hash>`` on one shared Docker FalkorDB), and every
    migrated test graph is ``test_``-prefixed — so a prefix-wide sweep is
    indistinguishable from a cross-session wipe. A ``scope=None``
    (server-global) sweep used to DETACH-DELETE every live peer's graphs,
    which surfaces as a random test losing the nodes it wrote moments
    earlier (``test_falkor_apply_points_merged``: ``count(a)==0``).
    ``tests/test_wipe_server.py`` calls ``wipe_server(proj)`` (scope=None)
    directly, so any concurrently running session's graphs were fair game.

    Ownership is the session journal (the single source of truth for
    graphs a session minted, cycle-8 P1-2) keyed by the LIVE session
    nonces from ``active_suite_markers()``. THIS process's own nonce is
    skipped: a session may always sweep its own graphs. Embedded
    (redislite) markers carry a random uuid nonce with no journal — they
    contribute nothing, which is correct (an embedded DB is not on the
    server).
    """
    # #3214: the one-shot form of the ownership primitive. ``wipe_server``
    # uses the two halves directly — the marker scan ONCE, then the journal
    # reads per graph — because the journal CONTENTS are the only part of
    # ownership a peer can change inside its deletion loop.
    return _peer_journaled_graphs(_live_peer_journal_files())


def _live_peer_journal_files() -> list[str]:
    """Journal file paths of the LIVE peer sessions (the EXPENSIVE half).

    #3214: split out of ``_live_peer_session_graphs`` so ``wipe_server`` can
    pay the marker scan ONCE and then re-read only the cheap journal FILES
    immediately before each delete. ``active_suite_markers`` is the costly
    part — a directory scan plus a per-marker pid/start-time liveness probe
    (which shells out), so calling the composition per graph is not an
    option. The live-session SET is also stable across a deletion loop, and a
    peer that starts DURING enumeration is still picked up because
    ``wipe_server`` resolves this AFTER ``list_graphs()``.
    """
    from tortoise.embedded_reaper import ACTIVE_SUITES_DIR, active_suite_markers
    ours = os.environ.get("TORTOISE_TEST_SESSION", "")
    paths: list[str] = []
    for marker in active_suite_markers():
        token = marker.get("token") or ""
        if "-" not in token:
            continue
        nonce = token.split("-", 1)[1]
        if not nonce or nonce == ours:
            continue  # our own session — its graphs are ours to sweep
        paths.append(os.path.join(ACTIVE_SUITES_DIR,
                                  f"{nonce}.graphs.jsonl"))
    return paths


def _peer_journaled_graphs(paths: list[str]) -> set[str]:
    """The union of the given (live-peer) journal files' graph names.

    The CHEAP half: re-run per graph inside the deletion loop, so the
    protection cannot be stale by the length of the loop (#3214).
    """
    owned: set[str] = set()
    for path in paths:
        owned.update(_read_journal_file(path))
    return owned


def wipe_server(proj, scope: set[str] | None = None, drop: bool = False) -> None:
    """Server-mode hermeticity wipe (epic #1647, D-4).

    Enumerates list_graphs() and DETACH-DELETEs ONLY graphs named
    test_/tortoise_test_* — the guard-passing test-graph family. Every other
    graph is skipped, never wiped (fail-closed). Refuses non-loopback hosts
    (D-4): a test suite must never wipe a remote dev/shared server.

    scope (the session's created set, cycle-3 P1-7): when given, ONLY names
    in the scope are considered — a per-test wipe never blind-wipes another
    concurrent session's live graphs. scope=None is the server-global sweep,
    reserved for the session-end/last-suite-standing sweep ONLY — and since
    #3074 it also SPARES every graph journaled by a LIVE PEER session
    (``_live_peer_journal_files`` + ``_peer_journaled_graphs``), so no caller
    can destroy a concurrently running session's graphs by accident. #3214:
    the peer journals are re-read immediately before EACH graph's DETACH
    (not snapshotted once up front), because the journal is a file another
    process appends to — see the note at the loop.

    drop=True (cycle-4 P1-9): after DETACH, GRAPH.DELETE the wiped names via
    graph.delete() so server GRAPH.LIST stays bounded (E2E-7). Per-test
    wipes keep drop=False — graphs are reused across tests in a session.

    Per-graph failures are collected and re-raised (cycle-2 P2-7) — explicit
    wipes fail loud.
    """
    from tortoise.projection import _is_loopback_host  # shared predicate (P0-2)
    host = _projection_host(proj)
    if not _is_loopback_host(host):
        raise RuntimeError(
            f"wipe_server() refuses non-loopback host {host!r} — test wipes "
            f"are local-only (decision D-4)")
    # #3074: the scope=None sweep is the ONLY path that names no graphs up
    # front, so it is the ONLY one that can land on a live peer's graph.
    # An explicit scope is journal-derived (the caller's own session).
    is_global = scope is None
    failures: list[tuple[str, Exception]] = []
    dropped: list[str] = []
    default_graph = _uri_default_graph_name()
    # #3214: enumerate FIRST, then resolve the live peers' journals. The old
    # order snapshotted the protected set BEFORE enumerating, so a peer graph
    # minted in that gap was visible to the loop yet already outside the
    # snapshot — and swept. Resolving after enumeration also picks up a peer
    # session that started while we were listing.
    graphs = list(proj.db.list_graphs() or [])
    peer_journals = _live_peer_journal_files() if is_global else []
    for g in graphs:
        if scope is not None and g not in scope:
            continue  # cycle-3 P1-7: per-test wipes touch only the session's set
        # Cycle-8 P1-1: per-test scopes NEVER DETACH the shared URI-default
        # graph (the job-URI path, e.g. tortoise_test_matrix) — a frame-gated
        # from_uri append may journal it, and a per-session DETACH races
        # concurrent sessions' live writes. The session-end/last-suite-standing
        # sweep (scope=None → global) still owns it.
        if scope is not None and g == default_graph:
            continue
        # ⚠️ DIVERGENCE (#7795 review P2): `_SERVER_WIPE_PREFIXES` is
        # deliberately NARROWER than `_SWEEP_OWNED_PREFIXES` — it omits the
        # product namespaces. This loop's input is GRAPH.LIST (the whole
        # server, no ownership attribution), so on a shared/dev docker
        # `team_*`/`org_*` may be a real tenant's (or a live peer's) graph;
        # the journal-based `_sweep_drop` may include them because there the
        # journal IS the ownership record. Do NOT dedupe the two sets
        # (#7795 review P2). NAMING the symbol (rather than re-inlining the
        # tuple) is load-bearing: the register tie cannot detect a literal.
        if not g.startswith(_SERVER_WIPE_PREFIXES):
            continue  # fail-closed: never wipe a non-test graph
        # #3074/#3214: re-read the live peers' journals IMMEDIATELY before
        # this graph's DETACH. The up-front snapshot's window was
        # enumerate→delete for EVERY graph; re-reading per graph narrows it to
        # re-read→delete for ONE. (The marker scan itself runs once above —
        # the journal CONTENTS are the only part of ownership a peer can
        # change inside the loop.) Still NOT atomic — see #3214 for the
        # residual: ownership lives in a local file written by another
        # process, and the delete is a server command on a different channel,
        # with no conditional/transactional delete spanning the two.
        if peer_journals and g in _peer_journaled_graphs(peer_journals):
            continue  # a live PEER session owns this graph
        # #2961: presence-gated (detach-only at this phase). A blind
        # `MATCH (n) DETACH DELETE n` against a name a concurrent session
        # just dropped RE-CREATES it as an AOF-invisible phantom, and the
        # GRAPH.DELETE below then poisons the shared append-only file.
        try:
            if safe_graph_delete(proj.db, g, detach=True, drop=False):
                if drop:
                    dropped.append(g)
            elif graph_exists(proj.db, g):
                # #2961 review P2: False is "already absent" (fine — nothing
                # to detach) OR "the guard refused". A silent no-op here loses
                # this test's isolation, and _wipe_or() would still advance
                # the wiped cursor as if the wipe had happened. Collect it.
                failures.append((g, RuntimeError(
                    "graph-delete guard REFUSED to detach: the cross-process "
                    "lock is unavailable")))
            elif drop:
                dropped.append(g)
        except Exception as e:  # P2-7: collect + re-raise, never pass silently
            failures.append((g, e))
    if failures:
        raise RuntimeError(
            "wipe_server() failed on graph(s): " +
            "; ".join(f"{g}: {e!r}" for g, e in failures))
    for g in dropped:  # cycle-4 P1-9: DETACH-then-DELETE keeps GRAPH.LIST bounded
        try:
            # Cycle-6 P1-0 (FM-2): graph.delete() rides execute_command —
            # NEVER query("GRAPH.DELETE") (that transmits GRAPH.QUERY <g>
            # "GRAPH.DELETE" --compact, a Cypher parse error).
            # Cycle-5 P2-3 + #2961: safe_graph_delete re-checks presence
            # under the cross-process lock, so a graph already dropped by a
            # concurrent suite (last-suite-standing) or an earlier stale
            # sweep is a SUCCESS that transmits NO command — the poisoning
            # GRAPH.DELETE is never sent.
            if not safe_graph_delete(proj.db, g, detach=False, drop=True) \
                    and graph_exists(proj.db, g):
                # #2961 review P2: the delete did not happen and the graph is
                # still there — a refusal, not an idempotent no-op.
                failures.append((g, RuntimeError(
                    "graph-delete guard REFUSED GRAPH.DELETE: the "
                    "cross-process lock is unavailable")))
        except Exception as e:
            # Cycle-5 P2-3: a graph already dropped by a concurrent suite
            # (last-suite-standing) or an earlier stale sweep is SUCCESS; only
            # genuine command errors collect. #2961 review P2: this tolerance
            # is still REQUIRED even though the call above is now guarded —
            # the guard closes the window only against GUARDED peers, and an
            # unguarded peer issuing GRAPH.DELETE directly can still win the
            # race between our presence read and our delete (see the guard
            # module's own "An UNGUARDED peer ... can still interleave" note).
            # Dropping it made a benign concurrent delete red the sweep.
            if _is_missing_graph_error(e):
                continue
            failures.append((g, e))
    if failures:
        raise RuntimeError(
            "wipe_server() GRAPH.DELETE failed on graph(s): " +
            "; ".join(f"{g}: {e!r}" for g, e in failures))


def _is_missing_graph_error(e: Exception) -> bool:
    """True when the error means the graph no longer exists (idempotent).

    Real server text (v4.16.7, empirically verified): GRAPH.DELETE on a
    missing graph raises "Invalid graph operation on empty key" — the
    patterns below cover it and the family of client-side variants."""
    s = str(e).lower()
    return any(k in s for k in ("graph not found", "no such graph",
                                "does not exist", "unknown graph",
                                "invalid graph operation", "empty key"))


def _wipe_or(proj, scope: set[str] | None = None) -> None:
    """Mode-dispatching hermeticity wipe (plan-review P0-2).

    Embedded projection → wipe(proj) (all-graphs, today's semantics). Server
    projection → wipe_server(proj, scope=scope) (test-prefix-filtered,
    loopback-only). Every migrated per-test wipe converts to this so the
    server-mode refusal never raises on the docker lane.

    Cycle-4 P0-1 (WIRING): when the caller passes NO scope (every converted
    call site), the scope DEFAULTS to `_created_since_last_wipe()` — the
    session's created-since-last-wipe delta — NEVER None (scope=None, true
    server-global, is reachable only by calling wipe_server directly — the
    session-end/last-suite-standing sweep path; cycle-8 P2-8). Cycle-5 P1-2:
    the default additionally unions {proj.graph_name} — a session-cached
    shared projection (journaled once) would otherwise drop out of the delta
    slice after the first wipe and never be re-wiped. Cycle-6 P2-12: the
    union EXCLUDES the URI-path default graph name.

    Cycle-4 P2-10: after a successful wipe the persisted cursor advances to
    the FILE journal's length, so the next per-test wipe is O(delta), not
    O(session) (cycle-7 P1-4: the FILE length, NOT len(_JOURNAL) — product
    mints are file-only).
    """
    if getattr(proj, "_is_embedded", False):
        wipe(proj)
        return
    if scope is None:
        scope = _created_since_last_wipe()  # cycle-4 P0-1: never None by default
        _gn = getattr(proj, "graph_name", None)
        if _gn:
            scope.add(_gn)  # cycle-5 P1-2: the caller means THIS projection's graph
        _uri_default = _uri_default_graph_name()
        if _gn == _uri_default:
            scope.discard(_gn)  # cycle-6 P2-12: never per-test DETACH the default
    wipe_server(proj, scope=scope)
    _write_wiped_cursor(len(_read_journal()))


# ── Epic #1647 Task 2 Step 7: session-end / stale / atexit sweeps ──────────
# Shared by the conftest session fixture (URI lane). Sweep helpers take
# skip_on_non_loopback=True (cycle-4 P1-8): ALLOW_REMOTE sessions log-and-
# skip instead of raising — D-4's RuntimeError refusal is for EXPLICIT
# wipe_server()/wipe_or calls only. Failure policy (cycle-8 P2-3/P2-4):
# log-and-continue per graph; the journal file is removed ONLY when every
# journaled graph was dropped (keep-on-partial — the next session's stale
# sweep retries the remainder).


def _proj_for_uri(uri: str):
    """A host-mode projection for a URI, constructed WITHOUT from_uri so the
    frame-gated journal append never fires from sweep code."""
    from urllib.parse import urlparse

    from tortoise.config import parse_uri_userinfo
    parsed = urlparse(uri)
    # #3039: decode userinfo through the single shared rule (urlparse does
    # NOT percent-decode; the client constructor does not either).
    username, password = parse_uri_userinfo(uri)
    return FalkorProjection(
        host=parsed.hostname or "localhost",
        port=parsed.port or 16379,
        username=username,
        password=password,
        graph_name=f"test_sweep_{os.urandom(4).hex()}",
        ssl=(parsed.scheme == "rediss"),
        skip_health_check=True,
    )


def _sweep_proj(uri: str):
    """Context manager yielding a host-mode projection for sweep operations;
    best-effort cleanup deletes the probe graph so a sweep never leaves a
    mint behind (the projection's _ensure_indexes creates it). #2961: the
    cleanup is presence-gated — the probe graph may never have been
    materialised, and a GRAPH.DELETE on the resulting phantom key poisons
    the shared AOF."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        proj = _proj_for_uri(uri)
        try:
            yield proj
        finally:
            try:
                # #2961: presence-gated — never GRAPH.DELETE an absent graph.
                # Review P3: best-effort, so a refusal must not raise — but it
                # must not be SILENT either. This probe graph is never
                # journaled, so no sweep retries it; only a later global wipe
                # reclaims it.
                if not safe_graph_delete(proj.db, proj.graph_name,
                                         detach=False, drop=True) \
                        and graph_exists(proj.db, proj.graph_name):
                    logging.getLogger(__name__).warning(
                        "sweep: the graph-delete guard REFUSED to drop the "
                        "probe graph %r — it is not journaled, so only a "
                        "global wipe will reclaim it", proj.graph_name)
            except Exception:
                pass
            try:  # noqa: SIM105
                proj.close()
            except Exception:
                pass

    return _ctx()


def _drop_one_graph(proj, g: str, *, drop: bool) -> bool:
    """DETACH-then-DELETE one graph (cycle-4 P1-9 + cycle-6 P1-0:
    graph.delete() rides execute_command, never query("GRAPH.DELETE")).

    #2961: both commands are SKIPPED entirely when the graph is not
    currently present. A blind DETACH against a name a concurrent sweep
    just dropped re-creates it as an AOF-invisible phantom (FalkorDB
    persists effects, and an empty graph emits none) whose later
    GRAPH.DELETE poisons the append-only file and crash-loops the shared
    container. ``safe_graph_delete`` presence-gates inside a cross-process
    lock, so the race cannot reproduce the phantom.

    Log-and-continue on error (cycle-8 P2-3 — hygiene never fails the suite).
    An already-absent graph still returns True: the journal entry is
    satisfied and must not be retried forever (keep-on-partial)."""
    try:
        if safe_graph_delete(proj.db, g, detach=True, drop=drop):
            return True
        # False is ambiguous (#2961 review): "already absent" (the journal
        # entry is satisfied and must not be retried forever — keep-on-partial)
        # vs "the guard refused because it could not take the lock" (the graph
        # is STILL THERE — recording a drop would leak it and drop the
        # journal). Re-check presence to tell them apart.
        if graph_exists(proj.db, g):
            logging.getLogger(__name__).warning(
                "session sweep: %r was NOT dropped (guard refused); "
                "keeping the journal entry", g)
            return False
        return True
    except Exception as e:
        logging.getLogger(__name__).warning(
            "session sweep: drop of %r failed: %r", g, e)
        return False


def _remove_journal_file(journal_file: str) -> None:
    """Remove the journal AND its sidecars (both are per-session
    bookkeeping — a removed journal without its sidecar leaves a stray
    .cursor / .instance file in ACTIVE_SUITES_DIR every docker session).

    An EMPTY path removes nothing: the callers read the path from an env var,
    and `"" + ".instance"` would be a RELATIVE `.instance` unlinked from the
    process CWD — a file that is not this journal's. `_read_wiped_cursor`
    already guards its own `"" + ".cursor"` for the same reason."""
    if not journal_file:
        return
    for p in (journal_file, journal_file + ".cursor",
              journal_file + JOURNAL_INSTANCE_SUFFIX):
        try:  # noqa: SIM105
            os.remove(p)
        except OSError:
            pass


def _owned_names(names, default_graph) -> set[str]:
    """The shared ownership filter: owned ∧ journalled ∧ ¬default.

    This is exactly the set `_sweep_drop` may DETACH+DELETE, and the only set
    `_owned_survivors` may count as an E2E-7 leak (#3634 Task 5 review P2).
    Factored so the delete path and the leak predicate cannot drift apart: a
    name the sweep refuses to own must never be reported as a leak the sweep
    failed to drop, and a name the sweep owns must never be silently exempt.

    The URI-path default graph is excluded here because a per-session sweep
    must not race other concurrent sessions' writes on the shared default
    (cycle-4 P2-2 / cycle-8 P1-1); the last-suite-standing full sweep owns it.
    """
    return {n for n in names
            if owns_by_ownership_record(n) and n != default_graph}


def _sweep_drop(proj, journal_file: str, *, drop: bool = True,
                skip_on_non_loopback: bool = True) -> dict:
    """Drop the FILE journal's graph set on proj's server (cycle-8 P1-2:
    the drop set is the FILE journal — never the in-memory list).

    Per-graph DETACH + (drop=True) GRAPH.DELETE; failures log-and-continue;
    the journal file is removed ONLY when every graph dropped (cycle-8 P2-4
    keep-on-partial — a crashed/partial sweep cannot lose its own drop-set
    bookkeeping; the next session's stale sweep retries). Returns a summary
    dict {"dropped", "failed", "preserved", "journal_removed"} or
    {"skipped": ...}.

    RESIDUAL, stated because it is the same defect one level down: the
    INSTANCE binding is recorded PER JOURNAL (``_journal_instance``), while a
    journal's ENTRIES are not stamped with the instance they were minted on
    (``_journal_append_product`` takes only a name). A session that mints on
    two instances — realistic: a test that points ``TORTOISE_DB_URI``/its own
    projection at the shared lane mid-run — can therefore still satisfy one
    instance's entry by absence while sweeping the other. Closing that needs a
    per-entry instance stamp at the append seam, which is a journal-FORMAT
    change: filed as #9355 (this comment claimed "is filed" for two revisions
    before anyone checked the tracker, and it was not — the number is here so the
    next reader can verify it instead of trusting the sentence). The
    ``_stale_sweep`` gate is what this module can enforce today.

    FAIL-CLOSED name gate (#7795): only the families in
    ``_SWEEP_OWNED_PREFIXES`` are ever DETACH+DELETEd. A name outside them
    reached the journal because a test drove PRODUCT code with a shared path
    (e.g. ``doctor --db docker://…/tortoise`` — the doctor CLI runs
    in-process, so its ``from_uri`` journals from the test frame). Those are
    PRESERVED and reported in ``preserved``: a test run must never wipe the
    dev/compose/Cloud graph, and retrying would not make the name ours, so
    the journal is still removed.

    #1686: team_* graphs reach the drop set ONLY via the journal — they are
    never test-prefixed (hosted parity: team_create + the hosted mint sites
    append them via _journal_append_product). Raw select_graph team_* mints
    in test code are journal-blind and are closed by _leftover_sweep's
    team_* pass instead.
    """
    from tortoise.projection import _is_loopback_host
    host = _projection_host(proj)
    if skip_on_non_loopback and not _is_loopback_host(host):
        logging.getLogger(__name__).info(
            "session sweep SKIPS non-loopback host %r — graphs preserved for "
            "the next session (ALLOW_REMOTE write-only escape, D-4)", host)
        return {"skipped": f"non-loopback {host!r}", "journal_removed": False}
    names = _read_journal_file(journal_file)
    default_graph = _uri_default_graph_name()
    # Duplicate entries (per-test seam re-appends) are idempotent — dedupe once,
    # preserving order, so `preserved` reports each name exactly once.
    unique = list(dict.fromkeys(names))
    # The SAME ownership filter `_owned_survivors` (the E2E-7 gate) counts on —
    # the delete set and the leak predicate are one predicate by construction.
    owned = _owned_names(unique, default_graph)
    # #7795 fail-closed: a name the sweep does not own is PRESERVED — never
    # DETACH+DELETE a dev/compose/Cloud graph. See the docstring. `unique`
    # minus `owned` minus the default is exactly that preserved set.
    preserved = [g for g in unique if g != default_graph and g not in owned]
    dropped: list[str] = []
    failed: list[str] = []
    for g in unique:
        if g not in owned:
            continue
        if _drop_one_graph(proj, g, drop=drop):
            dropped.append(g)
        else:
            failed.append(g)
    if preserved:
        # #7795 review P2: `preserved` is the gate's ONE product, and no
        # caller reads it (conftest discards the return dict; `_stale_sweep`
        # only counts journals). Surface it through the logging channel every
        # caller already honours — a preserved name means a test drove
        # PRODUCT code onto a shared path. What happens to the journal is
        # decided by the `failed` gate just below, so the message must state
        # the branch THIS run took: with no owned failure the file IS removed
        # (this warning is then the only record), but an owned failure KEEPS
        # it — and claiming otherwise sends the operator away from the file
        # that still holds the drop-set bookkeeping (P2-1).
        journal_clause = (
            "still consumed below, so retrying cannot reclaim them"
            if not failed else
            "KEPT (an owned drop failed) — a retry will re-preserve them")
        logging.getLogger(__name__).warning(
            "session sweep PRESERVED %d non-owned journaled graph(s): %s — "
            "NOT dropped (#7795 fail-closed); the journal is %s",
            len(preserved), ", ".join(sorted(preserved)), journal_clause)
    removed = False
    if not failed:
        _remove_journal_file(journal_file)
        removed = True
    return {"dropped": dropped, "failed": failed, "preserved": preserved,
            "journal_removed": removed}


def _session_end_own_sweep(uri: str, journal_file: str, *,
                           skip_on_non_loopback: bool = True) -> dict:
    """Session-end sweep of THIS session's journaled graphs (Step 7 item 3).

    Gated on the journal's recorded instance exactly like `_stale_sweep`, and
    for the same reason: this path ends by REMOVING the journal (the only
    ownership record its graphs have) once every entry is accounted for, and
    `_sweep_drop` counts an ABSENT graph as satisfied. The two can disagree
    about the instance — the binding is written at conftest IMPORT while `uri`
    is read at fixture SETUP — so without this check a journal bound elsewhere
    is consumed here and its graphs become unattributable, which is the defect
    this PR removes. Setup-time agreement is the normal case, so this skips
    nothing in practice; it withholds the irreversible step when it does not.

    The skip is reported under BOTH ``skipped_instance`` (the reason, for the
    census) and ``skipped`` — the key `tests/conftest.py`'s teardown gate
    short-circuits on to mean "this sweep did not run". They are not
    interchangeable: ``skipped_instance`` says WHY, ``skipped`` says the sweep
    withheld all action, and the E2E-7 survivor gate scores a sweep that did
    not run as a leak unless the latter is set. Withholding the sweep and then
    probing the journal's names anyway would raise on state this function
    deliberately left alone — a false red, not a leak.
    """
    bound = _journal_instance(journal_file)
    target = _uri_instance_key(uri)
    if bound is not None and bound != target:
        why = ("its recorded instance binding is UNREADABLE, so which server "
               "these graphs are on cannot be established"
               if not bound else f"bound to {bound}")
        reason = f"{why}, this sweep targets {target}"
        return {"dropped": [], "failed": [], "preserved": [],
                "journal_removed": False, "skipped": reason,
                "skipped_instance": reason}
    with _sweep_proj(uri) as proj:
        return _sweep_drop(proj, journal_file, drop=True,
                           skip_on_non_loopback=skip_on_non_loopback)


def _live_graph_names(uri: str) -> set[str]:
    """The live server's graph names. Mirrors the existing probe idiom
    (conftest.py's `with _sweep_proj(uri) as probe: probe.db.list_graphs()`)."""
    with _sweep_proj(uri) as probe:
        return set(probe.db.list_graphs() or [])


def _owned_survivors(journal_names, live_names, default_graph) -> set[str]:
    """Owned ∧ journalled ∧ ¬default ∧ still live.

    Uses the SAME ownership filter `_sweep_drop` drops on (`_owned_names`) —
    only a name the OWNERSHIP RECORD (the journal) authorises is ever a leak."""
    return _owned_names(journal_names, default_graph) & set(live_names)


def _team_sweep_allowed() -> bool:
    """#1686 (review P1-1): may the product-namespace stray pass run?

    The product's own mint namespace (hosted parity: real tenant graphs) is
    the _PRODUCT_GRAPH_PREFIXES family — `org_` since the tenancy rename
    (#3543), `team_` for graphs minted before it. A blanket delete there on
    a shared or dev docker would destroy legitimate product data — the
    pre-#1686 design deliberately kept wipes fail-closed to
    test_/tortoise_test_ prefixes. Allowed ONLY via an explicit operator
    opt-in (TORTOISE_TEST_SWEEP_TEAM_STRAYS=1). Journaled product-namespace
    graphs — `org_*` (current) and `team_*` (pre-rename) — ARE dropped by
    `_sweep_drop` (both spellings are in `_SWEEP_OWNED_PREFIXES`; the journal
    IS the ownership record), with two exceptions, NEITHER ownership-based: a
    non-loopback host skips the whole sweep (`skip_on_non_loopback`), and the
    URI-path DEFAULT graph takes the `default_graph` `continue` (a
    per-session sweep must not race the shared default; the
    last-suite-standing full sweep owns it). This gate protects only the
    journal-blind residual pass.

    #1884: the URI-path inference ("test" substring in the graph name) is
    RETRACTED. The longmem_eval re-validation runs against the SAME
    test-named URI path (.../tortoise_test_matrix) on the SHARED dev
    container that concurrent docker-lane pytest sessions use; a session
    ending last-suite-standing inferred "dedicated test DB" from the path
    and the journal-blind pass DETACH-DELETEd + GRAPH.DELETEd the eval's
    LIVE per-question graphs (then minted team_default__default__{qid}) mid-ingest —
    silent write loss (writes succeed client-side, the post-ingest census
    reads an empty namespace, gate red). A test-named path on a shared
    server is NOT an ownership record; the explicit opt-in is (CI's
    dedicated docker containers are fresh per job, so nothing accumulates
    there without the pass).

    #4128: it takes NO uri (the parameter was dead — the #1884 retraction left
    the env var as the SOLE gate, and a signature still holding a `uri` invites
    a reader to believe URI containment compensates). Callers that log the
    target hold the uri themselves; see `_sweep_team_strays`."""
    # OVERRIDES (#4128): the truthy-set parsing declared in #4097. This gate requires
    # the exact value "1": it is the SOLE authorization for an irreversible
    # journal-blind DETACH DELETE + GRAPH.DELETE of the real-tenant org_*/team_*
    # namespace (the #1884 URI inference was retracted and the `uri` parameter is gone,
    # so no containment check compensates), and widening a destructive opt-in surface is
    # not a vocabulary-coherence win. The refusal is logged with the exact required
    # spelling, so the narrowing is discoverable. Pinned by
    # tests/test_env_truthy.py::test_team_sweep_gate_is_narrow_by_design.
    return os.environ.get("TORTOISE_TEST_SWEEP_TEAM_STRAYS") == "1"


def _sweep_team_strays(proj, uri: str) -> list[str]:
    """Drop journal-blind stray product-namespace graphs (#1686 closure).

    Matches _PRODUCT_GRAPH_PREFIXES. Guarded by _team_sweep_allowed() —
    never on a shared/dev docker (explicit opt-in only since #1884; the
    URI-path "test" inference retracted — see _team_sweep_allowed).
    DETACH+DELETE per graph, log-and-continue; returns the dropped names.
    Runs AFTER wipe_server in _leftover_sweep (journaled product-namespace
    names were already dropped by _sweep_drop; this closes the
    raw-select_graph class).

    `uri` is kept HERE (not in the gate) only for the refusal log, so an
    operator can see which target was skipped."""
    if not _team_sweep_allowed():
        logging.getLogger(__name__).info(
            "leftover %s pass SKIPPED — %r (set "
            "TORTOISE_TEST_SWEEP_TEAM_STRAYS=1 to opt in)",
            "/".join(_PRODUCT_GRAPH_PREFIXES), uri)
        return []
    dropped: list[str] = []
    for g in proj.db.list_graphs() or []:
        if not g.startswith(_PRODUCT_GRAPH_PREFIXES):
            continue
        try:
            # #2961: presence-gated + serialized — an already-absent graph
            # transmits NO command instead of the poisoning GRAPH.DELETE.
            # Only a real drop is recorded: a lock refusal must not append a
            # name whose graph still exists.
            if safe_graph_delete(proj.db, g, detach=True, drop=True):
                dropped.append(g)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "leftover product-namespace drop failed for %r: %r", g, e)
    return dropped


def _legacy_sweep_allowed() -> bool:
    """#3634: may the journal-blind LEGACY RESIDUE pass run?

    The residue cohort (``_LEGACY_RESIDUE_PREFIXES``) is names whose journals
    are GONE, so neither the journal sweep (``_sweep_drop``) nor
    ``wipe_server``'s test-prefix filter can attribute them — the only handle
    left is the name SHAPE. That makes this pass journal-blind, and it
    authorises an irreversible DETACH DELETE + GRAPH.DELETE on shape alone,
    so it is fail-closed: allowed ONLY via an explicit operator opt-in
    (``TORTOISE_TEST_SWEEP_LEGACY=1``). The residue set is disjoint from every
    owned family by construction
    (``tests/test_graph_name_ownership.py::test_residue_is_disjoint_from_every_owned_family``),
    so this pass can never become a third copy of ``wipe_server``. The
    refusal is logged by ``_sweep_legacy_strays``, so the narrowing is
    discoverable."""
    # OVERRIDES (#4097): env-truthiness truthy-set parsing ("1"/"true"/"yes"/"on").
    # This gate requires the exact value "1": it is the SOLE authorization for an
    # irreversible journal-blind DETACH DELETE + GRAPH.DELETE of the residue
    # cohort, and widening a destructive opt-in surface is not a
    # vocabulary-coherence win. Pinned by
    # tests/test_wipe_server.py::test_legacy_sweep_gate_is_narrow_by_design, and
    # its deliberate `OVERRIDES` against the ledger's shrink-by-default rule is
    # recorded as a `_KNOWN_NARROW_READS` entry in tests/test_env_truthy.py and
    # an OVERRIDES comment on issue #3634.
    return os.environ.get("TORTOISE_TEST_SWEEP_LEGACY") == "1"


def _sweep_legacy_strays(proj, *, default_graph: str | None) -> list[str]:
    """Drop the journal-blind LEGACY RESIDUE cohort (#3634).

    ⛔ MUST NEVER BE CALLED FROM A DEFAULT TEARDOWN PATH. This pass is
    journal-blind: its input is ``GRAPH.LIST`` and its only authorization is
    the name shape plus the explicit ``TORTOISE_TEST_SWEEP_LEGACY=1`` opt-in.
    Wiring it into a session-end/atexit/stale path would turn a manual
    reclamation into an automatic delete of unowned names. The AST pin in
    ``tests/test_graph_name_ownership.py::test_legacy_sweep_has_no_default_call_site``
    fails if this symbol is called from any of the default-path files it
    scans.

    Predicate: ``is_legacy_residue(name, default_graph=default_graph)`` — the
    prefix list lives ONLY in ``_LEGACY_RESIDUE_PREFIXES`` (do not re-list it
    here). ``default_graph`` is the URI-path default (or None) so the shared
    default graph is refused exactly as in the journal path. LOOPBACK ONLY: a
    non-loopback host refuses before any DETACH/DELETE and returns ``[]`` (this
    pass has no caller to inherit the guard from, unlike ``_sweep_drop`` /
    ``_sweep_team_strays``). DETACH+DELETE per graph, log-and-continue; returns
    the dropped names.

    OPERATOR INVOCATION — the AST pin guarantees no default call site, so this
    is the only path; it is opt-in, loopback-only, and prints what it
    reclaimed (names the predicate refuses are skipped, not printed)::

        import os
        from tests._embedded import (
            _sweep_legacy_strays, _sweep_proj, _uri_default_graph_name,
        )

        os.environ["TORTOISE_TEST_SWEEP_LEGACY"] = "1"   # the explicit opt-in
        uri = os.environ["TORTOISE_DB_URI"]              # loopback only
        with _sweep_proj(uri) as proj:
            dropped = _sweep_legacy_strays(
                proj, default_graph=_uri_default_graph_name())
        print("reclaimed:", dropped)

    Pass ``default_graph=_uri_default_graph_name()`` (the URI-path default, or
    None when no URI is set) — any other value un-protects the shared default
    graph. On a loopback host the opt-in logger line names the required env
    var when it is unset."""
    from tortoise.projection import _is_loopback_host
    host = _projection_host(proj)
    if not _is_loopback_host(host):
        logging.getLogger(__name__).info(
            "legacy residue pass SKIPPED non-loopback host %r — refusing to "
            "delete on a remote server", host)
        return []
    if not _legacy_sweep_allowed():
        logging.getLogger(__name__).info(
            "legacy residue pass SKIPPED — set TORTOISE_TEST_SWEEP_LEGACY=1 "
            "to opt in (residue prefixes: %s)",
            "/".join(_LEGACY_RESIDUE_PREFIXES))
        return []
    dropped: list[str] = []
    for g in proj.db.list_graphs() or []:
        if not is_legacy_residue(g, default_graph=default_graph):
            continue
        try:
            # #2961: presence-gated + locked. A blind DETACH followed by a
            # GRAPH.DELETE is the phantom-creating sequence that poisons the
            # shared AOF; safe_graph_delete re-checks presence inside the
            # cross-process lock, and refuses when it cannot hold it.
            if safe_graph_delete(proj.db, g, detach=True, drop=True):
                dropped.append(g)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "legacy residue drop failed for %r: %r", g, e)
    return dropped


def _leftover_sweep(uri: str, *, skip_on_non_loopback: bool = True) -> dict:
    """LAST-suite-standing FULL sweep: every test-prefixed graph on the
    server (wipe_server scope=None → global, drop=True) PLUS, since #1686,
    journal-blind stray product-namespace graphs (org_*/team_*) — but ONLY
    when _team_sweep_allowed (an explicit
    TORTOISE_TEST_SWEEP_TEAM_STRAYS=1 opt-in; the URI-path inference is
    retracted since #1884): that family is the product's mint namespace and
    a blanket delete on a shared/dev docker would destroy real tenant data
    (review P1-1). Log-and-continue on errors — hygiene never fails the
    suite."""
    with _sweep_proj(uri) as proj:
        from tortoise.projection import _is_loopback_host
        host = _projection_host(proj)
        if skip_on_non_loopback and not _is_loopback_host(host):
            logging.getLogger(__name__).info(
                "leftover sweep SKIPS non-loopback host %r", host)
            return {"skipped": f"non-loopback {host!r}"}
        try:
            wipe_server(proj, scope=None, drop=True)
            dropped_teams = _sweep_team_strays(proj, uri)
            return {"full_sweep": True, "team_strays_dropped": dropped_teams}
        except Exception as e:
            logging.getLogger(__name__).warning(
                "leftover sweep failed: %r", e)
            return {"full_sweep": False, "error": str(e)}


def _sweep_census(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split `_stale_sweep`'s per-journal outcomes into DROPPED and DEFERRED.

    A census must count OUTCOMES, not list length. `_stale_sweep` puts a journal
    it deliberately SKIPPED into the same `stale` list as one it consumed (both
    belong to dead sessions), so `len(stale)` reports a journal nothing was
    dropped for as "dropped" — and the operator then reads "N dead session
    journal(s) dropped" on one line and "N dead journal(s) left for another
    instance" on the next, two adjacent lines contradicting each other.
    `journal_removed` is the only field that says a record was consumed.

    The DEFERRED half is keyed on `skipped_instance` specifically:
    `_sweep_drop` also returns a `skipped` reason for a NON-LOOPBACK target,
    which is a different fact ("this sweep did not run at all") and must not be
    reported as "this journal belongs to another instance".
    """
    return (
        [r for r in entries if r.get("journal_removed")],
        [r for r in entries if r.get("skipped_instance")],
    )


def _stale_sweep(uri: str, *, skip_on_non_loopback: bool = True) -> dict:
    """Session-start stale sweep (Step 7 item 1): drop DEAD sessions'
    journaled graphs.

    Liveness (cycle-8 P2-7): a journal is LIVE iff its matching
    {pid}-{nonce} marker parses through active_suite_markers() as a LIVE
    marker (pid+start verified against the live process's start time — the
    recycled-pid guard, #1642 FIX 5). Bare marker-file EXISTENCE is NOT the
    liveness rule. Dead (no matching live marker) → drop its journaled
    graphs + remove the journal (keep-on-partial defers the remainder).

    INSTANCE BINDING (measured defect, 2026-10-20). A journal names graphs but
    it did not name the SERVER they live on, and `_sweep_drop` treats an ABSENT
    graph as a satisfied entry — so a stale journal swept against the WRONG
    instance dropped nothing, called every entry satisfied, and DELETED THE
    JOURNAL. From that moment the graphs had no ownership record at all: no
    journal-driven sweep can see them, `wipe_server` is fail-closed to the
    region's prefixes and only acts on the instance it runs against, and the
    only journal-blind pass is an explicit operator opt-in. Measured state on
    the two host instances: **0 of 2,331 graphs** belonged to any surviving
    journal, while 24 dead-session markers sat in ACTIVE_SUITES_DIR whose
    journals were gone (this function removes the journal and, until now, left
    the marker as the only trace that a possession had been consumed).

    So a dead journal is consumed only against the instance it was WRITTEN
    against (`{journal}.instance`, written by the code that resolves the
    journal path). A mismatch SKIPS it — the journal survives, its graphs stay
    attributable, and the session that does run against that instance reaps
    them. An UNRECORDED journal (legacy, or a sidecar that could not be written)
    keeps the pre-fix behaviour: unknown is not a mismatch, and refusing here
    would strand every journal written before this binding existed.
    """
    from tortoise.embedded_reaper import ACTIVE_SUITES_DIR as _ASD
    from tortoise.embedded_reaper import active_suite_markers
    try:
        entries = os.listdir(_ASD)
    except OSError:
        return {"stale": []}
    live_nonces = {
        m["token"].split("-", 1)[1] for m in active_suite_markers()
        if m.get("token") and "-" in m["token"]
    }
    target = _uri_instance_key(uri)
    results: list[dict] = []
    consumed_markers: set[str] = set()
    for e in sorted(entries):
        if not e.endswith(".graphs.jsonl"):
            continue
        nonce = e[: -len(".graphs.jsonl")]
        if nonce in live_nonces:
            continue  # a live suite's journal — never touch
        jf = os.path.join(_ASD, e)
        bound = _journal_instance(jf)
        if bound is not None and bound != target:
            # NOT ours to judge: these graphs are on ANOTHER instance, so
            # "absent here" is not evidence that they are gone. Consuming the
            # journal would destroy the only ownership record they have. An
            # UNRESOLVABLE target (None) lands here too — unknown is not
            # "matches", and the cost of being wrong is an irreversible one.
            why = ("its recorded instance binding is UNREADABLE, so which "
                   "server these graphs are on cannot be established"
                   if not bound else f"bound to {bound}")
            results.append({"journal": e,
                            "skipped_instance": f"{why}, this sweep targets "
                                                f"{target}",
                            "journal_removed": False})
            continue
        with _sweep_proj(uri) as proj:
            res = _sweep_drop(proj, jf, drop=True,
                              skip_on_non_loopback=skip_on_non_loopback)
        results.append({"journal": e, **res})
        if res.get("journal_removed"):
            consumed_markers.add(nonce)
    # NO orphan-sidecar reap here, deliberately. `_bind_journal_instance`
    # writes `<nonce>.graphs.jsonl.instance` at conftest IMPORT, while a docker
    # session's MARKER (this loop's liveness record) is written later, in the
    # autouse session fixture — so during the whole COLLECTION phase a live
    # session has a sidecar, no marker and no journal (the journal appears on
    # the first append), which is textually identical to "stranded". A reap
    # keyed on marker absence therefore deletes a live peer's binding, and
    # without it that peer's journal reads as LEGACY: the instance gate switches
    # itself off and the next wrong-instance sweep consumes it — the defect this
    # PR removes, re-entered. Measured 2026-10-20 on `pytest tests/
    # --collect-only` for this tree: 2 m 34 s of collection, i.e. the overlap is
    # the normal case for two concurrent lanes. The residue this leaves is a
    # sidecar for a session that CRASHES after import and before its first
    # append (a few dozen bytes); `_remove_journal_file` still reaps the sidecar
    # of every journal a sweep consumes.
    # Housekeeping: a consumed journal's DEAD marker is now meaningless, and
    # leaving it is what made "a marker with no journal" the only surviving
    # trace of the consumption measured above. Only markers whose nonce we just
    # consumed are touched — a live marker is never removed (its nonce is in
    # `live_nonces`, so it cannot reach here).
    for e in sorted(entries):
        if e.endswith(".graphs.jsonl") or e.endswith(JOURNAL_INSTANCE_SUFFIX):
            continue
        if "-" not in e:
            continue
        if e.split("-", 1)[1] in consumed_markers:
            try:  # noqa: SIM105
                os.remove(os.path.join(_ASD, e))
            except OSError:
                pass
    return {"stale": results}


@pytest.fixture(scope="session")
def shared_proj():
    """One session-scoped embedded projection (#1012).

    Replaces per-test `FalkorProjection(fresh-tmp-path)` construction in
    converted files: ONE redislite server for the whole session instead of
    one per test. Yields None when embedded mode is unavailable so callers
    keep the historical skip semantics (`if shared_proj is None: return`).

    Epic #1647 (D-1=A): URI-aware seam — when a supported TORTOISE_DB_URI is
    set, construct server-mode via from_uri with a guard-passing shared-tier
    graph name (test_suite_<uuid>) instead; the URI branch runs BEFORE
    has_falkor() (P2-16: the probe would redirect and mint a server graph).
    Unset → today's embedded construction unchanged (P1 zero-change).
    """
    if _uri_set_supported():
        proj = FalkorProjection.from_uri(
            os.environ["TORTOISE_DB_URI"],
            graph_name=f"test_suite_{os.urandom(4).hex()}")
        yield proj
        proj.close()
        return
    if not has_falkor():
        yield None
        return
    tmpdir = tempfile.mkdtemp(prefix="tortoise_shared_embedded_")
    register_session_tmpdir(tmpdir)
    db_path = os.path.join(tmpdir, "shared.db")
    proj = FalkorProjection(db_path, graph_name="test")
    yield proj
    proj.close()


@contextlib.contextmanager
def fresh_embedded_proj(db_dir, *, graph_name: str | None = None, **kwargs):
    """Function-scoped sanctioned embedded construction (#3769).

    The per-test counterpart to ``shared_proj``. ``shared_proj`` is
    ``scope="session"``, so its single server is built **once** and anything
    read at construction time — including ``TORTOISE_EMBEDDED_AOF`` — is frozen
    at the first case's value. A parametrised test would then observe the first
    case's server, and its assertion would be vacuous **in exactly the way it
    exists to prevent** (#3624 review: the default-off and opt-in-on cases must
    not be able to see one another).

    Constructs a FRESH server per call, on an explicit path inside the caller's
    own directory, so construction-time flags are honoured per call and the
    caller can inspect that directory for on-disk artifacts.

    The raw construction lives HERE, at the seam — which is precisely the
    rationale ``RAW_EMBEDDED_ALLOWLIST`` records for allowlisting
    ``_embedded.py`` ("seam/helper — raw constructions ARE the
    embedded-under-test input"). A consumer test therefore needs no
    ``RAW_EMBEDDED_ALLOWLIST`` entry of its own.

    It DOES, however, need a SECOND carve-out: the caller's test module stem
    must be listed in ``TEST_NO_REDIRECT_STEMS``. Under a URI lane
    (``TORTOISE_DB_URI`` + ``TORTOISE_TEST_MODE=1``) a stem that is not exempt
    gets redirected — ``path`` is discarded and the construction connects to a
    server — so there is no fresh embedded server and no on-disk artifact to
    inspect. This seam therefore FAILS CLOSED on that case rather than yielding
    a projection that would make an ``expect_aof=False`` assertion vacuous.

    Teardown never masks the caller's assertion.
    """
    db_path = os.path.join(str(db_dir), "graph.db")
    kwargs.setdefault("allow_nonstandard_path", True)
    kwargs.setdefault("skip_health_check", True)
    if graph_name is not None:
        kwargs["graph_name"] = graph_name
    proj = FalkorProjection(path=db_path, **kwargs)
    if not getattr(proj, "_is_embedded", False):
        with contextlib.suppress(Exception):
            proj.close()
        raise RuntimeError(
            "fresh_embedded_proj is embedded-only: the caller's test module "
            "must be listed in TEST_NO_REDIRECT_STEMS (tests/_embedded.py). "
            "Otherwise the URI redirect flips this construction to a server, "
            "`path` is discarded, and no on-disk artifact exists — which would "
            "make an expect_absent assertion vacuous (#3769)"
        )
    try:
        yield proj
    finally:
        with contextlib.suppress(Exception):
            proj.close()
