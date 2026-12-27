"""HTTP test coverage for Tortoise Hosted API endpoints — issue #7824.

Covers:
- POST/GET /v1/points (create, list, kind validation, content length)
- GET /v1/team (tier, limits, point_count)
- POST/GET /v1/team/keys (create returns plaintext once, list returns hashes)
- POST/GET /v1/sessions (capture with extraction, list)
- GET /health, GET /health/security
- Auth matrix (missing header, empty bearer, wrong prefix, invalid key → 401)
- HSTS header present on all responses
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import pathlib
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

# #67: TORTOISE_SECRET_PEPPER is mandatory for auth module — set before import
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
# Rate limiter trips 429 in full-suite runs (>100 points per shared IP bucket).
# Tests opt out; production keeps the limit (RATE_LIMIT_DISABLED=1).
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tortoise.hosted_api import (  # noqa: I001
    app,
    get_current_org,
    get_current_user,
    ForwardedProtoMiddleware,
)
from tortoise.sdk import SESSION_READ_FIELDS, TortoiseSDK

from tests._verdict import require_answered, verdict_client

# The autouse ``_reset_health_probe`` fixture replaces
# ``hosted_api._health_probe_interval`` with a near-infinite lambda for EVERY
# test in this module (so the background refresher cannot overwrite a test's
# patched verdict). Clamp assertions must use the REAL resolver, captured here
# before any fixture runs.
import tortoise.hosted_api as _ha_mod
#: #16026: the boundary's OWN customer-safe sentences, imported rather than typed
#: out — asserting the module's constant is a behaviour assertion ("this is the
#: sentence a customer gets"), while a hardcoded copy turns a copyedit into a
#: five-site edit for a behaviour that did not change.
from tortoise.hosted_errors import (
    _HOSTED_EXTRACTION_FALLBACK as hosted_err_sentence,
    _HOSTED_POST_STEP_FALLBACK as hosted_warn_sentence,
)

_REAL_HEALTH_PROBE_INTERVAL = _ha_mod._health_probe_interval


def _verdict_client(asgi_app, **kwargs):
    """#8582: the client-construction seam for this module.

    Every client this module builds goes through here, so a transport
    wait-bound refusal (#3834) reaching ANY read bound from one is a NON-ANSWER
    — an INCONCLUSIVE skip naming the bound — instead of the `assert 504 == 200`
    FAIL a loaded box produced (measured 2026-10-13: 4 failed / 428 passed on
    `tests/test_hosted_api.py`, all four on `POST /v1/sessions`).

    TWO clients stay plain, both declared in
    `test_verdict_contract.py::_CONVERTED_CLIENT_SEAMS` for this file:
    the #3246 capture-retry helper's client (`TestSessionActorStamp2600._setup`),
    which must OBSERVE the 504 to re-issue the request; and the refusal pin's
    own control, which must observe the 504 to prove the refusal is real.
    """
    return verdict_client(asgi_app, **kwargs)


# ── Test constants ───────────────────────────────────────────────────────────

TEST_ORG_ID = "team-001"
# #1719 (Task 3): org_memberships.user_id is a uuid column — real JWT
# subjects are UUIDs; non-UUID user_id literals are prod-impossible
# (FakeControlPlane fidelity raises HTTP 400 on them).
_U1 = "9f2c1a40-0000-4a00-8000-000000000001"
_U2 = "9f2c1a40-0000-4a00-8000-000000000002"
_U9 = "9f2c1a40-0000-4a00-8000-000000000009"
_U_INTRUDER = "9f2c1a40-0000-4a00-8000-00000000000d"
  # epic #1647 (T7): a TEAM id, not a test namespace — a "test-" prefix would trip the SDK's hyphenated test-* normalization (sdk.py) and map the team graph to test_team_001_tortoise while org_graph_name resolves team_team-001 (backup dump divergence)
TEST_TEAM = {
    "org_id": TEST_ORG_ID,
    "key_id": "test-key-001",
    "tier": "free",
    # C1/C2 tenancy fields (the resolution dict a tt_ legacy key would
    # produce: deleg NULL, scopes [] → legacy_full_access owner class).
    "graph_id": None,
    "scopes": [],
    "legacy_full_access": True,
    "delegation_depth": None,
    "created_by_key_id": None,
    # get_current_org always resolves the full limits dict — test stubs must
    # match, or fail-closed quota enforcement 500s instead of passing (#310).
    "max_users": 1,
    "max_graphs": 1,
    "max_points": 10000,
    "max_api_keys": 2,
    "max_sessions": None,
}

# #10602: a SECOND org, used only where a test needs two reads on DIFFERENT
# snapshot identities (``_namespace`` is the org_id, and it is the
# fallback-snapshot key). Same shape as TEST_TEAM, different tenant.
_SECOND_TEAM = {**TEST_TEAM, "org_id": "team-002"}


# ── Fixtures ─────────────────────────────────────────────────────────────────


def _count_about_edges(point_id: str, object_id: str) -> int:
    import tortoise.hosted_api as ha
    sdk = ha._make_sdk(namespace=TEST_TEAM["org_id"])
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (p:Point {id:$pid})-[:aboutObject]->(o {id:$oid}) RETURN count(*)",
        params={"pid": point_id, "oid": object_id},
    ).result_set
    return rows[0][0] if rows else 0


def _count_stub_nodes() -> int:
    import tortoise.hosted_api as ha
    sdk = ha._make_sdk(namespace=TEST_TEAM["org_id"])
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (n) WHERE (n:Point OR n:Subject OR n:Operator) "
        "AND n.content IS NULL AND n.name IS NULL RETURN count(n)").result_set
    return rows[0][0] if rows else 0


def _about_object_targets(point_id: str) -> list:
    """Every ``(p)-[:aboutObject]->(x)`` target of *point_id* as
    ``[label, id]`` pairs — label-agnostic, so a wrong-label steal is visible."""
    import tortoise.hosted_api as ha
    sdk = ha._make_sdk(namespace=TEST_TEAM["org_id"])
    proj = sdk._get_proj()
    return proj.g.query(
        "MATCH (p:Point {id:$pid})-[:aboutObject]->(x) "
        "RETURN labels(x), x.id",
        params={"pid": point_id},
    ).result_set


def _warm_data_graph():
    """Open the org's data graph and return its SDK.

    The #3834 transport wait bound (10s) measures the FIRST request that opens
    the embedded graph; on a loaded box that open alone can exceed it, which
    refuses an unrelated request with 504 (the #4098-class environment flake,
    not a product failure). The regression test below calls the handler
    coroutine directly instead of going through that middleware, and warms the
    graph here so its assertion is about the edge, not about box load.
    """
    import tortoise.hosted_api as ha
    sdk = ha._make_sdk(namespace=TEST_TEAM["org_id"])
    sdk._get_proj().g.query("RETURN 1")
    return sdk


def _listed_key(client, kid, timeout: float = 3.0) -> dict:
    """Return the GET /v1/team/keys row for `kid`, tolerating the embedded
    lane's write-visibility lag (a just-minted node may not be visible on an
    immediate read — the #1502-class single-writer race; the canonical docker
    lane is instant). Bounded retry — a genuinely missing key still fails with
    a clear message instead of a bare IndexError."""
    import time
    deadline = time.monotonic() + timeout
    while True:
        keys = client.get("/v1/team/keys").json()["keys"]
        hit = [k for k in keys if k["id"] == kid]
        if hit:
            return hit[0]
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"minted key {kid} missing from list after {timeout:.1f}s: "
                f"{[k['id'] for k in keys]}")
        time.sleep(0.15)


#: The DB path the ACTIVE fixture's patched ``__init__`` forces (#2273 review
#: finding 1). Written by :func:`_patch_tortoise_sdk_init`, read by
#: :func:`_assert_fixture_pins_anchor_db_path`.
#:
#: WHY THIS EXISTS: the pin guard's ``pin == _resolve_embedded_db_path()``
#: comparison is NOT discriminating on its own. `_resolve_embedded_db_path()`
#: returns ``TORTOISE_DB_PATH`` VERBATIM whenever its dirname exists or can be
#: created (hosted_api.py ``_resolve_embedded_db_path``), so once the pin is
#: asserted non-empty that comparison reduces to ``pin == pin`` — a pin at a
#: directory that exists passes even when it is not the fixture's DB at all,
#: which is exactly the #2273 divergence (pin set, anchor bound elsewhere).
#: Comparing against the path the patch REALLY forces is what can reject it.
_FORCED_DB_PATH: str | None = None


def _patch_tortoise_sdk_init(db_path: str):
    """Make TortoiseSDK use a temp db_path when constructed without one.

    Records ``db_path`` in :data:`_FORCED_DB_PATH` so the #2273 pin guard can
    compare ``TORTOISE_DB_PATH`` against the DB this fixture ACTUALLY opened —
    the only value that tells a right pin from a wrong one.
    """
    global _FORCED_DB_PATH
    import tortoise.hosted_api as ha_mod

    _orig_init = ha_mod.TortoiseSDK.__init__

    def _patched_init(self, db_path_arg=None, *, namespace=None,
                      graph_name=None, **kwargs):
        # graph_name (C5 #2114 D-C5-1 seam): forward it — swallowing the
        # kwarg would silently open the DEFAULT team graph for a custom
        # graph request (cross-graph test blindness).
        _orig_init(self, db_path, namespace=namespace, graph_name=graph_name)

    ha_mod.TortoiseSDK.__init__ = _patched_init
    # Break the _make_sdk embedded fallback anchor (#1470): _FALLBACK_KEEPALIVE
    # is module-level and survives test files, so an anchored SDK bound to a
    # PREVIOUS test's temp DB leaks state into this test (the anchor's socket
    # dies when that tempdir is removed → redis.socket ConnectionError, or the
    # previous graph's rows appear in the "fresh" temp DB). Clear it so
    # _make_sdk re-binds to THIS test's temp DB.
    ha_mod._FALLBACK_KEEPALIVE.clear()
    _FORCED_DB_PATH = db_path
    return _orig_init


def _restore_tortoise_sdk_init(original_init):
    """Restore original TortoiseSDK.__init__ AND clear the forced-path record."""
    global _FORCED_DB_PATH
    import tortoise.hosted_api as ha_mod

    # #2273 review finding 1, second half: `_FORCED_DB_PATH` must not outlive
    # the fixture that wrote it. The pin guard's ``assert forced`` says "the
    # guard must run with the fixture ACTIVE", and that sentence is only true
    # if the record is cleared on teardown — otherwise a PREVIOUS test's
    # (already-deleted) temp DB satisfies the arm and the guard compares the
    # pin against a dead path instead of rejecting a fixture-less run. Same
    # class as the tautology this PR replaced: an assertion that cannot fail
    # for the reason it claims.
    _FORCED_DB_PATH = None
    ha_mod.TortoiseSDK.__init__ = original_init
    # #1502-class: evict the embedded-fallback anchor created DURING this
    # test (e.g. by the registry-mode rename helper's _make_sdk). Without
    # this, a stale anchor bound to this test's temp DB leaks into the next
    # test file's run (dead socket / stale rows) — the #1497 pattern from
    # test_writer_inventory.
    #
    # #1950: clearing ALONE leaked the anchored SDKs — the redislite daemon
    # stays alive until its last connection is GC'd (nondeterministic), so a
    # later test whose tempdir reuses the same path hits EmbeddedStoreBusyError
    # and a mid-test anchor eviction can tear the daemon down between a
    # consent seed and the gate read (intermittent 403). Close the anchors
    # deterministically (redislite SHUTDOWN SAVE) before dropping the dict.
    _close_keepalive_anchors(ha_mod)


@contextmanager
def _forced_db_path_patch(db_path: str):
    """Patch ``TortoiseSDK.__init__`` to force *db_path*, restoring ALWAYS.

    :func:`_patch_tortoise_sdk_init` and :func:`_restore_tortoise_sdk_init` are
    a setup/teardown PAIR, so a caller that writes them as straight-line code
    runs the restore only on the PASSING path. On the failing path the restore
    is skipped — and with it the ``_FORCED_DB_PATH`` reset and
    :func:`_close_keepalive_anchors` — so ``TortoiseSDK.__init__`` stays bound
    to the forcing closure and ``_FORCED_DB_PATH`` stays set for the rest of
    the pytest process: every later ``TortoiseSDK(...)`` in the file (and in
    every file sharing the process) lands on one stray temp DB, and the pin
    guard's ``assert forced`` is satisfied by a fixture that is no longer
    active. That is the failure the teardown guard below exists to report, so
    it must not be the failure that skips its own cleanup.

    pytest states the same contract for its own fixtures — "if any of those
    steps in the setup raise an exception, none of the teardown code will run"
    (docs: how-to/fixtures) — which is why ``yield`` fixtures and
    ``addfinalizer`` exist instead of straight-line teardown. This is that
    shape for a non-fixture caller (#2273 review, exception-safety).
    """
    orig_init = _patch_tortoise_sdk_init(db_path)
    try:
        yield orig_init
    finally:
        _restore_tortoise_sdk_init(orig_init)


def _close_keepalive_anchors(ha_mod) -> None:
    """Close every _FALLBACK_KEEPALIVE anchor, then drop the dict."""
    keepalive = ha_mod._FALLBACK_KEEPALIVE
    for ns in list(keepalive):
        anchor = keepalive.pop(ns, None)
        if anchor is not None:
            try:  # noqa: SIM105
                anchor.close()
            except Exception:
                pass


def _pin_db_path(db_path: str) -> str | None:
    """Pin ``TORTOISE_DB_PATH`` to the DB the patched ``__init__`` forces.

    #1950's fix, extracted so the three fixtures cannot drift (#2273). Every
    fixture here patches ``TortoiseSDK.__init__`` onto its own temp DB, but
    ``_make_sdk``/``_registry_anchor`` resolve their ``db_path`` from
    ``TORTOISE_DB_PATH`` via ``_resolve_embedded_db_path()``. Unpinned, those
    two DIVERGE — measured 2026-11-10 in the embedded lane with the
    ``internal_client`` fixture:

        pin (ambient conftest guard)  /tmp/…/tortoise-embedded-lane-…/tortoise.db
        anchor._proj._path            /tmp/…/tmpfc2pqjn6/test.db
        _anchor_usable(anchor, pin)   False

    ``_anchor_usable()`` False is the #1607/#1950 failure exactly: the
    process-lifetime anchor is evicted, closed and recreated on every registry
    access, so the guarantee it exists for ("writes through it are visible to
    later calls") is void. The anchor is on the SAME DB as the fixture's seed
    (the patch forces the anchor too) — what is wrong is the usability CHECK,
    which compares it against the ambient pin.

    Returns the PREVIOUS value so the caller can restore it. A bare ``pop``
    (what the #1950 precedent did) deletes a dev shell's export and, for the
    remainder of THAT test, the conftest guard — conftest's autouse
    ``_isolate_process_env`` (``tests/conftest.py``, ``TORTOISE_`` prefix)
    repairs the key after every test, so the leak is capped at one test rather
    than the session (this file's ``client`` comment says the same).
    Snapshot-restore is still the better shape — nothing leaks at all, and it is
    what ``tests/_http_fixtures.py`` documents as the P3-correct one.
    """
    prev = os.environ.get("TORTOISE_DB_PATH")
    os.environ["TORTOISE_DB_PATH"] = db_path
    return prev


def _restore_db_path(prev: str | None) -> None:
    """Undo :func:`_pin_db_path` — restore the previous pin, or clear it."""
    if prev is None:
        os.environ.pop("TORTOISE_DB_PATH", None)
    else:
        os.environ["TORTOISE_DB_PATH"] = prev


@pytest.fixture
def client():
    """TestClient with auth override and temp FalkorDBLite DB.

    All /v1/* endpoints receive TEST_TEAM as the authenticated team.
    All TortoiseSDK instances use the same temp embedded DB.
    # #1927: the team's onboarding state is seeded with session_recording=True
    # (the default) so the session-capture tests exercise the pipeline gates
    # deterministically; the off-switch tests seed their own state.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")

        # Override auth — skip API key lookup
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)

        # Patch SDK to use temp DB file
        _orig_init = _patch_tortoise_sdk_init(db_path)
        # #1950: pin TORTOISE_DB_PATH to the SAME temp DB the patched init
        # forces, so _make_sdk's keepalive anchor path matches and the anchor
        # is REUSED instead of evicted + closed on every registry access (each
        # eviction shut the redislite daemon down mid-test, losing the consent
        # seed between this fixture's write and the gate read → 403).
        _prev_db_path = _pin_db_path(db_path)

        try:
            # #2273 review (note 2): the seed and its two self-checks live
            # INSIDE the `try`, like `internal_client`'s. Outside it a seed
            # failure left both the pin AND the patched `__init__` unrestored:
            # `TORTOISE_*` is repaired by conftest's `_isolate_process_env`,
            # `TortoiseSDK.__init__` is not — so one failed seed leaked a temp
            # DB path and a patched SDK constructor into every later test in
            # the process. That is the drift this PR's own rationale argues
            # against; the restore is unconditional now.
            import tortoise.hosted_api as ha_mod
            # #1927: provision the Team node first (the state writer is
            # MATCH...SET — a silent no-op without it), then seed the flag so
            # the session-capture tests run deterministically.
            _seed_capture_team_node(ha_mod, TEST_ORG_ID)
            state = ha_mod._update_onboarding_state(
                TEST_ORG_ID, session_recording=True)
            # #1950: self-verify the consent seed — if the write silently
            # no-ops, every session-capture test 403s downstream; fail loud
            # HERE with the actual persisted state instead.
            assert state.get("session_recording") is True, state
            assert ha_mod._get_onboarding_state(TEST_ORG_ID).get(
                "session_recording") is True, \
                "consent seed not visible to the gate read"

            with _verdict_client(app) as tc:
                yield tc
        finally:
            _restore_db_path(_prev_db_path)
            _restore_tortoise_sdk_init(_orig_init)
            app.dependency_overrides.clear()


@pytest.fixture
def unauth_client():
    """TestClient WITHOUT auth override — tests real auth rejection.

    SDK is still patched to use a temp DB so the auth layer can
    attempt registry lookups without crashing.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")

        _orig_init = _patch_tortoise_sdk_init(db_path)
        # #2273/#1950: pin TORTOISE_DB_PATH to the SAME temp DB the patched
        # init forces. Without it the auth layer's registry lookups resolve
        # `_make_sdk`/`_registry_anchor` onto the AMBIENT DB while every
        # patched SDK opens the temp one — the divergence `_pin_db_path`
        # documents, i.e. the docstring's promise that "the auth layer can
        # attempt registry lookups" on this DB is false without it.
        _prev_db_path = _pin_db_path(db_path)

        try:
            with _verdict_client(app) as tc:
                yield tc
        finally:
            _restore_db_path(_prev_db_path)
            _restore_tortoise_sdk_init(_orig_init)
            app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def llm_extraction_provider(monkeypatch):
    """Install the offline MockModel session extractor (#822).

    LLM extraction is the default (and only) capture extraction — the regex
    loop was removed as a product path. Every session-capture test runs the
    real M2 pipeline (LLMExtractor via the EventAPI projection) with zero
    network via the TORTOISE_SESSION_LLM_MOCK=1 test seam (precedent:
    TORTOISE_BACKUP_STORAGE=memory / RATE_LIMIT_DISABLED).
    """
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


# ═══════════════════════════════════════════════════════════════════════════════
# Health Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


def _reset_health_probe_state(monkeypatch) -> None:
    """The whole of ``_reset_health_probe``'s reset, as a PLAIN function.

    Extracted so the reset is exercisable directly: pytest refuses to call a
    fixture function (``Fixtures are not meant to be called directly``), which
    would otherwise make the #3396 guard below untestable.
    """
    import tortoise.hosted_api as ha_mod
    import tortoise.monitoring as mon

    monkeypatch.setattr(ha_mod, "_health_probe_interval", lambda: 3600.0)
    ha_mod._HEALTH_PROBE.reset()
    ha_mod._READY_PROBE.reset()
    ha_mod._CONTROL_PLANE_PROBE.reset()
    # #3062's round-2 review: reset the process-global SDK CACHE too, not just the
    # coordinators. A leftover probe worker can rebuild ``_probe_sdk`` with the
    # previous env key after this fixture has run, which is what made
    # ``test_probe_connection_is_reused_not_rebuilt_per_call`` count 2 builds
    # (green in the docker lane, red in the embedded lane).
    #
    # This and ``_reset_probe_worker()`` below are COMPLEMENTARY, not alternatives:
    # nulling the worker slot does not stop an already-abandoned acquisition from
    # re-populating ``_PROBE_SDK_CACHE`` under the old env key, and clearing the
    # cache does not release an occupied worker slot.
    ha_mod._probe_sdk_reset()
    # #3396: the coordinators are not the only process-global singleton — the
    # shared ``monitoring._PROBE_WORKER`` is submitted to by the REAL ``_probe_db``
    # (``hosted_api.py`` -> ``monitoring.probe_db`` -> ``_probe_worker().submit``),
    # and a probe whose SDK acquisition is abandoned at
    # ``PROBE_SDK_ACQUISITION_BUDGET`` leaves its single slot occupied.
    # ``_probe_worker()`` replaces the worker only when it is NOT ``alive``, so an
    # occupied-but-alive worker is handed back; ``_reset_probe_worker()`` (which
    # nulls the global) is the only way to get a USABLE slot while the abandoned
    # call is still inside its socket operation. The slot itself frees when that
    # call returns (monitoring.py: "holds the single shared ``_probe_worker`` slot
    # while it does"; proved by
    # tests/test_monitoring.py::test_same_worker_recovers_after_a_released_hang,
    # which recovers on the SAME worker with no reset). The old thread is a daemon
    # — abandoned, never joined.
    mon._reset_probe_worker()


@pytest.fixture(autouse=True)
def _reset_health_probe(monkeypatch):
    """#2850: /health and /health/ready share a module-level single-flight probe
    coordinator. The hang tests below deliberately wedge it; without this
    reset the wedge would leak into every later test in this file.

    The background refresher is also stretched to a near-infinite interval for
    the module: it would otherwise re-probe behind a test's back and overwrite
    a deliberately patched verdict. The refresher's own behavior is covered by
    ``test_health_probe_loop_refreshes_the_coordinator``.

    #3396: resetting the COORDINATORS is not enough. The shared
    ``monitoring._PROBE_WORKER`` is a SECOND process-global: the real
    ``_probe_db`` submits to it, and a probe whose SDK acquisition is abandoned
    at ``PROBE_SDK_ACQUISITION_BUDGET`` keeps its single slot while that call runs
    (it is abandoned, never cancelled, so it returns on its own). A worker that is
    occupied but still ``alive`` is handed back by the lazy accessor, so the reset
    below is the only way to get a usable slot BEFORE that call returns; until
    then a direct ``_probe_db()`` can time out (``first["ok"] is False``).
    ``monitoring._reset_probe_worker()`` is the escape hatch available for ops
    recovery, and is what ``tests/test_monitoring.py``'s ``_fresh_probe_worker``
    calls on both sides of its yield. (That coordinator sentence above is about the
    health COORDINATOR and is a different object from the shared worker named here.)
    """
    _reset_health_probe_state(monkeypatch)
    yield
    _reset_health_probe_state(monkeypatch)


def test_reset_health_probe_drops_a_wedged_probe_worker(monkeypatch):
    """#3396: a WEDGED probe worker must not survive ``_reset_health_probe``.

    The lazy accessor only replaces a worker that is NOT ``alive``
    (``monitoring._probe_worker()``); an occupied-but-alive worker is therefore
    handed back, so ``monitoring._reset_probe_worker()`` is the only way to get a
    usable slot while the abandoned call is still running. (The slot frees by
    itself once that call returns — it is abandoned, not cancelled.) So if this
    module's autouse fixture omits that reset, an abandoned acquisition from an
    earlier test in the file keeps the slot and a direct ``_probe_db()`` can
    report ``ok: False``.

    Deterministic by construction: it occupies the slot itself and then runs the
    same reset the autouse fixture runs, so it does not depend on test ORDER (the
    issue's documented ``-k "health or Health"`` repro is order- and timing-
    dependent — that is why it passed most of the time and made the previous fix
    attempt look unverifiable).

    What this test proves and what it does NOT: it proves the reset drops an
    occupied worker (the reset's contract). It does NOT prove the intermittent
    ``-k "health or Health"`` failure is fixed — the underlying class is that a
    ``_SingleSlotWorker`` thread cannot be joined or cancelled, so an abandoned
    acquisition holds the slot until its own socket call returns.
    """
    import tortoise.monitoring as mon

    started, release = threading.Event(), threading.Event()

    def _block():
        started.set()
        release.wait(60)

    wedged = mon._probe_worker()
    wedged.submit(_block)
    try:
        # Generous bound: this box runs many concurrent sessions, and a red here
        # must mean the reset failed, not that a freshly-started daemon thread was
        # starved of the CPU. `release` is set in `finally` either way.
        assert started.wait(30), "the shared probe worker never ran the blocker"
        # Precondition: wedged but ALIVE, so the lazy accessor reuses it —
        # which is what keeps this leak invisible to every liveness check.
        assert mon._probe_worker() is wedged, (
            "precondition: a wedged-but-alive worker must be reused")

        _reset_health_probe_state(monkeypatch)
        try:
            assert mon._probe_worker() is not wedged, (
                "#3396: the wedged probe worker survived the reset — "
                "the next test inherits a wedged slot and its probe times out")
        finally:
            release.set()
    finally:
        release.set()


def _force_probe_refresh(ha_mod, timeout: float = 10.0) -> dict:
    """Make /health's in-memory verdict deterministic for a test (#2850).

    ``/health`` is now PURE IN-MEMORY — it never runs the probe itself, so
    monkeypatching ``_probe_db`` and immediately GETting ``/health`` would race
    the background refresher (and could report a verdict produced by the
    unpatched probe). Reset the single-flight coordinator and run it once
    synchronously so the next ``/health`` reports exactly this result.

    This is the seam that replaced request-driven probing: the request path no
    longer does I/O, so a test that wants a specific DB verdict has to state it
    (patch ``_probe_db``) and then force the refresh.
    """
    probe = ha_mod._HEALTH_PROBE
    probe.reset()
    return probe.wait(timeout)


class TestHealthEndpoints:
    """GET /health and GET /health/security."""

    def test_health_returns_ok(self, client):
        """Liveness — process up. Deep DB check (#1384) rides along in `db`
        but never gates liveness (the DB gate is /health/ready, #338 follow-up
        — a DB-coupled /health caused cold-start deploy failures)."""
        import tortoise.hosted_api as ha_mod

        # #2850: /health reads memory only; force the refresher's first
        # completed verdict so the assertion is not racing it.
        _force_probe_refresh(ha_mod)
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["db"]["ok"] is True
        assert isinstance(body["db"]["latency_ms"], (int, float))

    def test_health_probe_passes_no_setup_allowance(self, client, monkeypatch):
        """#3143 review: the hosted liveness gate must keep the tight shared
        budget. ``_probe_db()`` is the hosted leg of the platform `/health`
        direct callers and is NOT covered by the selfhost pin; a regression
        threading the MCP cold-start allowance into it would silently turn the
        documented ~1.5s bound (#1384) into setup + 1.5s."""
        import tortoise.hosted_api as ha_mod
        import tortoise.monitoring as mon

        seen = {}
        real_probe_db = mon.probe_db

        def _spy_probe_db(sdk=None, setup_timeout=None, *, acquire=None):
            seen["setup_timeout"] = setup_timeout
            seen["acquire"] = acquire
            return real_probe_db(sdk, setup_timeout=setup_timeout,
                                 acquire=acquire)

        monkeypatch.setattr(mon, "probe_db", _spy_probe_db)
        result = ha_mod._probe_db()
        assert seen["setup_timeout"] is None, seen
        assert seen["acquire"] is not None, (
            "#3446: _probe_db must hand the SDK acquisition to probe_db as "
            "acquire= so it runs as a BOUNDED phase — passing an "
            "already-acquired sdk leaves the phase unbounded on this "
            "coordinator's thread and makes DB_PROBE_HARD_TIMEOUT unprovable"
        )
        assert "ok" in result

    def test_health_degraded_when_db_down(self, client, monkeypatch):
        """#1384: a stopped FalkorDB flips /health to degraded — 200, never
        500, and no graph-touching request was needed."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setattr(
            ha_mod, "_probe_db",
            lambda: {"ok": False, "latency_ms": 12.3,
                     "error": "ConnectionError: NXDOMAIN"},
        )
        _force_probe_refresh(ha_mod)
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "degraded"
        assert body["db"] == {"ok": False, "latency_ms": 12.3,
                              "error": "ConnectionError: NXDOMAIN"}

    def test_health_never_raises_when_probe_raises(self, client, monkeypatch):
        """#1384: a raising probe must never crash the liveness handler."""
        import tortoise.hosted_api as ha_mod

        def _boom():
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(ha_mod, "_probe_db", _boom)
        _force_probe_refresh(ha_mod)
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "degraded"
        assert body["db"]["ok"] is False
        assert "probe exploded" in body["db"]["error"]

    def test_health_ready_reports_db(self, client):
        """Readiness — DB connectivity (what /health used to check)."""
        r = client.get("/health/ready")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "db": "connected"}

    # ── #2850 P0: liveness must survive a black-holed FalkorDB ──────────

    def test_health_returns_bounded_when_probe_hangs_forever(self, client, monkeypatch):
        """The 2026-09-10 incident: a stalled FalkorDB made Fly's http_check
        (15s) fail while the process was still serving. A probe that NEVER
        returns must not stop /health from answering — the handler reads the
        hard-bounded coordinator, never the shared asyncio default executor."""
        import threading
        import time

        import tortoise.hosted_api as ha_mod

        started = threading.Event()

        def _hang():
            started.set()
            time.sleep(600)  # black-holed connect: never returns
            return {"ok": True, "latency_ms": 0.0, "error": None}

        monkeypatch.setattr(ha_mod, "_probe_db", _hang)
        monkeypatch.setattr(ha_mod._HEALTH_PROBE, "_timeout", 0.3)
        # #2850: /health reads memory only — start the (hanging) probe through
        # the coordinator so the assertion races nothing.
        _force_probe_refresh(ha_mod, timeout=0.1)

        start = time.monotonic()
        r = client.get("/health")
        elapsed = time.monotonic() - start

        assert r.status_code == 200
        assert elapsed < 5.0, f"/health took {elapsed:.2f}s with a hung probe"
        assert started.is_set()
        body = r.json()
        assert body["status"] == "degraded"
        assert body["db"]["ok"] is False
        # The stall is observable — not a fossil "ok".
        assert body["probe"]["in_flight"] is True

    def test_health_repeated_hung_checks_do_not_accumulate(self, client, monkeypatch):
        """A 15s-interval checker hitting a wedged DB must not spawn a probe
        thread per check: concurrent/repeated reads coalesce onto the one
        in-flight probe."""
        import threading
        import time

        import tortoise.hosted_api as ha_mod

        calls = {"n": 0}

        def _hang():
            calls["n"] += 1
            time.sleep(600)
            return {"ok": True, "latency_ms": 0.0, "error": None}

        monkeypatch.setattr(ha_mod, "_probe_db", _hang)
        monkeypatch.setattr(ha_mod._HEALTH_PROBE, "_timeout", 0.05)
        _force_probe_refresh(ha_mod, timeout=0.05)

        before = sum(1 for t in threading.enumerate() if t.is_alive())
        for _ in range(6):
            r = client.get("/health")
            assert r.status_code == 200
        after = sum(1 for t in threading.enumerate() if t.is_alive())

        assert calls["n"] == 1, f"probe ran {calls['n']}x — reads were not coalesced"
        assert after - before <= 1, f"{after - before} probe threads accumulated"

    def test_health_ready_fails_closed_when_probe_hangs(self, client, monkeypatch):
        """Readiness stays fail-closed (503) — but DROPPING the old unbounded
        on-loop ``_get_proj().g.query()`` means a hung DB can no longer block
        the event loop for every other request. Readiness reads its OWN
        coordinator (``_READY_PROBE``), so it probes LIVE rather than joining
        the liveness refresher's in-flight probe."""
        import time

        import tortoise.hosted_api as ha_mod

        def _hang():
            time.sleep(600)
            return {"ok": True, "latency_ms": 0.0, "error": None}

        monkeypatch.setattr(ha_mod, "_probe_db", _hang)
        monkeypatch.setattr(ha_mod._READY_PROBE, "_timeout", 0.2)

        r = client.get("/health/ready")
        assert r.status_code == 503

    def test_health_ready_never_serves_a_pre_outage_verdict(self, client, monkeypatch):
        """#2850 review P1: readiness must not answer 200 from a completed probe.

        Readiness records ``{ok: True}``; the plane then dies; the next probe
        cannot finish before ``run()``'s deadline. Pre-fix, ``run()`` returned
        ``_view_locked()`` — the stale completed verdict, still inside the 30s
        ``stale_after`` window — so /health/ready answered 200 "connected" for
        ~5s while the plane was dead (which matters because deploy-hosted.yml
        asserts readiness LAST). The autouse ``_reset_health_probe`` fixture
        resets the coordinators before every test, which is why priming has to
        happen INSIDE the test and the old suite missed this.
        """
        import time

        import tortoise.hosted_api as ha_mod

        # Prime the readiness coordinator with a completed OK.
        monkeypatch.setattr(
            ha_mod, "_probe_db",
            lambda: {"ok": True, "latency_ms": 0.5, "error": None})
        ha_mod._READY_PROBE.reset()
        assert ha_mod._READY_PROBE.wait(timeout=2.0)["ok"] is True

        # The plane dies and the probe wedges; the read budget expires.
        def _hang():
            time.sleep(600)
            return {"ok": True, "latency_ms": 0.0, "error": None}

        monkeypatch.setattr(ha_mod, "_probe_db", _hang)
        monkeypatch.setattr(ha_mod._READY_PROBE, "_timeout", 0.2)

        r = client.get("/health/ready")
        assert r.status_code == 503, (
            "readiness answered from a completed pre-outage probe")

    def test_in_flight_gauge_tracks_requests_and_releases(self):
        """#2850 review P0: the watchdog's idle gate is fed by this gauge.

        Two halves: a request is counted WHILE it is in flight (so a loop
        blocked serving it is never mistaken for a wedge), and the slot is
        released exactly once, including on an exception — a leaked count
        would permanently disarm the kill.
        """
        import asyncio

        import tortoise.hosted_api as ha_mod
        import tortoise.monitoring as monitoring

        seen = {}

        async def _inner(scope, receive, send):
            seen["during"] = monitoring.workload_in_flight()

        async def _drive():
            await ha_mod.InFlightMiddleware(_inner)({"type": "http"}, None, None)

        assert monitoring.workload_in_flight() == 0
        asyncio.run(_drive())
        assert seen["during"] == 1
        assert monitoring.workload_in_flight() == 0

        async def _boom(scope, receive, send):
            raise RuntimeError("handler exploded")

        with pytest.raises(RuntimeError):
            asyncio.run(
                ha_mod.InFlightMiddleware(_boom)({"type": "http"}, None, None))
        assert monitoring.workload_in_flight() == 0, "in-flight slot leaked"

    def test_in_flight_gauge_is_wired_into_the_real_app(self, client, monkeypatch):
        """#2850 round-2 review: the class-level test above proves
        ``InFlightMiddleware`` WORKS, not that it is INSTALLED. Deleting
        ``app.add_middleware(InFlightMiddleware)`` would leave every other test
        green while the watchdog's idle predicate silently read 0 forever — and
        the kill would then fire mid-request, which is the P0 this whole issue
        exists to remove.
        """
        import tortoise.hosted_api as ha_mod
        import tortoise.monitoring as monitoring

        # (a) registered, and second-outermost: WaitBoundMiddleware (#3834) is
        # registered last and so wraps it. Starlette's add_middleware INSERTS at
        # index 0, so the LAST-registered middleware is first in the list.
        classes = [m.cls for m in ha_mod.app.user_middleware]
        assert ha_mod.InFlightMiddleware in classes, (
            "InFlightMiddleware is not installed — the idle gate always reads 0")
        # #3834: WaitBoundMiddleware is now registered LAST (outermost), so the
        # gauge sits immediately inside it. That order is REQUIRED, not
        # incidental: the bound ABANDONS (never cancels) a breached handler, and
        # the gauge must keep counting that handler until it genuinely finishes.
        # Reversing the two would release the gauge at the 10 s refusal while the
        # abandoned work still runs — the exact #2850 mis-read. The gauge still
        # wraps every handler and every short-circuiting middleware.
        assert classes[0] is ha_mod.WaitBoundMiddleware, (
            f"the wait bound must be outermost (registered last): {classes!r}")
        assert classes[1] is ha_mod.InFlightMiddleware, (
            f"the gauge must wrap every handler (registered second-outermost): {classes!r}")

        # (b) a REAL request through the module-level app: the gauge is >= 1
        # WHILE the handler runs, and released afterwards. ``/health`` is read
        # from memory only, so spying on this seam does not perturb timing.
        seen = {}
        real = ha_mod.loop_heartbeat_info

        def _spy():
            seen["during"] = monitoring.workload_in_flight()
            return real()

        monkeypatch.setattr(ha_mod, "loop_heartbeat_info", _spy)
        assert monitoring.workload_in_flight() == 0
        r = client.get("/health")
        assert r.status_code == 200
        assert seen.get("during", 0) >= 1, (
            "the wired gauge did not count a real request in flight")
        assert monitoring.workload_in_flight() == 0, "in-flight slot leaked"

    def test_health_probe_interval_is_clamped_below_the_stale_window(self, monkeypatch):
        """A refresh period above PROBE_STALE_AFTER reports a HEALTHY DB as
        degraded and then fails the deploy gate (review P2)."""
        import tortoise.hosted_api as ha_mod
        from tortoise.monitoring import PROBE_STALE_AFTER

        monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", "3600")
        assert _REAL_HEALTH_PROBE_INTERVAL() <= PROBE_STALE_AFTER / 2.0
        monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", "5")
        assert _REAL_HEALTH_PROBE_INTERVAL() == 5.0
        monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", "-3")
        assert _REAL_HEALTH_PROBE_INTERVAL() == ha_mod.HEALTH_PROBE_REFRESH_S

    def test_non_finite_health_probe_interval_falls_back_to_default(
            self, monkeypatch, caplog):
        """Round-2 review P2: ``float()`` accepts ``nan``/``inf`` and neither
        is caught by ``v <= 0`` (``nan <= 0`` is False) nor by the ``v > cap``
        clamp (``nan > cap`` is False). A nan period flows into
        ``asyncio.sleep(nan)``, which returns almost immediately — the refresher
        becomes a busy loop hammering the DB probe and the event loop; an
        infinite period means the probe never refreshes, so a healthy DB reads
        stale forever. Both must fall back to the default, at ERROR.
        """
        import logging

        import tortoise.hosted_api as ha_mod

        for raw in ("nan", "NaN", "inf", "Infinity", "-inf"):
            caplog.clear()
            monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", raw)
            with caplog.at_level(logging.ERROR, logger="tortoise.monitoring"):
                period = _REAL_HEALTH_PROBE_INTERVAL()
            assert period == ha_mod.HEALTH_PROBE_REFRESH_S, (raw, period)
            assert any(r.levelno >= logging.ERROR for r in caplog.records), raw

    def test_sub_floor_health_probe_interval_falls_back_to_default(
            self, monkeypatch, caplog):
        """Round-3 review P2: a finite but tiny period busy-loops the probe
        exactly as ``nan`` did — ``1e-9`` is ~50 generations/s, each spawning a
        daemon thread and issuing a DB round trip. The upper clamp was
        one-sided; a floor is required too."""
        import logging

        import tortoise.hosted_api as ha_mod

        for raw in ("1e-9", "0.001", "0.49"):
            caplog.clear()
            monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", raw)
            with caplog.at_level(logging.WARNING, logger="tortoise.monitoring"):
                period = _REAL_HEALTH_PROBE_INTERVAL()
            assert period == ha_mod.HEALTH_PROBE_REFRESH_S, (raw, period)
            assert any(r.levelno >= logging.WARNING for r in caplog.records), raw
        # At/above the floor is honoured.
        monkeypatch.setenv("TORTOISE_HEALTH_PROBE_INTERVAL", "0.5")
        assert _REAL_HEALTH_PROBE_INTERVAL() == 0.5

    def test_probe_connection_is_reused_not_rebuilt_per_call(self, monkeypatch):
        """The probe must own ONE bounded DB connection, not build+leak a
        fresh SDK on every check (the connection half of the #2850 leak).

        Round-2 review: the old form asserted ``calls["n"] == 1`` and raced a
        PROCESS-GLOBAL SDK cache — a leftover probe thread from a previous test
        can rebuild ``_probe_sdk`` (computing the PREVIOUS env key before our
        ``monkeypatch.setenv`` lands) after our reset, making the count 2 (green
        in the docker lane, red in the embedded one). ``HealthProbe.reset()``
        nulls its ``_worker`` handle, so the leftover thread cannot be joined.
        Fixed by counting only builds attributable to this test's own probe
        path, and by pinning ``_probe_sdk_key`` so no thread can compute a
        mismatching key. The autouse fixture also resets the SDK cache, not just
        the probe coordinators. #3446 moved the build off the caller's thread,
        so the count follows it onto the probe worker lane (see ``_factory``).
        """
        from unittest.mock import MagicMock

        import tortoise.hosted_api as ha_mod

        own_thread = threading.current_thread().name
        calls = {"all": 0, "own": 0, "probe_lane": 0}

        def _factory(*, namespace=None, graph_name=None):
            # Count builds by the LANE they run on. Leftover
            # ``tortoise-health-probe`` threads from earlier tests share the
            # process-global cache (and cannot be joined — ``HealthProbe.reset()``
            # drops its ``_worker`` handle), so the original test deliberately
            # counted only its OWN thread's builds. #3446 moved the build off
            # that thread and onto the shared probe worker, which made
            # ``calls["own"] <= 1`` structurally 0 — a VACUOUS guard. The
            # rewritten test asserts the thread move directly (``own == 0``)
            # and lets ``first_sdk is second_sdk`` carry the anti-rebuild check.
            calls["all"] += 1
            name = threading.current_thread().name
            if name == own_thread:
                calls["own"] += 1
            if name.startswith("tortoise-probe-worker"):
                calls["probe_lane"] += 1
            sdk = MagicMock()
            sdk._get_proj.return_value.g.query.return_value = MagicMock()
            return sdk

        monkeypatch.setattr(ha_mod, "_make_sdk", _factory)
        monkeypatch.setenv("TORTOISE_DB_PATH", "/tmp/tortoise-probe-reuse-test.db")
        # Also pin the cache key so a leftover thread cannot churn the cache
        # with a pre-setenv key while we hold the two handles we compare.
        monkeypatch.setattr(ha_mod, "_probe_sdk_key",
                            lambda: ("pinned", "reuse-test"))

        ha_mod._probe_sdk_reset()
        try:
            first = ha_mod._probe_db()
            first_sdk = ha_mod._PROBE_SDK_CACHE["sdk"]
            assert first_sdk is not None
            second = ha_mod._probe_db()
            second_sdk = ha_mod._PROBE_SDK_CACHE["sdk"]
        finally:
            ha_mod._probe_sdk_reset()

        assert first["ok"] is True and second["ok"] is True
        assert first_sdk is second_sdk, (
            "the probe rebuilt its connection between two consecutive checks")
        # #3446: the build must happen on the PROBE WORKER lane, not on this
        # test's thread. ``own == 0`` is the assertion that carries the weight:
        # it reds the moment the acquisition moves back inline. (It replaces
        # the old ``calls["own"] <= 1``, which became structurally 0 — and
        # therefore VACUOUS — as soon as the acquisition left this thread.)
        #
        # Deliberately NOT asserted here: an upper bound on ``probe_lane``. Every
        # leftover in-flight probe from an earlier test in this file builds on
        # that same shared lane, so a count is the flaky half — and it is also
        # redundant: a per-call rebuild is caught by ``first_sdk is
        # second_sdk`` above. ``>= 1`` is monotone, so it cannot flake.
        assert calls["probe_lane"] >= 1, (
            "no SDK build reached the probe worker lane — the acquisition did "
            "not run there")
        assert calls["own"] == 0, (
            "#3446: the SDK acquisition ran on the CALLER's thread — it must be "
            "handed to probe_db as acquire= and bounded on the probe worker")

    def test_health_security_returns_posture(self, client):
        r = client.get("/health/security")
        assert r.status_code == 200
        body = r.json()
        assert "pepper_configured" in body
        assert "internal_key_configured" in body
        assert body["hashing"] == "pbkdf2_hmac_sha256"
        assert "api_auth_enforced" in body
        assert isinstance(body["api_auth_enforced"], bool)


# ═══════════════════════════════════════════════════════════════════════════════
# #2850 / #2953 — liveness/readiness decouple + bind-before-boot-sweeps
# ═══════════════════════════════════════════════════════════════════════════════


def _free_tcp_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestLivenessDecouple:
    """#2850: the "am I alive?" answer must not share fate with the work."""

    def test_health_returns_instantly_with_a_saturated_shared_executor(self, monkeypatch):
        """THE regression test for the 2026-09-10 outage.

        ``/health`` used to be ``await asyncio.to_thread(_probe_db)`` — a
        submission to the event loop's DEFAULT ThreadPoolExecutor, shared with
        ~89 other ``to_thread`` call sites whose queue wait has NO timeout.
        Fill that pool with blocked DB calls and the pre-fix handler could not
        answer at all. The handler must now return from pure in-memory state,
        so a saturated pool is irrelevant to it.
        """
        import asyncio
        import concurrent.futures
        import threading
        import time

        import tortoise.hosted_api as ha_mod

        async def _run() -> tuple[float, dict]:
            loop = asyncio.get_running_loop()
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(pool)
            gate = threading.Event()
            # 8 submissions onto a 1-worker pool: 1 runs, 7 queue forever.
            for _ in range(8):
                loop.run_in_executor(None, gate.wait, 30)
            await asyncio.sleep(0.05)
            started = time.monotonic()
            try:
                body = await ha_mod.health()
            finally:
                gate.set()
                pool.shutdown(wait=False)
            return time.monotonic() - started, body

        elapsed, body = asyncio.run(_run())
        assert elapsed < 0.5, (
            f"/health took {elapsed:.2f}s behind a saturated shared executor — "
            "the handler is still doing a thread hand-off")
        assert body["status"] in ("ok", "degraded")
        assert "db" in body

    def test_health_probe_loop_refreshes_the_coordinator(self, monkeypatch):
        """The refresher is what keeps /health's memory honest — if it dies or
        stops, the DB verdict freezes (and goes stale → degraded). Run it for a
        couple of short cycles and prove it lands a fresh verdict with no
        request at all."""
        import asyncio
        import contextlib

        import tortoise.hosted_api as ha_mod

        calls = {"n": 0}

        def _probe():
            calls["n"] += 1
            return {"ok": True, "latency_ms": 0.5, "error": None}

        monkeypatch.setattr(ha_mod, "_probe_db", _probe)
        monkeypatch.setattr(ha_mod, "_health_probe_interval", lambda: 0.05)
        ha_mod._HEALTH_PROBE.reset()

        async def _run():
            task = asyncio.get_running_loop().create_task(ha_mod._health_probe_loop())
            await asyncio.sleep(0.4)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(_run())
        assert calls["n"] >= 1, "the refresher never probed"
        view = ha_mod._HEALTH_PROBE.snapshot()
        assert view["ok"] is True, view

    def test_health_probe_refresh_budget_tracks_the_resolved_interval(
            self, monkeypatch):
        """Round-4 review P2: the ``/health`` self-heal gate must equal the
        refresher's RESOLVED period, not the hardcoded ``HEALTH_PROBE_REFRESH_S``
        (10s). With an operator period in 0.5-15s, a frozen 10s gate let
        ``/health`` start a duplicate DB probe once per cycle while the
        refresher was still healthy."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setattr(ha_mod, "_health_probe_interval", lambda: 12.5)
        assert ha_mod._HEALTH_PROBE._refresh_budget_now() == 12.5, (
            "the /health self-heal gate is frozen at the hardcoded default, "
            "not the resolved refresher period")

    def test_health_shape_is_backwards_compatible(self, client):
        """The dashboard and the deploy workflow read this shape; the #2850
        fields are additive and status stays 200 either way."""
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert set(body) >= {"status", "db"}
        assert body["status"] in ("ok", "degraded")
        assert set(body["db"]) >= {"ok", "latency_ms", "error"}
        assert "loop_stale_ms" in body

    def test_health_reports_a_live_loop_heartbeat(self, client):
        """The lifespan arms the heartbeat, so a serving app reports a fresh
        loop (the whole point of the /healthz signal)."""
        import tortoise.monitoring as monitoring

        body = client.get("/health").json()
        assert body["loop_stale_ms"] is not None
        assert body["loop_stale_ms"] < monitoring.LOOP_STALE_AFTER * 1000

    def test_lifespan_starts_the_dedicated_healthz_listener(self, client):
        """#2850 item 4: the app start-up must bind the dedicated port, and it
        must answer 200 while the loop is healthy."""
        import urllib.request

        import tortoise.hosted_api as ha_mod

        server = getattr(ha_mod.app.state, "_healthz_server", None)
        assert server is not None, "lifespan did not start the /healthz listener"
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            assert r.status == 200
            payload = r.read()
        assert b"\"status\": \"ok\"" in payload or b'"status":"ok"' in payload

    def test_a_RE_ENTERED_lifespan_does_not_inherit_the_process_age(self, monkeypatch):
        """#12630: the never-produced bound dates THIS instance's probe, not the
        process's age — so a lifespan entered minutes into the process answers 200.

        `_HEALTH_PROBE.reset()` runs on every lifespan entry and starts a new
        "has a result been produced yet" waiting period, but the bound that
        judges that period read `_HEALTH_PROBE_EPOCH_MONOTONIC` (then named
        `_PROCESS_BOOT_MONOTONIC`), which was set once at
        module import and never re-based. A second lifespan (an in-process app
        instance, a `TestClient` reuse, a re-entered lifespan) therefore had the
        PROCESS's age as its window age, so the 120 s bound was already blown the
        moment it was evaluated: `probe-never-produced-a-result` -> `failed` ->
        `503 data-plane-failed` through a perfectly healthy boot.

        That is not hypothetical — it is a REQUIRED red. `test-slow` is in
        `python-ci-gate`'s `needs:`, and `test_hosted_api.py` runs late enough in
        a slow shard that the process has long crossed 120 s by the time this
        file's listener is polled, so the shard reds on a tree that is fine
        (measured: PR #12732's run 43620217070, job `test-slow (c)`, 1 failed /
        844 passed — this test's sibling above, and nothing from the diff).

        THE MUTANT is the aging below: age the epoch past the bound and enter a
        fresh lifespan. Nothing else is needed to reproduce the 503, so removing
        the re-base in `_lifespan` turns this test RED.

        ⛔ THE PROBE IS BLOCKED ON PURPOSE, and the no-result REASON is asserted
        (review P2). Leaving the real probe running made the guard a ~40 ms race:
        when the request beat the refresher's first probe the verdict rode the
        epoch arm, but when the probe landed `ok: true` first the verdict was
        `healthy` and the test passed **with or without** the re-base — a green
        for the wrong reason. The blocked probe returns only when the test
        releases it, so inside the sub-second assertion window the verdict can
        only be `unknown` / `no-probe-result-yet`, and the epoch bound is the term
        that answers. Nothing here depends on the 30 s stale window, which is what
        would otherwise hand the verdict a completed result.
        """
        import json
        import urllib.error
        import urllib.request

        from fastapi import FastAPI

        import tortoise.hosted_api as ha_mod
        import tortoise.monitoring as monitoring

        def _get(port: int) -> tuple[int, dict]:
            """Read /healthz, keeping the BODY on a 503.

            `urlopen` raises for 5xx, so the status assert alone would leave the
            reason the test exists to report unprinted (review P2: the mutant's
            output was a bare `HTTPError` traceback with no diagnostic).
            """
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        release = threading.Event()

        def _blocked_probe() -> dict:
            # Returns only when THIS TEST releases it, so no result can exist while
            # the assertions run. Without this the request can beat the refresher's
            # first probe by ~40 ms and the test would pass with or without the
            # re-base — the vacuity this pin exists to remove. (`HealthProbe.run()`
            # is hard-bounded, so nothing waits on this thread; it is a daemon and
            # the `finally` below releases it.)
            release.wait(300)
            return {"ok": True, "observed": True, "latency_ms": 0.0,
                    "error": None}

        # Keep the boot cheap and deterministic: the sweeps are not this test's
        # subject, and the in-process stall self-kill must never fire here.
        monkeypatch.setattr(ha_mod, "_sweep_events", lambda: None)
        monkeypatch.setattr(ha_mod, "_purge_deleted_orgs", lambda: None)
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "0")
        monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", str(_free_tcp_port()))

        app_under_test = FastAPI(lifespan=ha_mod._lifespan)
        try:
            with _verdict_client(app_under_test):
                pass  # the first lifespan: the app instance the process boots with

            # Now make the PROCESS look old — a `test-slow` shard that reaches
            # this file ~6 minutes in. `_HEALTH_PROBE_EPOCH_MONOTONIC` is the
            # datum the bound reads, so aging it IS the state the shard produces;
            # the re-base in the re-entered lifespan is what must discard it.
            monkeypatch.setattr(
                ha_mod, "_HEALTH_PROBE_EPOCH_MONOTONIC",
                time.monotonic() - (ha_mod._health_probe_never_produced_bound_s()
                                    + 280.0))
            monkeypatch.setattr(ha_mod, "_probe_db", _blocked_probe)

            with _verdict_client(app_under_test):  # the RE-ENTERED lifespan
                server = getattr(app_under_test.state, "_healthz_server", None)
                assert server is not None, (
                    "lifespan did not start the /healthz listener")
                status, body = _get(server.server_address[1])
                # Assert the REASON, not just the status: a `healthy` verdict
                # would mean the probe answered and this test proved nothing.
                assert body["dataplane"]["state"] == "unknown", body
                assert body["dataplane"]["detail"]["reason"] == \
                    "no-probe-result-yet", body
                assert status == 200, (
                    f"a re-entered lifespan answered {status} on a healthy boot — "
                    f"the never-produced bound inherited the PROCESS's age "
                    f"instead of this instance's probe reset: {body}")
                assert body["status"] == "ok", body
        finally:
            release.set()
            monitoring.stop_health_listener(
                getattr(app_under_test.state, "_healthz_server", None))


class TestBootOrder:
    """#2953: uvicorn binds the listening socket only AFTER
    ``lifespan.startup()`` returns, so nothing in the startup half may await
    real work — the boot sweeps used to."""

    def test_port_accepts_connections_while_boot_sweeps_block(self, monkeypatch):
        """The regression test for #2953.

        Patch the event sweep to block on an event. Pre-fix, ``_lifespan``
        awaited it during startup, so ``loop.create_server`` was never reached
        and the machine accepted NOTHING for the sweep's whole duration (every
        deploy and restart). Post-fix the sweep runs as a background task: the
        socket is already bound while the sweep is still blocked inside.
        """
        import socket
        import threading
        import time

        import uvicorn
        from fastapi import FastAPI

        import tortoise.hosted_api as ha_mod

        entered = threading.Event()
        release = threading.Event()

        def _blocking_sweep() -> None:
            entered.set()
            release.wait(60)

        monkeypatch.setattr(ha_mod, "_sweep_events", _blocking_sweep)
        monkeypatch.setattr(ha_mod, '_purge_deleted_orgs', lambda: None)
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "0")
        monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", str(_free_tcp_port()))

        # A bare app wired to the REAL lifespan: this test is about startup
        # ordering, not about any route.
        app_under_test = FastAPI(lifespan=ha_mod._lifespan)
        server = uvicorn.Server(uvicorn.Config(
            app_under_test, host="127.0.0.1", port=0, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            port = None
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if server.started and server.servers:
                    port = server.servers[0].sockets[0].getsockname()[1]
                    break
                time.sleep(0.05)
            assert port is not None, "server never started"
            with socket.create_connection(("127.0.0.1", port), timeout=2.0):
                pass  # bound AND accepting while the sweep is still blocked
            # The listener the lifespan started is on app_under_test.state.
            assert app_under_test.state._healthz_server is not None
            wait_until = time.monotonic() + 5.0
            while not entered.is_set() and time.monotonic() < wait_until:
                time.sleep(0.02)
            assert entered.is_set(), (
                "the boot sweep never ran — the assertion above is vacuous")
            assert not release.is_set(), (
                "the sweep finished before we connected — cannot distinguish "
                "blocking startup from a background task")
        finally:
            # Shut down WITHOUT releasing the sweep: the lifecycle must not
            # wait for a blocked sweep thread (cancellation is delivered at the
            # await, the abandoned worker keeps running as a daemon).
            server.should_exit = True
            thread.join(timeout=20)
            shutdown_was_prompt = not thread.is_alive()
            release.set()
            import tortoise.monitoring as monitoring

            monitoring.stop_health_listener(
                getattr(app_under_test.state, "_healthz_server", None))
        assert shutdown_was_prompt, "shutdown hung on the blocked boot sweep"


# ═══════════════════════════════════════════════════════════════════════════════
# Build/version surface (#2208)
# ═══════════════════════════════════════════════════════════════════════════════

class TestVersionEndpoint:
    """GET /v1/version — public version/sha surface so clients (and the
    onboarding instructions — not a skill, #4365) can detect an outdated
    server before authenticating.
    """

    def test_version_returns_package_version(self, client):
        import tortoise

        r = client.get("/v1/version")
        assert r.status_code == 200
        body = r.json()
        assert body["version"] == tortoise.__version__
        assert "commit_sha" in body
        # #2208 review F5: openapi info.version must mirror the package
        # version (was a stale hardcoded "0.1.0") — pin it so drift fails loud.
        assert app.version == tortoise.__version__

    def test_version_is_public_no_auth(self, unauth_client):
        """Skew detection must work BEFORE auth — no Authorization header."""
        r = unauth_client.get("/v1/version")
        assert r.status_code == 200
        body = r.json()
        assert body["version"]

    def test_version_commit_sha_reads_env(self, client, monkeypatch):
        """commit_sha mirrors the deploy-time TORTOISE_GIT_SHA (baked by
        deploy-hosted.yml); None when no deploy pipeline set it."""
        monkeypatch.setenv("TORTOISE_GIT_SHA", "16075c8f2ff182b44614d6a83dc4d92933ae70db")
        r = client.get("/v1/version")
        assert r.status_code == 200
        assert r.json()["commit_sha"] == "16075c8f2ff182b44614d6a83dc4d92933ae70db"

        monkeypatch.delenv("TORTOISE_GIT_SHA")
        r = client.get("/v1/version")
        assert r.status_code == 200
        assert r.json()["commit_sha"] is None

    def test_version_commit_sha_blank_env_is_null(self, client, monkeypatch):
        """An empty (not unset) TORTOISE_GIT_SHA must not leak as "" — null."""
        monkeypatch.setenv("TORTOISE_GIT_SHA", "")
        r = client.get("/v1/version")
        assert r.status_code == 200
        assert r.json()["commit_sha"] is None


# ═══════════════════════════════════════════════════════════════════════════════
# Auth Matrix
# ═══════════════════════════════════════════════════════════════════════════════


class TestAuthMatrix:
    """Authorization rejection for missing/invalid tokens."""

    def test_missing_auth_header_returns_401(self, unauth_client):
        r = unauth_client.get("/v1/points")
        assert r.status_code == 401
        assert "Missing Authorization header" in r.text

    def test_empty_bearer_returns_401(self, unauth_client):
        r = unauth_client.get("/v1/points", headers={"Authorization": "Bearer "})
        assert r.status_code == 401
        assert "Invalid API key format" in r.text

    def test_wrong_prefix_returns_401(self, unauth_client):
        r = unauth_client.get(
            "/v1/points", headers={"Authorization": "Token abc123"}
        )
        assert r.status_code == 401
        assert "Authorization header must use Bearer scheme" in r.text

    def test_invalid_api_key_returns_401(self, unauth_client):
        r = unauth_client.get(
            "/v1/points",
            headers={"Authorization": "Bearer tt_invalid_key_0000000000000000"},
        )
        assert r.status_code == 401
        assert "Invalid API key" in r.text

    def test_auth_required_for_team_info(self, unauth_client):
        r = unauth_client.get("/v1/team")
        assert r.status_code == 401

    def test_auth_required_for_create_point(self, unauth_client):
        r = unauth_client.post("/v1/points", json={"content": "test"})
        assert r.status_code == 401

    def test_auth_required_for_create_key(self, unauth_client):
        r = unauth_client.post("/v1/team/keys")
        assert r.status_code == 401

    def test_auth_required_for_list_keys(self, unauth_client):
        r = unauth_client.get("/v1/team/keys")
        assert r.status_code == 401

    def test_auth_required_for__capture_session(self, unauth_client):
        r = unauth_client.post(
            "/v1/sessions",
            json={"conversation": [{"role": "user", "content": "hello"}]},
        )
        assert r.status_code == 401

    def test_auth_required_for_list_sessions(self, unauth_client):
        r = unauth_client.get("/v1/sessions")
        assert r.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# Auth — last_used_at tracking (#685)
# ═══════════════════════════════════════════════════════════════════════════════


class TestLastUsedAtTracking:
    """API key last_used_at is set on successful authentication."""

    def test_last_used_at_set_on_successful_auth(self):
        """#685: get_current_org updates key.last_used_at on valid auth."""
        import asyncio  # noqa: I001
        from unittest.mock import MagicMock
        from tortoise.auth import hash_api_key
        from tortoise.hosted_api import _make_sdk, get_current_org

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                sdk = _make_sdk(namespace="registry")

                # Seed a Team node (get_current_org queries Team after auth)
                sdk._get_registry().query(
                    "CREATE (t:Team {id: $id, tier: 'free'})",
                    params={"id": "test-team-lua"},
                )

                # Create a valid API key and hash it
                key_token = "tt_testkey_last_used_at_000000001"
                key_hash = hash_api_key(key_token)
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: $id, org_id: $tid, "
                    "key_hash: $kh, key_prefix: $kp, created_by: $cb})",
                    params={
                        "id": "test-key-lua",
                        "tid": "test-team-lua",
                        "kh": key_hash,
                        "kp": key_token[:10],
                        "cb": "test",
                    },
                )

                # Build a mock request with the valid key
                request = MagicMock()
                request.url.path = "/v1/points"
                request.headers = {"Authorization": f"Bearer {key_token}"}
                request.state = MagicMock()

                result = asyncio.run(get_current_org(request))

                assert result["org_id"] == "test-team-lua"
                assert result["key_id"] == "test-key-lua"

                # Verify last_used_at was written — a parseable recent ISO-8601
                # timestamp (not just any non-null value)
                from datetime import datetime, timezone
                row = sdk._get_registry().query(
                    "MATCH (k:APIKey {id: $id}) RETURN k.last_used_at",
                    params={"id": "test-key-lua"},
                ).result_set
                assert len(row) == 1
                assert row[0][0] is not None, \
                    "last_used_at should be set after successful auth"
                last_used = datetime.fromisoformat(row[0][0])
                assert last_used.tzinfo is not None, "last_used_at must be timezone-aware"
                age = datetime.now(timezone.utc) - last_used  # noqa: UP017
                assert age.total_seconds() < 30, \
                    f"last_used_at should be recent, got {row[0][0]}"
            finally:
                _restore_tortoise_sdk_init(_orig_init)

    def test_get_current_org_carries_backup_enabled(self):
        """#3376: the registry key lane exposes the org's ``backup_enabled``
        so /v1/team can answer "are backups even on for this team?". A legacy
        Team node with no property resolves None — the client keeps the
        NEUTRAL empty copy rather than fabricating a disabled state."""
        import asyncio  # noqa: I001
        from unittest.mock import MagicMock
        from tortoise.auth import hash_api_key
        from tortoise.hosted_api import _make_sdk, get_current_org

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                sdk = _make_sdk(namespace="registry")
                for tid, token, enabled in (
                        ("pro-backed", "tt_pro_backed_key_000000001", True),
                        ("legacy-no-flag", "tt_legacy_no_flag_key_000001", None)):
                    props = f", backup_enabled: {str(enabled).lower()}" if enabled is not None else ""
                    sdk._get_registry().query(
                        f"CREATE (t:Team {{id: $id, tier: 'pro'{props}}})",
                        params={"id": tid},
                    )
                    sdk._get_registry().query(
                        "CREATE (k:APIKey {id: $id, org_id: $tid, "
                        "key_hash: $kh, key_prefix: $kp, created_by: $cb})",
                        params={"id": f"key-{tid}", "tid": tid,
                                "kh": hash_api_key(token),
                                "kp": token[:10], "cb": "test"},
                    )
                    request = MagicMock()
                    request.url.path = "/v1/team"
                    request.headers = {"Authorization": f"Bearer {token}"}
                    request.state = MagicMock()
                    result = asyncio.run(get_current_org(request))
                    assert result["org_id"] == tid
                    assert result["backup_enabled"] is enabled, (
                        f"{tid}: expected backup_enabled={enabled!r}, "
                        f"got {result.get('backup_enabled')!r}")
            finally:
                _restore_tortoise_sdk_init(_orig_init)

    def test_get_current_team_returns_c1_tenancy_fields(self):
        """C1 (#2110): the registry resolve path returns graph scope + scopes +
        legacy class + delegation (parity with resolve_api_key). Legacy key
        (no props) → graph_id None, scopes [], legacy_full_access True;
        minted key → scopes + deleg=0, not legacy."""
        import asyncio  # noqa: I001
        from unittest.mock import MagicMock
        from tortoise.auth import hash_api_key
        from tortoise.hosted_api import _make_sdk, get_current_org

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                sdk = _make_sdk(namespace="registry")
                sdk._get_registry().query(
                    "CREATE (t:Team {id: $id, tier: 'free', "
                    "graph_name: 'team_legacy-team'})",
                    params={"id": "legacy-team"},
                )
                # Legacy key: no tenancy props (pre-C1 node)
                legacy_token = "tt_legacy_key_c1_000000001"
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: $id, org_id: $tid, "
                    "key_hash: $kh, key_prefix: $kp, created_by: $cb})",
                    params={
                        "id": "legacy-key", "tid": "legacy-team",
                        "kh": hash_api_key(legacy_token),
                        "kp": legacy_token[:10], "cb": "test",
                    },
                )
                request = MagicMock()
                request.url.path = "/v1/points"
                request.headers = {
                    "Authorization": f"Bearer {legacy_token}"}
                request.state = MagicMock()
                result = asyncio.run(get_current_org(request))
                assert result["org_id"] == "legacy-team"
                assert result["graph_id"] is None
                assert result["graph_namespace"] == "team_legacy-team"  # default
                assert result["scopes"] == []
                assert result["legacy_full_access"] is True
                assert result["delegation_depth"] is None
                assert result["created_by_key_id"] is None

                # Minted key: scopes + deleg=0 → NOT legacy
                #
                # #8694: the child's LINEAGE must resolve — a delegated key is
                # only as live as the key that minted it, so the parent it
                # names is a real node here. A dangling `created_by_key_id` is
                # not a shape the mint can produce (the value is the minting
                # caller's id) and now fails closed at resolution.
                minted_token = "tt_minted_key_c1_000000001"
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: 'parent-key', "
                    "org_id: 'legacy-team', created_by: 'test'})",
                )
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: $id, org_id: $tid, "
                    "key_hash: $kh, key_prefix: $kp, created_by: $cb, "
                    "graph_id: 'g_abc123def4567890', "
                    "scopes: ['graphs:read', 'graphs:write'], "
                    "delegation_depth: 0, "
                    "created_by_key_id: 'parent-key'})",
                    params={
                        "id": "minted-key", "tid": "legacy-team",
                        "kh": hash_api_key(minted_token),
                        "kp": minted_token[:10], "cb": "test",
                    },
                )
                sdk._get_registry().query(
                    "CREATE (g:Graph {id: 'g_abc123def4567890', "
                    "org_id: 'legacy-team', name: 'prod', "
                    "kind: 'custom', namespace: 'team_legacy-team_g_g_abc123def4567890'})",
                )
                request.headers = {
                    "Authorization": f"Bearer {minted_token}"}
                result2 = asyncio.run(get_current_org(request))
                assert result2["graph_id"] == "g_abc123def4567890"
                assert result2["graph_namespace"] == \
                    "team_legacy-team_g_g_abc123def4567890"
                assert result2["scopes"] == ["graphs:read", "graphs:write"]
                assert result2["legacy_full_access"] is False
                assert result2["delegation_depth"] == 0
                assert result2["created_by_key_id"] == "parent-key"

                # Graph-bound key whose node is missing → fail-closed None
                # (never widen onto the default graph; security review P1)
                orphan_token = "tt_orphan_key_c1_000000001"
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: $id, org_id: $tid, "
                    "key_hash: $kh, key_prefix: $kp, created_by: $cb, "
                    "graph_id: 'g_ghost000000000000', delegation_depth: 0})",
                    params={
                        "id": "orphan-key", "tid": "legacy-team",
                        "kh": hash_api_key(orphan_token),
                        "kp": orphan_token[:10], "cb": "test",
                    },
                )
                request.headers = {
                    "Authorization": f"Bearer {orphan_token}"}
                result3 = asyncio.run(get_current_org(request))
                assert result3["graph_id"] == "g_ghost000000000000"
                assert result3["graph_namespace"] is None  # fail-closed
                assert result3["legacy_full_access"] is False

                # provision_tenant-shaped Team node (NO graph_name prop):
                # team-wide key falls back to org_{org_id} convention
                sdk._get_registry().query(
                    "CREATE (t:Team {id: 'pt-team', tier: 'free'})",
                )
                pt_token = "tt_pt_key_c1_000000000001"
                sdk._get_registry().query(
                    "CREATE (k:APIKey {id: 'pt-key', org_id: 'pt-team', "
                    "key_hash: $kh, key_prefix: $kp, created_by: 'x'})",
                    params={"kh": hash_api_key(pt_token), "kp": pt_token[:10]},
                )
                request.headers = {"Authorization": f"Bearer {pt_token}"}
                result4 = asyncio.run(get_current_org(request))
                assert result4["graph_namespace"] == "org_pt-team"  # derived
            finally:
                _restore_tortoise_sdk_init(_orig_init)


# ═══════════════════════════════════════════════════════════════════════════════
# Points Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


class TestPointsCreate:
    """POST /v1/points — create a Point."""

    def test_create_point_returns_expected_shape(self, client):
        r = client.post("/v1/points", json={"content": "hello world"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "id" in body
        assert body["content"] == "hello world"
        assert body["kind"] == "statement"

    def test_create_point_enqueues_dream(self, client, monkeypatch):
        """#85: create_point triggers the per-tenant dream queue.

        #2850: this used to read ``_DREAM_QUEUES`` from the TEST thread right
        after the request while the worker's debounce (``_DREAM_DEBOUNCE_S``)
        drains and evicts that same queue on the LOOP thread. The assertion
        only passes when the response is delivered inside that window, and the
        window is lost deterministically once boot maintenance shares the GIL
        with the worker's blocking ``sdk.dream()`` — which is now the normal
        case, because the #2953 boot sweeps no longer run before the bind.
        Spy on the enqueue instead: the call site is what this test is about,
        it is recorded synchronously inside the request, and it pins the
        PAYLOAD (the new point's id as the dirty root) — so the assertion no
        longer depends on cross-thread timing and covers strictly more.
        """
        import tortoise.hosted_api as ha

        calls: list[tuple[str, list[str]]] = []
        real_enqueue = ha._enqueue_dream

        def _spy(org_id, dirty_roots, **kwargs):
            calls.append((org_id, list(dirty_roots)))
            return real_enqueue(org_id, dirty_roots, **kwargs)

        monkeypatch.setattr(ha, "_enqueue_dream", _spy)
        # Fresh queue state for this test.
        ha._DREAM_QUEUES.pop(TEST_ORG_ID, None)
        r = client.post("/v1/points", json={"content": "dream trigger"})
        assert r.status_code == 200, r.text
        assert [c[0] for c in calls] == [TEST_ORG_ID]
        assert calls[0][1] == [r.json()["id"]], \
            "the created point must be the enqueued dirty root"

    def test_create_point_carries_the_org_wide_default_tenant_to_the_dream(
            self, client, monkeypatch):
        """#10025 review F2: an ORG-WIDE key's dream records are NAMED, not refused.

        The dream pass opens its own SDK, so the enqueueing request has to carry
        the record tenant across the queue. The call site gated that carry on
        `graph_namespace`, i.e. on `org["graph_id"]` — and an org-wide API KEY
        (the shape the issue measured on all 128 production keys) has none, so
        nothing was carried and every `ConfidenceChanged` the pass emitted was
        refused `no_tenant`, silently, while two docstrings claimed otherwise.

        Route level on purpose: the resolver's own shape table is pinned in
        `test_10025_graph_identity.py`; this pins the WIRE — that the point-write
        handler hands the resolved tenant to `_enqueue_dream` for the org-wide
        credential instead of `None`. `_resolve_record_tenant` is stubbed so the
        assertion is about the call site, not about whether this host has
        Supabase configured.

        ⛔ This test must leave the PROCESS-GLOBAL dream state exactly as it
        found it (`_DREAM_QUEUES` / `_DREAM_RECORD_TENANTS` / `_DREAM_TASKS`) and
        must not start a drain. Both were #10027 CI reds at `96f6d91a1` (job
        121608127165):

        * the first shape POPPED `_DREAM_TASKS[org]` and cancelled it. That dict
          is shared by every test in the session, so the entry is usually a
          PREVIOUS test's task whose loop is already closed — `Task.cancel()`
          schedules a callback on that loop and raises `RuntimeError: Event loop
          is closed`, out of this test's `finally`.
        * calling the real `_enqueue_dream` with real roots SPAWNS
          `_dream_worker` on this test's loop; the worker wakes after the
          fixture has closed that loop and popped `TORTOISE_DB_PATH`, so its
          `_make_sdk` re-mints the keepalive anchor for a path no later test
          expects (#1950 class) and the session reads a stale, empty graph.

        So the spy calls the real `_enqueue_dream` with `dirty_roots=[]` — its
        documented no-op early return — which still proves the real signature
        accepts what the route passes, while enqueuing nothing. The carry
        itself (the queue key and `_DREAM_RECORD_TENANTS`) is pinned by
        `test_9078_record_written_by_production_path.py::test_the_dream_drain_
        carries_the_enqueueing_requests_tenant`, which runs on a loop of its own
        and cancels its own tasks.
        """
        import tortoise.hosted_api as ha

        row = "g_0123456789abcdef"
        monkeypatch.setattr(ha, "_resolve_record_tenant",
                            lambda org: (org["org_id"], row))
        app.dependency_overrides[get_current_org] = lambda: dict(
            TEST_TEAM, default_graph_id=row)

        # What the SESSION already had, so this test can put it back: these are
        # process globals shared with every other test in the run.
        _preexisting = (dict(ha._DREAM_TASKS), dict(ha._DREAM_RECORD_TENANTS),
                        dict(ha._DREAM_QUEUES))

        # A PEER test's abandoned drain, in the exact shape CI had it: a task
        # whose event loop is already CLOSED (a previous test's TestClient
        # portal, torn down with the task still pending). `cancel()` on such a
        # task schedules a callback on that dead loop and raises — the measured
        # #10027 red, `RuntimeError: Event loop is closed`. Modelled rather than
        # built from a real dead loop so the pin adds no `Task was destroyed but
        # it is pending` / `coroutine was never awaited` noise of its own.
        class _TaskOnAClosedLoop:
            def cancel(self) -> None:
                raise RuntimeError("Event loop is closed")

            def done(self) -> bool:
                return False

            def cancelled(self) -> bool:
                return False

        stale_task = _TaskOnAClosedLoop()
        ha._DREAM_TASKS[TEST_ORG_ID] = stale_task

        before = (dict(ha._DREAM_TASKS), dict(ha._DREAM_RECORD_TENANTS),
                  dict(ha._DREAM_QUEUES))
        seen: list[dict] = []
        real_enqueue = ha._enqueue_dream

        def _spy(org_id, dirty_roots, **kwargs):
            seen.append(kwargs)
            # No-op path on purpose (see the docstring): the real function,
            # the real kwargs, and NO drain spawned for this test to leak.
            return real_enqueue(org_id, [], **kwargs)

        monkeypatch.setattr(ha, "_enqueue_dream", _spy)
        try:
            r = client.post("/v1/points",
                            json={"content": "org-wide dream tenant"})
            assert r.status_code == 200, r.text

            after = (dict(ha._DREAM_TASKS), dict(ha._DREAM_RECORD_TENANTS),
                     dict(ha._DREAM_QUEUES))
            assert after == before, (
                "the point-write route left PROCESS-GLOBAL dream state behind; "
                "a later test in this session then drains it (or cancels a task "
                "on a closed loop) — see #10027 CI reds: "
                f"tasks/tenants/queues {before} -> {after}")
            assert ha._DREAM_TASKS.get(TEST_ORG_ID) is stale_task, (
                "a peer test's queued drain was dropped or replaced — "
                f"{ha._DREAM_TASKS.get(TEST_ORG_ID)!r}")
            assert not stale_task.cancelled(), (
                "this test cancelled a task it did not create; on a closed "
                "loop that raises `RuntimeError: Event loop is closed` "
                "(#10027 CI red)")
        finally:
            # Put the session's own state back (in place — these mappings are
            # module globals other tests hold references to).
            # `strict=True`: `_preexisting` is built from the same three
            # mappings, so a length mismatch is a bug in THIS test's snapshot,
            # not a state both sides are allowed to disagree on — truncation
            # here would silently leave one global unrestored (B905).
            for _mapping, _snapshot in zip(
                    (ha._DREAM_TASKS, ha._DREAM_RECORD_TENANTS,
                     ha._DREAM_QUEUES), _preexisting, strict=True):
                _mapping.clear()
                _mapping.update(_snapshot)

        assert len(seen) == 1, seen
        # The org-wide key rides the ORG-KEYED drain, whose SDK
        # (`_open_sdk` → `_make_sdk(namespace=org_id)`) opens the same graph
        # `_data_sdk` opened for this request — so carrying the default tenant
        # names the graph the pass actually writes.
        assert seen[0].get("graph_namespace") is None, seen[0]
        assert seen[0].get("record_tenant") == (TEST_ORG_ID, row), (
            "an org-wide API key's dream pass is left unnamed, so every record "
            "it emits is refused `no_tenant` on the default graph #10025 gave "
            f"an id: {seen[0]}")

    def test_create_point_with_explicit_kind(self, client):
        r = client.post(
            "/v1/points", json={"content": "a decision", "kind": "decision"}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["kind"] == "decision"

    def test_create_point_with_kind_observation(self, client):
        r = client.post(
            "/v1/points",
            json={"content": "tagged point", "kind": "observation", "tags": ["test-tag"]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["kind"] == "observation"

    def test_create_point_with_tags(self, client):
        r = client.post(
            "/v1/points",
            json={"content": "tagged", "tags": ["alpha", "beta"]},
        )
        assert r.status_code == 200, r.text

    def test_create_point_with_all_allowed_kinds(self, client):
        # Ontology v3.1 §5 core vocabulary (#7881) — not just the old 5.
        allowed = {"statement", "decision", "evidence", "observation", "hypothesis",
                   "vision", "strategy", "plan", "goal", "target"}
        for kind in sorted(allowed):
            r = client.post(
                "/v1/points",
                json={"content": f"test {kind}", "kind": kind},
            )
            assert r.status_code == 200, f"kind={kind}: {r.text}"
            assert r.json()["kind"] == kind

    def test_create_point_rejects_invalid_kind(self, client):
        r = client.post(
            "/v1/points",
            json={"content": "bad kind", "kind": "invalid_kind_xyz"},
        )
        assert r.status_code == 422, r.text

    def test_create_point_rejects_empty_content(self, client):
        r = client.post("/v1/points", json={"content": ""})
        assert r.status_code == 422, r.text

    def test_create_point_rejects_content_too_long(self, client):
        r = client.post("/v1/points", json={"content": "x" * 10001})
        assert r.status_code == 422, r.text

    def test_create_point_content_at_max_length(self, client):
        r = client.post("/v1/points", json={"content": "x" * 10000})
        assert r.status_code == 200, r.text


class TestPointsCreateConfidenceAndAuthor:
    """#4032: `confidence` / `authoredBy` were dropped at the REST boundary.

    `CreatePointRequest` declared neither field, so pydantic's default
    ``extra='ignore'`` discarded them and the route never forwarded them to
    ``sdk.create_point`` — the write reported ``ok`` while BOTH fields were
    lost. The wire names are not invented here: the hosted client
    (agent-infra ``scripts/tortoise-memory.mjs``) sends exactly these on
    ``write-points`` / ``write-claim``, and the in-repo Python client
    (``tortoise_client.write_claim``) already persists them through
    ``sdk.create_point``. Each test below pins one half of the contract: the
    value is STORED, or the request is ANSWERED with a 4xx — never a success
    that silently discards it.
    """

    def _read_point(self, client, point_id: str) -> dict:
        r = client.get(f"/v1/points/{point_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def test_confidence_and_authoredBy_persist(self, client):
        r = client.post(
            "/v1/points",
            json={
                "content": "confidence round trip",
                "kind": "hypothesis",
                "confidence": 0.8,
                "authoredBy": "research-skill",
            },
        )
        assert r.status_code == 200, r.text
        props = self._read_point(client, r.json()["id"])
        assert props.get("confidence") == 0.8, props
        assert props.get("authoredBy") == "research-skill", props

    def test_confidence_zero_persists_not_dropped(self, client):
        # 0.0 is FALSY — a truthiness guard at the boundary would drop it.
        # The client's `is not None` guards are exactly what this pins.
        r = client.post(
            "/v1/points",
            json={"content": "zero confidence", "kind": "hypothesis", "confidence": 0.0},
        )
        assert r.status_code == 200, r.text
        props = self._read_point(client, r.json()["id"])
        assert props.get("confidence") == 0.0, props

    def test_out_of_range_confidence_is_rejected_not_dropped(self, client):
        # A value the store cannot hold must be ANSWERED (422), not silently
        # discarded while the write reports ok.
        r = client.post(
            "/v1/points",
            json={"content": "bad confidence", "kind": "statement", "confidence": 5},
        )
        assert r.status_code == 422, r.text

    def test_absent_extras_do_not_write_null_props(self, client):
        # The fix must ADD props only when supplied — never stamp nulls onto
        # a point that did not ask for them (a null confidence would look
        # "recorded" to a reader).
        r = client.post("/v1/points", json={"content": "no extras", "kind": "statement"})
        assert r.status_code == 200, r.text
        props = self._read_point(client, r.json()["id"])
        assert "confidence" not in props, props
        assert "authoredBy" not in props, props

    def test_credibility_calibrates_the_point(self, client):
        # #1088: the REST write surface can AUTHOR a baseline — the same
        # capability the MCP `tortoise_create_point` tool has. Without it a
        # live write can never be made EP-able through this endpoint (the
        # fail-closed calibration gate makes `/v1/dream` refuse it).
        r = client.post(
            "/v1/points",
            json={"content": "credibility round trip", "kind": "statement",
                  "credibility": "gold"},
        )
        assert r.status_code == 200, r.text
        props = self._read_point(client, r.json()["id"])
        assert props.get("baseline_set") is True, props
        # An author-stated baseline carries the CONTRACT source token — a
        # mere `!= "system-default"` would pass for a null or garbage value.
        from tortoise.sdk import BASELINE_SOURCE_SET_BY_AUTHOR
        assert props.get("baseline_source") == BASELINE_SOURCE_SET_BY_AUTHOR, props

    def test_credibility_on_a_dedup_hit_calibrates_the_point(self, client):
        # #7980: the dedup hit used to log-and-drop the authored prior, so the
        # retry returned 200 with the point still uncalibrated — and an
        # uncalibrated live point makes the fail-closed #344/#1157 gate refuse
        # the whole graph for `/v1/dream`. `dedup` must be named on this
        # surface (it defaults False here); on self-host the same exposure is
        # the default path.
        body = {"content": "hosted dedup-hit credibility",
                "kind": "statement", "dedup": True}
        first = client.post("/v1/points", json=body)
        assert first.status_code == 200, first.text
        pid = first.json()["id"]
        assert not self._read_point(client, pid).get("baseline_set")
        second = client.post("/v1/points", json={**body, "credibility": "gold"})
        assert second.status_code == 200, second.text
        assert second.json()["id"] == pid, "must dedup, not duplicate"
        props = self._read_point(client, pid)
        assert props.get("baseline_set") is True, props
        from tortoise.sdk import BASELINE_SOURCE_SET_BY_AUTHOR
        assert props.get("baseline_source") == BASELINE_SOURCE_SET_BY_AUTHOR, props
        # #398 (owner ruling 2026-10-12): the declared word is ONE weak evidence
        # body, not the ladder prior it names (gold ⇒ 10.0 was superseded), and
        # it is kept as the `credibility` label so a real source can later
        # displace it. This test previously passed only because the dedup-hit
        # path wrote the word's ladder prior and no label (the defect).
        from tortoise.source_credibility import AUTHOR_ASSERTION_WEAK_PC
        assert props.get("credibility") == "T0", props
        assert props.get("ep_alpha") == 1.0 + AUTHOR_ASSERTION_WEAK_PC, props

    def test_bad_credibility_is_rejected_not_500(self, client):
        # A ladder word the store cannot resolve must be ANSWERED with a 4xx
        # (like the sibling confidence bound), never mapped to the route's
        # catch-all 500 — the value is a client error, not a server fault.
        r = client.post(
            "/v1/points",
            json={"content": "bad credibility", "kind": "statement",
                  "credibility": "platinum"},
        )
        assert r.status_code == 422, r.text


class TestPointsList:
    """GET /v1/points — list Points."""

    def test_list_points_returns_array(self, client):
        # Create a point first so there's something to list
        client.post("/v1/points", json={"content": "point one"})
        client.post("/v1/points", json={"content": "point two"})

        r = client.get("/v1/points")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "points" in body
        assert "count" in body
        assert body["count"] >= 2

    def test_list_points_empty_graph(self, client):
        r = client.get("/v1/points")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["points"] == []
        assert body["count"] == 0

    def test_list_points_respects_limit(self, client):
        for i in range(10):
            client.post("/v1/points", json={"content": f"point {i}"})

        r = client.get("/v1/points", params={"limit": 3})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 3

    def test_list_points_filter_by_kind(self, client):
        """GET /v1/points?kind=<kind> returns only matching Points."""
        client.post("/v1/points", json={"content": "a decision", "kind": "decision"})
        client.post("/v1/points", json={"content": "an observation", "kind": "observation"})
        client.post("/v1/points", json={"content": "another statement", "kind": "statement"})

        r = client.get("/v1/points", params={"kind": "decision"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] >= 1
        for p in body["points"]:
            assert p.get("pointKind", p.get("kind")) == "decision"

    def test_list_points_filter_by_kind_multi(self, client):
        """GET /v1/points?kind=<kind> returns only matching Points — second variant."""
        client.post("/v1/points", json={"content": "alpha point", "kind": "evidence"})
        client.post("/v1/points", json={"content": "beta point", "kind": "hypothesis"})
        client.post("/v1/points", json={"content": "plain point"})

        r = client.get("/v1/points", params={"kind": "evidence"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] >= 1
        for p in body["points"]:
            assert p.get("pointKind", p.get("kind")) == "evidence"


# ═══════════════════════════════════════════════════════════════════════════════
# Team Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


class TestTeamInfo:
    """GET /v1/team — team tier, limits, point count."""

    def test_team_info_returns_expected_fields(self, client):
        r = client.get("/v1/team")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["org_id"] == TEST_ORG_ID
        assert body["tier"] == "free"
        assert body["max_users"] == 1
        assert body["max_graphs"] == 1
        # max_teams removed (D1): multi-team is a user capability, not a tier
        # field — the response omits it (None) rather than a pre-existing 500.
        assert body["max_orgs"] is None
        assert "point_count" in body
        assert isinstance(body["point_count"], int)
        # #4331: node usage vs the plan's node allowance.
        assert "nodes_used" in body and isinstance(body["nodes_used"], int)
        assert body["max_nodes"] == 10000  # TEST_TEAM.max_points (free tier)

    def test_team_info_exposes_backup_enabled(self, client):
        """#3376: /v1/team carries the org's per-org backup flag so the Graphs
        Last-backup column can name the ineligible state (the sweep predicate
        is ``tier != 'free' AND backup_enabled``) instead of rendering the
        neutral "None recorded" forever.

        The route forwards the RESOLVED org dict value verbatim: a dict with
        no key (legacy / dependency-override lane) reads None, and the client
        must then keep the neutral copy rather than claim "disabled"."""
        # TEST_TEAM omits the field → None, never a fabricated False.
        assert client.get("/v1/team").json()["backup_enabled"] is None
        app.dependency_overrides[get_current_org] = (
            lambda: {**TEST_TEAM, "backup_enabled": False})
        try:
            assert client.get("/v1/team").json()["backup_enabled"] is False
        finally:
            app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)

    def test_team_info_nodes_used_counts_object_not_point_count(self, client):
        """#4331: `nodes_used` is the count the points cap gates —
        non-episodic Points PLUS Object + Subject (#1911) — NOT `point_count`
        (:Point-only, demo-excluded). An Object write moves nodes_used and
        leaves point_count alone; rendering point_count against the node cap
        would be a lying UI."""
        before = client.get("/v1/team").json()
        r = client.post("/v1/objects",
                        json={"name": "node-cap-obj", "objectKind": "project"})
        assert r.status_code == 200, r.text
        after = client.get("/v1/team").json()
        assert after["nodes_used"] == before["nodes_used"] + 1
        assert after["point_count"] == before["point_count"]

    def test_unhandled_500_carries_cors_headers(self, client, monkeypatch):
        """#1591: an unhandled exception must return a 500 WITH the CORS
        headers for the request origin — cross-origin clients otherwise read
        it as a misleading 'CORS blocked' (unhandled 500s bubble OUTSIDE the
        CORS middleware)."""

        @app.get("/__test_boom")
        async def _boom():
            raise RuntimeError("boom")

        # A fresh client WITHOUT raise_server_exceptions — the handler's
        # 500 response (with the CORS headers) is what we're asserting.
        with _verdict_client(app, raise_server_exceptions=False) as tc:
            r = tc.get("/__test_boom",
                       headers={"Origin": "https://app.premiselabs.co"})
        assert r.status_code == 500
        assert r.headers.get("access-control-allow-origin") == "https://app.premiselabs.co"
        assert r.json()["detail"] == "Internal server error"


    def test_sessions_fail_soft_when_graph_unavailable(self, client, monkeypatch):
        """#1591: /v1/sessions must return an empty list (never a 500) when
        the team graph is missing — a 500 would strip the CORS headers and
        surface as a misleading 'CORS blocked' in the dashboard."""
        import tortoise.hosted_api as ha

        def _boom(*a, **kw):
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(ha.TortoiseSDK, "_get_proj", _boom)
        r = client.get("/v1/sessions")
        assert r.status_code == 200, r.text
        assert r.json() == {"sessions": []}

    def test_session_detail_fails_soft_when_graph_unavailable(self, client, monkeypatch):
        """#1591: /v1/sessions/{id} returns {"session": None} (never 500)
        when the team graph is missing — a 500 would strip the CORS headers
        and surface as a misleading 'CORS blocked' in the dashboard."""
        import tortoise.hosted_api as ha

        def _boom(*a, **kw):
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(ha.TortoiseSDK, "_get_proj", _boom)
        r = client.get("/v1/sessions/some-id")
        assert r.status_code == 200, r.text
        assert r.json() == {"session": None}

    def test_create_object_idempotent(self, client):
        """#1643 (Task 2): POST /v1/objects wraps sdk.create_object —
        deterministic id by name, idempotent across calls (node outcome)."""
        r1 = client.post("/v1/objects", json={"name": "proj-x", "objectKind": "project"})
        assert r1.status_code == 200, r1.text
        o1 = r1.json()
        assert o1["id"]
        r2 = client.post("/v1/objects", json={"name": "proj-x", "objectKind": "project"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["id"] == o1["id"], "create_object must be idempotent by name"

    def test_create_subject_wraps_sdk_idempotent(self, client):
        """#1660: POST /v1/subjects wraps sdk.create_subject —
        deterministic id by name, idempotent across calls."""
        r1 = client.post("/v1/subjects", json={"name": "daniel", "subjectKind": "person"})
        assert r1.status_code == 200, r1.text
        s1 = r1.json()
        assert s1["id"]
        r2 = client.post("/v1/subjects", json={"name": "daniel", "subjectKind": "person"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["id"] == s1["id"], "create_subject must be idempotent by name"

    def test_create_subject_requires_name(self, client):
        r = client.post("/v1/subjects", json={"subjectKind": "person"})
        assert r.status_code == 422

    def test_create_subject_bare_recreate_keeps_the_named_kind(self, client):
        """#9572: the ROUTE, not just the request model, must forward the kind
        only when it was named.

        The first version of #9572's fix changed the pydantic defaults and left
        the handler forwarding `body.subjectKind` — so the door kept sending the
        fabricated `"other"` and kept resetting a stored kind. This pins the
        handler's forwarding itself: a handler that re-introduces
        `props["subjectKind"] = body.subjectKind or "other"` fails here while a
        model-only test stays green.
        """
        r1 = client.post("/v1/subjects", json={"name": "probe-rest-z",
                                               "subjectKind": "team"})
        assert r1.status_code == 200, r1.text
        assert r1.json()["subjectKind"] == "team", r1.json()
        # bare re-create: no kind named — must NOT reset the stored one
        r2 = client.post("/v1/subjects", json={"name": "probe-rest-z"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["subjectKind"] == "team", (
            f"bare re-create reset the kind: {r2.json().get('subjectKind')!r}")

    def test_create_object_bare_recreate_keeps_the_named_kind(self, client):
        """#9572: the Object twin of the route-level pin above."""
        r1 = client.post("/v1/objects", json={"name": "probe-rest-obj-z",
                                              "objectKind": "capability"})
        assert r1.status_code == 200, r1.text
        assert r1.json()["objectKind"] == "capability", r1.json()
        r2 = client.post("/v1/objects", json={"name": "probe-rest-obj-z"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["objectKind"] == "capability", (
            f"bare re-create reset the kind: {r2.json().get('objectKind')!r}")

    def test_create_object_requires_name(self, client):
        r = client.post("/v1/objects", json={"objectKind": "project"})
        assert r.status_code == 422

    def test_create_subject_blank_kind_does_not_reset_the_named_kind(self, client):
        """#9572 review P2: the SECOND spelling of "no kind named" — blank.

        The route pins above cover an ABSENT kind. `""` is not `None`, so it
        passed the handler's `is not None` gate (a bare value names no pack, by
        design), was forwarded as a real kind, and the fold's
        `coalesce($k, stored)` — first NON-NULL argument — stored `""` over the
        caller's `team`. A discriminator no pack declares is worse than the
        pre-fix `other`; a blank FIRST create beat the `'other'` default too.
        """
        r1 = client.post("/v1/subjects", json={"name": "probe-rest-blank-z",
                                               "subjectKind": "team"})
        assert r1.status_code == 200, r1.text
        assert r1.json()["subjectKind"] == "team", r1.json()
        r2 = client.post("/v1/subjects", json={"name": "probe-rest-blank-z",
                                               "subjectKind": ""})
        assert r2.status_code == 200, r2.text
        assert r2.json()["subjectKind"] == "team", (
            f"a blank subjectKind reset the stored kind: "
            f"{r2.json().get('subjectKind')!r}")
        # …and a blank FIRST create still gets the fold's ON CREATE default
        r3 = client.post("/v1/subjects", json={"name": "probe-rest-blank-y",
                                               "subjectKind": "   "})
        assert r3.status_code == 200, r3.text
        assert r3.json()["subjectKind"] == "other", (
            f"a blank first create stored {r3.json().get('subjectKind')!r}")

    def test_create_object_blank_kind_does_not_reset_the_named_kind(self, client):
        """#9572 review P2: the Object twin of the blank-kind route pin."""
        r1 = client.post("/v1/objects", json={"name": "probe-rest-blank-obj-z",
                                              "objectKind": "capability"})
        assert r1.status_code == 200, r1.text
        assert r1.json()["objectKind"] == "capability", r1.json()
        r2 = client.post("/v1/objects", json={"name": "probe-rest-blank-obj-z",
                                              "objectKind": ""})
        assert r2.status_code == 200, r2.text
        assert r2.json()["objectKind"] == "capability", (
            f"a blank objectKind reset the stored kind: "
            f"{r2.json().get('objectKind')!r}")
        r3 = client.post("/v1/objects", json={"name": "probe-rest-blank-obj-y",
                                              "objectKind": "  "})
        assert r3.status_code == 200, r3.text
        assert r3.json()["objectKind"] == "other", (
            f"a blank first create stored {r3.json().get('objectKind')!r}")

    def test_point_with_about_object_wires_edge(self, client):
        """#1643 (Task 2): an about_object on the point write wires the
        (p)-[:aboutObject]->(o) EDGE (never a bare prop) — visible to
        traversal, and NO stub nodes are minted (#334 class)."""
        ro = client.post("/v1/objects", json={"name": "proj-y", "objectKind": "project"})
        obj_id = ro.json()["id"]
        rp = client.post("/v1/points", json={
            "content": "I'm building proj-y",
            "kind": "statement",
            "about_object": obj_id,
        })
        assert rp.status_code == 200, rp.text
        pid = rp.json()["id"]
        # The aboutObject edge exists.
        rows = _count_about_edges(pid, obj_id)
        assert rows == 1, f"expected 1 aboutObject edge, got {rows}"
        # No stub Subject/operator nodes were minted.
        assert _count_stub_nodes() == 0, "stub nodes minted (#334 class)"

    def test_point_about_object_rejects_wrong_label_target(self, client):
        """#3586 review P2: ``about_object`` is an Object handle, so the edge
        must never land on a non-Object node whose id happens to match.

        The HTTP door forwards a CLIENT-SUPPLIED value straight to
        ``create_about_edge``. Resolution there was label-agnostic (id OR
        eventId across EVERY label), so passing a Subject id produced
        ``(Point)-[:aboutObject]->(Subject)`` — a structurally invalid edge a
        caller cannot tell from data, and the exact wrong-label steal the
        ``target_label`` opt-in closes. The call site now scopes to Object.

        The handler coroutine is invoked directly rather than over the ASGI
        stack: the assertion is about the edge this call site wires, and the
        shared transport middleware's 10s wait bound (#3834) measures a cold
        embedded graph open — a box-load reading, not a product property.
        """
        import asyncio
        from types import SimpleNamespace

        import tortoise.hosted_api as ha

        sdk = _warm_data_graph()
        subj_id = sdk._create_subject("wrong-label-target",
                                     subjectKind="company")["id"]
        assert subj_id != "", "subject id must be minted"
        body = ha.CreatePointRequest(
            content="a point about_object-addressing a Subject id",
            kind="statement", about_object=subj_id)
        # A header-less request stand-in: `_async_audit` explicitly tolerates
        # one (#2104) and nothing else in the handler reads the request.
        request = SimpleNamespace(state=SimpleNamespace(), client=None)
        out = asyncio.run(ha.create_point(body, request, org=dict(TEST_TEAM)))
        # No aboutObject edge may exist at all: the value addresses a Subject,
        # and no Object carries that id.
        targets = _about_object_targets(out["id"])
        assert targets == [], f"wrong-label steal: aboutObject -> {targets}"


    def test_team_info_fails_soft_when_graph_unavailable(self, client, monkeypatch):
        """#1591: a missing/broken team graph must NOT hard-500 /v1/team —
        it fails soft (point_count=0, graph_ready=false) so the dashboard
        renders and the graph recovers on the next write."""
        import tortoise.hosted_api as ha

        def _boom(*a, **kw):
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(ha.TortoiseSDK, "_get_proj", _boom)
        r = client.get("/v1/team")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["point_count"] == 0
        # #4331: the node count (a second graph read) degrades the same way —
        # it must never turn the fail-soft overview into a 500, and a failed
        # read is None (unknown), NOT a falsely reassuring 0.
        assert body["nodes_used"] is None
        assert body["max_nodes"] == 10000
        assert body["graph_ready"] is False

    def test_team_info_reflects_point_count(self, client):
        # Start fresh — the fixture gives each test a new DB
        r = client.get("/v1/team")
        initial_count = r.json()["point_count"]

        # Create some points
        client.post("/v1/points", json={"content": "p1"})
        client.post("/v1/points", json={"content": "p2"})
        client.post("/v1/points", json={"content": "p3"})

        r = client.get("/v1/team")
        assert r.json()["point_count"] == initial_count + 3


# ═══════════════════════════════════════════════════════════════════════════════
# #5475 — the per-graph pack approval set must not be self-widening
# ═══════════════════════════════════════════════════════════════════════════════


class TestPackApprovalGateOnKindWrites5475:
    """#5475: ``POST /v1/objects`` / ``POST /v1/subjects`` persisted an
    unvalidated ``objectKind``/``subjectKind`` verbatim, and
    ``pack_state.graph_kind_namespaces`` mines ``ns:kind`` values out of the
    graph's data into the graph's APPROVAL set. So one authenticated write of
    ``marketing:contentBrief`` widened a ``dev``-only graph to also allow
    ``marketing`` — the gate's own input was writable by the write it gated.

    The fix is an INPUT constraint on the allowed set: a namespaced kind is
    writable only when its namespace is ALREADY in the graph's approval set
    (records ∪ data), so a write can never add a namespace. The union keeps
    its #2714 indicator-2 property — historical data stays writable — because
    a namespace the data already carries IS in the set it is checked against.
    """

    def _seed_install(self, *namespaces: str) -> TortoiseSDK:
        """Write ``:PackInstall`` activation records into THIS org's graph.

        ``_make_sdk(namespace=TEST_ORG_ID)`` is the exact graph
        ``_data_sdk_offloaded`` opens for a graph-bound-less org key (see its
        docstring), so the record the test seeds is the one the route reads.
        """
        sdk = _ha_mod._make_sdk(namespace=TEST_ORG_ID)
        for ns in namespaces:
            sdk._get_proj().g.query(
                "MERGE (p:PackInstall {namespace: $ns}) "
                "SET p.version='0.0.0', p.status='active', p.source='starter'",
                params={"ns": ns})
        return sdk

    def test_reproduction_blocked_write_cannot_widen_the_set(self, client):
        """The issue's reproduction, end to end: a dev-only graph refuses the
        foreign namespace, and the refusal leaves the approval set alone.

        FAIL-ON: the route persists ``objectKind='marketing:contentBrief'``,
        so ``marketing`` appears in the data leg and the same graph's approval
        set becomes ``{dev, marketing}`` — the self-widening the issue names.
        REACHABLE: the write is a real HTTP request through the live route and
        the second read is the resolver the write gate itself consumes.
        """
        from tortoise.pack_state import graph_installed_namespaces
        sdk = self._seed_install("dev")
        assert graph_installed_namespaces(sdk) == frozenset({"dev"})

        r = client.post("/v1/objects",
                        json={"name": "widened", "objectKind": "marketing:contentBrief"})
        assert r.status_code == 422, r.text

        assert graph_installed_namespaces(sdk) == frozenset({"dev"}), (
            "the refused write must not leave a marketing row for the data "
            "leg to mine back into the approval set")

    def test_subject_kind_is_gated_too(self, client):
        """The same door on ``/v1/subjects`` — the issue names both."""
        self._seed_install("dev")
        r = client.post("/v1/subjects",
                        json={"name": "persona", "subjectKind": "marketing:persona"})
        assert r.status_code == 422, r.text

    def test_approved_namespace_is_writable(self, client):
        """The constraint is not a blanket ban: an INSTALLED namespace keeps
        writing its namespaced kinds (the extractor's gated S5 forms include
        the full ``ns:kind`` spelling)."""
        self._seed_install("dev", "marketing")
        r = client.post("/v1/objects",
                        json={"name": "campaign", "objectKind": "marketing:campaign"})
        assert r.status_code == 200, r.text

    def test_bare_kind_is_never_gated(self, client):
        """A bare (legacy/core) kind names no pack, so it cannot widen the
        set and must keep writing — the same core-leg exemption every gate
        seam takes (``compile_vocab`` never gates its core legs)."""
        self._seed_install("dev")
        r = client.post("/v1/objects", json={"name": "proj", "objectKind": "project"})
        assert r.status_code == 200, r.text

    def test_no_records_is_the_catalog_union_back_compat(self, client):
        """#2714 indicator 3: a graph with NO ``:PackInstall`` records has no
        gate — the approval set is the catalog union, so the write is
        admitted exactly as it was before #5475."""
        r = client.post("/v1/objects",
                        json={"name": "pre-records", "objectKind": "marketing:contentBrief"})
        assert r.status_code == 200, r.text

    def test_historical_data_namespace_stays_writable(self, client):
        """#2714 indicator 2's back-compat clause, at the door: a namespace
        ALREADY present in the graph's data is in the approval set, so it is
        never refused — the data leg's whole purpose is preserved.

        FAIL-ON: the gate is re-derived from records only, so a graph whose
        marketing rows predate its pack state refuses the update.
        REACHABLE: the marketing row is a real node in the same graph the
        resolver scans.
        """
        from tortoise.pack_state import graph_installed_namespaces
        sdk = self._seed_install("dev")
        sdk._get_proj().g.query(
            "MERGE (n:Object {id: 'l7-historical'}) "
            "SET n.objectKind = 'marketing:campaign'",
        )
        assert graph_installed_namespaces(sdk) == frozenset({"dev", "marketing"})
        r = client.post("/v1/objects",
                        json={"name": "campaign-2", "objectKind": "marketing:campaign"})
        assert r.status_code == 200, r.text


# ═══════════════════════════════════════════════════════════════════════════════
# API Key Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


class TestKeysCreate:
    """POST /v1/team/keys — create a new API key."""

    def test_create_key_returns_plaintext_once(self, client):
        r = client.post("/v1/team/keys")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "id" in body
        assert "key" in body
        assert body["key"].startswith("tt_")
        assert "key_prefix" in body
        assert body["key_prefix"].startswith("tt_")
        assert body["key_prefix"] == body["key"][:10]
        assert "created_at" in body

    def test_create_key_plaintext_is_valid_hex(self, client):
        r = client.post("/v1/team/keys")
        body = r.json()
        hex_part = body["key"][3:]
        # Should be 32 hex chars (UUID4 hex)
        assert len(hex_part) == 32
        assert all(c in "0123456789abcdef" for c in hex_part)

    def test_create_multiple_keys_produces_unique(self, client):
        r1 = client.post("/v1/team/keys")
        r2 = client.post("/v1/team/keys")
        assert r1.json()["key"] != r2.json()["key"]
        assert r1.json()["id"] != r2.json()["id"]

    def test_create_key_with_name_roundtrips(self, client):
        # 20260825000001: optional label rides the mint body and survives.
        r = client.post("/v1/team/keys", json={"name": "CI deploy"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["name"] == "CI deploy"
        # the label appears in the list response
        assert _listed_key(client, body["id"])["name"] == "CI deploy"

    def test_create_key_name_optional_and_defaults_unnamed(self, client):
        # no body / empty label → stored unnamed (name null in the list).
        # Cap is 2 keys/team (TEST_TEAM.max_api_keys), so at most two mints.
        for body in (None, {"name": "   "}):
            r = client.post("/v1/team/keys", json=body) if body is not None else client.post("/v1/team/keys")
            assert r.status_code == 200, r.text
            kid = r.json()["id"]
            assert _listed_key(client, kid).get("name") is None, f"body={body!r}"

    def test_create_key_name_clamped_to_64_chars(self, client):
        long = "x" * 200
        r = client.post("/v1/team/keys", json={"name": long})
        assert r.status_code == 200, r.text
        assert r.json()["name"] == "x" * 64
        assert _listed_key(client, r.json()["id"])["name"] == "x" * 64


class TestKeysExpiry2426:
    """#2426: configurable API-key expiration on mint — REGISTRY lane.

    POST /v1/team/keys accepts optional {expires_in (days 1-366) XOR
    expires_at (ISO)}; the registry APIKey node stores expires_at and the
    response echoes it. Absent = Never — the legacy byte-identical shape
    ({id,key,key_prefix,created_at,name}) is preserved (exact-equality pin
    in test_writer_inventory). Enforcement already lives in auth (~1558-1570);
    these tests pin the WRITE + echo + 422 matrix + cap-accounting
    (expired-but-unrevoked durables stop counting against max_api_keys) +
    the expired-key-does-not-authenticate behavior for a MINTED expiry.
    """

    @staticmethod
    def _approx_days(iso_a: str, iso_b: str) -> float:
        """Whole days between two ISO timestamps (server clock = client
        clock in-test; a 30d mint should land within ~2 minutes of now+30d)."""
        from datetime import datetime
        ta = datetime.fromisoformat(iso_a.replace("Z", "+00:00"))
        tb = datetime.fromisoformat(iso_b.replace("Z", "+00:00"))
        return (ta - tb).total_seconds() / 86400.0

    def test_expires_in_mint_echoes_and_lists(self, client):
        r = client.post("/v1/team/keys", json={"expires_in": 30})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "expires_at" in body, "an expiring mint must echo expires_at"
        exp = body["expires_at"]
        # expires_at ≈ now + 30 days (±2 min for handler/clock skew)
        skew = self._approx_days(exp, datetime.now(UTC).isoformat())
        assert 29.9 <= skew <= 30.1, f"expires_at not ~now+30d: {exp} ({skew:.3f}d)"
        # the stored registry node carries the same expiry (list round-trip)
        listed = _listed_key(client, body["id"])
        assert listed.get("expires_at") == exp
        # minted key still authenticates (expiry in the future)
        assert r.status_code == 200

    def test_expires_at_iso_mint(self, client):
        from datetime import datetime
        # date-only expires_at → end of that UTC day (valid through the date)
        target = (datetime.now(UTC) + timedelta(days=5)).date().isoformat()
        r = client.post("/v1/team/keys", json={"expires_at": target})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["expires_at"].startswith(target + "T23:59:59"), body["expires_at"]
        # full ISO datetime with Z normalizes too
        later = (datetime.now(UTC) + timedelta(days=10)).isoformat()
        r2 = client.post("/v1/team/keys", json={"expires_at": later})
        assert r2.status_code == 200, r2.text
        assert self._approx_days(r2.json()["expires_at"], later) == 0.0

    def test_expires_at_offset_normalized_to_utc(self, client):
        """#2426 code-review P2: an explicit non-UTC offset (e.g. +05:00)
        must be stored UTC-normalized — every registry-lane expiry predicate
        compares lexicographic ISO strings against a +00:00 now, so an offset
        expiry would authenticate hours late/early and diverge from the
        supabase lane's instant compare."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        # 5 days out at +05:00 → stored form must be the SAME instant as the
        # equivalent +00:00 datetime (offset stripped, not preserved).
        inst = datetime.now(UTC) + timedelta(days=5)
        local = inst.astimezone(ZoneInfo("Asia/Karachi"))  # +05:00, no DST
        r = client.post("/v1/team/keys", json={"expires_at": local.isoformat()})
        assert r.status_code == 200, r.text
        stored = r.json()["expires_at"]
        assert stored.endswith("+00:00"), f"must be UTC-normalized: {stored}"
        assert self._approx_days(stored, inst.isoformat()) == 0.0

    def test_never_body_keeps_legacy_shape_and_lists_never(self, client):
        # #2426: absent expiry = Never — no expires_at key in the response
        # (legacy byte-identical envelope) and the listed row has expires_at
        # null. The pre-#2426 client never sees a new response key.
        for body in (None, {"name": "forever"}):
            r = client.post("/v1/team/keys", json=body) if body else client.post("/v1/team/keys")
            assert r.status_code == 200, r.text
            assert "expires_at" not in r.json(), f"Never mint must not echo expires_at: {r.json()}"
            assert _listed_key(client, r.json()["id"]).get("expires_at") is None

    def test_malformed_non_empty_mint_body_422(self, client):
        """#17314: malformed non-empty JSON mint bodies must 422, never
        silently degrade to legacy full-access tt_ issuance. Truly empty body
        and {} stay backward-compatible (covered above and by the legacy
        body test)."""
        for raw in (b"{not json", b"[]", b'"str"', b"null", b"42"):
            r = client.post(
                "/v1/team/keys", content=raw,
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 422, f"raw={raw!r} -> {r.status_code}: {r.text}"
        # Empty body remains the legacy owner mint.
        r = client.post("/v1/team/keys", content=b"",
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        assert r.json()["key"].startswith("tt_")

    @pytest.mark.parametrize("body", [
        {"expires_in": 0},
        {"expires_in": -1},
        {"expires_in": 367},
        {"expires_in": "30"},        # string days — reject
        {"expires_in": 1.5},          # float days — reject
        {"expires_in": True},         # bool is not a day count
        {"expires_at": "not-a-date"},
        {"expires_at": "2026-13-45"},
        {"expires_at": 12345},
        {"expires_at": "2020-01-01"},  # past — would mint a dead key
        {"expires_in": 30, "expires_at": "2030-01-01"},  # both — exclusive
        {"expires_at": "2099-01-01"},  # beyond the 366-day ceiling
    ])
    def test_validation_422_matrix(self, client, body):
        r = client.post("/v1/team/keys", json=body)
        assert r.status_code == 422, f"body={body} → {r.status_code}: {r.text}"

    def test_expired_durable_frees_a_cap_slot(self, client):
        """#2426 cap accounting: an expired-but-unrevoked durable stops
        counting against max_api_keys — a team at cap with an expired key
        can mint again (never wedged). Without the fix the third mint 402s
        forever."""
        from datetime import datetime

        import tortoise.hosted_api as ha_mod
        a = client.post("/v1/team/keys", json={"name": "expiring", "expires_in": 30})
        b = client.post("/v1/team/keys", json={"name": "keeper"})
        assert a.status_code == 200 and b.status_code == 200
        # at cap (free max_api_keys=2) → 402 control
        assert client.post("/v1/team/keys").status_code == 402
        # expire key `a` (direct node write — mint-time validation forbids
        # past expiries by construction)
        past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        ha_mod._make_sdk(namespace="registry")._get_registry().query(
            "MATCH (k:APIKey {id:$id}) SET k.expires_at = $ea",
            params={"id": a.json()["id"], "ea": past},
        )
        # expired durable no longer counts → the cap slot is free
        r = client.post("/v1/team/keys", json={"name": "replacement"})
        assert r.status_code == 200, r.text

    def test_expired_key_does_not_authenticate(self, client):
        """#2426 pin: a minted expiry is ENFORCED by the existing auth layer
        (hosted_api ~1558-1570, registry lane) — once expires_at passes, the
        key 401s even though it is unrevoked and counted nowhere."""
        from datetime import datetime

        import tortoise.hosted_api as ha_mod
        r = client.post("/v1/team/keys", json={"expires_in": 30})
        assert r.status_code == 200, r.text
        kid, key = r.json()["id"], r.json()["key"]
        app.dependency_overrides.clear()  # real auth (registry lookup)
        try:
            live = client.get("/v1/team", headers={"Authorization": f"Bearer {key}"})
            assert live.status_code == 200, live.text
            past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MATCH (k:APIKey {id:$id}) SET k.expires_at = $ea",
                params={"id": kid, "ea": past},
            )
            dead = client.get("/v1/team", headers={"Authorization": f"Bearer {key}"})
            assert dead.status_code == 401, dead.text
        finally:
            app.dependency_overrides.clear()


class TestRevokedKeysDoNotConsumeCap2481:
    """#2481 (REGISTRY lane) — revoked keys are audit tombstones, never
    max_api_keys budget consumers. The reported bug: after revoking a key
    a team could not mint a replacement while only revoked tombstones
    remained. Audit result: the standalone mint gates all count via
    quota._count_resource with the predicate `revoked_at IS NULL AND
    (expires_at IS NULL OR > now) AND (created_via IS NULL OR <>
    'bootstrap')` (#2426 expiry; #4140/R13 bootstrap) — revoked rows never
    count. (The recovery-mint lanes carry their OWN predicates with the
    same exclusions; #4140's rule is one LOGICAL predicate, not one literal
    string.) These tests PIN that: revoke-then-mint succeeds at cap, a
    pre-existing tombstone stack alone can never 402 (legacy mint) or 409
    (scoped mint), and only a true ACTIVE overage still 402s/409s
    (active-key semantics unchanged)."""

    def test_revoke_then_mint_succeeds_at_cap(self, client):
        """Team at max (2 active) revokes one key → the revoked row must
        not hold the slot; a replacement mint immediately succeeds."""
        a = client.post("/v1/team/keys")
        b = client.post("/v1/team/keys")
        assert a.status_code == 200 and b.status_code == 200
        # control: at the cap with 2 ACTIVE keys → 402
        assert client.post("/v1/team/keys").status_code == 402
        # revoke one key → its tombstone must NOT consume the cap slot
        r = client.delete(f"/v1/team/keys/{a.json()['id']}")
        assert r.status_code == 200 and r.json()["revoked"] is True
        m = client.post("/v1/team/keys", json={"name": "replacement"})
        assert m.status_code == 200, m.text

    def test_revoked_tombstone_stack_never_blocks_mint(self, client):
        """Repeated create+revoke leaves only revoked tombstones behind;
        the team must mint at the cap on every cycle. The 402 (legacy mint)
        and 409 (scoped mint) gates fire ONLY on a true ACTIVE overage —
        never on the tombstone stack."""
        for i in range(4):
            r = client.post("/v1/team/keys", json={"name": f"cycle-{i}"})
            assert r.status_code == 200, r.text
            d = client.delete(f"/v1/team/keys/{r.json()['id']}")
            assert d.status_code == 200, d.text
        # every key this team ever minted is now a revoked tombstone → two
        # fresh mints land; a third 402s ONLY because 2 are ACTIVE.
        k1 = client.post("/v1/team/keys")
        k2 = client.post("/v1/team/keys")
        assert k1.status_code == 200 and k2.status_code == 200
        assert client.post("/v1/team/keys").status_code == 402
        # the scoped-mint 409 gate reads the SAME count — tombstones cannot
        # 409 it either; the 2 active keys can.
        assert client.post("/v1/team/keys",
                           json={"scopes": ["graphs:read"]}).status_code == 409
        # revoke one active key → BOTH the 402 and 409 surfaces free up
        assert client.delete(
            f"/v1/team/keys/{k1.json()['id']}").status_code == 200
        # scoped-mint 409 surface first (tombstones still present)
        s = client.post("/v1/team/keys", json={"scopes": ["graphs:read"]})
        assert s.status_code == 200, s.text
        # legacy-mint 402 surface too
        assert client.delete(
            f"/v1/team/keys/{s.json()['id']}").status_code == 200
        assert client.post("/v1/team/keys").status_code == 200


class TestBootstrapKeysCapExempt4140:
    """#4140 / R13 (REGISTRY lane) — bootstrap (24h session) keys are
    cap-EXEMPT: they never consume a ``max_api_keys`` slot on the standalone
    mint gate, while every DURABLE credential (provisioned / recovery / NULL
    legacy created_via) still does. The bug: ``quota._count_resource
    ("api_keys")`` counted bootstrap nodes, so a free org (allowance 2) with
    one session key could mint only one durable key before 402.

    The exemption is NULL-TOLERANT — a legacy node with no ``created_via``
    is DURABLE and must count (the over-exemption direction this predicate
    must fail closed on)."""

    @staticmethod
    def _seed(kid, *, created_via="provisioned", expires_at=None,
              revoked_at=None):
        from datetime import UTC, datetime

        import tortoise.hosted_api as ha_mod
        ha_mod._make_sdk(namespace="registry")._get_registry().query(
            "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:'h', "
            "key_prefix:$kp, created_by:$cb, created_at:$now, "
            "created_via:$cv, expires_at:$ea, revoked_at:$ra})",
            params={"id": kid, "tid": TEST_ORG_ID, "kp": f"tt{kid[:8]}",
                    "cb": _U1, "now": datetime.now(UTC).isoformat(),
                    "cv": created_via, "ea": expires_at, "ra": revoked_at},
        )

    def test_count_excludes_live_bootstrap(self, client):
        from datetime import UTC, datetime, timedelta

        from tortoise.quota import _count_resource
        future = (datetime.now(UTC) + timedelta(hours=24)).isoformat()
        self._seed("b1", created_via="bootstrap", expires_at=future)
        self._seed("b2", created_via="bootstrap", expires_at=future)
        self._seed("d1", created_via="provisioned")
        assert _count_resource(TEST_ORG_ID, "api_keys") == 1

    def test_count_includes_every_durable_class(self, client):
        from datetime import UTC, datetime, timedelta

        from tortoise.quota import _count_resource
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        self._seed("p", created_via="provisioned")
        self._seed("r", created_via="recovery")
        self._seed("n", created_via=None)          # legacy NULL → durable
        self._seed("other", created_via="agent_signup")
        # near-miss literals are NOT the exact exemption
        self._seed("cap", created_via="Bootstrap")
        self._seed("sp", created_via="bootstrap ")
        self._seed("boot", created_via="bootstrap", expires_at=future)
        assert _count_resource(TEST_ORG_ID, "api_keys") == 6

    def test_count_excludes_expired_and_revoked_durable(self, client):
        from datetime import UTC, datetime, timedelta

        from tortoise.quota import _count_resource
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        self._seed("expired", created_via="provisioned", expires_at=past)
        self._seed("revoked", created_via="provisioned", revoked_at=past)
        self._seed("live", created_via="provisioned")
        assert _count_resource(TEST_ORG_ID, "api_keys") == 1

    def test_standalone_mint_gate_ignores_bootstrap_and_blocks_at_cap(
            self, client):
        """Boundary: with free max_api_keys=2, two live bootstrap nodes
        occupy NO slot (both durable mints land); the third durable mint
        402s (legacy mint)."""
        from datetime import UTC, datetime, timedelta
        future = (datetime.now(UTC) + timedelta(hours=24)).isoformat()
        self._seed("b1", created_via="bootstrap", expires_at=future)
        self._seed("b2", created_via="bootstrap", expires_at=future)
        assert client.post("/v1/team/keys", json={"name": "d1"}).status_code == 200
        assert client.post("/v1/team/keys", json={"name": "d2"}).status_code == 200
        assert client.post("/v1/team/keys", json={"name": "d3"}).status_code == 402
        # the scoped-mint 409 gate reads the SAME count → same boundary
        assert client.post(
            "/v1/team/keys", json={"scopes": ["graphs:read"]}).status_code == 409

    def test_null_legacy_durable_still_consumes_a_slot(self, client):
        """Over-exemption guard: a node with NULL created_via is DURABLE —
        two of them fill the free cap and the next mint 402s. This is the
        direction the predicate must fail closed on."""
        self._seed("n1", created_via=None)
        self._seed("n2", created_via=None)
        assert client.post("/v1/team/keys").status_code == 402


class TestKeyAllowance3874:
    """#3874: /v1/team exposes the org's API-key allowance BEFORE the cap,
    from the same source the mint gate enforces — the pre-cap read and the
    at-cap 402 must agree, so a future change to one cannot silently desync
    the other.

    EXECUTES the real path: the allowance is read from a live GET /v1/team on
    the REAL registry key-auth lane (not the dependency-override stub, which
    would just echo whatever the test injected), then keys are minted through
    POST /v1/team/keys until the gate refuses.
    """

    def test_pre_cap_allowance_equals_at_cap_refusal(self, client):
        import re

        import tortoise.hosted_api as ha_mod

        # A stored allowance that differs from BOTH the free-tier pricing
        # default and the TEST_TEAM stub (2) — so a surface that ignores the
        # stored limit, or falls back to a hardcode, cannot pass.
        stored = 4
        ha_mod._make_sdk(namespace="registry")._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.max_api_keys = $n",
            params={"id": TEST_ORG_ID, "n": stored},
        )

        # Mint the auth credential under the override — the override only
        # supplies the org DICT; the mint gate already reads the stored limit.
        boot = client.post("/v1/team/keys")
        assert boot.status_code == 200, boot.text
        token = boot.json()["key"]

        # Drop the override → the REAL registry key-auth lane resolves /v1/team
        # (the override would otherwise return TEST_TEAM's injected value).
        app.dependency_overrides.pop(get_current_org, None)
        try:
            h = {"Authorization": f"Bearer {token}"}

            # (a) PRE-CAP: the allowance is readable before any cap is hit.
            body = client.get("/v1/team", headers=h).json()
            allowance = body["max_api_keys"]
            assert allowance == stored, (
                "pre-cap surface did not expose the org's stored allowance: "
                f"{allowance!r} != {stored!r}")

            # (b) The mint gate's OWN resolver agrees with the exposed field.
            gate_limit = ha_mod._org_node_sync_limits(TEST_ORG_ID)["max_api_keys"]
            assert gate_limit == allowance, (
                "the exposed allowance and the mint gate's resolver disagree: "
                f"{allowance!r} != {gate_limit!r}")

            # (c) Every mint below the advertised allowance succeeds — the
            # number is the enforced bound, not merely echoed (the boot key
            # already occupies one slot).
            for i in range(stored - 1):
                r = client.post("/v1/team/keys", headers=h,
                                json={"name": f"fill-{i}"})
                assert r.status_code == 200, (
                    f"mint {i + 2}/{stored} refused below the advertised "
                    f"allowance: {r.status_code} {r.text}")

            # (d) AT-CAP: the refusal names the SAME allowance (the dashboard
            # parses this number for its at-cap notice).
            # #4614: the 402 detail is now the STRUCTURED refusal (a dict with
            # `code`/`resource`/`used`/`limit`), not a bare string. The prose
            # survives as `detail["message"]` — byte-identical to the old
            # detail, which is what keeps the dashboard's number parse working
            # (`website/apps/dashboard/src/main.jsx`'s `api()` maps
            # `detail.message` -> `err.message`; `keyAllowance.capLimitFrom`
            # regexes that message). The structured fields are asserted too:
            # a `code` is what lets a caller tell a quota refusal from any
            # other 402 without matching text.
            r = client.post("/v1/team/keys", headers=h)
            assert r.status_code == 402, r.text
            detail = r.json()["detail"]
            assert isinstance(detail, dict), r.text
            assert detail.get("code") == "quota_exceeded", r.text
            assert detail.get("resource") == "api_keys", r.text
            assert detail.get("limit") == allowance, (
                f"the refusal's structured limit {detail.get('limit')!r} != the "
                f"advertised allowance {allowance!r}")
            m = re.search(r"limit reached \((\d+)\)", detail.get("message") or "")
            assert m is not None, r.text
            assert int(m.group(1)) == allowance, (
                f"pre-cap allowance {allowance} != at-cap refusal {m.group(1)} "
                "— the two surfaces desynced")
        finally:
            app.dependency_overrides[get_current_org] = \
                lambda: dict(TEST_TEAM)

    def test_session_lane_allowance_comes_from_the_gate_resolver(
            self, monkeypatch):
        """#3874: the SESSION lane (the lane the dashboard's /v1/team call
        actually uses — Supabase mode) must take its max_api_keys from the
        MINT GATE's own resolver, not a precedence copied into the session
        lane. If it keeps a second source, a future stored allowance could
        be enforced by the gate while the pre-cap surface advertises the
        tier default (the exact desync the issue forbids).

        Pinned sharply by substituting the gate resolver: a session lane
        with its own source would return the tier default (2), not 9.
        """
        from starlette.datastructures import Headers
        from starlette.requests import Request

        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://3874.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-3874")
        # Abuse telemetry must not fire — best-effort, but keep it inert.
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        fake = FakeControlPlane()
        fake.seed("organizations", [{"id": TEST_ORG_ID, "tier": "free",
                                     "name": "3874 Org"}])
        fake.seed("org_memberships", [{
            "user_id": _U1, "org_id": TEST_ORG_ID, "role": "owner",
            "status": "active"}])
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        # The gate's resolver is the ONE allowance source. Substituting it
        # must flow straight through the session lane.
        monkeypatch.setattr(ha_mod, "_org_node_sync_limits",
                            lambda _org_id: {"max_api_keys": 9})

        request = Request({
            "type": "http", "method": "GET", "path": "/v1/team",
            "query_string": b"", "headers": Headers({}).raw,
        })
        team = asyncio.run(ha_mod._session_user_org(request, {"user_id": _U1}))
        assert team["org_id"] == TEST_ORG_ID, team
        assert team["max_api_keys"] == 9, (
            "the session lane must read the allowance from the mint gate's "
            f"resolver, got {team['max_api_keys']!r}")


class TestKeysList:
    """GET /v1/team/keys — list API keys (hashes only)."""

    def test_list_keys_returns_array(self, client):
        # Create a key first
        client.post("/v1/team/keys")

        r = client.get("/v1/team/keys")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "keys" in body
        assert len(body["keys"]) >= 1

    def test_list_keys_never_returns_plaintext(self, client):
        created = client.post("/v1/team/keys")
        plaintext_key = created.json()["key"]

        r = client.get("/v1/team/keys")
        keys = r.json()["keys"]

        for k in keys:
            assert "key" not in k, "plaintext key leaked in list response"
            assert "key_prefix" in k
            # key_prefix is first 10 chars (tt_ + 8 hex), not the full key
            assert len(k["key_prefix"]) == 10
            assert plaintext_key not in str(k)

    def test_list_keys_has_expected_fields(self, client):
        client.post("/v1/team/keys")
        r = client.get("/v1/team/keys")
        for k in r.json()["keys"]:
            assert "id" in k
            assert "key_prefix" in k
            assert "created_at" in k
            # last_used_at and revoked_at may be None — fine

    def test_list_keys_includes_name_field(self, client):
        # 20260825000001: every listed key carries the (nullable) label.
        kid = client.post("/v1/team/keys", json={"name": "ci"}).json()["id"]
        listed = _listed_key(client, kid)
        assert "name" in listed
        assert listed.get("name") == "ci"
        r = client.get("/v1/team/keys")
        assert all("name" in k for k in r.json()["keys"])


class TestKeysRename:
    """PATCH /v1/team/keys/{id} — rename (label) / toggle. Registry path.

    The endpoint is session-authed (get_current_user dependency) and enforces
    owner/admin via _require_owner_admin in BOTH modes — registry mode
    resolves the Membership graph, so the tests seed an owner membership.
    Supabase-mode rename/toggle/403 coverage lives in test_dashboard_login.py.
    """

    def _override_session_user(self):
        # Stub the session JWT (registry mode skips JWT verification) and
        # seed an owner Membership so _require_owner_admin passes.
        app.dependency_overrides[get_current_user] = \
            lambda: {"user_id": _U1, "email": "owner@example.com"}
        import tortoise.hosted_api as ha
        sdk = ha._make_sdk(namespace="registry")
        sdk._get_registry().query(
            "MERGE (m:Membership {user_id:$uid, org_id:$tid, status:'active'}) "
            "SET m.role='owner'",
            params={"uid": _U1, "tid": TEST_ORG_ID},
        )

    def _override_non_owner(self):
        # Session user with NO membership — _require_owner_admin must 403.
        app.dependency_overrides[get_current_user] = \
            lambda: {"user_id": _U_INTRUDER, "email": "intruder@example.com"}

    def test_rename_key_updates_label(self, client):
        self._override_session_user()
        kid = client.post("/v1/team/keys", json={"name": "staging"}).json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"name": "prod"})
        assert r.status_code == 200, r.text
        # registry mode has no enabled column — echo preserves the #1148
        # no-op contract {key_id, enabled: True} alongside the applied name
        assert r.json() == {"key_id": kid, "enabled": True, "name": "prod"}
        listed = _listed_key(client, kid)
        assert listed["name"] == "prod"

    def test_rename_clears_label_with_empty_string(self, client):
        self._override_session_user()
        kid = client.post("/v1/team/keys", json={"name": "staging"}).json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"name": "   "})
        assert r.status_code == 200, r.text
        assert r.json()["name"] is None
        listed = _listed_key(client, kid)
        assert listed.get("name") is None

    def test_rename_clears_label_with_null(self, client):
        # The dashboard sends JSON null to clear a label — null must be
        # applied (field present), not treated as absent (P1 review fix).
        self._override_session_user()
        kid = client.post("/v1/team/keys", json={"name": "staging"}).json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"name": None})
        assert r.status_code == 200, r.text
        assert r.json()["name"] is None
        listed = _listed_key(client, kid)
        assert listed.get("name") is None

    def test_rename_clamps_to_64_chars(self, client):
        self._override_session_user()
        kid = client.post("/v1/team/keys").json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"name": "x" * 200})
        assert r.status_code == 200, r.text
        assert r.json()["name"] == "x" * 64

    def test_rename_and_toggle_in_one_patch(self, client):
        self._override_session_user()
        kid = client.post("/v1/team/keys", json={"name": "ci"}).json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"enabled": False, "name": "off-ci"})
        assert r.status_code == 200, r.text
        # registry mode: enabled is a no-op (no flag column) — name applies
        assert r.json()["key_id"] == kid
        assert r.json()["name"] == "off-ci"

    def test_rename_unknown_key_404(self, client):
        self._override_session_user()
        r = client.patch("/v1/team/keys/does-not-exist", json={"name": "x"})
        assert r.status_code == 404, r.text

    def test_rename_non_owner_403(self, client):
        # Registry mode enforces owner/admin like supabase mode (P2 review
        # fix) — a user with no membership cannot rename any key by id.
        self._override_non_owner()
        kid = client.post("/v1/team/keys", json={"name": "staging"}).json()["id"]
        r = client.patch(f"/v1/team/keys/{kid}", json={"name": "hijacked"})
        assert r.status_code == 403, r.text
        # label unchanged
        listed = _listed_key(client, kid)
        assert listed.get("name") == "staging"

    # ── #1708 D7: additive created_via/expires_at (registry lane) ───────────
    def test_list_keys_has_created_via_expires_at_fields(self, client, monkeypatch):
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        client.post("/v1/team/keys")
        r = client.get("/v1/team/keys")
        for k in r.json()["keys"]:
            assert "created_via" in k
            assert "expires_at" in k

    def test_list_keys_agent_signup_registry_writes_props(self, client, monkeypatch):
        """#1709: the registry-lane agent_signup mint now WRITES created_via/
        expires_at props (parity with the Supabase lane) — the list endpoint
        round-trips them (no longer None). The client fixture overrides
        get_current_org → TEST_TEAM, so re-point the override at the minted
        team before GET (list_api_keys is team-scoped; the signup key lives
        under its own fresh org_id)."""
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        r = client.post("/v1/agent/signup", json={})
        assert r.status_code == 200, r.text
        signup_team = r.json()["org_id"]
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM, org_id=signup_team)
        r = client.get("/v1/team/keys")
        keys = r.json()["keys"]
        assert keys, "signup team should have exactly one key"
        assert keys[0]["created_via"] == "provisioned"  # #1709 registry parity
        assert keys[0]["expires_at"] is None            # durable key — no expiry
        app.dependency_overrides.clear()

    def test_list_keys_create_api_key_registry_writes_props(self, client, monkeypatch):
        """#1753: the registry-lane create_api_key mint writes created_via/
        expires_at props too (parity with the agent_signup + Supabase lanes) —
        without them the selfhost dashboard lists durable keys as
        'ephemeral · session' and hides rename. Mint via POST /v1/team/keys
        (TEST_TEAM), then the list round-trips the props."""
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        r = client.post("/v1/team/keys", json={"name": "ci"})
        assert r.status_code == 200, r.text
        kid = r.json()["id"]
        listed = _listed_key(client, kid)
        assert listed["created_via"] == "provisioned"  # #1753 registry parity
        assert listed["expires_at"] is None            # durable key — no expiry


class TestListApiKeysSupabase:
    """#1708 D7: Supabase lane — org_api_keys reads created_via/expires_at
    through the seam; real-key auth pins the disabled/expired → 401 contract
    the CLI reuse path (401 → re-mint) depends on. Reuses the client fixture
    (lifespan/MCP-mount + SDK-init patch + _FALLBACK_KEEPALIVE hygiene)."""

    @pytest.fixture(autouse=True)
    def _supabase_env(self, client, monkeypatch):
        import tortoise.supabase_control as sc
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://listkeys.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-listkeys")
        fake = FakeControlPlane()
        fake.seed("api_keys", [{
            "id": "k1", "org_id": "team-001", "key_prefix": "tt_abcdef1234",
            "created_at": "2026-08-01T00:00:00Z", "last_used_at": None,
            "revoked_at": None, "enabled": True,
            "created_via": "bootstrap", "expires_at": "2026-08-02T00:00:00Z",
        }])
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM, org_id="team-001")
        yield fake
        app.dependency_overrides.clear()

    def test_list_keys_supabase_round_trips_created_via(self, client):
        r = client.get("/v1/team/keys")
        k = r.json()["keys"][0]
        assert k["created_via"] == "bootstrap"
        assert k["expires_at"] == "2026-08-02T00:00:00Z"

    def test_disabled_key_401_on_team(self, client, _supabase_env, monkeypatch):
        """Pins the reuse suite's '401 → re-mint' contract at the server auth
        boundary: a disabled key must 401 (a fail-open regression here would
        make reuse silently reuse a disabled key).
        #1096 residual: while a Supabase schema is one migration behind
        (enabled column absent), the drift-tolerant seam re-authenticates a
        disabled key — accepted degrade window, documented in the PR body."""
        fake = _supabase_env
        app.dependency_overrides.pop(get_current_org, None)  # real key auth
        from tortoise.auth import lookup_hash
        token = "tt_disabled_0000000000000000001"
        fake.seed("api_keys", [{
            "id": "k-disabled", "org_id": "team-001",
            "lookup_hash": lookup_hash(token), "key_prefix": token[:10],
            "created_at": "2026-08-01T00:00:00Z", "last_used_at": None,
            "revoked_at": None, "enabled": False,
            "created_via": "provisioned", "expires_at": None,
        }])
        fake.seed("organizations", [{"id": "team-001", "name": "T", "tier": "free"}])
        r = client.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, r.text

    def test_expired_key_401_on_team(self, client, _supabase_env, monkeypatch):
        """Same contract pin for past-expires_at keys (24h bootstrap expiry)."""
        fake = _supabase_env
        app.dependency_overrides.pop(get_current_org, None)  # real key auth
        from tortoise.auth import lookup_hash
        token = "tt_expired_00000000000000000001"
        fake.seed("api_keys", [{
            "id": "k-expired", "org_id": "team-001",
            "lookup_hash": lookup_hash(token), "key_prefix": token[:10],
            "created_at": "2026-08-01T00:00:00Z", "last_used_at": None,
            "revoked_at": None, "enabled": True,
            "created_via": "bootstrap",
            "expires_at": "2026-08-02T00:00:00Z",  # in the past
        }])
        fake.seed("organizations", [{"id": "team-001", "name": "T", "tier": "free"}])
        r = client.get("/v1/team", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, r.text



# ═══════════════════════════════════════════════════════════════════════════════
# Session Endpoints
# ═══════════════════════════════════════════════════════════════════════════════


class TestDreamEndpoint:
    """POST /v1/dream — trigger EP stabilization (#85)."""

    def test_dream_incremental(self, client, monkeypatch):
        # #5049: `POST /v1/dream` is not exempt from the transport wait bound.
        # A 504 refusal is a non-answer (the handler may still complete), so the
        # verdict is INCONCLUSIVE — this was one of the four reds #8122 measured
        # as `assert 504 == 200` at a full-file run.
        #
        # ⛔ #10027 CI red: this used to dream an EMPTY per-test graph, which is
        # not the incremental ("local") shape at all. With no dirty root to
        # hydrate, the I1 router resolves `full`, and a graph with no anchors
        # short-circuits to the empty-scan result (`{batches: 0,
        # converged_all: True, scanned_count: 0}`) — no `converged`, no
        # `iterations`. It only ever passed by reading a DIRTY graph left in a
        # reused embedded anchor by an earlier test in the file, so the
        # assertion measured ambient process state rather than this route's
        # incremental contract (job 121608127165 measured the empty-scan body
        # here). Seed the dirty root the mode router needs, on THIS test's
        # graph: `credibility` is explicit because the fail-closed calibration
        # gate (#344/#1157) demands an authored baseline before an EP surface
        # runs. The write-triggered drain is stubbed out so nothing clears the
        # flag between the write and the pass (its `_dream_worker` is a
        # different subject, and starting one here leaks a task past this
        # test's loop).
        import tortoise.hosted_api as ha

        async def _no_drain(org_id, key=None):  # pragma: no cover - never runs
            return None

        monkeypatch.setattr(ha, "_dream_worker", _no_drain)
        w = client.post("/v1/points", json={"content": "incremental dream seed",
                                            "credibility": "gold"})
        assert w.status_code == 200, w.text
        r = require_answered(client.post("/v1/dream"),
                             what="POST /v1/dream answered")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "converged" in body
        assert "iterations" in body

    def test_dream_full(self, client):
        r = client.post("/v1/dream?full=true")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "converged_all" in body or "converged" in body

    def test_dream_after_writes(self, client):
        """Writes then dream → stabilization without explicit EP (O/I/T #85).

        #1088: a no-status write lands LIVE, and the fail-closed calibration
        gate (#344/#1157) demands an authored baseline before an EP surface
        runs — the writes carry an explicit ``credibility`` through the REST
        write surface (the same author-set baseline the MCP tool accepts).
        The gate itself is test_calibration.py's subject; this test is the
        dream endpoint's stabilization path."""
        for claim in ("claim A", "claim B"):
            r = client.post("/v1/points", json={"content": claim,
                                                "kind": "statement",
                                                "credibility": "gold"})
            assert r.status_code == 200, r.text
        r = client.post("/v1/dream?full=true")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("converged_all", body.get("converged", False)) is True


class TestSessionCapture:
    """POST /v1/sessions — capture an agent session."""

    SIMPLE_CONVERSATION = [  # noqa: RUF012
        {"role": "user", "content": "Hello, can you help me?"},
        {"role": "assistant", "content": "Of course! What do you need?"},
    ]

    def test_capture_session_returns_expected_shape(self, client):
        r = client.post(
            "/v1/sessions",
            json={"conversation": self.SIMPLE_CONVERSATION},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert "session_id" in body
        assert body["turns"] == 2
        assert "extracted" in body
        assert "points" in body
        # #822/#1530: extraction_mode reflects what actually ran — the v2
        # extractor via the mock seam reports the resolved route ("llm:mock").
        assert body["extraction_mode"] == "llm:mock"
        assert body["extraction_provider"] == "mock"
        # P1 #1529: success responses carry the fail-closed surface — additive
        # errors/warnings. E3 (#1535) emits a source-turn resolution warning
        # on the offline mock path, so warnings is an additive LIST (never
        # crashes the response) — assert list-ness, not emptiness.
        assert body["errors"] == []
        assert isinstance(body["warnings"], list)
        # #2335 WI-1a: the receipt carries the stats key (always-present
        # additive contract) — the hosted llm:mock lane runs the REAL v2
        # extractor, so the full extractor_v2 telemetry is present
        # (entities/chunks/s4_merge/recovery/llm), NOT the empty M2 shape.
        assert "stats" in body, "hosted receipt must carry the stats key"
        st = body["stats"]
        assert isinstance(st, dict) and st, "hosted v2 capture carries real stats"
        assert st.get("chunks", 0) >= 1, st
        assert isinstance(st.get("llm"), dict)
        assert isinstance(st.get("recovery"), dict)

    def test_capture_session_with_explicit_id(self, client):
        r = client.post(
            "/v1/sessions",
            json={
                "conversation": self.SIMPLE_CONVERSATION,
                "session_id": "my-custom-session",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["session_id"] == "my-custom-session"

    def test_capture_session_extracts_points(self, client):
        """LLM-default extraction: every sentence of a dense conversation
        becomes a Point (the decision/claim regexes are gone, #822)."""
        conv = [
            {"role": "user", "content": "Let's use PostgreSQL for the backend."},
            {"role": "assistant", "content": "I think that's a good choice."},
        ]
        r = client.post("/v1/sessions", json={"conversation": conv})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["extracted"] >= 1, body
        assert body["extraction_mode"] == "llm:mock"
        assert body["extraction_provider"] == "mock"

    def test_capture_session_empty_conversation_rejected(self, client):
        """P1 #1529 (E2E-8 owned negative): an empty conversation is rejected
        with 422 BEFORE any write — never a "graceful" 200 + extracted:0, and
        no Session node may be written."""
        r = client.post("/v1/sessions", json={"conversation": []})
        assert r.status_code == 422, r.text
        assert "extractable content" in r.json()["detail"]
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        sessions = sdk._get_proj().g.query(
            "MATCH (s:Session) RETURN count(s)").result_set
        assert sessions[0][0] == 0, \
            "no Session node may be written for an empty capture"

    def test_capture_session_rejects_missing_conversation(self, client):
        r = client.post("/v1/sessions", json={})
        assert r.status_code == 422, r.text

    # ── #490/#822: turn Points MERGE, M2 LLM Points are fresh per capture ──

    def test_capture_session_no_content_dedup_across_captures(self, client, monkeypatch):
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")  # M2-mock-specific
        """#490/#822 + #1727 (Task 11, T2-P2c): re-capturing the SAME
        session_id is idempotent — the turn Points MERGE (1 total) and the
        M2 LLM extraction is SKIPPED on the re-POST (session already existed),
        so exactly ONE LLM point exists for the capture (the pre-1727
        behavior minted fresh LLM points per capture; the plan pins the
        idempotency scope = Session + turn Points, extraction skipped)."""
        conv = [
            {"role": "user", "content": "Let's use PostgreSQL for the backend."},
        ]
        payload = {"conversation": conv, "session_id": "dedup-session-490"}
        r1 = client.post("/v1/sessions", json=payload)
        assert r1.status_code == 200, r1.text
        r2 = client.post("/v1/sessions", json=payload)
        assert r2.status_code == 200, r2.text
        assert r2.json()["extraction_mode"] == "replayed", r2.json()
        assert r2.json()["extracted"] == 0, r2.json()
        # #2335 WI-1a: replayed receipt carries stats == {} (empty-on-replay)
        assert r2.json()["stats"] == {}, r2.json()["stats"]

        # Turn Point MERGEs across captures (idempotent): 1 turn point
        # containing PostgreSQL + 1 LLM point (extraction ran once — the
        # re-POST skipped it).
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (p:Point) WHERE p.content CONTAINS 'PostgreSQL' RETURN count(p)"
        ).result_set
        assert r[0][0] == 2, f"expected 2 (1 turn + 1 LLM), got {r[0][0]}"

    def test_capture_session_llm_points_are_fresh_ulids(self, client, monkeypatch):
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")  # M2-mock-specific
        """#822: M2 extraction mints a fresh ULID per LLM Point per capture —
        no deterministic-id hazard, no content-hash dedup (deferred to the
        value-first pipeline, epic #909)."""
        conv = [
            {"role": "assistant", "content": "I think Postgres is the right choice."},
        ]
        r1 = client.post("/v1/sessions", json={"conversation": conv})
        r2 = client.post("/v1/sessions", json={"conversation": conv})
        assert r1.status_code == 200 and r2.status_code == 200
        p1 = {p["id"] for p in r1.json()["points"]}
        p2 = {p["id"] for p in r2.json()["points"]}
        # Both captures produced ULID ids, distinct across captures.
        import re as _re
        for pid in p1 | p2:
            assert _re.match(r"^[0-9a-f]+-[0-9a-f]{12}$", pid), f"non-ULID id: {pid}"
        assert p1.isdisjoint(p2), f"fresh-ULID contract violated: {p1} vs {p2}"

    def test_capture_session_turn_points_are_session_scoped(self, client):
        """#490 P2-2: turn Points are the episodic stream OF THIS SESSION —
        identical turns in DIFFERENT sessions must NOT collapse into one
        Point (only extracted claims dedup across sessions).
        P1 #1529: content must be non-blank ("ok" is below the 3-char floor
        → the whole-conversation blank gate would 422 pre-mutation)."""
        conv = [
            {"role": "user", "content": "okay"},
        ]
        r1 = client.post("/v1/sessions", json={"conversation": conv})
        r2 = client.post("/v1/sessions", json={"conversation": conv})
        assert r1.status_code == 200 and r2.status_code == 200

        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        # "ok" triggers no decision/claim extraction → only turn Points exist.
        # Two distinct sessions (auto-generated ids) must yield TWO turn
        # Points — a content-hash dedup would collapse them into one.
        r = proj.g.query(
            "MATCH (p:Point) WHERE p.pointKind = 'event' RETURN count(p)"
        ).result_set
        assert r[0][0] == 2, f"expected 2 session-scoped turn Points, got {r[0][0]}"

    def test_capture_session_re_capture_is_idempotent_for_turns(self, client):
        """#490/#822: re-capturing the SAME session_id must not duplicate
        turn Points (MERGE on {session_id}_t{i}) — LLM-extracted Points are
        fresh per capture, but the episodic turn stream stays idempotent."""
        conv = [{"role": "user", "content": "Hello"}]
        for _ in range(2):
            r = client.post(
                "/v1/sessions",
                json={"conversation": conv, "session_id": "same-session-490"},
            )
            assert r.status_code == 200, r.text

        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)",
            params={"sid": "same-session-490"},
        ).result_set
        assert r[0][0] == 1, f"expected 1 turn Point, got {r[0][0]}"

    # ── P1 (#1529): fail-closed capture at the HTTP layer ─────────────────

    def test_capture_session_blank_conversation_rejected(self, client):
        """P1: whole-conversation blank → 422. Requires the D10 validator
        guard (None content would otherwise 500 in Pydantic before the
        handler).

        ⛔ The last three rows are OVER-CAP blanks (#4897 review round 12). The window
        appends a truncation marker to a body it clips, so a blank past the cap has
        NON-blank text at the gate while holding nothing extractable — the gate must judge
        the marker-FREE body. This list stopped at ``" " * 5000`` — exactly the cap, the
        one boundary NOT clipped — so reverting only the HOSTED gate to the marked window
        left the whole suite green while an over-cap blank POST stopped 422-ing.

        ⛔ AND the FINAL THREE rows, for the same reason one round later (#4897 review
        round 14). Round 14 added "a turn with no content of its own yields no claims" to
        ``_session_llm_transcript``, which refuses the blank and lookalike rows on its OWN —
        so reverting this gate to the marked window went green again. These three clip to a
        body with no >=3-char SENTENCE, which that skip does not cover, so the marker is the
        only sentence in the transcript unless the gate strips it.
        """
        from tortoise.sdk import _capture_truncation_marker
        for conv in ([{"role": "user", "content": "ok"}],
                     [{"role": None, "content": None}],
                     [{"role": "user"}],
                     [{"role": "user", "content": " " * 5000}],
                     [{"role": "user", "content": 0}],
                     [{"role": "user", "content": "ab"}],
                     [{"role": "user", "content": " " * 5001}],
                     [{"role": "user", "content": "\n" * 6000}],
                     [{"role": "user", "content": "\t" * 6000}],
                     # A client-supplied MARKER LOOKALIKE — the row that isolates the gate change.
                     # The blank rows above are ALSO covered by "a blank retention is not marked",
                     # so reverting the hosted gate to the marked window left this suite green while
                     # an over-cap blank POST stopped 422-ing (verified: the mutation survived).
                     [{"role": "user", "content": _capture_truncation_marker(5001)}],
                     # the round-14 rows: no >=3-char sentence in the clipped body
                     [{"role": "user", "content": "X" + " " * 6000}],
                     [{"role": "user", "content": "  .  " * 2000}],
                     [{"role": "user", "content": _capture_truncation_marker(5001) + " "}]):
            r = client.post("/v1/sessions", json={"conversation": conv})
            assert r.status_code == 422, (conv, r.text)

    def test_capture_session_llm_failure_surfaces_errors(self, client, monkeypatch):
        """P1: extraction failure (DEFAULT v2 branch) → 200 + additive errors,
        warnings == [], mode 'error', turn points + Event + agentSession Source
        still land (documented partial, never a silent extracted:0)."""
        import tortoise.extractor_v2 as ev2

        def _v2_fail(model, conversation, **kw):
            return {"session_id": "s", "story_arc": "", "embed_list": {},
                    "search": {}, "payload": None, "chain_notes": [],
                    "link_before_create": [], "supersessions": [],
                    "warnings": [], "minted_kinds": [], "stats": {},
                    "errors": ["RuntimeError: provider returned 500"]}

        monkeypatch.setattr(ev2, "extract_session_v2", _v2_fail)
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["extraction_mode"] == "error"
        assert body["extracted"] == 0
        # #16026: an UNMAPPED extractor error is not published verbatim on a
        # hosted response — it is replaced by a curated sentence + a ref (the raw
        # text, "RuntimeError: provider returned 500", goes to the log beside it).
        assert not any("provider returned 500" in e for e in body["errors"])
        assert not any("RuntimeError" in e for e in body["errors"])
        _assert_hosted_ref(body["error_ref"])
        assert any(hosted_err_sentence.format(ref=body["error_ref"]) in e
                   for e in body["errors"]), body["errors"]
        assert body["diagnostics"] == [], body["diagnostics"]
        assert body["warnings"] == [], "failure carries errors, never warnings"
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        turns = proj.g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN count(t)").result_set
        assert turns[0][0] == 1, "turn points must still land"
        events = proj.g.query(
            "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)").result_set
        assert events[0][0] == 1, "the capture attempt is recorded (hosted Event block)"
        sources = proj.g.query(
            "MATCH (s:Source) WHERE s.sourceKind='agentSession' RETURN count(s)").result_set
        assert sources[0][0] == 1, "the agentSession Source is materialized on failure too"

    def test_capture_session_partial_emission_surfaces_points(self, client, monkeypatch):
        """P1 (D2 at the HTTP layer, M2 branch): partial emission → 200 + mode
        'error' + warnings == [] + extracted > 0; partial points wired; Event
        recorded."""
        class _Partial:
            version = "partial@0"

            def run(self, transcript, source_id, api):
                api.add_point("decision: ship serve first", {"source": source_id})
                raise RuntimeError("provider rate limited mid-run")

        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                            lambda: _Partial())
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["extraction_mode"] == "error"
        assert body["extracted"] == len(body["points"]) >= 1
        # #16026: same boundary as the v2 arm above — the raw
        # "RuntimeError: provider rate limited mid-run" is logged, not published.
        assert not any("RuntimeError" in e for e in body["errors"])
        _assert_hosted_ref(body["error_ref"])
        assert any(hosted_err_sentence.format(ref=body["error_ref"]) in e
                   for e in body["errors"]), body["errors"]
        assert body["warnings"] == [], "failure carries errors, never warnings"
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        wired = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "
            "WHERE p.pointKind IS NULL RETURN count(p)",
            params={"sid": body["session_id"]}).result_set
        assert wired[0][0] == body["extracted"], "partial points must be wired"
        events = proj.g.query(
            "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)").result_set
        assert events[0][0] == 1, "the capture attempt is recorded on partial failure"

    def test_capture_session_zero_extraction_warns(self, client, monkeypatch):
        """P1 (D6 at the HTTP layer): completed-but-empty extraction → 200 +
        additive warning, truthful mode (surface 26 on both surfaces)."""
        class _EmptyOut:
            version = "empty-out@0"

            def run(self, transcript, source_id, api):
                pass

        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor",
                            lambda: _EmptyOut())
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "the weather today is fine"}]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["extraction_mode"] == "llm"
        assert body["extracted"] == 0
        assert any("no points" in w for w in body["warnings"])
        assert body["errors"] == []

    def test_capture_session_non_string_content_coerced(self, client):
        """P1 (#721 parity): non-string turn content must NOT crash — neither
        in the Pydantic validator (D10 guard) nor in the turn loop. Split by
        the whole-conversation blank gate: single-turn 0 is BLANK → 422;
        non-blank coerced forms (12345, False, dict-with-words) → 200 +
        stored. Explicit session ids make graph assertions deterministic."""
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": 0}], "session_id": "coerce-s0"})
        assert r.status_code == 422, r.text
        assert "extractable content" in r.json()["detail"]
        cases = [("coerce-s1", {"text": "we decided to ship v2"}),
                 ("coerce-s2", 12345),
                 ("coerce-s4", False),
                 ("coerce-s5", {"text": None}),
                 ("coerce-s6", [1, 2, 3])]
        for sid, content in cases:
            r = client.post("/v1/sessions", json={
                "conversation": [{"role": "user", "content": content}],
                "session_id": sid})
            assert r.status_code == 200, (content, r.text)
            assert r.json()["turns"] == 1
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        expected = {"coerce-s1": "[user] {'text': 'we decided to ship v2'}",
                    "coerce-s2": "[user] 12345",
                    "coerce-s4": "[user] False",
                    "coerce-s5": "[user] {'text': None}",
                    "coerce-s6": "[user] [1, 2, 3]"}
        for sid, want in expected.items():
            rows = sdk._get_proj().g.query(
                "MATCH (t:Point {id:$id}) RETURN t.content",
                params={"id": f"{sid}_t0"}).result_set
            assert rows and rows[0][0] == want, (sid, rows)

    def test_capture_session_event_write_failure_warns(self, client, monkeypatch):
        """P1 (D4 at the HTTP layer): create_event failure is non-fatal (#721)
        AND surfaces an additive warning — a missing Event is visible, never
        indistinguishable from a clean capture."""
        def boom(*args, **kwargs):
            raise RuntimeError("falkordb down")

        # #12901 privatised the method, so the STRING target must name the `def`
        # the class actually holds — a string-keyed patch is the one shape a
        # receiver-based sweep cannot type.
        monkeypatch.setattr("tortoise.sdk.TortoiseSDK._create_event", boom)
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        assert any("Event" in w or "event" in w.lower() for w in r.json()["warnings"])

    def test_capture_session_stamping_failure_warns(self, client, monkeypatch):
        """P1 (D4): the HOSTED duplicated stamping block failing (Event created,
        points unstamped) surfaces an additive warning under 200. The handler
        builds its own SDK per request — patch TortoiseSDK._get_proj to the
        shared test projection so the raw-graph query patch is in the write
        path (same embedded DB either way)."""
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        _raw = proj.g._g
        _real_query = _raw.query  # _GuardedGraph.query is a read-only slot method

        def _boom_stamp(query, **params):
            if "SET n.eventId=" in query:
                raise RuntimeError("stamping query failed")
            return _real_query(query, **params)

        monkeypatch.setattr(_raw, "query", _boom_stamp)
        monkeypatch.setattr("tortoise.sdk.TortoiseSDK._get_proj",
                            lambda self: proj)
        # #1727 (Task 11): the _get_proj patch also redirects the consent
        # gate's REGISTRY read into the team projection (a namespace-shifted
        # registry graph the fixture seed can't reach) — patch the gate read
        # directly so this stamping-behavior test reaches the stamping block.
        monkeypatch.setattr(ha_mod, "_get_onboarding_state",
                            lambda org_id: {"session_recording": True})
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        # #8501: the EVENT MINT and the provenance STAMP are separate halves
        # now, so this failure is reported as the stamp it is — the mint
        # succeeded here.
        assert any("provenance stamp failed" in w
                   for w in r.json()["warnings"]), r.json()["warnings"]

    def test_capture_session_mint_failure_warns_once(self, client, monkeypatch):
        """#8501: the mint's two failure shapes are DISTINCT — a RAISE (phase 1)
        and a create that returns no id (the stamp block). Splitting them must
        not make one failure report both warnings on the HOSTED lane either."""
        def boom(*args, **kwargs):
            raise RuntimeError("falkordb down")

        # #12901 privatised the method, so the STRING target must name the `def`
        # the class actually holds — a string-keyed patch is the one shape a
        # receiver-based sweep cannot type.
        monkeypatch.setattr("tortoise.sdk.TortoiseSDK._create_event", boom)
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "auth is the top issue"}]})
        assert r.status_code == 200, r.text
        warnings = r.json()["warnings"]
        mint = [w for w in warnings if "sessionCaptured Event write" in w]
        assert len(mint) == 1, f"one mint failure, {len(mint)} warnings: {warnings!r}"
        assert not any("returned no id/eventId" in w for w in warnings), (
            f"the receipt names a shape that did not happen: {warnings!r}")

    def test_capture_session_audit_failure_keeps_structured_200(self, client, monkeypatch):
        """P1 (D4): a post-commit _async_audit failure must not turn a committed
        capture into a raw 500 (wrap log-only)."""
        import tortoise.hosted_api as ha_mod

        def boom(*args, **kwargs):
            raise RuntimeError("audit sink down")

        monkeypatch.setattr(ha_mod, "_async_audit", boom)
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        assert r.json()["extraction_mode"] in ("llm:mock", "llm")

    def test_capture_session_source_materialization_failure_warns(self, client, monkeypatch):
        """P1 (D4 at the HTTP layer): Source materialization failure is an
        additive warning, never a 500 after writes. (Hosted has no body `ok`
        field — the HTTP status is the success signal.)"""
        import tortoise.sdk as sdk_mod

        def boom(*args, **kwargs):
            raise RuntimeError("source write failed")

        monkeypatch.setattr(sdk_mod.TortoiseSDK, "_materialize_session_source", boom)
        r = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r.status_code == 200, r.text
        assert any("Source" in w for w in r.json()["warnings"])

    def test_capture_session_blank_over_quota_is_422_not_402(self, client, monkeypatch):
        """P1 ordering lock: the 422 blank gate precedes the quota estimate.
        max_points=1 + TWO pre-existing non-episodic points (count=2): blank →
        est=0 → 2+0 > 1 → gate-after-quota yields 402 while gate-first yields
        422 — the assertion discriminates; non-blank → 2+est > 1 → 402 either
        order (control)."""
        import tortoise.hosted_api as ha_mod
        from tortoise.hosted_api import app, get_current_org
        app.dependency_overrides[get_current_org] = lambda: {
            **TEST_TEAM, "max_points": 1}
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        sdk._create_point(kind="statement", content="pre-existing non-episodic point 1")
        sdk._create_point(kind="statement", content="pre-existing non-episodic point 2")
        r = client.post("/v1/sessions", json={"conversation": []})
        assert r.status_code == 422, r.text  # blank gate BEFORE quota: 422 wins
        r2 = client.post("/v1/sessions", json={
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}]})
        assert r2.status_code == 402, r.text  # non-blank over quota: 402 still fires


    def test_capture_error_contract_hosted_diagnostics(self, client, monkeypatch):
        """#2335 WI-2 + #16026: the hosted capture resp carries the curated
        headline and NO raw extraction text.

        #16026 changed the SECOND half of the #2335 contract on the hosted lane
        only: the SDK/self-host receipt still carries the raw strings under
        `diagnostics`, while a hosted multi-tenant response keeps the KEY (a
        consumer must not see it vanish) and publishes `[]`, plus an additive
        `error_ref` correlating the customer's receipt to the server-side log
        line that holds the raw text.
        """
        import tortoise.extractor_v2 as ev2

        def _v2_out(*a, **kw):
            return {
                "session_id": kw.get("session_id", "s"),
                "story_arc": "", "embed_list": {},
                "search": {"mode": "embedded", "degraded": True},
                "payload": None,
                "chain_notes": [], "link_before_create": [], "supersessions": [],
                "warnings": [], "minted_kinds": [],
                "errors": [
                    "no embed list produced (S2/S4 empty) — nothing to embed"],
                "stats": {"llm": {"calls": 1}, "recovery": {}},
                "error_census": {"empty_embed_list": 1},
            }
        monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
        conv = [{"role": "user", "content": "Let's use PostgreSQL."}]
        r = client.post("/v1/sessions", json={
            "session_id": "err-contract-hosted", "conversation": conv})
        assert r.status_code == 200, r.text
        b = r.json()
        headline = b["errors"][0]
        for tok in ("S2", "S4", "embed list"):
            assert tok.lower() not in headline.lower(), (headline, tok)
        # The raw string is GONE from the tenant response (#16026) — the key
        # stays, empty.
        assert b["diagnostics"] == [], b["diagnostics"]
        assert "no embed list produced" not in r.text
        # ...and the receipt carries a quotable ref instead.
        _assert_hosted_ref(b["error_ref"])
        # the report hook rides the errored hosted receipt
        assert b["report_url"].endswith(
            "issues/new?template=bug_report.yml"), b["report_url"]


    def test_list_sessions_extracted_counts_non_turn_points_regardless_of_kind(self, client):
        """#3555: the LIST's `extracted` must count every non-turn point and
        must agree with the DETAIL endpoint.

        Measured defect: `list_sessions` filtered on `pointKind IN ['decision',
        'statement']` while `get_session_detail` (both its count and its points
        list, added under #822) used the non-turn filter, so the SAME session
        reported a different `extracted` on the list than on the detail.

        The reachable producers of that divergence are pinned separately here,
        because they need DIFFERENT arms of the predicate: an UNTYPED point
        (the M2 lane's shape -- extractor_v2 repairs a missing or
        `unclassified` kind to 'statement' before the write, so NULL arrives
        from M2) needs `IS NULL`, while a registered kind outside the old pair
        (mintable through non-extractor write paths) needs `<> 'event'`.

        The graph is built directly (not through POST /v1/sessions) because the
        subject here is the READ predicate. Over the four points below the
        candidate predicates separate: 3 = correct, 2 = the `IS NULL` arm
        dropped, 1 = the old hardcoded pair, 4 = count every contained point
        (which would report the TURN as an extraction).
        """
        import tortoise.hosted_api as ha_mod
        proj = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        sid = "sess-3555-nonturn"
        proj.g.query(
            "MERGE (s:Session {id:$sid}) "
            "SET s.created_at='2026-10-05T00:00:00Z', s.turn_count=0 "
            # 1. an UNTYPED point (no pointKind at all) -- the M2 lane's shape,
            #    and the only reason the `IS NULL` arm exists:
            "MERGE (p:Point {id:$sid + '-x1'}) "
            "SET p.content='untyped (M2)', p.createdAt=1 "
            "MERGE (s)-[:CONTAINS]->(p) "
            # 2. a registered kind OUTSIDE the old pair, mintable through a
            #    non-extractor write path:
            "MERGE (r:Point {id:$sid + '-x2'}) "
            "SET r.pointKind='requirement', r.content='counted too', r.createdAt=2 "
            "MERGE (s)-[:CONTAINS]->(r) "
            # 3. a kind the old pair already counted (regression):
            "MERGE (d:Point {id:$sid + '-x3'}) "
            "SET d.pointKind='decision', d.content='ship it', d.createdAt=3 "
            "MERGE (s)-[:CONTAINS]->(d) "
            # 4. a TURN, which must stay excluded:
            "MERGE (t:Point {id:$sid + '-t9'}) "
            "SET t.pointKind='event', t.content='[user] hi', t.createdAt=4 "
            "MERGE (s)-[:CONTAINS]->(t)",
            params={"sid": sid})
        try:
            listed = client.get("/v1/sessions").json()["sessions"]
            row = next((x for x in listed if x["id"] == sid), None)
            assert row is not None, f"the session must be listed: {[x['id'] for x in listed][:5]!r}"
            assert row["extracted"] == 3, (
                "the list must count every NON-TURN point: the untyped (M2) "
                "point needs the `IS NULL` arm, the 'requirement' point needs "
                f"the `<> 'event'` arm, and the turn must stay excluded: {row!r}")
            detail = client.get(f"/v1/sessions/{sid}").json()
            assert detail["extracted"] == row["extracted"] == 3, (
                "list and detail must agree on one session's extracted figure: "
                f"list={row['extracted']!r} detail={detail['extracted']!r}")
        finally:
            proj.g.query("MATCH (s:Session {id:$sid}) DETACH DELETE s", params={"sid": sid})
            proj.g.query("MATCH (p:Point) WHERE p.id STARTS WITH $sid DETACH DELETE p",
                         params={"sid": sid})


class TestSessionCaptureWriteVerb:
    """W5 (#2104): POST /v1/sessions speaks the frozen memory_write_v1 write
    verb (S12/DM-2) — protocol_version REQUIRED, provenance REQUIRED,
    per-point status/ep_updated/dedup enriched in place (D8 additive); the
    provenance stamp carries source_session/source_harness/ingested_at
    (S1); and the gate order pins the S2 amendment (boundary 422 precedes
    the recording-off 409)."""

    CONVERSATION = [  # noqa: RUF012
        {"role": "user", "content": "W5 write-verb provenance contract test."},
    ]

    def test_capture_response_speaks_write_verb(self, client):
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-verb-session",
            "harness": "codex",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["protocol_version"] == "memory_write_v1"
        assert body["status"] in ("ok", "partial")
        assert body["error"] is None
        prov = body["provenance"]
        assert prov["source_session"] == "w5-verb-session"
        assert prov["source_harness"] == "codex"
        assert prov["ingested_at"]
        # Legacy surface intact (D8) + per-point verb facts enriched.
        assert body["extracted"] == len(body["points"])
        for p in body["points"]:
            assert "ep_updated" in p and "dedup" in p and "status" in p
            assert p.get("point_id") == p.get("id")  # frozen-verb schema alias

    def test_capture_no_harness_normalizes_provenance_unknown(self, client):
        """P2-1 (review): a no-harness capture (T1-P3: harness optional) must
        still carry a complete provenance — source_harness normalizes to
        "unknown" in the stamp AND the envelope (FalkorDB SET null would
        DELETE the property, leaving provenance incomplete)."""
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-noharness-session",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["provenance"]["source_harness"] == "unknown"
        import tortoise.hosted_api as ha_mod
        ids = [p["id"] for p in body["points"]]
        if ids:
            rows = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj().g.query(
                "MATCH (n:Point) WHERE n.id IN $ids "
                "RETURN n.source_harness",
                params={"ids": ids},
            ).result_set
            for row in rows:
                assert row[0] == "unknown"

    def test_capture_points_stamped_with_provenance(self, client):
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-provenance-session",
            "harness": "pi",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        ids = [p["id"] for p in body["points"]]
        assert ids, "mock extraction produced no points"
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (n:Point) WHERE n.id IN $ids RETURN n.id, "
            "n.source_session, n.source_harness, n.ingested_at, n.eventId",
            params={"ids": ids},
        ).result_set
        by_id = {r[0]: r for r in rows}
        for pid in ids:
            assert pid in by_id, f"{pid} missing from graph"
            _id, src_sess, src_har, ingested, event_id = by_id[pid]
            assert src_sess == "w5-provenance-session"
            assert src_har == "pi"
            assert ingested
            assert event_id  # ontology-compliant provenance kept

    def test_capture_ingest_ep_user_visible_e2e5(self, client, monkeypatch):
        """W5 Phase C (#2104, indicator 3 / E2E-5 acceptance): EP updates on
        ingestion verified at the USER-VISIBLE level — after a capture the
        write-verb response carries ``ep_updated: true`` per extracted claim
        and the claims carry persisted EP posteriors (has_ep true); the
        pre-ingestion uncalibrated state (has_ep false — structurally, the W2
        strict bar was 0.0 while captured claims were draft) DIFFERS.

        Phase C promotes the extracted claims AND their capture operators to
        live on the capture path ONLY (the episodic turn stream stays draft)
        and runs a BOUNDED ingest EP pass (local — dirty-root refresh, never
        a full-graph pass) at the END of the capture write path, BEFORE the
        verb's enrichment read (ep_updated = graph truth post-EP — never
        fabricated). The m2 echo lane is used so the cue-word conversation
        produces a WIRED claim pair (operator-less claims have no EP factors
        and stay honestly uncalibrated)."""
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        conv = [
            {"role": "user", "content": "The auth dead-end is the top issue "
                                         "because it blocks every deploy."},
            {"role": "assistant", "content": "Therefore we should ship serve "
                                               "--http first."},
        ]
        r = client.post("/v1/sessions", json={
            "conversation": conv,
            "session_id": "w5c-e2e5-session",
            "harness": "codex",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        ids = [p["id"] for p in body["points"]]
        assert len(ids) >= 2, body
        for p in body["points"]:
            # user-visible EP-on-ingest: claims are live AND calibrated
            assert p["status"] == "live", p
            assert p["ep_updated"] is True, p
        import tortoise.hosted_api as ha_mod
        proj = ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        cal = proj.g.query(
            "MATCH (n:Point) WHERE n.id IN $ids AND "
            "(n.posterior_alpha IS NOT NULL OR n.ep_alpha IS NOT NULL) "
            "RETURN count(n)",
            params={"ids": ids},
        ).result_set
        assert cal[0][0] == len(ids), \
            f"every wired claim must calibrate post-ingest ({cal[0][0]}/{len(ids)})"
        # the episodic turn stream stays draft (turn stream, not beliefs)
        trows = proj.g.query(
            "MATCH (t:Point) WHERE t.is_episodic = true RETURN DISTINCT t.status"
        ).result_set
        assert trows and all(st == "draft" for (st,) in trows), trows

    def test_capture_isolated_claim_ep_updated_stays_honest(self, client):
        """Anti-gaming pin (W5 Phase C #2104): an OPERATOR-LESS extracted
        claim (the deterministic v2 mock seam emits one isolated point with
        no operators) has no EP factors — the bounded ingest pass trivially
        stamps lastDreamedAt but can never fabricate persisted α/β, so the
        verb's ``ep_updated`` (has_ep = the point actually carries EP
        params) stays False. Promotion is capture-scoped: the claim is live,
        but uncalibrated-by-construction is reported honestly."""
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5c-isolated-session",
            "harness": "pi",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["extracted"] >= 1
        assert all(p["ep_updated"] is False for p in body["points"]), \
            body["points"]

    def test_capture_gate_boundary_422_before_409(self, client):
        """S2 amendment (verified order): the boundary 422 (invalid harness
        — Pydantic SessionRequest validation, fires before the handler on
        REST) precedes the recording-off 409.  Recording off must never mask
        a malformed payload."""
        import tortoise.hosted_api as ha_mod
        ha_mod._update_onboarding_state(
            TEST_ORG_ID, session_recording=False)
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "harness": "not-a-real-harness",  # boundary failure
        })
        assert r.status_code == 422, (r.status_code, r.text)
        assert "harness" in r.text.lower()

    def test_capture_gate_409_when_recording_off(self, client):
        """Recording off + VALID payload -> 409 (state-conflict), no Session
        write, no receipt."""
        import tortoise.hosted_api as ha_mod
        ha_mod._update_onboarding_state(
            TEST_ORG_ID, session_recording=False)
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-recording-off-session",
        })
        assert r.status_code == 409, r.text
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        rows = sdk._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN count(s)",
            params={"sid": "w5-recording-off-session"},
        ).result_set
        assert rows[0][0] == 0  # no Session write when recording off

    def test_capture_true_retry_failed_session_reattempts(self, client, monkeypatch):
        """#2335 WI-2b (hosted twin): a capture that FAILS records
        capture_ok=False; a same-session re-POST RE-ATTEMPTS extraction and,
        on success, the receipt reflects the retry (not a no-op replay)."""
        import tortoise.extractor_v2 as ev2
        calls = {"n": 0}

        def _v2_fail_then_succeed(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "session_id": kw.get("session_id", "s"),
                    "story_arc": "", "embed_list": {},
                    "search": {"mode": "embedded", "degraded": True},
                    "payload": None,
                    "chain_notes": [], "link_before_create": [],
                    "supersessions": [], "warnings": [], "minted_kinds": [],
                    "errors": ["RuntimeError: provider returned 500"],
                    "stats": {"llm": {"calls": 1}, "recovery": {}},
                    "error_census": {},
                }
            return {
                "session_id": kw.get("session_id", "s"),
                "story_arc": "story", "embed_list": {},
                "search": {"mode": "embedded", "degraded": True},
                "payload": {"entities": [], "events": [], "points": [
                    {"content": "the retry worked", "pointKind": "statement",
                     "about_entities": []}], "operators": []},
                "chain_notes": [], "link_before_create": [],
                "supersessions": [], "warnings": [], "minted_kinds": [],
                "stats": {"llm": {"calls": 1}, "recovery": {}},
                "error_census": {},
            }
        monkeypatch.setattr(ev2, "extract_session_v2", _v2_fail_then_succeed)
        conv = [{"role": "user", "content": "we decided X"}]
        payload = {"conversation": conv, "session_id": "h-retry-2335"}
        r1 = client.post("/v1/sessions", json=payload)
        assert r1.status_code == 200, r1.text
        assert r1.json()["errors"], "first attempt fails"
        r2 = client.post("/v1/sessions", json=payload)
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["extraction_mode"] != "replayed", b2
        assert calls["n"] == 2, "the retry must re-run extraction"
        # capture_ok now True on the Session node
        import tortoise.hosted_api as ha_mod
        rows = ha_mod.TortoiseSDK(
            namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.capture_ok",
            params={"sid": "h-retry-2335"}).result_set
        assert rows and rows[0][0] is True, rows

    def test_capture_true_retry_m2_failed_session_replays(self, client,
                                                           monkeypatch):
        """#2335 WI-2b / review (PR #2473): TRUE retry is v2-lane (hosted
        twin). A FAILED M2 capture leaves live partial claims; the same-
        session re-POST replays (no re-run, no duplicates)."""
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        calls = {"n": 0}

        class _PartialFailingSessionExtractor:
            version = "partial-m2@0"

            def run(self, transcript, source_id, api):
                calls["n"] += 1
                api.add_point("decision: ship serve first",
                              {"source": source_id})
                raise RuntimeError("provider rate limited mid-run")

        monkeypatch.setattr(
            "tortoise.sdk._build_session_llm_extractor",
            lambda: _PartialFailingSessionExtractor())
        payload = {"conversation": [
            {"role": "user", "content": "we decided X"}],
            "session_id": "h-m2-failed-2335"}
        r1 = client.post("/v1/sessions", json=payload)
        assert r1.status_code == 200, r1.text
        assert r1.json()["errors"], "first m2 attempt fails"
        assert r1.json()["extracted"] >= 1
        r2 = client.post("/v1/sessions", json=payload)
        assert r2.status_code == 200, r2.text
        assert r2.json()["extraction_mode"] == "replayed", r2.json()
        assert calls["n"] == 1, "m2 failed session must not re-extract"
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        row = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.capture_ok, "
            "s.capture_extractor", params={"sid": "h-m2-failed-2335"}
        ).result_set
        assert row[0][0] is False and row[0][1] == "m2", row

    def test_capture_replay_zero_new_nodes_verb_ok(self, client):
        """Idempotency: re-POST of the same session_id (recording on) writes
        0 new nodes — extraction is skipped, the verb still speaks ok."""
        for _ in range(2):
            r = client.post("/v1/sessions", json={
                "conversation": self.CONVERSATION,
                "session_id": "w5-replay-session",
            })
            assert r.status_code == 200, r.text
        first = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-replay-session",
        }).json()
        assert first["protocol_version"] == "memory_write_v1"
        # A replay extracts nothing new: the verb reports the (empty)
        # point set honestly.
        assert first["extracted"] == 0


    def test_capture_session_id_overlong_rejected_boundary_422(self, client):
        """P2 (review round 1): session_id becomes the point-level
        source_session — unbounded caller strings would amplify onto every
        extracted point.  Over-long ids fail the boundary 422 (Pydantic
        max_length) BEFORE the recording gate."""
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "x" * 500,
        })
        assert r.status_code == 422, r.text

    def test_capture_enrichment_failure_never_500s_committed_capture(
            self, client, monkeypatch):
        """P1 (review round 1): a transient failure in the post-write
        enrichment read must NOT 500 a committed capture (D4 posture) — it
        degrades to an additive warning and the verb reports what it could."""
        # Patch the enrichment read's Graph.query at the HANDLE CLASS level
        # on BOTH lanes (#1647 docker-lane redirect: the test-* team maps to
        # a SERVER-backed graph — falkordb.graph.Graph — while the carve-out
        # lane uses the embedded redislite handle; the boom must reach
        # whichever class the lane actually executes). Selective so unrelated
        # queries in the same window pass through untouched.
        from redislite.falkordb_client import Graph as _EmbeddedGraph
        _graph_classes = [_EmbeddedGraph]
        try:
            from falkordb.graph import Graph as _ServerGraph
            _graph_classes.append(_ServerGraph)
        except Exception:
            pass
        _orig_query = {cls: cls.query for cls in _graph_classes}

        # #6072: dispatch through the PUBLISHED contract, not `type(self)`.
        # The cypher guard subclasses the vendor graph class so no un-guarded
        # query verb is reachable through the MRO — deliberately, and that
        # isolation stays. The consequence is that `type(self)` here is a
        # GENERATED SUBCLASS, so `_orig_query[type(self)]` raised KeyError and
        # this test failed the REQUIRED python-ci-gate leg. Asking the guard for
        # the vendor class is the supported way and does not depend on how the
        # guard isolates the verbs.
        from tortoise.cypher_guard import unguarded_graph_class

        # #11702: the read is now a fully-literal statement (it returns the RAW
        # belief columns and lets the Python twin decide presence), so match on
        # its own shape rather than on a predicate spelling — a stale needle
        # here made the boom never fire and the test silently asserted the happy
        # path (it failed as `ok != partial`).
        def _selective_boom(self, cypher, params=None, timeout=None):
            if "coalesce(n.pointKind, 'statement')" in cypher and \
                    "n.posterior_beta, n.ep_beta" in cypher:
                raise RuntimeError("transient graph failure")
            # The guard's overridden verb delegates via super(), so the patched
            # vendor method still receives the call — the only thing that broke
            # was resolving WHICH vendor class to dispatch to.
            return _orig_query[unguarded_graph_class(type(self))](
                self, cypher, params=params, timeout=timeout)

        for cls in _graph_classes:
            monkeypatch.setattr(cls, "query", _selective_boom)
        r = client.post("/v1/sessions", json={
            "conversation": self.CONVERSATION,
            "session_id": "w5-enrich-fail-session",
        })
        # Committed + 200; the failure is additive, never a 500.
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["protocol_version"] == "memory_write_v1"
        # facts={} -> every extracted point is skipped -> the verb is
        # PARTIAL, never an unqualified ok over unverifiable points.
        assert body["status"] == "partial"
        assert any("enrichment read failed" in w for w in body["warnings"])


class TestSessionList:
    """GET /v1/sessions — list captured sessions."""

    def test_list_sessions_returns_array(self, client):
        # Capture a session first
        client.post(
            "/v1/sessions",
            json={
                "conversation": [
                    {"role": "user", "content": "Session 1 message."}
                ]
            },
        )

        r = client.get("/v1/sessions")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "sessions" in body
        assert len(body["sessions"]) >= 1
        assert "id" in body["sessions"][0]
        assert "created_at" in body["sessions"][0]
        assert "turns" in body["sessions"][0]
        assert "extracted" in body["sessions"][0]

    def test_list_sessions_empty(self, client):
        r = client.get("/v1/sessions")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["sessions"] == []

    def test_sdk_session_read_parity_with_the_hosted_projection(self, client):
        """#3557: the SDK's session read and the hosted read serve ONE
        projection.

        The capture lane writes a durable ``:Session`` node (plus a
        ``sessionCaptured`` Event) and never an ``AgentSession`` Event, so
        ``TortoiseSDK.get_session`` — which queried the indexer lane's Event
        kind — returned ``None`` for every captured session: the read half of
        the capture lane was missing. Both the list and the by-id hosted
        surfaces must agree with it on the shared projection.

        The assertion iterates ``SESSION_READ_FIELDS`` rather than a
        hardcoded subset, and pins the hosted response KEY SETS against it,
        so a field added to the SDK read or to either hosted handler fails
        here instead of drifting silently. (The tuple itself is declared
        SDK-side and imports nothing from ``tortoise/hosted_api.py``, whose
        handlers spell their columns inline — the key-set assertion is what
        binds the hosted side.)
        """
        captured = _ha_mod._make_sdk(namespace=TEST_ORG_ID)._capture_session([
            {"role": "user",
             "content": "We decided to ship serve --http first."},
        ])
        session_id = captured["session_id"]

        served = next(
            row for row in client.get("/v1/sessions").json()["sessions"]
            if row["id"] == session_id)
        detail = client.get(f"/v1/sessions/{session_id}").json()

        read = _ha_mod._make_sdk(namespace=TEST_ORG_ID)._get_session(session_id)
        assert read is not None, (
            "the SDK session read must see a captured :Session — the capture "
            "lane writes no AgentSession Event (#3557)")
        # #3557 review (P2): the tuple is declared SDK-side; nothing imports
        # it from ``tortoise/hosted_api.py``, whose handlers spell their
        # columns inline. Pinning the hosted KEY SETS against it is what
        # converts "a field added to one read surface without the other fails
        # here" from a claim into a fact — a column ADDED to either handler
        # (the likely drift direction) reddens these lines.
        assert set(read) == set(detail) == set(SESSION_READ_FIELDS) | {
            "actor_display", "turn_points", "extracted_points", "source",
            # #15541: the capture diagnostic is DETAIL-only — served by the
            # hosted by-id handler AND by the SDK read that mirrors it, and
            # deliberately NOT by the list (`served`, asserted without it on the
            # next line). It is in this union because both detail doors carry it.
            "capture_diagnostics"}
        assert set(served) == set(SESSION_READ_FIELDS) | {"actor_display"}
        for field in SESSION_READ_FIELDS:
            # #3555: `extracted` is compared on ALL THREE surfaces now. It was
            # excluded below this comment because the list endpoint computed
            # that one field differently (legacy `pointKind IN
            # ['decision','statement']` against the SDK/detail non-turn
            # filter); the list now counts with the same predicate, so the
            # exclusion is retired WITH the divergence instead of left to hide
            # a re-divergence.
            assert read[field] == served[field], (
                f"{field} diverges between the SDK read ({read[field]!r}) "
                f"and GET /v1/sessions ({served[field]!r})")
            assert read[field] == detail[field], (
                f"{field} diverges between the SDK read ({read[field]!r}) "
                f"and GET /v1/sessions/{{id}} ({detail[field]!r})")
        # The hosted surfaces and the SDK read one node, so the shared field
        # list is one vocabulary. A zero count would make the parity
        # assertion vacuous — the mock extractor mints a TYPED point
        # ('statement', a kind the legacy pair counted too), so this test
        # binds SURFACE PARITY only; the predicate itself is discriminated by
        # test_list_sessions_extracted_counts_non_turn_points_regardless_of_kind
        # (#3555).
        assert read["extracted"] >= 1


# ═══════════════════════════════════════════════════════════════════════════════
# Session Detail
# ═══════════════════════════════════════════════════════════════════════════════


class _ScopedRecordConn:
    """A record connection that can CARRY THE TENANT SCOPE the shared read installs.

    ⛔ WHY THIS EXISTS (#10021 review P1). `get_session_detail` no longer calls
    `record_read._turns` directly: it calls `record_read.session_turns`, whose
    FIRST statement is `scope_connection(conn, org_id)` — a `set_config` plus a
    read-back of the GUC and of the role's RLS posture (`record_projection`).
    The doubles these legs used had only `close()`, so that line raised
    `AttributeError`, the door's fail-soft arm read it as "the record did not
    answer", and both legs stopped testing the rule they name (measured at head
    `a100a4430`: `2 failed`, both `'_Conn' object has no attribute 'cursor'`).

    The cursor ECHOES the tenant it was handed, so the real `scope_connection`
    verification passes, and answers NO rows otherwise — these legs supply the
    record's answer through their own `_turns` stub and assert the door's use of
    it. The scope INSTALL itself is pinned against an RLS-modelling connection in
    `tests/test_10000_turns_record_only.py`
    (`test_the_turn_read_is_scoped_so_rls_cannot_empty_it`), not here; what a leg
    asserting `statements` buys is that a door which STOPPED scoping reddens
    instead of passing on a double that never asked.
    """

    def __init__(self, *, narrative=()):
        self.tenant = None
        #: The `session_narrative` rows this connection answers with — the
        #: record's OWN account of `turn_count`, which the shared read needs to
        #: tell a COMPLETE answer from a short one.
        self.narrative = tuple(narrative)
        self.statements: list[str] = []

    def cursor(self):
        return _ScopedRecordCursor(self)

    def close(self):
        pass


class _ScopedRecordCursor:
    """The two `scope_connection` statements, the narrative row, and nothing else."""

    def __init__(self, conn):
        self._conn = conn
        self._rows: list = []

    def execute(self, sql, params=()):
        from tortoise.record_projection import TENANT_GUC_SQL, TENANT_SCOPE_SQL

        flat = " ".join(sql.split())
        self._conn.statements.append(flat)
        if flat == " ".join(TENANT_GUC_SQL.split()):
            self._conn.tenant = params[0]
            self._rows = [("",)]
        elif flat == " ".join(TENANT_SCOPE_SQL.split()):
            # `bypassing is False` is the posture the real read-back must
            # report; the tenant is the one this connection was just scoped to.
            self._rows = [{"tenant": self._conn.tenant, "bypassing": False}]
        elif "FROM public.session_narrative" in flat:
            self._rows = list(self._conn.narrative)
        else:
            # No turn row: the legs stub `_turns` themselves.
            self._rows = []
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


class TestSessionDetail:
    """GET /v1/sessions/{session_id} — session detail (#714)."""

    def test_detail_404_nonexistent(self, client):
        """404 when session doesn't exist."""
        r = client.get("/v1/sessions/nonexistent-session-id")
        assert r.status_code == 404, r.text

    def test_detail_response_shape(self, client):
        """Successful response includes turn_points, extracted_points, counts."""
        # Capture a session with content that triggers extraction
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "Let's use PostgreSQL for the backend."},
                {"role": "assistant", "content": "I think that's a good choice."},
            ],
            "session_id": "detail-shape-test",
        })
        assert r.status_code == 200, r.text
        sid = r.json()["session_id"]

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == sid
        assert "created_at" in body
        assert body["turns"] == 2
        assert body["extracted"] >= 1
        assert isinstance(body["turn_points"], list)
        assert isinstance(body["extracted_points"], list)
        assert len(body["turn_points"]) == 2
        assert len(body["extracted_points"]) >= 1
        # Turn shape
        turn = body["turn_points"][0]
        assert "id" in turn
        assert "role" in turn
        assert "content" in turn
        # Extracted point shape
        ep = body["extracted_points"][0]
        assert "id" in ep
        assert "content" in ep
        assert "kind" in ep

    def test_detail_refuses_visibly_when_the_record_cannot_answer(
            self, client, monkeypatch):
        """#8447: an unreadable RECORD must not serve `turns: []` as an answer.

        Instance 2 of the issue, in the shape it has at this tree: on an armed
        deployment the turns are RECORD rows (#10000/#10011) and the graph holds
        only the Session's counters — so when the record read fails, the
        fail-soft fallback has no graph copy to serve and `turns: []` is
        indistinguishable from a session with no turns. That is the refusal
        rendered as a legitimate empty answer, with its only signal in a WARNING
        the caller never reads.

        Measured precondition: the graph carries NO turn node for this session
        while the record does — which is exactly the state an armed capture
        leaves (#10000/#10011 keep the transcript in the RECORD and write only
        the Session's counters to the graph). The fixture's patched SDK init
        drops `event_log_path`, so the capture below lands in the graph and that
        copy is then removed — the precondition is ASSERTED, not assumed.

        Mutation: drop the `raise _record_unavailable()` (serve the graph-only
        `turns: []` with 200) — this test reds on the status code.
        """
        sid = "detail-record-refusal"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 2, r.json()

        import tortoise.hosted_api as ha

        # The record is ARMED (the read door's own predicate) and the graph holds
        # only the Session's counters — the armed shape, asserted.
        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "DETACH DELETE t", params={"sid": sid})
        left = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        assert left[0][0] == 0, left

        def _down(*_a, **_k):
            raise RuntimeError("the record is unreachable")

        monkeypatch.setattr(ha, "_open_record", _down)
        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the record held this session's transcript and could not answer, "
            f"and the read served 200 {r.json().get('turn_points')!r} instead: "
            f"{r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

        # The SAME request is byte-identical where the record CAN answer: the
        # refusal fires only when the caller would otherwise be told "no turns".
        from tortoise.record_read import Turn

        conn = _ScopedRecordConn()
        monkeypatch.setattr(ha, "_open_record", lambda: conn)
        monkeypatch.setattr(ha._record_read, "_turns", lambda *_a, **_k: [
            Turn(turn_id=f"{sid}_t0", index=0,
                 content="[user] We decided to use FalkorDB.",
                 speaker="user", created_at="2026-10-25T00:00:00+00:00"),
            Turn(turn_id=f"{sid}_t1", index=1, content="[assistant] Noted.",
                 speaker="assistant", created_at="2026-10-25T00:00:01+00:00"),
        ])
        ok = client.get(f"/v1/sessions/{sid}")
        assert ok.status_code == 200, ok.text
        assert len(ok.json()["turn_points"]) == 2, ok.json()["turn_points"]
        assert any("set_config" in s for s in conn.statements), (
            "the door read the record's turns without installing the tenant "
            "scope — under the production role that read is EMPTY, not an "
            "error, so 'the record did not answer' and 'the record holds "
            "nothing' become the same answer (#10000 review P0-1)")

    def test_detail_still_serves_the_graph_copy_when_the_record_cannot_answer(
            self, client, monkeypatch):
        """#8447 must not repeal #1591: a graph copy that EXISTS is still served.

        The refusal above is for the case the fallback cannot cover — nothing to
        serve. Without this test a mutant
        `if _record_read_failed: raise _record_unavailable()` passes the whole
        suite: the sibling test DELETES the graph's turn nodes before the call,
        so the guard is never reached with turns present.

        Shape: capture while UNARMED (the graph holds the turns — the pre-arming
        deployment), then arm the record and make its read fail. The caller must
        still get 200 and the SAME turns, not a 503.

        Mutation: drop the count comparison entirely, i.e.
        `if _record_read_failed: raise _record_unavailable()` — this test reds on
        the 503. (Dropping only an emptiness clause would NOT red here: this
        session's `turn_count` is 2 and the graph holds 2 nodes, so the count
        comparison alone keeps it at 200. The test that kills a bare emptiness
        test is `test_detail_serves_a_known_empty_capture`.)
        """
        sid = "detail-record-down-graph-copy"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 2, r.json()

        import tortoise.hosted_api as ha

        # ARMED for the READ only: the capture above already landed the graph
        # copy, which is the pre-arming state #1591 protects.
        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would pass without "
            "exercising the fallback at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, (
            "#1591 repealed: a graph copy that EXISTS was refused because the "
            f"record could not answer — {r.status_code} {r.text[:300]}")
        turns = r.json()["turn_points"]
        assert len(turns) == 2, turns
        assert [t["role"] for t in turns] == ["user", "assistant"], turns

    def test_detail_refuses_a_graph_copy_that_is_a_stale_prefix(
            self, client, monkeypatch):
        """#8447: a graph copy SHORTER than the session's own turn count is a
        truncated transcript, and `200` would render it as a complete one.

        The sibling tests cover the two obvious states — the graph copy is
        EMPTY (refuse) and the graph copy is COMPLETE (serve). This one is the
        third, and its shape is still reachable at this head by a route that is
        NOT the sweep's gate (that gate is gone: `_write_capture_turns` now
        takes the sweep's ids from BOTH stores — `_record_turn_residue`
        (the record's own rows) beside `prior_graph_turns` (the graph's own
        `CONTAINS`-wired turn ids) — and issues the graph
        `DETACH DELETE` under a bare `if stale:`). The route is the WRITE ORDER:
        `_write_session_and_turns` MERGEs the `:Session` (its `turn_count`
        included) BEFORE it calls `_write_capture_turns`, so any failure in the
        turn statement after that MERGE — a graph write that exhausts its
        retries, or a per-turn fallback that lands only part of the unrecorded
        window — leaves a session DECLARING 4 turns while the graph holds fewer.
        The READ door's refusal must not depend on the writer having succeeded,
        which is why this arm is pinned rather than assumed unreachable.

        With the record then unreachable, the fallback yields 2 turn_points
        while the response's own `turns` (the Session's `turn_count`) says 4 —
        the caller cannot tell the transcript is short, and the body even
        contradicts itself.

        The fixture patches the SDK init so captured turns land in the GRAPH, so
        the armed capture cannot be replayed end to end here. The state it
        leaves is reproduced directly and ASSERTED: `turn_count` 4 on the
        Session, with the last two turn nodes removed so the copy is a strict
        prefix (ids `_t0`/`_t1`).

        Mutation: drop the `served < expected` arm of
        `record_read.served_turn_count` — or restore the old emptiness-only test
        (`and not turns`) beside it — and this REDs on the 200, which is the
        silent truncation.
        """
        sid = "detail-record-down-stale-prefix"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
                {"role": "user", "content": "And Postgres for the record."},
                {"role": "assistant", "content": "Agreed."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 4, r.json()

        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "WHERE t.id IN $ids DETACH DELETE t",
            params={"sid": sid, "ids": [f"{sid}_t2", f"{sid}_t3"]})

        # The precondition, asserted rather than assumed: the graph copy is a
        # strict PREFIX (2 nodes) of a 4-turn transcript.
        nodes = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert nodes[0][0] == 2, nodes
        assert counts[0][0] == 4, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the fallback served a 2-turn PREFIX of a 4-turn transcript at "
            f"{r.status_code}: {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_serves_a_known_empty_capture(self, client, monkeypatch):
        """#8447: `turn_count: 0` is a CAPTURE THAT STORED NO TURNS — an empty
        graph copy is then the COMPLETE answer, not a truncated one.

        The neighbouring tests pin refuse-on-empty, refuse-on-prefix and
        serve-on-complete. None exercises the state where the session's OWN count
        is a known zero, because every capture they use stores two turns.
        Collapsing the count with `sess[2] or 0` made that state unanswerable: a
        record outage turned a truthful `200 {"turn_points": [], "turns": 0}`
        into a 503 — an over-block, the opposite of the silence #8447 forbids and
        just as wrong.

        Shape: a Session whose `turn_count` is 0 carrying no turn node — what a
        capture of zero turns leaves. The count is ASSERTED, so this cannot
        silently degrade into the absent-count case pinned next door.

        Mutation: restore `_expected_turns = sess[2] or 0` with an emptiness
        clause (`if _record_read_failed and not turns: raise`) — this REDs on the
        503.
        """
        sid = "detail-record-known-empty"
        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MERGE (s:Session {id:$sid}) "
            "SET s.created_at=$now, s.turn_count=0, s.is_episodic=true",
            params={"sid": sid, "now": "2026-10-25T00:00:00+00:00"})
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert counts[0][0] == 0, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, (
            "a session whose OWN count is zero has nothing to truncate, and the "
            f"read refused it anyway: {r.status_code} {r.text[:300]}")
        assert r.json()["turn_points"] == [], r.json()
        assert r.json()["turns"] == 0, r.json()

    def test_detail_refuses_a_graph_copy_that_is_a_stale_superset(
            self, client, monkeypatch):
        """#8447: the MIRROR of the prefix case — a copy LONGER than the
        session's own count is a transcript the session no longer has.

        `<` saw only truncation, so the direction the guard could not see is the
        one that survived. ⛔ NOT the sweep's gate: at this head the sweep runs
        unconditionally over `max(graph mark, record high-water)` (#10021), so a
        re-capture DOES remove the surplus. The superset is still reachable two
        ways, and the fixture builds the second:

          * a sweep whose journal half failed — the removal is journal-emitted,
            so a refused append leaves the graph nodes in place;
          * a graph copy written BEFORE the record was armed, on a session with
            no `turn_max_index`: the bound then falls back to
            `coalesce(s.turn_max_index, s.turn_count, 0)`, which substitutes a
            WINDOW length for the mark, and the record holds no rows to raise it
            (an unarmed capture wrote none).

        With the record unreachable the endpoint then served those points at 200
        beside its own `turns: 2` — a body that contradicts itself, and a
        transcript that is not the session's.

        Shape: capture 4 turns, then set the Session's `turn_count` to 2 leaving
        all four nodes in place — the residue a skipped or failed sweep leaves.
        Both the node count and the count are ASSERTED.

        Mutation: restore `len(turns) < _expected_turns` — this REDs on the 200.
        """
        sid = "detail-record-down-stale-superset"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
                {"role": "user", "content": "And Postgres for the record."},
                {"role": "assistant", "content": "Agreed."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 4, r.json()

        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MATCH (s:Session {id:$sid}) SET s.turn_count=2",
            params={"sid": sid})

        # The precondition, asserted rather than assumed: FOUR nodes, count TWO.
        nodes = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert nodes[0][0] == 4, nodes
        assert counts[0][0] == 2, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the fallback served a 4-node SUPERSET as a 2-turn transcript at "
            f"{r.status_code}: {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_refuses_a_copy_one_turn_short(self, client, monkeypatch):
        """#8447: the ±1 BOUNDARY of the count comparison — the shape a window
        length makes most likely, not a contrived one.

        The neighbouring pins are all at ±2 or at exact equality of the count
        (`:4255` 2-vs-2, `:4376` 0-vs-0, `:4306` 2-vs-4, `:4423` 4-vs-2). That
        leaves the boundary one step in unpinned: a mutant that tolerates an
        off-by-one —

            if len(turns) != _expected_turns and len(turns) != _expected_turns - 1: raise

        — passes every other test in this class. #8447 names exactly this
        boundary ("exactly-at-limit", "limit+1"), and the guard's own NAMED LIMITS
        note records that `turn_count` is a WINDOW LENGTH (`sdk.py:4295-4302`), so
        a one-turn discrepancy is the mildest form of the appending mismatch that
        note defers — the most likely truncation shape here, not the least.

        Shape: capture 4 turns, then remove ONLY the last turn node — a copy one
        turn short of the session's own count. Both numbers are ASSERTED, so this
        cannot silently degrade into the ±2 prefix case pinned above.

        Mutation: add a one-short tolerance to the count comparison — this REDs
        on the 200.
        """
        sid = "detail-record-down-off-by-one-short"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
                {"role": "user", "content": "And Postgres for the record."},
                {"role": "assistant", "content": "Agreed."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 4, r.json()

        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "WHERE t.id = $id DETACH DELETE t",
            params={"sid": sid, "id": f"{sid}_t3"})

        # The precondition, asserted rather than assumed: THREE nodes, count FOUR.
        nodes = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert nodes[0][0] == 3, nodes
        assert counts[0][0] == 4, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the fallback served a 3-turn copy of a 4-turn transcript — one turn "
            f"short — at {r.status_code}: {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_refuses_a_copy_one_turn_long(self, client, monkeypatch):
        """#8447: the MIRROR of the ±1 boundary — exactly one turn LONGER than
        the session's own count is still not the session's transcript.

        `test_detail_refuses_a_copy_one_turn_short` kills the `- 1` tolerance;
        this kills the `+ 1` one, which is a separate line and survives every
        other pin in this class for the same reason (the existing superset case is
        at +2, `:4423`). Without it, one direction of the boundary is pinned and
        the other is not, and a future "off-by-one is harmless" adjustment in that
        direction restores a body that contradicts itself with a fully green
        suite.

        Shape: capture 4 turns, then set the Session's `turn_count` to 3 leaving
        all four nodes in place — the state a 3-turn re-capture leaves when the
        stale-turn sweep is skipped. Both numbers are ASSERTED.

        Mutation: add a one-long tolerance to the count comparison — this REDs on
        the 200.
        """
        sid = "detail-record-down-off-by-one-long"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
                {"role": "user", "content": "And Postgres for the record."},
                {"role": "assistant", "content": "Agreed."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 4, r.json()

        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MATCH (s:Session {id:$sid}) SET s.turn_count=3",
            params={"sid": sid})

        # The precondition, asserted rather than assumed: FOUR nodes, count THREE.
        nodes = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert nodes[0][0] == 4, nodes
        assert counts[0][0] == 3, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the fallback served a 4-node copy as a 3-turn transcript — one turn "
            f"long — at {r.status_code}: {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_refuses_when_the_session_has_no_turn_count(
            self, client, monkeypatch):
        """#8447: an ABSENT count is not a known zero — it is an unknown, and the
        read refuses rather than assert "no turns" on a session it cannot count.

        The commit path's `MERGE (s:Session)` (`hosted_api.py:16928`) and the held
        path (`:18036`) create Session nodes with no `turn_count` at all; a
        legacy capture whose count went missing looks identical from here.
        Collapsing that None into 0 (`sess[2] or 0`) folded it into the emptiness
        test by accident — this pins the split as deliberate, and pins WHICH way
        the unknown falls. The cost is the over-block disclosed at the guard: a
        commit-only session on a journaling deployment is refused while the record
        is down. That is the fail-closed direction, chosen because the alternative
        asserts an emptiness this arm cannot verify.

        Shape: a Session created with NO `turn_count` and no turn node — the
        commit path's node. The ABSENCE is ASSERTED, so this cannot silently
        become the known-zero case pinned next door.

        Mutation: treat absent as zero (`if _expected_turns is None: pass`) —
        this REDs on the 200.
        """
        sid = "detail-record-no-turn-count"
        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MERGE (s:Session {id:$sid}) "
            "SET s.created_at=$now, s.is_episodic=true",
            params={"sid": sid, "now": "2026-10-25T00:00:00+00:00"})
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert counts[0][0] is None, counts

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the session carries no turn_count, so its empty copy is evidence of "
            f"nothing and must not be served as an answer: {r.status_code} "
            f"{r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_refuses_an_uncountable_copy_that_is_not_empty(
            self, client, monkeypatch):
        """#8447: an ABSENT count refuses a NON-EMPTY copy too — the size of the
        copy is not evidence, because absent means no bound was ever written.

        The sibling test above pins absent + EMPTY. That test alone cannot
        distinguish "refuse an UNCOUNTABLE copy" from "refuse an EMPTY copy", so
        it survived a guard written as `if _expected_turns is None: if not
        turns: raise`. That guard served a non-empty absent-count copy at 200 as
        a complete transcript — the #8447 shape on the one population with no
        count to check it against: a copy that cannot be proven a PREFIX or a
        SUPERSET of the session is not the session.

        Shape: a Session with NO `turn_count` and TWO turn nodes, record read
        failing. Both the absence and the node count are ASSERTED.

        Mutation: restore the size test (`if _expected_turns is None: if not
        turns: raise`) — this REDs on the 200. Mutation: treat absent as known
        zero (`_expected_turns = 0`) — this REDs too (2 != 0).
        """
        sid = "detail-record-no-turn-count-with-turns"
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
            ],
            "session_id": sid,
        })
        assert r.status_code == 200, r.text
        assert r.json()["turns"] == 2, r.json()

        import tortoise.hosted_api as ha

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        # Drop the count, KEEP the turns: the legacy population `turn_count`
        # cannot bound. Both halves of the shape are then asserted below rather
        # than assumed.
        proj.g.query(
            "MATCH (s:Session {id:$sid}) REMOVE s.turn_count",
            params={"sid": sid})
        counts = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
            params={"sid": sid}).result_set
        assert counts[0][0] is None, counts
        nodes = proj.g.query(
            "MATCH (s:Session {id:$sid})-[:CONTAINS]->(t:Point {pointKind:'event'}) "
            "RETURN count(t)", params={"sid": sid}).result_set
        assert nodes[0][0] == 2, nodes

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None, (
            "the read door resolves no record tenant — this test would not reach the "
            "fallback arm at all")
        monkeypatch.setattr(ha, "_open_record", lambda: (_ for _ in ()).throw(
            RuntimeError("the record is unreachable")))

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the session carries no turn_count, so a 2-node copy cannot be "
            "proven complete — serving it is the silent-truncation shape: "
            f"{r.status_code} {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_refuses_a_short_record_answer_instead_of_a_contradicting_body(
            self, client, monkeypatch):
        """⛔ #10021 review P2: a record that ANSWERED SHORT is not served as 200.

        The completeness guard used to run only when the record read RAISED, so
        this exact session was served `200 {"turns": 4, "turn_points": [2
        rows]}` — the two numbers in one body taken from two stores with nothing
        reconciling them, which is the truncated-result-indistinguishable-from-
        complete shape #8447 exists to prevent, arriving through the SUCCESS
        path. The record STATES 4 turns (`session_narrative.turn_count`, its own
        account) and holds 2; the graph holds no turn node, so the union is 2.

        Both arms now ask ONE rule (`record_read.served_turn_count`), and a
        transcript shorter than the larger claim is refused with the same
        explicit error the failure arm uses. Serving the 2 rows with `turns: 2`
        was the other candidate and is rejected: it keeps the body consistent but
        makes a provably incomplete transcript look complete.

        Mutation: put the predicate back behind `if _record_read_failed:` — this
        REDs on the 200 (and on the contradicting body it serves).
        """
        sid = "detail-record-answers-disagreeing"
        import tortoise.hosted_api as ha
        from tortoise.record_read import Turn

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MERGE (s:Session {id:$sid}) "
            "SET s.created_at=$now, s.is_episodic=true, s.turn_count=4",
            params={"sid": sid, "now": "2026-10-25T00:00:00+00:00"})

        # The record's OWN account says 4 turns while it holds 2: the partial
        # shape that must not be served as a complete transcript.
        conn = _ScopedRecordConn(narrative=[(None, None, 0, 4)])

        # #10021: the shared read predicate also asks the JOURNAL half of the
        # capability question, so an armed read needs both — the DSN alone is
        # the write's arming, not the record's tenure of these turns.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        assert ha._record_tenant_for_read({"org_id": "org-1"}) is not None
        monkeypatch.setattr(ha, "_open_record", lambda: conn)
        monkeypatch.setattr(ha._record_read, "_turns", lambda *_a, **_k: [
            Turn(turn_id=f"{sid}_t0", index=0, content="[user] from record 0.",
                 speaker="user", created_at="2026-10-25T00:00:00+00:00"),
            Turn(turn_id=f"{sid}_t1", index=1, content="[assistant] from record 1.",
                 speaker="assistant", created_at="2026-10-25T00:00:01+00:00"),
        ])

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 503, (
            "the record answered SHORT of its own count — a 200 here serves "
            f"2 rows under `turns: 4`: {r.status_code} {r.text[:300]}")
        assert r.json()["detail"]["error_code"] == "record_unavailable", r.json()

    def test_detail_publishes_the_served_length_when_the_record_holds_more_than_the_window(
            self, client, monkeypatch):
        """The OTHER direction: `turns` must describe the transcript served.

        An armed append leaves the record holding `offset + window` rows while
        `s.turn_count` is the WINDOW length, so publishing the window put a 2
        above a 4-row list — the same self-contradicting body from the other
        side. The union IS the complete transcript: it is served, with its own
        length.

        ⛔ THE SHAPE IS THE WRITER'S OWN, WINDOW COUNT AND ALL (#10021 review P2).
        This pin used to build `narrative.turn_count = 4` — a value the writer
        NEVER produces for an append (`sdk._write_session_and_turns` stores
        `turn_count = len(turns)` for the window it is writing, and
        `SessionRecorded` carries that same value into
        `public.session_narrative.turn_count`), so the pin passed on the one
        shape that `served != expected` could not refuse and `served_turn_count`
        refused the real one. Every number here is what the writer actually
        leaves after an append at `turn_offset=2`: four record rows `_t0.._t3`,
        `s.turn_count = 2` (the last WINDOW), `s.turn_max_index = 3` (the
        id-space end the append reaches), and the record's own
        `turn_count = 2` — SAME as the session's, so `expected` is 2 against 4
        served.

        Mutation: publish `sess[2]` again — this REDs on `turns == 4`. Restore
        the `served != expected` refusal in `record_read.served_turn_count` —
        this REDs on the 503.
        """
        sid = "detail-record-appended-window"
        import tortoise.hosted_api as ha
        from tortoise.record_read import Turn

        proj = ha._make_sdk(namespace=TEST_ORG_ID)._get_proj()
        proj.g.query(
            "MERGE (s:Session {id:$sid}) "
            "SET s.created_at=$now, s.is_episodic=true, s.turn_count=2, "
            "    s.turn_max_index=3",
            params={"sid": sid, "now": "2026-10-25T00:00:00+00:00"})

        # ⛔ The record's own count is the WINDOW length too, exactly as the
        # writer leaves it — not a whole-run count, which no append produces.
        conn = _ScopedRecordConn(narrative=[(None, None, 0, 2)])
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", "/tmp/no-journal-needed")
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-record")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-record")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        monkeypatch.setattr(ha, "_open_record", lambda: conn)
        monkeypatch.setattr(ha._record_read, "_turns", lambda *_a, **_k: [
            Turn(turn_id=f"{sid}_t{i}", index=i,
                 content=f"[user] turn {i}.", speaker="user",
                 created_at="2026-10-25T00:00:00+00:00")
            for i in range(4)
        ])

        r = client.get(f"/v1/sessions/{sid}")
        assert r.status_code == 200, (
            "a COMPLETE append was refused — its four record rows are the whole "
            "transcript and `turn_count` is only the last window: "
            f"{r.status_code} {r.text[:300]}")
        body = r.json()
        assert len(body["turn_points"]) == 4, body["turn_points"]
        assert body["turns"] == 4, (
            "the body publishes the WINDOW length above the transcript it "
            f"serves: turns={body['turns']!r} over {len(body['turn_points'])} rows")

    def test_detail_exposes_the_session_source_node(self, client):
        """#3809: the detail carries the session's graph Source node
        (``session:<id>``, sourceKind ``agentSession``) so
        ``tortoise session verify`` can prove the "in the graph as a source"
        link over the REST surface rather than inferring it from turn points.

        Mutation: drop the ``source`` query/field from ``get_session_detail`` —
        the key is absent and this REDs."""
        r = client.post("/v1/sessions", json={
            "conversation": [
                {"role": "user", "content": "We decided to use FalkorDB."},
                {"role": "assistant", "content": "Noted."},
            ],
            "session_id": "detail-source-test",
        })
        assert r.status_code == 200, r.text
        sid = r.json()["session_id"]
        body = client.get(f"/v1/sessions/{sid}").json()
        assert "source" in body, body
        assert body["source"] is not None, body
        assert body["source"]["url"] == f"session:{sid}"
        assert body["source"]["sourceKind"] == "agentSession"

    def test_detail_cross_team_isolation(self, client):
        """Session from a different namespace is not found (404).

        The harness patches TortoiseSDK to use a shared temp DB, but
        namespaces isolate graphs — a session written to namespace
        ``test_hosted_other_team_999_<uuid>`` (epic #1647 T7 per-test
        namespace) is invisible to the endpoint which resolves
        ``TEST_ORG_ID`` (``team-001``).
        """
        from datetime import datetime  # noqa: I001
        from tortoise.hosted_api import _make_sdk

        sdk_b = _make_sdk(namespace=f"test_hosted_other_team_999_{os.urandom(4).hex()}")
        proj_b = sdk_b._get_proj()
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017

        # Create a session + turn point in other-team's graph
        proj_b.g.query(
            "CREATE (s:Session {id:'team-b-session', created_at:$now, turn_count:1})",
            params={"now": now},
        )
        proj_b.g.query(
            "CREATE (t:Point {id:'team-b-session_t0', content:'[user] secret', "
            "pointKind:'event', is_operator:false, status:'draft', "
            "createdAt:$now, updatedAt:$now})",
            params={"now": now},
        )
        proj_b.g.query(
            "MATCH (s:Session {id:'team-b-session'}), "
            "(t:Point {id:'team-b-session_t0'}) "
            "MERGE (s)-[:CONTAINS]->(t)",
        )

        # Team A (client) tries to access team B's session → 404
        r = client.get("/v1/sessions/team-b-session")
        assert r.status_code == 404, (
            f"cross-team isolation broken: expected 404, got {r.status_code}"
        )

    def test_detail_role_parsing_no_brackets(self, client):
        """Content without [role] prefix → role 'unknown'."""
        from datetime import datetime  # noqa: I001
        from tortoise.hosted_api import _make_sdk

        sdk = _make_sdk(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017

        # Create a session with a turn point that has no [role] prefix
        proj.g.query(
            "CREATE (s:Session {id:'role-test-session', created_at:$now, turn_count:1})",
            params={"now": now},
        )
        proj.g.query(
            "CREATE (t:Point {id:'role-test-session_t0', content:'no brackets here', "
            "pointKind:'event', is_operator:false, status:'draft', "
            "createdAt:$now, updatedAt:$now})",
            params={"now": now},
        )
        proj.g.query(
            "MATCH (s:Session {id:'role-test-session'}), "
            "(t:Point {id:'role-test-session_t0'}) "
            "MERGE (s)-[:CONTAINS]->(t)",
        )

        r = client.get("/v1/sessions/role-test-session")
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["turn_points"]) == 1
        assert body["turn_points"][0]["role"] == "unknown"
        assert body["turn_points"][0]["content"] == "no brackets here"


# ═══════════════════════════════════════════════════════════════════════════════
# HSTS Header
# ═══════════════════════════════════════════════════════════════════════════════


class TestHSTSHeader:
    """Strict-Transport-Security header present on all responses."""

    HSTS_VALUE = "max-age=31536000; includeSubDomains"

    def test_hsts_on_health(self, client):
        r = client.get("/health")
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_secured_endpoint(self, client):
        r = client.get("/v1/points")
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_error_response(self, unauth_client):
        r = unauth_client.get("/v1/points")
        assert r.status_code == 401
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_create_point(self, client):
        r = client.post("/v1/points", json={"content": "hsts test"})
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_team_info(self, client):
        r = client.get("/v1/team")
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_create_key(self, client):
        r = client.post("/v1/team/keys")
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE

    def test_hsts_on_session_capture(self, client):
        r = client.post(
            "/v1/sessions",
            json={"conversation": [{"role": "user", "content": "hi"}]},
        )
        assert r.headers.get("Strict-Transport-Security") == self.HSTS_VALUE


class TestSecurityHeaders:
    """Additional security headers beyond HSTS."""

    def test_x_content_type_options(self, client):
        r = client.get("/v1/points")
        assert r.headers.get("X-Content-Type-Options") == "nosniff"

    def test_x_frame_options(self, client):
        r = client.get("/v1/points")
        assert r.headers.get("X-Frame-Options") == "DENY"

    def test_x_xss_protection(self, client):
        r = client.get("/v1/points")
        assert r.headers.get("X-XSS-Protection") == "1; mode=block"

    def test_security_headers_on_error(self, unauth_client):
        r = unauth_client.get("/v1/points")
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert r.headers.get("X-Frame-Options") == "DENY"
        assert r.headers.get("X-XSS-Protection") == "1; mode=block"


# ═══════════════════════════════════════════════════════════════════════════════
# Internal Endpoints
# ═══════════════════════════════════════════════════════════════════════════════

_INTERNAL_KEY = "test-internal-shared-secret-xyz"


@pytest.fixture
def internal_client():
    """TestClient with auth override + internal key configured.

    Combines the client fixture's team auth bypass with
    FASTAPI_INTERNAL_KEY set so _check_internal passes.
    """
    import tortoise.hosted_api as ha_mod  # noqa: F401

    old_key = os.environ.get("FASTAPI_INTERNAL_KEY", "")
    os.environ["FASTAPI_INTERNAL_KEY"] = _INTERNAL_KEY

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")

        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        _orig_init = _patch_tortoise_sdk_init(db_path)
        # #2273/#1950: pin TORTOISE_DB_PATH to the SAME temp DB the patched
        # init forces, so the KEEPALIVE ANCHOR stays usable.
        #
        # What is NOT the reason (measured 2026-11-10, unpinned = pre-fix): the
        # C3 seed below and the mint's team lookup already share ONE database —
        # the seed writes through `_make_sdk` and the mint reads through that
        # same SDK's `_get_registry()` (`sdk.py::_get_registry` uses the
        # existing connection, not `_registry_anchor()`), and the patched
        # `__init__` forces BOTH onto `db_path`. `-k TestBodySweepCaps` is
        # **4 passed** with the pin removed entirely.
        #
        # What the pin fixes: `_make_sdk` also maintains the process-lifetime
        # keepalive anchor, created through the same patched `__init__` and so
        # bound to `db_path` — but `_anchor_usable()` compares the anchor's real
        # path against `_resolve_embedded_db_path()`, i.e. `TORTOISE_DB_PATH`.
        # Unpinned, that comparison is False on EVERY access, so a healthy
        # anchor is evicted + closed + recreated per call (#1607/#1950: "the
        # anchor is not process-lifetime", plus the #2172 evict/create race).
        _prev_db_path = _pin_db_path(db_path)

        try:
            # C3 (#2112): seed the Team node the auth override bypasses — the
            # registry mint path (sdk._apikey_create) validates the team exists
            # (mirror of the client fixture's seed; production teams always
            # exist — the override skips the resolution that would have found
            # them). Inside the `try` so a seed failure still restores the env.
            import tortoise.hosted_api as ha_mod2
            ha_mod2._make_sdk(namespace="registry")._get_registry().query(
                "CREATE (t:Team {id:$id})",
                params={"id": TEST_ORG_ID},
            )
            with _verdict_client(app) as tc:
                yield tc
        finally:
            _restore_db_path(_prev_db_path)
            _restore_tortoise_sdk_init(_orig_init)
            app.dependency_overrides.clear()
            os.environ["FASTAPI_INTERNAL_KEY"] = old_key


def _assert_fixture_pins_anchor_db_path(fixture_name: str) -> None:
    """#2273/#1950: the fixture must pin `TORTOISE_DB_PATH` to the DB its patched
    `__init__` forces, so the keepalive ANCHOR stays usable.

    What the pin is NOT for (measured 2026-11-10, embedded lane, this file):
    the C3 seed and the mint's team lookup already share ONE database — the
    patch forces every SDK the fixture's app builds onto its temp DB, and the
    mint reads through that same SDK's own connection (`_get_registry`), never
    through `_registry_anchor()`. `-k TestBodySweepCaps` is 4 passed with the
    pin removed entirely, so nothing here depends on the seed landing in the
    anchor's DB.

    What it IS for: `_make_sdk` also creates the process-lifetime keepalive
    anchor through the same patched `__init__`, so the anchor is bound to the
    temp DB — but `_anchor_usable(anchor, _resolve_embedded_db_path())`
    compares it against `TORTOISE_DB_PATH`. Unpinned, that comparison is False
    on EVERY access, so a healthy anchor is evicted, closed and recreated per
    registry access: the process-lifetime guarantee it exists for (#1607) is
    void, and the evict/create path is the #2172 race.

    Measured 2026-11-10 (embedded lane):

        fixed:              pin == forced == anchor._proj._path   usable=True
        unpinned (pre-fix): .pin=<guard>/tortoise.db
                            .anchor_path=<fixture tmp>/test.db  usable=False
    """
    import tortoise.hosted_api as ha

    pin = os.environ.get("TORTOISE_DB_PATH") or ""
    assert pin, (
        f"{fixture_name} must pin TORTOISE_DB_PATH (#2273/#1950): the patch "
        "forces the fixture's SDKs onto its temp DB while _anchor_usable() "
        "compares the keepalive anchor against the ambient (here: unset) "
        "env, so the anchor can never match and is recreated per access")
    # ⛔ THIS IS THE DISCRIMINATING ASSERTION (#2273 review finding 1). A wrong
    # pin — set, but to a DIFFERENT DB than the fixture patches its SDKs onto —
    # is the #2273 divergence, and only this comparison can see it:
    # `_resolve_embedded_db_path()` echoes the pin back verbatim whenever its
    # dirname is creatable, so the policy comparison below passes for any pin at
    # an existing directory. Measured: pinning `internal_client` to
    # `/tmp/not-the-fixture-db.db` leaves the policy assertion GREEN.
    forced = _FORCED_DB_PATH
    assert forced, (
        f"{fixture_name} guard must run with the fixture ACTIVE: no patched "
        "TortoiseSDK.__init__ recorded the DB path it forces (#2273)")
    assert pin == forced, (
        f"{fixture_name}'s TORTOISE_DB_PATH pin ({pin!r}) must be the DB its "
        f"patched TortoiseSDK.__init__ forces ({forced!r}) — otherwise "
        "_anchor_usable() compares the keepalive anchor (bound to that DB) "
        "against the ambient pin, is False on every access, and the healthy "
        "anchor is evicted + recreated per registry access (#2273/#1950)")
    assert pin == ha._resolve_embedded_db_path(), (
        f"{fixture_name}'s TORTOISE_DB_PATH pin ({pin!r}) must be the path "
        "_resolve_embedded_db_path() returns "
        f"({ha._resolve_embedded_db_path()!r}) — otherwise _anchor_usable() "
        "can never match the anchor the fixture seeded")

    if os.environ.get("TORTOISE_DB_URI"):
        # URI mode: `_registry_anchor()` is the #4661 probe cache, not a
        # `_FALLBACK_KEEPALIVE` anchor, so there is no embedded DB for the
        # anchor to hold. (The pin is still load-bearing here: it is half of
        # `_registry_probe_identity()`, so it reaches the probe's derived graph
        # name.) The pin assertions above are this lane's whole contract.
        return

    anchor = ha._registry_anchor()
    anchor_path = getattr(getattr(anchor, "_proj", None), "_path", None)
    # ⛔ THESE TWO ARE POST-CONDITIONS, NOT DETECTORS (review P2, this head).
    # `_registry_anchor()` evicts an unusable anchor and rebuilds it from
    # `_resolve_embedded_db_path()`, i.e. from the pin — so an anchor bound to
    # the wrong DB is REPAIRED here instead of reported, and both arms pass by
    # construction once the pin is right (planting a drifted anchor in
    # `_FALLBACK_KEEPALIVE` leaves this guard green). The discriminating
    # assertion is `pin == forced` above (pin wrong → 3 failed; pin removed →
    # 3 failed). What these establish is that the policy is CONSISTENT after
    # the pin: the anchor addresses the pinned DB, and it is the cached handle
    # on the next access (no rebuild).
    assert ha._anchor_usable(anchor, pin), (
        f"{fixture_name}'s registry anchor is bound to a different DB than "
        f"its TORTOISE_DB_PATH pin ({anchor_path!r} != {pin!r}) — "
        "`_registry_anchor()` would normally repair that, so this failing "
        "means the pin itself is wrong (see `pin == forced` above)")
    assert ha._registry_anchor() is anchor, (
        "the registry anchor must be the CACHED handle on the next access "
        "(#1607) — a rebuild here means it was evicted, which after a correct "
        "pin can only come from a dead daemon")


# ⛔ `embedded_only` IS LOAD-BEARING — FOR THE ANCHOR ARMS, NOT THE PIN ASSERTION.
# What the mark buys: `test_hosted_api.py` is in `config/ci-surfaces.yml`
# `slow_files` (not `carve_out`), so the docker slow leg DOES run this file in
# full — but that leg exports `TORTOISE_DB_URI`, and the guard returns at the
# URI branch above before it reaches its anchor arms. Unmarked, the guards
# would still execute there and `pin == forced` would still catch a missing
# pin (measured: marks stripped, docker-shape lane → 4 passed; marks stripped
# + `_pin_db_path` made a no-op → 3 failed, 1 passed), so the pin assertion is
# NOT what the mark protects — the URI-less anchor/identity arms are, and
# without the mark they run in NO CI job. `test-d14-hosted-api` selects by
# `-m embedded_only` with no URI precisely for them: the mark is what makes
# those legs execute on every PR. Unmarked, a guard is deselected from D14
# (and is stopped nowhere else). (D14's checked-in manifest accepts supersets,
# so new marks need no manifest edit.)


@pytest.mark.embedded_only  # #2273 pins-anchor guard: URI-less anchor/identity legs (D14)
def test_internal_client_pins_the_db_path_its_anchor_reads(internal_client):
    """#2273: `internal_client` must not seed one DB and read another."""
    _assert_fixture_pins_anchor_db_path("internal_client")


@pytest.mark.embedded_only  # #2273 pins-anchor guard: URI-less anchor/identity legs (D14)
def test_unauth_client_pins_the_db_path_its_anchor_reads(unauth_client):
    """#2273: same omission, same failure — pinned for `unauth_client`."""
    _assert_fixture_pins_anchor_db_path("unauth_client")


@pytest.mark.embedded_only  # #1950/#2273 pins-anchor guard: URI-less anchor/identity legs (D14)
def test_client_pins_the_db_path_its_anchor_reads(client):
    """#1950/#2273: the sibling `client` pin is guarded by the same check.

    The fix was extracted so the three fixtures `cannot drift again` — that
    claim is only true if all three are asserted, not just the two that were
    missing the pin.
    """
    _assert_fixture_pins_anchor_db_path("client")


def test_the_forced_path_record_does_not_outlive_its_fixture():
    """#2273 review finding 1: `assert forced` must mean "a fixture is ACTIVE".

    ``_FORCED_DB_PATH`` is written by :func:`_patch_tortoise_sdk_init` and read
    by :func:`_assert_fixture_pins_anchor_db_path`. If teardown does not clear
    it, the arm is satisfied by a PREVIOUS test's temp DB — which is already
    deleted — so a guard run with no fixture active compares the pin against a
    dead path and reports a wrong-pin failure instead of the real one. The
    record is per-fixture-activation state, so teardown must reset it.

    Ordering-independent by construction: it drives the real patch/restore pair
    rather than relying on another test having leaked a value, and it drives it
    through :func:`_forced_db_path_patch` so the cleanup is a ``finally`` and
    not straight-line code after an assertion (#2273 review, exception-safety:
    a guard whose cleanup runs only when it passes is a guard that damages the
    run it is supposed to explain).
    """
    with _forced_db_path_patch("/tmp/tt_not_a_real_db/test.db"):
        assert _FORCED_DB_PATH == "/tmp/tt_not_a_real_db/test.db", (
            "the patch must record the path it forces — otherwise the pin "
            "guard at _assert_fixture_pins_anchor_db_path has nothing to "
            "compare against")
    assert _FORCED_DB_PATH is None, (
        f"teardown must clear the recorded forced path (still "
        f"{_FORCED_DB_PATH!r}): a stale record makes `assert forced` pass for a "
        "run with NO fixture active, so the guard cannot tell an active "
        "fixture from a dead one (#2273 review finding 1)")


def test_the_forced_path_record_is_cleared_even_when_the_guard_body_fails():
    """#2273 review, exception-safety: the FAILING path must clean up too.

    The sibling teardown guard drives the real patch/restore pair. If that pair
    were straight-line code, the one case the guard exists to report — a red
    assertion inside its body — would also be the case where it skipped its own
    restore, leaving ``TortoiseSDK.__init__`` rebound to the forcing closure
    and ``_FORCED_DB_PATH`` set for the rest of the process. The PR body's
    mutant A (recording removed) reds the sibling guard exactly that way, and
    on a full-file run it would turn one honest failure into hundreds of
    misattributed ones. This test injects that failure and asserts BOTH halves
    of the restore ran.

    Not marked ``embedded_only``: like its sibling it needs no DB (the patch
    replaces the constructor, so nothing is ever opened) and runs in both legs.
    """
    orig_init = _ha_mod.TortoiseSDK.__init__

    with (
        pytest.raises(RuntimeError, match="stand-in for a red assertion"),
        _forced_db_path_patch("/tmp/tt_not_a_real_db/test.db"),
    ):
        assert _FORCED_DB_PATH == "/tmp/tt_not_a_real_db/test.db", (
            "the patch must record the path it forces")
        raise RuntimeError("stand-in for a red assertion inside the guard")

    assert _FORCED_DB_PATH is None, (
        f"the FAILING path must still clear the recorded forced path (still "
        f"{_FORCED_DB_PATH!r}): a stale record makes `assert forced` pass for a "
        "run with NO fixture active, so the pin guard silently validates a dead "
        "fixture (#2273 review, exception-safety)")
    assert _ha_mod.TortoiseSDK.__init__ is orig_init, (
        "the FAILING path must still restore TortoiseSDK.__init__ — otherwise "
        "every later SDK in this process opens one stray temp DB, so one "
        "honest failure becomes hundreds of misattributed ones")


def test_register_journals_minted_team_graph(tmp_path, monkeypatch):
    """#1686: /v1/register's team_* mint is journaled (registry branch —
    the direct select_graph mint, not team_create) so the session sweep
    drops it. Mirrors the billing_client embedded pattern: delenv URI +
    TORTOISE_DB_PATH → the register handler constructs embedded; a temp
    journal env makes the membership assertion exact. No docker needed."""
    import os as _os

    from tests._embedded import _read_journal_file
    from tortoise.hosted_api import app

    db = _os.path.join(tmp_path, "register_api.db")
    journal = tmp_path / "register.graphs.jsonl"
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", db)
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("TORTOISE_TEST_JOURNAL_FILE", str(journal))
    with _verdict_client(app) as tc:
        r = tc.post("/v1/register", json={
            "email": "journal-owner@example.com",
            "password": "supersecret1",
        })
    assert r.status_code == 200, r.text
    body = r.json()
    gn = body["graph_name"]
    assert gn.startswith("org_")
    assert gn in _read_journal_file(str(journal)), \
        "register_user mint must be journaled (#1686)"


class TestInternalProvision:
    """POST /internal/provision — tenant provisioning."""

    INTERNAL_HEADERS = {"Authorization": f"Bearer {_INTERNAL_KEY}"}  # noqa: RUF012

    def test_provision_valid_returns_200(self, internal_client):
        payload = {
            "org_id": "provisioned-team-1",
            "org_name": "Provisioned Team",
            "api_key_hash": "abc123hash",
            "created_by": "user-001",
        }
        r = internal_client.post("/internal/provision", json=payload, headers=self.INTERNAL_HEADERS)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "provisioned"
        assert body["org_id"] == "provisioned-team-1"
        assert "graph_name" in body


    def test_provision_free_text_display_name_and_controls(self, internal_client):
        """#16812: /internal/provision accepts free-text org_name (apostrophe,
        punctuation, Unicode) and rejects control chars / over-length (org_id
        stays strict)."""
        base = {"org_id": "freetext-16812", "api_key_hash": "abc123hash",
                "created_by": "user-16812"}
        for name in ("Ben O'Hara", "\u00d3 h\u00c1ra & Co.", "Acme, Inc."):
            r = internal_client.post("/internal/provision",
                                     json={**base, "org_name": name},
                                     headers=self.INTERNAL_HEADERS)
            assert r.status_code == 200, (name, r.text)
        for bad in ("Bad\x00Name", "line\nbreak", "A" * 65):
            r = internal_client.post("/internal/provision",
                                     json={**base, "org_name": bad},
                                     headers=self.INTERNAL_HEADERS)
            assert r.status_code == 400, (bad, r.text)
        # org_id namespace seam stays strict
        r = internal_client.post("/internal/provision",
                                 json={**base, "org_id": "bad id!",
                                       "org_name": "Ben O'Hara"},
                                 headers=self.INTERNAL_HEADERS)
        assert r.status_code == 400, r.text

    def test_provision_journals_minted_graph(self, internal_client, monkeypatch, tmp_path):
        """#1686: /internal/provision's team_* mint (tenant_provision) is
        journaled via the product-side seam so the session sweep drops it."""
        from tests._embedded import _read_journal_file

        journal = tmp_path / "provision.graphs.jsonl"
        monkeypatch.setenv("TORTOISE_TEST_JOURNAL_FILE", str(journal))
        payload = {
            "org_id": "provisioned-team-9",
            "org_name": "Provisioned Team 9",
            "api_key_hash": "abc123hash",
            "created_by": "user-009",
        }
        r = internal_client.post("/internal/provision", json=payload,
                                 headers=self.INTERNAL_HEADERS)
        assert r.status_code == 200, r.text
        gn = r.json()["graph_name"]
        assert gn.startswith("org_")
        assert gn in _read_journal_file(str(journal)), \
            "tenant_provision mint must be journaled (#1686)"

    def test_provision_does_not_journal_a_graph_it_did_not_mint(
            self, internal_client, monkeypatch, tmp_path):
        """#7795 review P2-3: `provision_tenant` takes a CALLER-SUPPLIED
        `org_id` (`body.get("org_id")`) with no existence guard, so an
        unconditional journal append would hand the session sweep a graph
        THIS call did not create — a live tenant graph for DETACH+DELETE.
        The append is existence-guarded (mirroring
        `_eager_provision_org_graph`): a provision whose graph already
        carries a `TeamMeta` mints nothing and must NOT journal it."""
        from tests._embedded import _read_journal_file

        journal = tmp_path / "provision_preexisting.graphs.jsonl"
        monkeypatch.setenv("TORTOISE_TEST_JOURNAL_FILE", str(journal))
        payload = {
            "org_id": "provisioned-team-preexisting",
            "org_name": "Provisioned Team Preexisting",
            "api_key_hash": "abc123hash",
            "created_by": "user-pe",
        }
        # First call mints the graph (and journals it — pinned by the test
        # above).
        r1 = internal_client.post("/internal/provision", json=payload,
                                  headers=self.INTERNAL_HEADERS)
        assert r1.status_code == 200, r1.text
        gn = r1.json()["graph_name"]
        assert gn in _read_journal_file(str(journal))
        # Reset the RECORD only: the graph (and its TeamMeta) still exists,
        # so the second call mints nothing and must not re-journal it.
        journal.write_text("")
        r2 = internal_client.post("/internal/provision", json=payload,
                                  headers=self.INTERNAL_HEADERS)
        assert r2.status_code == 200, r2.text
        assert r2.json()["graph_name"] == gn
        assert gn not in _read_journal_file(str(journal)), \
            "the graph pre-existed this call — journaling it would hand the " \
            "sweep a tenant graph this call did not mint (#7795 P2-3)"

    def test_provision_missing_fields_returns_400(self, internal_client):
        r = internal_client.post("/internal/provision", json={}, headers=self.INTERNAL_HEADERS)
        assert r.status_code == 400, r.text

    def test_provision_wrong_internal_key_returns_401(self, internal_client):
        r = internal_client.post(
            "/internal/provision",
            json={"org_id": "t1", "org_name": "n", "api_key_hash": "h", "created_by": "u"},
            headers={"Authorization": "Bearer wrong-key"},
        )
        assert r.status_code == 401, r.text

    def test_provision_missing_auth_returns_401(self, internal_client):
        r = internal_client.post(
            "/internal/provision",
            json={"org_id": "t1", "org_name": "n", "api_key_hash": "h", "created_by": "u"},
        )
        assert r.status_code == 401, r.text


class TestInternalDemo:
    """POST /v1/internal/demo — demo graph seeding."""

    INTERNAL_HEADERS = {"Authorization": f"Bearer {_INTERNAL_KEY}"}  # noqa: RUF012

    def test_demo_valid_returns_200(self, internal_client):
        r = internal_client.post(
            "/internal/demo",
            json={"org_id": "demo-team-1"},
            headers=self.INTERNAL_HEADERS,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "demo_created"
        assert body["org_id"] == "demo-team-1"
        assert "session_id" in body
        assert body["points"] > 0
        assert "layers" in body

    def test_demo_idempotent_second_call_returns_already_seeded(self, internal_client):
        payload = {"org_id": "demo-team-2"}
        h = self.INTERNAL_HEADERS

        r1 = internal_client.post("/internal/demo", json=payload, headers=h)
        assert r1.status_code == 200
        assert r1.json()["status"] == "demo_created"

        r2 = internal_client.post("/internal/demo", json=payload, headers=h)
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "already_seeded"

    def test_demo_missing_org_id_returns_400(self, internal_client):
        r = internal_client.post(
            "/internal/demo", json={}, headers=self.INTERNAL_HEADERS
        )
        assert r.status_code == 400, r.text

    def test_demo_wrong_internal_key_returns_401(self, internal_client):
        r = internal_client.post(
            "/internal/demo",
            json={"org_id": "t1"},
            headers={"Authorization": "Bearer wrong-key"},
        )
        assert r.status_code == 401, r.text

    def test_demo_missing_auth_returns_401(self, internal_client):
        r = internal_client.post("/internal/demo", json={"org_id": "t1"})
        assert r.status_code == 401, r.text


class TestRateLimitBehavior:
    """Verify rate limiter buckets by IP for invalid keys (brute-force defense).

    Uses a deterministic unit test of the bucket key selection logic rather
    than hammering the HTTP API (which is timing-flaky).
    """

    def _bucket_key(self, auth_header: str, client_host: str | None) -> str | None:
        """Mirror the middleware's bucket-key selection."""
        if auth_header.startswith("Bearer ") and auth_header[7:].startswith("tt_"):
            return auth_header[7:]  # valid-format key → per-key bucket
        if client_host:
            return f"ip:{client_host}"  # invalid/missing key → per-IP bucket
        return None

    def test_valid_key_uses_key_bucket(self):
        assert self._bucket_key("Bearer tt_valid123", "1.1.1.1") == "tt_valid123"

    def test_invalid_key_uses_ip_bucket(self):
        # Guessed keys (wrong format or non-tt_) fall to IP bucket
        assert self._bucket_key("Bearer wrongkey", "1.1.1.1") == "ip:1.1.1.1"
        assert self._bucket_key("", "1.1.1.1") == "ip:1.1.1.1"

    def test_guessed_keys_with_tt_prefix_use_per_key_bucket(self):
        # KNOWN LIMITATION: keys with valid tt_ format are bucketed per-key,
        # so an attacker cycling tt_ guesses gets a fresh bucket each.
        # This documents current behavior — the brute-force defense requires
        # key-validity checks (deferred; see hosted_api rate limiter note).
        keys = {self._bucket_key(f"Bearer tt_guess_{i}", "1.1.1.1") for i in range(10)}
        assert len(keys) == 10, f"expected 10 distinct key buckets, got {len(keys)}"

    def test_no_client_host_returns_none(self):
        # request.client None → no bucket key (middleware should 429/block)
        assert self._bucket_key("Bearer x", None) is None


class TestCrossTenantIsolation:
    """Verify Team A's points are invisible to Team B."""

    def test_team_isolation(self, client, internal_client):
        # Provision two teams
        for org_id in ("iso-team-a", "iso-team-b"):
            r = internal_client.post(
                "/internal/provision",
                json={
                    "org_id": org_id,
                    "org_name": f"Team {org_id}",
                    "api_key_hash": f"hash-{org_id}",
                    "created_by": "tester",
                },
                headers={"Authorization": f"Bearer {_INTERNAL_KEY}"},
            )
            assert r.status_code == 200, f"provision failed: {r.text}"

        # Create a point in team A's namespace directly
        from tortoise.hosted_api import _make_sdk
        sdk_a = _make_sdk(namespace=f"test_hosted_iso_team_a_{os.urandom(4).hex()}")
        sdk_a._create_point(content="TEAM_A_SECRET", kind="statement")
        # Create a point in team B
        sdk_b = _make_sdk(namespace=f"test_hosted_iso_team_b_{os.urandom(4).hex()}")
        sdk_b._create_point(content="TEAM_B_SECRET", kind="statement")

        # Verify team A's graph has its own point and NOT team B's
        pts_a = sdk_a._get_proj().g.query(
            "MATCH (n:Point) WHERE n.content CONTAINS 'SECRET' RETURN n.content"
        ).result_set
        contents_a = {r[0] for r in pts_a}
        assert "TEAM_A_SECRET" in contents_a
        assert "TEAM_B_SECRET" not in contents_a, "cross-tenant leak: team A sees team B data"


class TestIssueInsightAPI:
    """#1196 — GET /v1/issue-insight REST mirror (review c90: hosted coverage).

    The SDK method is covered in tests/test_issue_insight.py; this leg covers
    the hosted surface: fail-closed shape on an empty graph, cross-team
    isolation of repo stats, bounded limit validation, and the generic 500
    when the graph service raises.
    """

    def test_authed_call_returns_fail_closed_shape(self, client):
        """Fresh (empty) graph -> no_prior_knowledge, never a crash."""
        r = client.get("/v1/issue-insight", params={"title": "anything at all"})
        assert r.status_code == 200
        payload = r.json()
        assert payload["no_prior_knowledge"] is True
        assert payload["has_prior"] is False
        assert payload["repo_not_indexed"] is False
        assert payload["data_points"] == []
        assert "no prior knowledge" in payload["insight"]
        # #8447 — the route RELAYS the SDK's marker. `config/surface-manifest.yml`
        # declares `truncated` ALWAYS present on this body, so a route that
        # dropped it would break a declared contract field while every
        # SDK-level test stayed green (review round 4, P2: this arm ran no
        # route assertion at all, so the `api` registration guarded nothing).
        assert payload["truncated"] is False
        assert "total_available" not in payload

    def test_the_route_relays_a_truncated_verdict(self, client, monkeypatch):
        """#8447 — a cut read reaches the BODY with its exact total.

        A marker written on a sink is a developer fact; the contract is about
        what the caller receives. Driving the real route is what proves the
        relay rather than the SDK's internal bookkeeping.

        ⛔ The fixture must be a body the PRODUCER can emit (#10570 review, P3
        note). It was not: it paired `"at least 20 graph hit(s)"` with
        `total_available: 20`, and the producer never writes both —
        `sdk.py:34085` prefixes `"at least "` only when `_exact` is False, and
        `truncation.py:196` sets `total_available` only when it is True. An
        impossible pair cannot catch a relay that mixed the two. This arm is now
        the EXACT case (20 matches at `limit=2`, pool bound 20 — the boundary
        `tests/test_8447_issue_insight_truncation.py::
        test_a_pool_at_exactly_its_bound_is_not_marked_cut` pins); its qualified
        sibling is the test below.

        ⛔ GREEN on the pre-fix tree — a RELAY guard, not a red→green leg
        (#10570 review P3-1). Measured: both `-k route_relays` arms pass against
        base `origin/main` = `6b8793351` (`2 passed, 479 deselected`), because
        the route already returns the SDK dict verbatim, so a fake SDK that
        carries the marker itself needs nothing from this diff. What it pins is
        that the route does not WHITELIST or re-shape the body. The red→green
        arm on this route is the marker assertion block at the end of
        `test_authed_call_returns_fail_closed_shape`, which reads the real SDK.
        """
        import tortoise.hosted_api as hosted_api

        class _FakeSDK:
            def _issue_insight(self, title, body=None, repo=None, limit=2):
                return {
                    "has_prior": True, "no_prior_knowledge": False,
                    "repo_not_indexed": False,
                    "data_points": [{"kind": "statement", "content": "alpha"}],
                    "insight": "20 graph hit(s) relate to this issue "
                               "— check the graph before filing.",
                    "more_in_graph": "alpha",
                    "repo_stats": None,
                    "truncated": True, "total_available": 20,
                }

        monkeypatch.setattr(hosted_api, "_data_sdk",
                            lambda org: _FakeSDK())

        r = client.get("/v1/issue-insight", params={"title": "anything"})

        assert r.status_code == 200
        payload = r.json()
        assert payload["truncated"] is True
        assert payload["total_available"] == 20
        assert not payload["insight"].startswith("at least "), (
            "an EXACT total beside a qualified count is a pair the producer "
            "cannot emit — the fixture drifted off the contract")

    def test_the_route_relays_a_floor_without_inventing_a_total(
            self, client, monkeypatch):
        """The qualified arm: a saturated pool relays `at least N` and NO total.

        This is the pair that makes the relay's absence handling observable. A
        route that dropped `truncated`, or that filled a missing
        `total_available` with the floor it was handed, would pass the exact arm
        above and fail here.

        ⛔ Also GREEN on the pre-fix tree, for the same reason as its sibling:
        a relay guard, not a red→green leg (measured with it, `-k route_relays`
        → `2 passed` at base `6b8793351`).
        """
        import tortoise.hosted_api as hosted_api

        class _FakeSDK:
            def _issue_insight(self, title, body=None, repo=None, limit=2):
                return {
                    "has_prior": True, "no_prior_knowledge": False,
                    "repo_not_indexed": False,
                    "data_points": [{"kind": "statement", "content": "alpha"}],
                    "insight": "at least 25 graph hit(s) relate to this issue "
                               "— check the graph before filing.",
                    "more_in_graph": "alpha",
                    "repo_stats": None,
                    "truncated": True,
                }

        monkeypatch.setattr(hosted_api, "_data_sdk",
                            lambda org: _FakeSDK())

        r = client.get("/v1/issue-insight", params={"title": "anything"})

        assert r.status_code == 200
        payload = r.json()
        assert payload["truncated"] is True
        assert "total_available" not in payload, (
            "a floor never wears a total's clothes — the route must relay the "
            "ABSENCE, not fill it")
        assert payload["insight"].startswith("at least ")

    def test_cross_team_isolation(self, client):
        """Team B cannot see Team A's repo stats via the REST mirror."""
        from tortoise import github_map
        from tortoise.hosted_api import _make_sdk

        def _seed_issue(sdk, repo: str, number: int, *, state: str = "open",
                        closed_at: str | None = None) -> None:
            """The shape the GitHub indexer writes (#16155): an Object + its
            lifecycle Event, state folded onto the position axis. Retained
            `observation` Points ARE counted too since #16172 (the same SDK read
            unions them), so this helper seeds Objects only — the assertions below
            are about the seeded Objects, not about excluding the retained rows."""
            issue = {
                "number": number, "title": f"{repo} #{number} bug",
                "state": state, "created_at": "2026-07-10T10:00:00Z",
                "closed_at": closed_at,
                "html_url": f"https://github.com/{repo}/issues/{number}",
                "labels": [], "assignees": [], "user": {"login": "reporter"},
                "body": "",
            }
            proj = sdk._get_proj()
            proj.apply(github_map.issue_to_object(issue, repo))
            proj.apply(github_map.issue_to_event(issue, repo))

        # Team A indexes repo acme/app in ITS namespace.
        sdk_a = _make_sdk(namespace=TEST_ORG_ID)
        _seed_issue(sdk_a, "acme/app", 1)

        r_a = client.get("/v1/issue-insight",
                         params={"title": "login bug", "repo": "acme/app"})
        assert r_a.status_code == 200
        assert r_a.json()["repo_stats"] == {
            "repo": "acme/app", "prior_issues": 1, "open": 1,
        }

        # Team B: different org_id -> different namespace, same DB file.
        app.dependency_overrides[get_current_org] = lambda: dict(
            TEST_TEAM, org_id="team-002")
        sdk_b = _make_sdk(namespace="team-002")
        _seed_issue(sdk_b, "b-corp/web", 3, state="closed",
                    closed_at="2026-07-11T00:00:00Z")

        r_b = client.get("/v1/issue-insight",
                         params={"title": "login bug", "repo": "acme/app"})
        assert r_b.status_code == 200
        payload_b = r_b.json()
        # acme/app is not indexed in Team B's namespace -> fail-closed, and
        # Team A's stats never leak across the namespace boundary.
        assert payload_b["repo_not_indexed"] is True
        assert payload_b["repo_stats"] is None
        assert all("acme/app" not in (dp.get("content") or "")
                   for dp in payload_b["data_points"])

    def test_limit_is_bounded(self, client):
        """c85: limit outside [1,20] is rejected with 422, not 500."""
        for bad in (0, -1, 21, 1000):
            r = client.get("/v1/issue-insight",
                           params={"title": "x", "limit": bad})
            assert r.status_code == 422, f"limit={bad} should 422, got {r.status_code}"
        r = client.get("/v1/issue-insight", params={"title": "x", "limit": 20})
        assert r.status_code == 200
        r = client.get("/v1/issue-insight", params={"title": "x"})  # default 2
        assert r.status_code == 200

    def test_graph_service_failure_returns_generic_500(self, client, monkeypatch):
        """SDK exception -> HTTP 500 with a generic detail, never a traceback leak."""
        import tortoise.hosted_api as ha_mod

        def _boom(*args, **kwargs):
            raise RuntimeError("graph down")

        monkeypatch.setattr(ha_mod.TortoiseSDK, "_issue_insight", _boom)
        r = client.get("/v1/issue-insight", params={"title": "x", "repo": "owner/a"})
        assert r.status_code == 500
        assert r.json()["detail"] == "Insight unavailable"


class TestKeysRevoke:
    """DELETE /v1/team/keys/{id} — revoke an API key (team-scoped)."""

    def test_revoke_key_sets_revoked_at(self, client):
        created = client.post("/v1/team/keys").json()
        r = client.delete(f"/v1/team/keys/{created['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["revoked"] is True
        # Listed key now shows revoked
        listed = client.get("/v1/team/keys").json()
        target = [k for k in listed["keys"] if k["id"] == created["id"]]
        assert target and target[0]["revoked_at"] is not None

    def test_revoke_nonexistent_key_returns_404(self, client):
        r = client.delete("/v1/team/keys/nonexistent-key")
        assert r.status_code == 404

    def test_revoke_requires_auth(self, unauth_client):
        r = unauth_client.delete("/v1/team/keys/some-key")
        assert r.status_code == 401

    def test_revoking_twice_is_idempotent(self, client):
        created = client.post("/v1/team/keys").json()
        r1 = client.delete(f"/v1/team/keys/{created['id']}")
        r2 = client.delete(f"/v1/team/keys/{created['id']}")
        assert r1.status_code == 200
        assert r2.json()["already"] is True
        # Still exactly one revoked entry after double revoke
        listed = client.get("/v1/team/keys").json()
        target = [k for k in listed["keys"] if k["id"] == created["id"]]
        assert len(target) == 1


class TestPointsTagFilter:
    """GET /v1/points?tag=<tag> filters by TAGGED edge (#7883)."""

    def test_list_points_filter_by_tag(self, client):
        client.post("/v1/points", json={"content": "tagged point", "tags": ["alpha"]})
        client.post("/v1/points", json={"content": "untagged point"})

        r = client.get("/v1/points", params={"tag": "alpha"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] >= 1
        for p in body["points"]:
            assert "tagged point" in p["content"]

    def test_list_points_filter_by_tag_no_match(self, client):
        client.post("/v1/points", json={"content": "plain point"})

        r = client.get("/v1/points", params={"tag": "nonexistent"})
        assert r.status_code == 200, r.text
        assert r.json()["count"] == 0


class TestPointsNewKinds:
    """Ontology v3.1 core kinds beyond the old 5 (#7881)."""

    def test_create_vision_kind(self, client):
        r = client.post("/v1/points", json={"content": "vision statement", "kind": "vision"})
        assert r.status_code == 200, r.text
        assert r.json()["kind"] == "vision"

    def test_create_plan_kind(self, client):
        r = client.post("/v1/points", json={"content": "plan point", "kind": "plan"})
        assert r.status_code == 200, r.text
        assert r.json()["kind"] == "plan"

    def test_filter_by_new_kind(self, client):
        client.post("/v1/points", json={"content": "a strategy", "kind": "strategy"})
        client.post("/v1/points", json={"content": "plain"})
        r = client.get("/v1/points", params={"kind": "strategy"})
        assert r.status_code == 200
        body = r.json()
        assert body["count"] >= 1
        for p in body["points"]:
            assert p.get("pointKind", p.get("kind")) == "strategy"


class TestSessionEventAlignment:
    """Session capture creates an ontology-compliant :Event (#7882)."""

    def test_capture_creates_event_node(self, client):
        from tortoise.sdk import TortoiseSDK
        r = client.post(
            "/v1/sessions",
            json={"conversation": [
                {"role": "user", "content": "We decided to use FalkorDB Cloud."},
                {"role": "assistant", "content": "Agreed, that is the plan."},
            ]},
        )
        assert r.status_code == 200, r.text
        sid = r.json()["session_id"]

        # The client fixture patched TortoiseSDK.__init__ to use the temp DB,
        # so constructing an SDK inside the test reads the same graph.
        sdk = TortoiseSDK(namespace=TEST_ORG_ID)
        proj = sdk._get_proj()

        # The :Session node exists
        rows = proj.g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.id", params={"sid": sid}
        ).result_set
        assert rows, "Session node missing"

        # An :Event with eventKind sessionCaptured exists
        ev = proj.g.query(
            "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN e.eventId, e.startedAt",
        ).result_set
        assert ev, "Event node missing for session"
        eid = ev[0][0]

        # #1417: provenance is the point's eventId property, NOT an aboutEvent
        # content edge — extracted Points carry the sessionCaptured eventId;
        # no aboutEvent edges are minted by the capture path.
        no_edges = proj.g.query(
            "MATCH (e:Event {eventId:$eid})<-[:aboutEvent]-(p:Point) RETURN count(p)",
            params={"eid": eid},
        ).result_set
        assert no_edges[0][0] == 0, "capture path must not mint aboutEvent provenance"
        stamped = proj.g.query(
            "MATCH (p:Point) WHERE p.eventId = $eid RETURN count(p)",
            params={"eid": eid},
        ).result_set
        assert stamped[0][0] >= 1, "extracted Points must carry the Event's eventId"


# ── MCP sub-app mount (#236) ─────────────────────────────────────

class TestMCPSubAppMount:
    """/mcp is mounted on the hosted FastAPI app with its own auth."""

    def test_mcp_route_mounted(self, client):
        """GET /mcp returns transport metadata without auth (self-test)."""
        r = client.get("/mcp")
        assert r.status_code == 200
        body = r.json()
        assert body["protocol"] == "mcp"
        assert body["transport"] == "streamable-http"

    def test_mcp_post_401_without_auth(self, client):
        """MCP POST without tt_ Bearer → 401 (no tool leak)."""
        r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
                        headers={"Accept": "application/json, text/event-stream"})
        assert r.status_code == 401

    def test_health_still_works(self, client):
        """REST surface unaffected by the /mcp mount."""
        r = client.get("/health")
        assert r.status_code == 200


# ── Backup endpoints (#305) ─────────────────────────────────────

class TestBackupEndpoints:
    """Endpoint layer: /backups + /backups/restore wiring (#305).

    Exercises the seam the pipeline unit tests can't reach: auth/tier gating,
    _registry_sdk() wiring, exception mapping (400/402/409/503), prune-on-
    create, and the empty-backup-over-live guard through the HTTP surface.
    """

    @pytest.fixture
    def pro_client(self, client, monkeypatch):
        """Client with Pro tier + in-memory backup storage + env key."""
        import base64 as _b64  # noqa: I001
        from tortoise import hosted_api as _ha
        from tortoise.hosted_backup import MemoryStorage as _MS

        monkeypatch.setenv(
            "TORTOISE_BACKUP_KEY", _b64.b64encode(os.urandom(32)).decode()
        )
        _store = _MS()  # SHARED instance — _backup_storage is called per request
        monkeypatch.setattr(_ha, "_backup_storage", lambda: _store)
        # Decouple the machinery tests from the tier gate (#656): pricing.json
        # marks pro.hourly_backups "planned" (not live), so no tier passes the
        # gate today. This fixture represents "Pro WITH the feature enabled" —
        # the gate allowlist itself is tested by test_backup_tier_allowlist_from_pricing.
        from tortoise import pricing as _pricing
        monkeypatch.setattr(
            _pricing, "hourly_backups_enabled", lambda tier: tier == "pro"
        )
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM, tier="pro")
        # Epic #1647 (docker lane): the backup/restore seam resolves the team
        # graph via org_graph_name() → "org_{id}" — but on the server lane
        # the team SDK writes to the REDIRECT-derived guard-passing graph
        # (test_<stem>_<hash12(session+path+name)>). Without a seam, restore's
        # live_name ("team_team-001") is empty on the server → the
        # empty-backup-over-live 409 guard sees 0 live nodes and restore
        # succeeds over live data (the #1635 guard is DEFEATED). Route
        # org_graph_name to the SDK's actual graph in BOTH lanes (embedded:
        # the fixture-patched db_path SDK resolves team_team-001 verbatim;
        # server: the derived graph). The registry-source arg is unused by the
        # seam (the registry stamp is the historical literal either way).
        import tortoise.backup_sweep as _bs
        _sdk_graph = _ha._make_sdk(namespace=TEST_ORG_ID)._get_proj().graph_name
        monkeypatch.setattr(_bs, "org_graph_name",
                            lambda source, tid: _sdk_graph)
        yield client
        app.dependency_overrides.clear()

    def test_backup_free_tier_402(self, client):
        """Free tier cannot create/restore backups (402 upgrade prompt)."""
        r = client.post("/backups")
        assert r.status_code == 402
        detail = r.json()["detail"]
        assert detail["code"] == "tier_required"
        assert detail["feature"] == "hourly_backups"
        assert "Builder feature" in detail["message"]
        r = client.post("/backups/restore", json={"backup_key": "x", "confirm": True})
        assert r.status_code == 402
        assert r.json()["detail"]["code"] == "tier_required"

    def test_backup_solo_tier_402(self, client):
        """Solo tier cannot create backups (hourly_backups:false in pricing.json).

        Regression test for #656 — the old gate blocked only (None, 'free'),
        so a solo-tier team would have slipped past the backups gate.
        """
        app.dependency_overrides[get_current_org] = lambda: dict(
            TEST_TEAM, tier="solo"
        )
        try:
            r = client.post("/backups")
            assert r.status_code == 402, (
                f"expected 402 for solo tier, got {r.status_code}: {r.text}"
            )
            detail = r.json()["detail"]
            assert detail["code"] == "tier_required"
            assert detail["feature"] == "hourly_backups"
            assert detail["current_tier"] == "solo"
            r = client.post(
                "/backups/restore",
                json={"backup_key": "x", "confirm": True},
            )
            assert r.status_code == 402
        finally:
            app.dependency_overrides.clear()

    def test_backup_tier_allowlist_from_pricing(self, client):
        """The gate strictly mirrors pricing.json: only a real JSON `true`
        for features.hourly_backups passes. "planned" (string) is NOT live —
        so today NO tier passes (feature not shipped), and flipping pricing.json
        to `true` enables a tier with zero code change (#656).

        Expectations are derived from pricing.json itself (parity test) — the
        gate can never drift from the canonical source again.
        """
        from tortoise.pricing import _load as _load_pricing

        pricing = _load_pricing()
        expected_allowed = [
            tier for tier, spec in pricing.get("tiers", {}).items()
            if spec.get("features", {}).get("hourly_backups") is True
        ]
        expected_blocked = [
            tier for tier in pricing.get("tiers", {})
            if tier not in expected_allowed
        ]
        # Every tier in pricing.json behaves per its hourly_backups flag.
        for tier in expected_allowed:
            app.dependency_overrides[get_current_org] = lambda t=tier: dict(
                TEST_TEAM, tier=t
            )
            try:
                r = client.post("/backups")
                assert r.status_code != 402, (
                    f"{tier} has hourly_backups:true in pricing.json but was blocked: {r.text}"
                )
            finally:
                app.dependency_overrides.clear()
        for tier in expected_blocked:
            app.dependency_overrides[get_current_org] = lambda t=tier: dict(
                TEST_TEAM, tier=t
            )
            try:
                r = client.post("/backups")
                assert r.status_code == 402, (
                    f"{tier} lacks hourly_backups:true in pricing.json but passed the gate"
                )
            finally:
                app.dependency_overrides.clear()

        # Unknown tier → 402 (falls back to free limits).
        app.dependency_overrides[get_current_org] = lambda: dict(
            TEST_TEAM, tier="enterprise"
        )
        try:
            r = client.post("/backups")
            assert r.status_code == 402
        finally:
            app.dependency_overrides.clear()

    def test_backup_create_and_list_pro(self, pro_client):
        """Pro team: create returns a manifest; list shows it."""
        r = pro_client.post("/backups")
        assert r.status_code == 201, r.text
        manifest = r.json()
        assert manifest["org_id"] == TEST_ORG_ID
        assert manifest["node_count"] == 0
        assert manifest["backup_id"].startswith(TEST_ORG_ID + "/")

        r = pro_client.get("/backups")
        assert r.status_code == 200
        assert len(r.json()["backups"]) == 1

    def test_backup_failure_does_not_echo_the_exception_text(
            self, pro_client, monkeypatch, caplog):
        """#15356 — a foreign exception's own message never reaches the customer.

        The backup seam wraps boto/S3/R2 failures, whose text can carry the
        bucket, the storage key and the host. The route must answer with a
        generic message plus a quotable reference, and the full text must go to
        the server log under the SAME reference — otherwise the customer either
        sees the storage layout or gets a dead end they cannot report.

        Mutation this REDs: restore ``detail=f"Backup failed: {e}"`` (or drop
        the ref from either half) and the leaked-markers / reference assertions
        fail.
        """
        from tortoise import hosted_api as _ha

        # The shape the seam ACTUALLY produces: `R2Storage` raises
        # `StorageUnavailable` (its FOREIGN-fault type) with the object key
        # inside the message. Injecting an OSError would exercise an arm a
        # storage failure never reaches (review round 2 on #15356).
        from tortoise.hosted_backup import StorageUnavailable

        leaked = ("R2 upload failed for backups/team-001/20260101T000000Z_aaaa"
                  "/dump.enc: An error occurred (AccessDenied) when calling "
                  "the PutObject operation: s3://acme-prod-backups, "
                  "X-Amz-Credential=AKIAIOSFODNN7EXAMPLE")

        def _storage_fault(*_args, **_kwargs):
            raise StorageUnavailable(leaked)

        monkeypatch.setattr(_ha, "create_backup", _storage_fault)
        with caplog.at_level(logging.ERROR, logger="tortoise.hosted_api"):
            r = pro_client.post("/backups")
        assert r.status_code == 503, r.text
        detail = r.json()["detail"]
        for marker in ("acme-prod-backups", "s3://", "AKIAIOSFODNN7EXAMPLE"):
            assert marker not in detail, detail
        ref = re.search(r"err_[0-9a-f]{12}", detail)
        assert ref is not None, detail
        # The operator half: the SAME reference beside the full text, so the
        # customer can quote the id and support can find the cause.
        logged = [rec.getMessage() for rec in caplog.records
                  if rec.name == "tortoise.hosted_api"]
        assert any(ref.group(0) in line and "AKIAIOSFODNN7EXAMPLE" in line
                   for line in logged), logged

        # The OTHER half of the same split (review P1): a CURATED `RuntimeError`
        # — a missing `R2_*` config — is the operator's only remedy. It must be
        # RELAYED, not genericised, or a self-hoster is told nothing actionable.
        def _config_fault(*_args, **_kwargs):
            raise RuntimeError(
                "R2 not configured — set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID")

        monkeypatch.setattr(_ha, "create_backup", _config_fault)
        r = pro_client.post("/backups")
        assert r.status_code == 503, r.text
        assert "R2_ACCOUNT_ID" in r.json()["detail"], r.text
        assert "err_" not in r.json()["detail"], r.text

        # The THIRD population (review round 6 P1): `create_backup` raises
        # `BackupVerificationError` — a plain `RuntimeError`, from
        # `backup_ledger` — whose coverage text names the OBJECT KEYS it failed
        # on. A relay arm that merely trusted "RuntimeError from our own layer
        # is curated" echoed `backups/<org>/<graph>/…/dump.enc` straight back to
        # the tenant, so the ledger fault gets its own arm and this row pins it.
        from tortoise.backup_ledger import BackupVerificationError

        def _ledger_fault(*_args, **_kwargs):
            raise BackupVerificationError(
                "backup team-001/default/20260101T000000Z_aaaa: destination "
                "contradicts the ledger — coverage=failed; "
                "objects=backups/team-001/default/20260101T000000Z_aaaa/dump.enc"
                ":unreadable, backups/team-001/default/20260101T000000Z_aaaa/"
                "ledger.json:unreadable. Uploaded objects rolled back.")

        monkeypatch.setattr(_ha, "create_backup", _ledger_fault)
        r = pro_client.post("/backups")
        assert r.status_code == 503, r.text
        ledger_detail = r.json()["detail"]
        assert "backups/team-001" not in ledger_detail, ledger_detail
        assert "dump.enc" not in ledger_detail, ledger_detail
        assert re.search(r"err_[0-9a-f]{12}", ledger_detail), ledger_detail

        # The LIST arm, which is a separate `except StorageUnavailable` on a
        # separate route (review round 7 P2 — the only leg with no pin): a
        # prefix echo there would restore the leak on `GET /backups` while every
        # other row stayed green.
        def _list_fault(*_args, **_kwargs):
            raise StorageUnavailable(
                "R2 list failed for backups/team-001/: An error occurred "
                "(AccessDenied): s3://acme-prod-backups")

        monkeypatch.setattr(_ha, "list_backups", _list_fault)
        r = pro_client.get("/backups")
        assert r.status_code == 503, r.text
        list_detail = r.json()["detail"]
        for marker in ("backups/team-001", "s3://", "acme-prod-backups"):
            assert marker not in list_detail, list_detail
        assert re.search(r"err_[0-9a-f]{12}", list_detail), list_detail

        # The RESTORE arm — the third `except StorageUnavailable`, on a third
        # route (review round 10 P2: reverting it to `detail=f"Restore failed:
        # {e}"` left every suite green, so this arm's leak was unpinned while
        # the create/list rows stayed red-catchable). `restore_backup` is the
        # seam `R2Storage.download` raises through, and its message carries the
        # object key and the bucket.
        def _restore_fault(*_args, **_kwargs):
            raise StorageUnavailable(
                "R2 download failed for backups/team-001/default/"
                "20260101T000000Z_aaaa/dump.enc: An error occurred "
                "(AccessDenied): s3://acme-prod-backups")

        monkeypatch.setattr(_ha, "restore_backup", _restore_fault)
        r = pro_client.post(
            "/backups/restore",
            json={"backup_key": f"backups/{TEST_ORG_ID}/20260101T000000Z/dump.enc",
                  "confirm": True},
        )
        assert r.status_code == 503, r.text
        restore_detail = r.json()["detail"]
        for marker in ("backups/team-001", "dump.enc", "s3://",
                       "acme-prod-backups", "AccessDenied"):
            assert marker not in restore_detail, restore_detail
        assert re.search(r"err_[0-9a-f]{12}", restore_detail), restore_detail

        # The RESTORE arm's GENERIC 500 sibling (review P2): a fault that is none
        # of the typed ones (`RestoreVerificationError`/`ValueError`/`KeyError`
        # from the artifact, `StorageUnavailable` from storage, `RuntimeError`
        # from our own curated state) lands in `except Exception`. Its text is
        # the least curated of the set — an OS/registry message — so it must be
        # genericised behind a reference too.
        def _restore_foreign_fault(*_args, **_kwargs):
            raise OSError(
                "[Errno 30] Read-only file system: "
                "'/var/lib/tortoise/restore/team-001/tmp-restore.db'")

        monkeypatch.setattr(_ha, "restore_backup", _restore_foreign_fault)
        r = pro_client.post(
            "/backups/restore",
            json={"backup_key":
                  f"backups/{TEST_ORG_ID}/20260101T000000Z/dump.enc",
                  "confirm": True},
        )
        assert r.status_code == 500, r.text
        restore_500 = r.json()["detail"]
        for marker in ("/var/lib/tortoise", "tmp-restore.db",
                       "Read-only file system"):
            assert marker not in restore_500, restore_500
        assert re.search(r"err_[0-9a-f]{12}", restore_500), restore_500

        # The same class, the other shape: a REJECTED INPUT VALUE. The public
        # registration route answered `detail=str(ValidationError)`, which
        # pydantic v2 renders WITH the submitted value — on that route, the
        # password itself. (The route needs no auth, so this class's client
        # serves it; the response still names the fields it rejected.)
        r = pro_client.post("/v1/register",
                            json={"email": "not-an-email",
                                  "password": "hunter2"})
        assert r.status_code == 422, r.text
        for marker in ("hunter2", "not-an-email"):
            assert marker not in r.text, r.text
        # Assert the rejected FIELDS are named, and ONLY them — the outcome the
        # caller needs — without pinning the sentence or their order: an
        # exact-wording/ordering pin reddens on any legitimate rewording with no
        # behaviour change (the re-pin treadmill the test doctrine names).
        # ⛔ Not `"email" in message`: the static tail ALWAYS says "email must be
        # … and password must be …", so that assertion cannot red (review round 7
        # — it had exactly this flaw).
        # ⛔ Nor a regex over the sentence (`r"not valid \((.*)\)"`) — that version
        # of this assertion WAS the treadmill: it pinned the prose's exact phrase,
        # its parentheses and its `", "` separator, so `"invalid fields: …"`
        # reddened with the caller learning exactly the same thing (#15356 review).
        # The field list is served STRUCTURED in `detail["fields"]`, so the sentence
        # is free to be rewritten while this still pins the outcome.
        reg_detail = r.json()["detail"]
        assert reg_detail["error_code"] == "INVALID_REGISTER_BODY", reg_detail
        assert set(reg_detail["fields"]) == {"email", "password"}, reg_detail

    def test_restore_requires_confirm(self, pro_client):
        """Destructive restore requires confirm=true."""
        r = pro_client.post(
            "/backups/restore", json={"backup_key": "backups/x/dump.enc", "confirm": False}
        )
        assert r.status_code == 400
        assert "confirm" in r.json()["detail"]

    def test_restore_cross_team_key_400(self, pro_client):
        """A backup key outside the team's prefix is rejected (400)."""
        r = pro_client.post(
            "/backups/restore",
            json={"backup_key": "backups/other-team/20260101T000000Z/dump.enc", "confirm": True},
        )
        assert r.status_code == 400
        assert "cross-team" in r.json()["detail"]

    def test_restore_missing_object_400(self, pro_client):
        """Nonexistent backup object → clean 400, not 500."""
        r = pro_client.post(
            "/backups/restore",
            json={"backup_key": f"backups/{TEST_ORG_ID}/20260101T000000Z/dump.enc", "confirm": True},
        )
        assert r.status_code == 400
        assert "not found" in r.json()["detail"]

    def test_restore_empty_backup_over_live_409(self, pro_client):
        """Restoring an empty backup over a live graph with data → 409."""
        # 1. create an empty backup (team graph has no points yet)
        r = pro_client.post("/backups")
        assert r.status_code == 201
        manifest = r.json()
        backup_key = f"backups/{manifest['backup_id']}/dump.enc"
        # 2. seed live data via the API
        r = pro_client.post("/v1/points", json={"content": "a live decision"})
        assert r.status_code == 200, r.text
        # 3. restoring the empty backup must be rejected (409, live untouched)
        r = pro_client.post(
            "/backups/restore", json={"backup_key": backup_key, "confirm": True}
        )
        assert r.status_code == 409
        assert "empty backup" in r.json()["detail"]
        # live data still there
        r = pro_client.get("/v1/points")
        assert r.status_code == 200
        assert len(r.json()["points"]) == 1
# ── #329: session turn cap + extraction-aware points gate + dream budget ──

class TestSessionFloodGate:
    def test_turn_cap_rejected(self, client):
        """> MAX_SESSION_TURNS turns → 400 (checked before any write)."""
        from tortoise.quota import MAX_SESSION_TURNS
        conversation = [{"role": "user", "content": "hi"}] * (MAX_SESSION_TURNS + 1)
        r = client.post("/v1/sessions", json={
            "session_id": "cap-session", "conversation": conversation,
        })
        assert r.status_code == 400, r.text
        assert "cap" in r.text.lower()

    def test_turn_cap_exceeded_record(self, client, caplog):
        """#2335 WI-1c: the turn-cap refusal emits a structured record naming
        the cap + the demand (the >500-turn population is a leading indicator
        — currently invisible on the product lane)."""
        import logging

        from tortoise.quota import MAX_SESSION_TURNS

        conversation = [{"role": "user", "content": "hi"}] * (MAX_SESSION_TURNS + 1)
        with caplog.at_level(logging.WARNING, logger="tortoise.api"):
            r = client.post("/v1/sessions", json={
                "session_id": "cap-record-session", "conversation": conversation,
            })
        assert r.status_code == 400, r.text
        hits = [rec.getMessage() for rec in caplog.records
                if "turn_cap_exceeded" in rec.getMessage()]
        assert hits, "the turn-cap refusal must emit a structured record"
        assert str(MAX_SESSION_TURNS + 1) in hits[0], hits[0]
        assert str(MAX_SESSION_TURNS) in hits[0], hits[0]

    def test_backfill_window_lands_below_the_handler_cap(self, client):
        """#3575 P1-A: the backfill window must land at/below the HANDLER cap
        (`MAX_SESSION_TURNS`), not the Pydantic `max_length` — a 1005-turn
        session windowed to 1000 still 400s THIS route and writes NO receipt.

        Posting the real windowed payload through the app (not merely
        `SessionRequest(...)`) is the only assertion that bites: the Pydantic
        boundary (1000) silently accepts a payload the handler then rejects.
        """
        from tortoise.quota import MAX_SESSION_TURNS
        from tortoise.session_import import window_turns

        conversation = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
            for i in range(1005)
        ]
        windowed, dropped = window_turns(conversation)
        assert dropped == 1005 - len(windowed)
        # Hit the REAL route first: the Pydantic boundary (max_length=1000)
        # accepts `windowed`, so only the handler's own cap rejects it.
        r = client.post("/v1/sessions", json={
            "session_id": "backfill-window-over-cap",
            "conversation": windowed,
        })
        assert r.status_code == 200, (
            f"window kept {len(windowed)} turns; handler cap is "
            f"{MAX_SESSION_TURNS} — the real route refused and the receipt "
            f"is never written: {r.status_code} {r.text}"
        )

    def test_capture_observation_line_hosted(self, client, caplog):
        """#2335 WI-1d: the hosted capture emits the observation line with
        lane=hosted + the size fields (the hosted llm:mock lane runs the
        real v2 extractor, so chunks/edus/max-tokens are present)."""
        import json as _json
        import logging
        conv = [{"role": "user", "content": "Let's use PostgreSQL."},
                {"role": "assistant", "content": "Agreed."}]
        # the observation line is emitted by the SHARED sdk helper (_logger
        # = "tortoise.sdk") — capture at the propagation root
        with caplog.at_level(logging.INFO, logger="tortoise"):
            r = client.post("/v1/sessions", json={
                "session_id": "obs-hosted", "conversation": conv})
        assert r.status_code == 200, r.text
        lines = [rec.getMessage() for rec in caplog.records
                 if "capture_observation" in rec.getMessage()]
        assert lines, "a hosted capture must emit the observation line"
        obs = _json.loads(lines[0].split("capture_observation ", 1)[1])
        assert obs["lane"] == "hosted"
        assert obs["mode"].startswith("llm:")
        assert obs["chunks"] == 1, obs
        assert obs["edus"] == 2, obs

    def test_quota_refusal_record(self, client, caplog):
        """#2335 WI-1c: the 402 points-gate raise emits a structured record
        with est-at-refusal / count / max / tier — the hosted-low proxy for
        the 402-filtered population (refusal-heavy = UNKNOWN, not covered)."""
        import logging
        dense = ("we should go. " * 300)  # 4500 chars < 5000 turn limit
        conversation = [{"role": "user", "content": dense}] * 51
        with caplog.at_level(logging.WARNING, logger="tortoise.api"):
            r = client.post("/v1/sessions", json={
                "session_id": "quota-record-session", "conversation": conversation,
            })
        assert r.status_code == 402, r.text[:200]
        hits = [rec.getMessage() for rec in caplog.records
                if "quota_refusal" in rec.getMessage()]
        assert hits, "the 402 raise must emit a structured refusal record"
        msg = hits[0]
        # est-at-refusal, count, max, tier all present
        assert "est=" in msg and "max=" in msg, msg
        assert "tier=" in msg, msg

    def test_the_capture_402_is_a_structured_refusal_not_prose(self, client):
        """#4614: the capture points refusal is a DISTINGUISHABLE state.

        The gate refused with a bare prose ``detail``, so a caller could not
        tell a quota refusal from any other 402 without matching the message
        text — and our own capture clients are documented as forbidden from
        doing exactly that (``capture_spool.classify_failure``: *"a
        capacity/billing refusal is a category, not a string"*). Assert the
        machine-readable category and the numbers the gate actually compared,
        and that the prose survives as ``detail["message"]`` — whose shape the
        dashboard's number parse and its ``Last attempt — <detail>`` sub-line
        both depend on.
        """
        dense = ("we should go. " * 300)  # 4500 chars < 5000 turn limit
        conversation = [{"role": "user", "content": dense}] * 51
        r = client.post("/v1/sessions", json={
            "session_id": "quota-structured-session",
            "conversation": conversation,
        })
        assert r.status_code == 402, r.text[:200]
        detail = r.json()["detail"]
        assert isinstance(detail, dict), (
            f"the refusal is still a bare string — no caller can distinguish "
            f"it without matching prose: {detail!r}")
        assert detail["code"] == "quota_exceeded", detail
        assert detail["resource"] == "points", detail
        # The numbers the gate actually COMPARED — never a fresh recount.
        assert isinstance(detail["used"], int) and detail["used"] >= 0, detail
        assert isinstance(detail["limit"], int) and detail["limit"] > 0, detail
        assert isinstance(detail["estimate"], int) and detail["estimate"] > 0, detail
        # The GATE invariant (the property the refusal actually expresses) —
        # not `used < limit`, which is only true because this fixture's org
        # starts empty. An org already at/over its cap is refused with
        # `used >= limit`, and that case must not read as a broken refusal.
        assert detail["used"] + detail["estimate"] > detail["limit"], detail
        msg = detail["message"]
        assert msg.startswith("Team points limit reached: "), msg
        assert f"{detail['used']} in use + {detail['estimate']} estimated" in msg, msg
        assert f"exceeds {detail['limit']}." in msg, msg

    def test_the_ingest_window_does_not_run_ahead_of_the_points_cap(
            self, client, monkeypatch):
        """#10175: the PERMANENT 402 outranks the retryable 429 on THIS lane too.

        An org at ``max_points`` must be answered its quota refusal, never
        "retry shortly": a 429 promises a wait after which the request fits, and
        a request that can never fit is the unbreakable-loop class
        ``quota.commit_ingest_admit`` warns about.

        ⛔ TWO legs pin the ordering on this lane, and the charge whose
        placement they guard is the one #4051 §3.1 ADDED here: THIS one for the
        POINTS 402 (`max_points`), and
        `test_the_ingest_window_does_not_run_ahead_of_the_cohort_cap` for the
        COHORT 402 (`cohort_cost_cap`). The charge must sit after BOTH — a charge
        in the gap between them turns one permanent refusal into a retryable 429.
        `TestCommitPointsGate::test_the_points_cap_refuses_before_the_ingest_window`
        pins the COMMIT lane; `TestCaptureOrgIngestBound`'s four endpoint legs
        cannot pin this ordering — they run with `no_provider_keys`, i.e. the
        #3892 store-only path where the 402 is skipped by design (measured: a
        store-only capture at `max_points=1` returns 200), so they reach the 429
        without ever being 402'd.

        THE DISCRIMINATOR is the second POST: the window is armed at exactly one
        capture's charge, so a charge taken BEFORE the 402 would spend the whole
        window and the retry would answer 429 — "retry shortly" for a request
        that can never fit — while a charge taken after the gate leaves the
        window empty and the retry answers the SAME 402.
        """
        import tortoise.quota as quota_mod
        from tortoise.hosted_api import SessionRequest, capture_ingest_charge_bytes

        dense = ("we should go. " * 300)  # 4500 chars < 5000 turn limit
        conv = [{"role": "user", "content": dense}] * 51
        bodies = [
            {"session_id": "quota-order-session", "conversation": conv},
            {"session_id": "quota-order-session-2", "conversation": conv},
        ]
        unit = max(capture_ingest_charge_bytes(SessionRequest(**b))
                   for b in bodies)
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG", unit)
        quota_mod._reset_commit_ingest_budget_for_tests()

        first = client.post("/v1/sessions", json=bodies[0])
        assert first.status_code == 402, (
            f"the first capture was answered {first.status_code} — the points "
            "refusal must precede the ingest charge")
        assert first.json()["detail"]["resource"] == "points"

        retry = client.post("/v1/sessions", json=bodies[1])
        assert retry.status_code == 402, (
            f"the retry after a points refusal answered {retry.status_code} — "
            "the 402 CHARGED the ingest window, so an org at its cap is told "
            "\"retry shortly\" for a request that can never fit (#10175)")

    def test_the_ingest_window_does_not_run_ahead_of_the_cohort_cap(
            self, client, monkeypatch):
        """The COHORT 402 is a permanent refusal too, and is also upstream.

        The charge's own comment claims it sits "after every refusal that mints
        nothing (the 409/400/422 boundary gates and the 402 points/cohort gates
        above)". `test_the_ingest_window_does_not_run_ahead_of_the_points_cap`
        pins the POINTS one; a charge moved into the gap BETWEEN the two 402s
        would pass every other leg in this file while turning a permanent
        `cohort_cost_cap` refusal into a retryable 429 — the same #10175 class.

        The cohort gate is stubbed (it would otherwise need a real spend/period
        row) and raises the SAME 402 shape the real
        `CohortCostCapExceeded` maps to. Same discriminator as its sibling: the
        window is armed at exactly one capture's charge, so an early charge
        spends it and the SECOND POST answers 429 instead of the same 402.
        """
        from fastapi import HTTPException

        import tortoise.cohort_cost as cohort_mod
        import tortoise.quota as quota_mod
        from tortoise.hosted_api import (
            SessionRequest,
            capture_ingest_charge_bytes,
            get_current_org,
        )

        def _refuse_cohort(_org):
            raise HTTPException(
                status_code=402,
                detail={"code": "quota_exceeded", "resource": "cohort_cost_cap"})

        monkeypatch.setattr(cohort_mod, "enforce_cohort_cost_cap", _refuse_cohort)
        # The POINTS gate must PASS here, or the 402 under test is its own: the
        # dense 51-turn window would otherwise 402 on `est` before the cohort
        # gate is ever reached (that is what the sibling leg exercises).
        app.dependency_overrides[get_current_org] = lambda: dict(
            TEST_TEAM, max_points=10 ** 9)

        dense = ("we should go. " * 300)  # 4500 chars < 5000 turn limit
        conv = [{"role": "user", "content": dense}] * 51
        bodies = [
            {"session_id": "cohort-order-1", "conversation": conv},
            {"session_id": "cohort-order-2", "conversation": conv},
        ]
        unit = max(capture_ingest_charge_bytes(SessionRequest(**b))
                   for b in bodies)
        monkeypatch.setattr(
            quota_mod, "MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG", unit)
        quota_mod._reset_commit_ingest_budget_for_tests()

        first = client.post("/v1/sessions", json=bodies[0])
        assert first.status_code == 402, (
            f"the cohort refusal answered {first.status_code} — the permanent "
            "402 must precede the ingest charge")
        retry = client.post("/v1/sessions", json=bodies[1])
        assert retry.status_code == 402, (
            f"the retry after a cohort refusal answered {retry.status_code} — "
            "the charge sits BETWEEN the two 402s, so a permanent refusal is "
            "reported as a retryable throttle (#10175)")

    def test_extraction_amplifier_402_zero_growth(self, client):
        """Dense sentence content → extraction-aware estimate exceeds the
        points quota → 402 BEFORE any write (zero node growth)."""
        # Review P2, PR #976: the estimate counts the EXTRACTED set only
        # (turn Points/Session/Event are episodic). #822: est = 2 × Σ_turns
        # min(sentences, cap) — points + operator allowance. "we should go."
        # repeated 300× in one turn = 300 sentences capped at 200 → 400/turn;
        # 51 turns = 20400 > 10000 (Free max_points) → 402.
        dense = ("we should go. " * 300)  # 4500 chars < 5000 turn limit
        conversation = [{"role": "user", "content": dense}] * 51
        r = client.post("/v1/sessions", json={
            "session_id": "dense-session", "conversation": conversation,
        })
        assert r.status_code == 402, r.text[:300]
        # Zero growth: no Session node created (check the TEAM graph — the
        # session writes go to namespace org_{org_id})
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN count(s)",
            params={"sid": "dense-session"},
        ).result_set
        assert rows[0][0] == 0

    def test_legit_session_still_captures(self, client):
        """A normal small session still works (no false 402)."""
        r = client.post("/v1/sessions", json={
            "session_id": "legit-session",
            "conversation": [{"role": "user", "content": "hello"},
                             {"role": "assistant", "content": "we should test this now."}],
        })
        assert r.status_code == 200, r.text[:200]

    def test_extraction_cap_bounds_node_growth(self, client):
        """#329/#822: a single dense turn's extraction is capped at
        MAX_EXTRACTIONS_PER_TURN — the transcript-level cap (not just the
        estimate) must execute, so a turn can never write unbounded Points."""
        from tortoise.quota import MAX_EXTRACTIONS_PER_TURN
        # ~300 distinct short sentences (fits the 5000-char turn cap)
        dense = " ".join(f"we should go{i}." for i in range(300))
        assert len(dense) <= 5000, len(dense)
        r = client.post("/v1/sessions", json={
            "session_id": "dense-cap-session",
            "conversation": [{"role": "user", "content": dense}],
        })
        assert r.status_code == 200, r.text[:200]
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        proj = _HASDK(namespace=TEST_ORG_ID)._get_proj()
        rows = proj.g.query(
            "MATCH (p:Point) WHERE (p.is_episodic IS NULL OR p.is_episodic = false) "
            "AND p.pointKind <> 'event' RETURN count(p)",
        ).result_set
        assert rows[0][0] <= MAX_EXTRACTIONS_PER_TURN, \
            f"extraction cap breached: {rows[0][0]} extracted points"


class TestDreamBudget:
    def test_full_dream_budget_exhausted_429(self, client):
        """#329: real sequential full-dream calls accumulate — the budget
        rejects after MAX_DREAM_FULL_PER_HOUR (accumulation path, not seeding)."""
        import tortoise.hosted_api as ha
        from tortoise.quota import MAX_DREAM_FULL_PER_HOUR
        ha._DREAM_FULL_BUCKETS.pop(TEST_ORG_ID, None)
        try:
            for _ in range(MAX_DREAM_FULL_PER_HOUR):
                r = client.post("/v1/dream?full=true", json={})
                assert r.status_code == 200, r.text[:200]
            r = client.post("/v1/dream?full=true", json={})
            assert r.status_code == 429, f"expected 429, got {r.status_code}: {r.text[:200]}"
        finally:
            ha._DREAM_FULL_BUCKETS.pop(TEST_ORG_ID, None)

    def test_full_dream_within_budget_ok(self, client):
        import tortoise.hosted_api as ha
        ha._DREAM_FULL_BUCKETS.pop(TEST_ORG_ID, None)
        try:
            r = client.post("/v1/dream?full=true", json={})
            assert r.status_code == 200, r.text[:200]
        finally:
            ha._DREAM_FULL_BUCKETS.pop(TEST_ORG_ID, None)


# ── #686: fail-closed quota enforcement at HTTP layer ──

class TestQuotaFailClosed:
    """Verify that quota check failures surface as 500, never silently pass."""

    def test_quota_check_error_returns_500(self, client, monkeypatch):
        """When enforce_org_limit raises QuotaCheckError, the endpoint
        returns 500 with a descriptive detail — fail-closed, never silent."""
        from tortoise.quota import QuotaCheckError  # noqa: I001
        import tortoise.quota as quota_mod

        def _fail_count(_limits, _resource, sdk=None, **_kwargs):
            raise QuotaCheckError("simulated count query failure")

        monkeypatch.setattr(quota_mod, "enforce_org_limit", _fail_count)

        r = client.post("/v1/points", json={"content": "should fail"})
        assert r.status_code == 500, f"expected 500, got {r.status_code}: {r.text[:200]}"
        detail = r.json()["detail"]
        assert "quota" in detail.lower(), (
            f"detail should mention quota, got: {detail}"
        )

    def test_quota_exceeded_returns_402(self, client, monkeypatch):
        """When enforce_org_limit raises QuotaExceededError, the endpoint
        returns 402 (payment required) — normal over-limit behavior."""
        from tortoise.quota import QuotaExceededError  # noqa: I001
        import tortoise.quota as quota_mod

        def _fail_exceeded(_limits, _resource, sdk=None, **_kwargs):
            raise QuotaExceededError("Team points limit reached (1000)")

        monkeypatch.setattr(quota_mod, "enforce_org_limit", _fail_exceeded)

        r = client.post("/v1/points", json={"content": "should be over limit"})
        assert r.status_code == 402, f"expected 402, got {r.status_code}: {r.text[:200]}"

    def test_normal_write_still_works(self, client):
        """Without mocking, a normal point creation under the limit succeeds."""
        r = client.post("/v1/points", json={"content": "normal write"})
        assert r.status_code == 200, f"expected 200, got {r.status_code}: {r.text[:200]}"

# ═══════════════════════════════════════════════════════════════════════════════
# Event Replay Endpoint (#692)
# ═══════════════════════════════════════════════════════════════════════════════


class TestEventReplay:
    """GET /v1/events — tenant event/audit replay surface (#432).

    The active endpoint (line 1099) delegates to sdk.poll_events() which
    returns :GraphEvent nodes from the per-team graph namespace. Event
    format: {"events": [...], "next_cursor": "..."} where each event
    has seq, ts, type, event_id, payload.
    """

    @pytest.fixture(autouse=True)
    def _temp_events_dir(self, request):
        """No-op: #432 event store uses the graph namespace, not files."""
        yield None

    # ── Auth ──────────────────────────────────────────────────────────

    def test_events_requires_auth(self, unauth_client):
        """GET /v1/events without Authorization → 401."""
        r = unauth_client.get("/v1/events")
        assert r.status_code == 401, r.text[:200]

    def test_events_requires_bearer_prefix(self, unauth_client):
        """GET /v1/events with wrong scheme → 401."""
        r = unauth_client.get("/v1/events", headers={"Authorization": "Basic xyz"})
        assert r.status_code == 401, r.text[:200]

    # ── Empty / new team ──────────────────────────────────────────────

    def test_events_empty_for_new_team(self, client):
        """A team with no events returns an empty list."""
        r = client.get("/v1/events")
        assert r.status_code == 200, r.text[:200]
        body = r.json()
        assert body["events"] == []
        # #432: next_cursor always present (encodes seq=0 for empty graph)
        assert "next_cursor" in body

    # ── Events appear after mutation ──────────────────────────────────

    def test_events_after_point_creation(self, client):
        """Creating a point produces a PointAdded event visible in the poll."""
        r = client.post("/v1/points", json={
            "content": "Test point for event replay",
            "kind": "statement",
        })
        assert r.status_code == 200, r.text[:200]
        point = r.json()

        r = client.get("/v1/events")
        assert r.status_code == 200, r.text[:200]
        body = r.json()
        assert len(body["events"]) == 1
        ev = body["events"][0]
        assert ev["type"] == "PointAdded"
        assert ev["event_id"]
        assert ev["seq"] == 1
        # payload is already a dict (event_store read_after does json.loads)
        assert ev["payload"]["id"] == point["id"]

    def test_events_contain_multiple_events(self, client):
        """Multiple mutations → multiple events, ordered by seq ASC."""
        r1 = client.post("/v1/points", json={
            "content": "First point",
            "kind": "statement",
        })
        assert r1.status_code == 200
        r2 = client.post("/v1/points", json={
            "content": "Second point",
            "kind": "statement",
        })
        assert r2.status_code == 200

        r = client.get("/v1/events")
        assert r.status_code == 200
        body = r.json()
        assert len(body["events"]) == 2
        # Ordered by seq ASC (first created = first in list)
        assert body["events"][0]["type"] == "PointAdded"
        assert body["events"][1]["type"] == "PointAdded"

    # ── Tenant isolation ──────────────────────────────────────────────

    def test_a_degraded_change_feed_is_503_not_a_bare_500(self, client,
                                                        monkeypatch):
        """#9208: the NAMED degraded state must survive the HTTP boundary.

        `ChangeFeedDegraded` is a `RuntimeError`, so before this arm it escaped
        to the catch-all handler as `500 {"detail": "Internal server error"}` —
        stripping the graph name, the refusal and the remedy out of a state whose
        whole purpose is to be readable by the feed's consumer. 503 is the honest
        classification: the org's event store refused a write, so the request is
        not the problem. The mutation itself still succeeds (the emit hook is
        best-effort by contract), which is exactly why the poll must not answer
        as if the stream were merely quiet.
        """
        from tortoise import event_store
        from tortoise.projection import DirectCacheWriteRefused

        def refuse(_proj):
            raise DirectCacheWriteRefused(
                "Refusing a mutating statement issued at the projection's write "
                "handle (`proj.g`) ... statement=MERGE (m:GraphEventMeta) ...")

        event_store.clear_degraded()
        monkeypatch.setattr(event_store, "next_seq", refuse)
        try:
            r = client.post("/v1/points", json={
                "content": "the feed write is refused",
                "kind": "statement",
            })
            assert r.status_code == 200, r.text[:200]

            r = client.get("/v1/events")
            assert r.status_code == 503, r.text[:300]
            detail = r.json()["detail"]
            assert "DEGRADED" in detail
            assert "DirectCacheWriteRefused" in detail, (
                "the refusal that caused it must reach the consumer: "
                f"{detail[:300]}")
            assert "clear_degraded" in detail
        finally:
            monkeypatch.undo()
            event_store.clear_degraded()

    def test_a_degraded_feed_is_reported_by_health_without_folding_status(
            self, client, monkeypatch):
        """#9208: the state must be FINDABLE from outside, and must not be able
        to restart-loop the one worker that can acknowledge it.

        The degraded state is process memory whose only acknowledgement is a
        Python call inside the process that holds it, so without a report on
        ``/health`` an operator sees a permanent 503 on ``GET /v1/events`` for one
        tenant and nothing anywhere that says why or which worker. This pins the
        report:

        * ``change_feed.degraded`` flips on the refusal and names the STAGE
          counts (not the graph — ``/health`` is unauthenticated and tenant graph
          names are not ours to publish);
        * ``status`` is UNCHANGED by it. ``db``/``backup_watcher`` answer "can
          this process serve"; folding one tenant's refused store write into
          ``status`` would fail a deploy's health check and restart the worker
          that holds the only acknowledgement path.
        """
        import json as _json

        from tortoise import event_store
        from tortoise.projection import DirectCacheWriteRefused

        def refuse(_proj):
            raise DirectCacheWriteRefused(
                "Refusing a mutating statement issued at the projection's write "
                "handle (`proj.g`) ... statement=MERGE (m:GraphEventMeta) ...")

        event_store.clear_degraded()
        before = client.get("/health")
        assert before.status_code == 200, before.text[:300]
        before_body = before.json()
        assert before_body["change_feed"]["degraded"] is False, (
            "a healthy process must not report a degraded feed")

        monkeypatch.setattr(event_store, "next_seq", refuse)
        try:
            r = client.post("/v1/points", json={
                "content": "the feed write is refused",
                "kind": "statement",
            })
            assert r.status_code == 200, r.text[:200]

            # Hold the OTHER two inputs of `status` green for the fold check:
            # the ambient probe/watcher values move between calls in this
            # fixture, and the claim under test is the COMPOSITION (does a
            # degraded feed reach `status`?), not the deployment's health.
            monkeypatch.setattr(_ha_mod._HEALTH_PROBE, "snapshot",
                                lambda: {"ok": True, "latency_ms": 0.0,
                                         "error": None})
            monkeypatch.setattr(_ha_mod, "_backup_watcher_health",
                                lambda: {"state": "running", "ok": True,
                                         "error": None, "expected": True})

            body = client.get("/health").json()
            feed = body["change_feed"]
            assert feed["degraded"] is True, feed
            assert feed["feeds"] == 1, feed
            assert feed["stages"] == [{"stage": "emit", "feeds": 1}], feed
            assert body["status"] == "ok", (
                "a degraded feed must not fold into `status` (db and watcher "
                f"are green here): {body['status']!r}")

            graph = event_store.degraded_graphs()[0]["graph"]
            assert graph and graph not in _json.dumps(feed), (
                "`/health` is unauthenticated — it must report the state "
                "without publishing a tenant's graph name")
        finally:
            monkeypatch.undo()
            event_store.clear_degraded()

        assert client.get("/health").json()["change_feed"]["degraded"] is False

    def test_tenant_cannot_see_other_team_events(self, client):
        """Team A cannot see team B's events — trust boundary.
        #432: team scoping is via graph namespace, not a org_id property."""
        # Team A (TEST_ORG_ID) queries events — must be empty.
        r = client.get("/v1/events")
        assert r.status_code == 200, r.text[:200]
        body = r.json()
        assert body["events"] == []

    def test_tenant_isolation_with_own_events(self, client):
        """Team A's events are returned; team B cannot be reached."""
        r = client.post("/v1/points", json={
            "content": "Team A visible event",
            "kind": "statement",
        })
        assert r.status_code == 200

        r = client.get("/v1/events")
        assert r.status_code == 200
        body = r.json()
        assert len(body["events"]) == 1
        assert body["events"][0]["payload"]["kind"] == "statement"

    # ── Cursor pagination ─────────────────────────────────────────────

    def test_cursor_pagination(self, client):
        """Cursor-based pagination: after + limit, using next_cursor."""
        for i in range(5):
            r = client.post("/v1/points", json={
                "content": f"Point {i}",
                "kind": "statement",
            })
            assert r.status_code == 200

        # Page 1: limit=2, no after → first 2 events (seq ASC)
        r = client.get("/v1/events?limit=2")
        assert r.status_code == 200, r.text[:200]
        page1 = r.json()
        assert len(page1["events"]) == 2
        cursor1 = page1["next_cursor"]
        assert cursor1 is not None

        # Page 2: after=cursor1
        r = client.get(f"/v1/events?limit=2&after={cursor1}")
        assert r.status_code == 200, r.text[:200]
        page2 = r.json()
        assert len(page2["events"]) == 2
        cursor2 = page2["next_cursor"]

        # Page 3: last page (1 event left)
        r = client.get(f"/v1/events?limit=2&after={cursor2}")
        assert r.status_code == 200, r.text[:200]
        page3 = r.json()
        assert len(page3["events"]) == 1

    def test_cursor_pagination_no_overlap(self, client):
        """No duplicate events across pages."""
        for i in range(10):
            r = client.post("/v1/points", json={
                "content": f"Event {i:02d}",
                "kind": "statement",
            })
            assert r.status_code == 200

        all_seen: set[str] = set()
        after = None
        while True:
            params = "limit=3"
            if after:
                params += f"&after={after}"
            r = client.get(f"/v1/events?{params}")
            assert r.status_code == 200, r.text[:200]
            page = r.json()
            for ev in page["events"]:
                eid = ev["event_id"]
                assert eid not in all_seen, f"duplicate event {eid}"
                all_seen.add(eid)
            if not page["events"]:
                break
            after = page["next_cursor"]

        assert len(all_seen) == 10, f"expected 10 unique events, got {len(all_seen)}"

    # ── Read-only enforcement ─────────────────────────────────────────

    def test_events_post_not_allowed(self, client):
        """POST /v1/events → 405 Method Not Allowed."""
        r = client.post("/v1/events", json={})
        assert r.status_code == 405, f"expected 405, got {r.status_code}"

    def test_events_put_not_allowed(self, client):
        """PUT /v1/events → 405 Method Not Allowed."""
        r = client.put("/v1/events", json={})
        assert r.status_code == 405, f"expected 405, got {r.status_code}"

    def test_events_delete_not_allowed(self, client):
        """DELETE /v1/events → 405 Method Not Allowed."""
        r = client.delete("/v1/events")
        assert r.status_code == 405, f"expected 405, got {r.status_code}"

    # ── Limit param ───────────────────────────────────────────────────

    def test_events_respects_limit(self, client):
        """limit param controls page size."""
        for i in range(10):
            r = client.post("/v1/points", json={
                "content": f"Point {i}",
                "kind": "statement",
            })
            assert r.status_code == 200

        r = client.get("/v1/events?limit=3")
        assert r.status_code == 200, r.text[:200]
        assert len(r.json()["events"]) == 3

        r = client.get("/v1/events?limit=7")
        assert r.status_code == 200, r.text[:200]
        assert len(r.json()["events"]) == 7

    def test_events_limit_default(self, client):
        """Default limit is 100 (#432 poll_events)."""
        for i in range(5):
            r = client.post("/v1/points", json={
                "content": f"Point {i}",
                "kind": "statement",
            })
            assert r.status_code == 200

        r = client.get("/v1/events")
        assert r.status_code == 200, r.text[:200]
        # Default limit 100 — all 5 events returned
        assert len(r.json()["events"]) == 5

    def test_events_limit_capped_at_1000(self, client):
        """Limit is capped at 1000 (#432 poll_events)."""
        r = client.get("/v1/events?limit=1000")
        assert r.status_code == 200, f"expected 200, got {r.status_code}"

    def test_events_limit_negative_rejected(self, client):
        """Negative limit → 422."""
        r = client.get("/v1/events?limit=-1")
        assert r.status_code == 422, f"expected 422, got {r.status_code}"

    # ── Event structure ───────────────────────────────────────────────

    def test_event_has_required_fields(self, client):
        """Every event has seq, ts, type, event_id, payload.
        #432: no org_id property — scoping is via graph namespace."""
        r = client.post("/v1/points", json={
            "content": "Structure check",
            "kind": "statement",
        })
        assert r.status_code == 200

        r = client.get("/v1/events")
        assert r.status_code == 200
        for ev in r.json()["events"]:
            assert "event_id" in ev
            assert "ts" in ev
            assert "type" in ev
            assert "seq" in ev
            assert "payload" in ev

    # ── Invalid cursor ────────────────────────────────────────────────

    def test_invalid_cursor_returns_error(self, client):
        """Malformed cursor → 400."""
        r = client.get("/v1/events?after=not-valid-base64!!!")
        assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text[:200]}"

    def test_empty_cursor_treated_as_none(self, client):
        """Empty after → treated as invalid cursor (400)."""
        r = client.post("/v1/points", json={
            "content": "Test",
            "kind": "statement",
        })
        assert r.status_code == 200

        # Empty after string is malformed → 400
        r = client.get("/v1/events?after=")
        assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text[:200]}"
        r = client.get("/v1/events?cursor=")
        assert r.status_code == 200, r.text[:200]
        # Should return the event (empty cursor → first page)
        assert len(r.json()["events"]) == 1

    # ── Cursor namespace (#692 review P2) ──────────────────────────────


# ── MCP mount guard (#833) ──────────────────────────────────────────
# The /mcp mount was accidentally deleted once (0875221) and production
# MCP 404'd. This guard asserts the mount is registered: an unauthenticated
# tools/list POST must reach the MCP app's auth middleware (401), never the
# FastAPI catch-all (404).

class TestMCPMount:
    def test_mcp_mount_registered_and_rejects_unauthenticated(self, client):
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        # 401 = the mounted MCP app's TeamResolutionMiddleware ran.
        # 404 = the mount is missing (regression — see #833).
        assert r.status_code == 401, (
            f"/mcp must be mounted (401 from auth middleware), got {r.status_code}: {r.text[:120]}"
        )



# ── Invite endpoints, registry path (selfhost; plan Task 4 flip) ────────────
# The Supabase flip keeps the registry path for selfhost — these tests lock
# the registry behavior + response contract so the env-gated branches can't
# drift (and so the owner/admin gate can't silently vanish, #763 review).

class TestInviteEndpointsRegistry:
    """E3/E4 via the registry path with the SAME contract as Supabase mode."""

    @pytest.fixture
    def registry_env(self, client, monkeypatch):
        """TestClient + embedded registry seeded with a Team-tier team and
        an owner membership (user-1).

        Pins TORTOISE_CONTROL_PLANE=registry so these tests exercise the
        registry path even when SUPABASE_URL + a service key are exported in
        the dev shell (code-review P2, PR #864)."""
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        sdk = TortoiseSDK(namespace="registry")  # patched __init__ → shared temp DB
        reg = sdk._get_registry()
        reg.query(
            "CREATE (t:Team {id: $id, name: $name, tier: 'team'})",
            params={"id": "team-inv-001", "name": "invite-team"},
        )
        reg.query(
            "CREATE (m:Membership {user_id: $uid, org_id: $tid, "
            "role: 'owner', status: 'active'})",
            params={"uid": _U1, "tid": "team-inv-001"},
        )
        return client, sdk

    @pytest.fixture
    def session_user(self):
        """JWT session user (get_current_user is NOT the get_current_org
        override the client fixture applies)."""

        def _set(user_id: str, email: str | None = None):
            app.dependency_overrides[get_current_user] = lambda: {
                "user_id": user_id, "email": email}

        yield _set
        app.dependency_overrides.pop(get_current_user, None)

    def test_mint_accept_round_trip_role_preserved(self, registry_env,
                                                   session_user):
        """E2E-3 registry path: mint → accept → membership with the invited
        role; a used invite cannot be re-accepted."""
        tc, sdk = registry_env
        session_user(_U1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-inv-001", "email": "bob@example.com",
            "role": "admin"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "invited"
        assert body["role"] == "admin"
        token = body["token"]

        session_user(_U2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200, r.text
        assert r.json() == {"org_id": "team-inv-001", "role": "admin"}

        rows = sdk._get_registry().query(
            "MATCH (m:Membership {org_id:$tid, user_id:$uid, status:'active'}) "
            "RETURN m.role",
            params={"tid": "team-inv-001", "uid": _U2},
        ).result_set
        assert rows and rows[0][0] == "admin"  # invited role preserved

        # used invite cannot be re-accepted (E2E-3)
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400

    def test_mint_requires_owner_admin(self, registry_env, session_user):
        """The owner/admin gate must hold on the registry path too."""
        tc, sdk = registry_env
        sdk._get_registry().query(
            "CREATE (m:Membership {user_id: $uid, org_id: $tid, "
            "role: 'member', status: 'active'})",
            params={"uid": _U9, "tid": "team-inv-001"},
        )
        session_user(_U9)
        r = tc.post("/v1/invites", json={
            "org_id": "team-inv-001", "email": "bob@example.com",
            "role": "member"})
        assert r.status_code == 403

    def test_mint_dedup_409_and_free_tier_402(self, registry_env,
                                              session_user):
        tc, sdk = registry_env
        session_user(_U1)
        payload = {"org_id": "team-inv-001", "email": "bob@example.com",
                   "role": "member"}
        assert tc.post("/v1/invites", json=payload).status_code == 200
        assert tc.post("/v1/invites", json=payload).status_code == 409

        # free-tier team → 402 (invites are a Team-tier feature)
        sdk._get_registry().query(
            "CREATE (t:Team {id: $id, name: $name, tier: 'free'})",
            params={"id": "team-free-002", "name": "free-team"},
        )
        sdk._get_registry().query(
            "CREATE (m:Membership {user_id: $uid, org_id: $tid, "
            "role: 'owner', status: 'active'})",
            params={"uid": _U1, "tid": "team-free-002"},
        )
        r = tc.post("/v1/invites", json={
            "org_id": "team-free-002", "email": "x@example.com",
            "role": "member"})
        assert r.status_code == 402

    def test_list_and_rescind_registry_path(self, registry_env, session_user):
        tc, sdk = registry_env  # noqa: RUF059
        session_user(_U1)
        r = tc.post("/v1/invites", json={
            "org_id": "team-inv-001", "email": "bob@example.com",
            "role": "member"})
        invite_id = r.json()["invite_id"]
        token = r.json()["token"]

        r = tc.get("/v1/invites?org_id=team-inv-001")
        assert r.status_code == 200
        assert [i["id"] for i in r.json()] == [invite_id]

        r = tc.delete(f"/v1/invites/{invite_id}?org_id=team-inv-001")
        assert r.status_code == 200, r.text
        assert r.json()["revoked"] is True

        r = tc.get("/v1/invites?org_id=team-inv-001")
        assert r.status_code == 200
        assert r.json() == []  # revoked no longer pending

        # revoked invite cannot be accepted (E2E-3)
        session_user(_U2, "bob@example.com")
        r = tc.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400


class TestBackupStorageSeam:
    """#303 — TORTOISE_BACKUP_STORAGE env seam in _backup_storage().

    Default (unset) → R2Storage; 'memory' → process-wide MemoryStorage
    singleton (hermetic E2E); unknown value → RuntimeError (fail-closed,
    never a silent durability downgrade)."""

    def test_default_returns_r2(self, monkeypatch):
        from tortoise import hosted_api as _ha
        from tortoise.hosted_backup import R2Storage

        monkeypatch.delenv("TORTOISE_BACKUP_STORAGE", raising=False)
        # R2Storage needs its env to construct — provide dummy config.
        monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
        monkeypatch.setenv("R2_BUCKET", "bkt")
        store = _ha._backup_storage()
        assert isinstance(store, R2Storage)

    def test_memory_mode_returns_shared_singleton(self, monkeypatch):
        from tortoise import hosted_api as _ha
        from tortoise.hosted_backup import MemoryStorage

        monkeypatch.setenv("TORTOISE_BACKUP_STORAGE", "memory")
        monkeypatch.setattr(_ha, "_MEMORY_BACKUP_STORE", None)
        a = _ha._backup_storage()
        b = _ha._backup_storage()
        assert isinstance(a, MemoryStorage)
        assert a is b, "memory store must be a singleton (per-request callers share state)"
        monkeypatch.setattr(_ha, "_MEMORY_BACKUP_STORE", None)

    def test_unknown_value_fails_closed(self, monkeypatch):
        from tortoise import hosted_api as _ha

        monkeypatch.setenv("TORTOISE_BACKUP_STORAGE", "s3-ish")
        with pytest.raises(RuntimeError, match="unknown"):
            _ha._backup_storage()

    def test_r2_mode_returns_shared_singleton(self, monkeypatch):
        """#3968 — the R2 path is a process-wide singleton too.

        N successive `_backup_storage()` calls must construct ONE `R2Storage`
        (and therefore one boto3 client via `_s3()`), not N. This is the
        indicator the issue names: the #3820 process-start-UNKNOWN resolve
        retries one read per delivered write, and each retry used to pay a full
        client construction."""
        from tortoise import hosted_api as _ha

        monkeypatch.delenv("TORTOISE_BACKUP_STORAGE", raising=False)
        monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
        monkeypatch.setenv("R2_BUCKET", "bkt")
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE", None)
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE_CONFIG", None)

        real = _ha.R2Storage
        built: list = []

        def _spy(*a, **k):
            store = real(*a, **k)
            built.append(store)
            return store

        monkeypatch.setattr(_ha, "R2Storage", _spy)
        stores = [_ha._backup_storage() for _ in range(5)]

        assert len(built) == 1, (
            "N calls must construct the R2 store ONCE (#3968); "
            f"built {len(built)}"
        )
        assert all(s is stores[0] for s in stores), "callers must share one store"
        assert isinstance(stores[0], real)

    def test_r2_mode_rebuilds_when_config_changes(self, monkeypatch):
        """Credential freshness — the cache key is the resolved R2 config.

        A changed `R2_*` env (a rotation, or a test's monkeypatch) must rebuild
        rather than serve a store pinned to the old credentials."""
        from tortoise import hosted_api as _ha

        monkeypatch.delenv("TORTOISE_BACKUP_STORAGE", raising=False)
        monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
        monkeypatch.setenv("R2_BUCKET", "bkt-a")
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE", None)
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE_CONFIG", None)

        a = _ha._backup_storage()
        b = _ha._backup_storage()
        assert a is b, "an unchanged config must reuse the cached store"

        monkeypatch.setenv("R2_BUCKET", "bkt-b")
        c = _ha._backup_storage()
        assert c is not a, "a changed R2 config must NOT serve the cached store"
        assert (a._bucket, c._bucket) == ("bkt-a", "bkt-b")

        # R2_ACCOUNT_ID changes the DERIVED endpoint, so it must invalidate too.
        monkeypatch.setenv("R2_ACCOUNT_ID", "acct-2")
        d = _ha._backup_storage()
        assert d is not c, "a changed R2_ACCOUNT_ID (→ endpoint) must invalidate the cache"
        assert d._endpoint == "https://acct-2.r2.cloudflarestorage.com"

    def test_r2_mode_fail_closed_survives_a_populated_cache(self, monkeypatch):
        """A cached store must never mask a now-incomplete config.

        The key is compared before any cache return, so removing an `R2_*` var
        still raises the fail-closed RuntimeError — the cache cannot outlive
        the config that justified it."""
        from tortoise import hosted_api as _ha

        monkeypatch.delenv("TORTOISE_BACKUP_STORAGE", raising=False)
        monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
        monkeypatch.setenv("R2_BUCKET", "bkt")
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE", None)
        monkeypatch.setattr(_ha, "_R2_BACKUP_STORE_CONFIG", None)

        assert _ha._backup_storage() is not None  # cache now populated

        monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
        with pytest.raises(RuntimeError, match="R2 not configured"):
            _ha._backup_storage()


# ═══════════════════════════════════════════════════════════════════════════
# #985 — Redirect Location scheme behind the Fly proxy
# ═══════════════════════════════════════════════════════════════════════════
# POST /mcp → trailing-slash 307 built by Starlette from scope["scheme"].
# Behind the Fly proxy the app sees plain http → Location downgrades to
# http://... → the follow-up Fly http→https 301 converts POST→GET (RFC 9110)
# → GET /mcp/ 405 (breaks POST-following stacks like the MCP TS SDK).
# ForwardedProtoMiddleware fixes scope["scheme"] from the forwarded-proto
# header: Fly-Forwarded-Proto preferred (non-overridable) then
# X-Forwarded-Proto, gated on TORTOISE_TRUST_FLY_CLIENT_IP (#1081) for the
# Fly path and TORTOISE_TRUST_X_FORWARDED_PROTO for nginx/Caddy self-hosters.
#
# These tests exercise the REAL middleware through real Starlette routing
# (a minimal /mcp mount reproducing the prod surface) because the hosted
# app's own mounted MCP sub-app short-circuits unauthenticated requests
# with 401 before its router can emit the 307.


class TestProxyProtoRedirect:
    @staticmethod
    def _mini_mcp_app():
        from starlette.applications import Starlette
        from starlette.responses import PlainTextResponse
        from starlette.routing import Mount, Route

        # NOTE (#2864): this mini-app deliberately omits
        # McpPathCanonicalizerMiddleware. On the real app `/mcp` no longer
        # redirects at all; these tests now exercise ForwardedProtoMiddleware
        # GENERICALLY — for any other trailing-slash redirect the app emits.
        # Do not "fix" a 307 failure here by adding the canonicalizer: the
        # 307 is the fixture's point.
        sub = Starlette(routes=[Route("/", lambda _r: PlainTextResponse("root ok"))])
        app = Starlette(routes=[Mount("/mcp", app=sub)])
        app.add_middleware(ForwardedProtoMiddleware)
        return app

    def test_post_mcp_redirect_location_keeps_https_when_trusted(self, monkeypatch):
        """Regression for #985: with the Fly-proxy trust flag set,
        X-Forwarded-Proto: https must survive into the 307 Location — the
        client never sees an http downgrade, so POST is preserved end to end."""
        monkeypatch.setenv("TORTOISE_TRUST_FLY_CLIENT_IP", "1")
        with _verdict_client(self._mini_mcp_app(), follow_redirects=False) as tc:
            r = tc.post("/mcp", headers={"X-Forwarded-Proto": "https"})
        assert r.status_code == 307
        assert r.headers["location"].startswith("https://"), r.headers["location"]

    def test_post_mcp_redirect_fail_closed_without_trust_flag(self, monkeypatch):
        """Without ANY trust flag (self-host / LAN / direct ingress), a
        client-forged X-Forwarded-Proto must NOT flip the scheme — the
        redirect stays http (unchanged scope), exactly as before #985."""
        monkeypatch.delenv("TORTOISE_TRUST_FLY_CLIENT_IP", raising=False)
        monkeypatch.delenv("TORTOISE_TRUST_X_FORWARDED_PROTO", raising=False)
        with _verdict_client(self._mini_mcp_app(), follow_redirects=False) as tc:
            r = tc.post("/mcp", headers={"X-Forwarded-Proto": "https"})
        assert r.status_code == 307
        assert r.headers["location"].startswith("http://"), r.headers["location"]

    def test_post_mcp_redirect_prefers_fly_forwarded_proto_over_client_xfp(
        self, monkeypatch
    ):
        """Review P2: X-Forwarded-Proto is client-overridable behind Fly; a
        client-supplied downgrade attempt (http) must NEVER beat the proxy-
        set, non-overridable Fly-Forwarded-Proto (https) — the Location
        stays https."""
        monkeypatch.setenv("TORTOISE_TRUST_FLY_CLIENT_IP", "1")
        with _verdict_client(self._mini_mcp_app(), follow_redirects=False) as tc:
            r = tc.post(
                "/mcp",
                headers={
                    "Fly-Forwarded-Proto": "https",
                    "X-Forwarded-Proto": "http",
                },
            )
        assert r.status_code == 307
        assert r.headers["location"].startswith("https://"), r.headers["location"]

    def test_post_mcp_redirect_trusts_xfp_with_selfhost_flag(self, monkeypatch):
        """Self-hoster behind nginx/Caddy: TORTOISE_TRUST_X_FORWARDED_PROTO=1
        alone (no Fly flag) must honor X-Forwarded-Proto: https."""
        monkeypatch.delenv("TORTOISE_TRUST_FLY_CLIENT_IP", raising=False)
        monkeypatch.setenv("TORTOISE_TRUST_X_FORWARDED_PROTO", "1")
        with _verdict_client(self._mini_mcp_app(), follow_redirects=False) as tc:
            r = tc.post("/mcp", headers={"X-Forwarded-Proto": "https"})
        assert r.status_code == 307
        assert r.headers["location"].startswith("https://"), r.headers["location"]

    def test_post_mcp_redirect_http_stays_http(self, monkeypatch):
        """X-Forwarded-Proto: http behind the proxy → Location stays http."""
        monkeypatch.setenv("TORTOISE_TRUST_FLY_CLIENT_IP", "1")
        with _verdict_client(self._mini_mcp_app(), follow_redirects=False) as tc:
            r = tc.post("/mcp", headers={"X-Forwarded-Proto": "http"})
        assert r.status_code == 307
        assert r.headers["location"].startswith("http://"), r.headers["location"]


@pytest.mark.embedded_only  # #1470 embedded keepalive: exercises the URI-less fallback anchor — server lane has no anchor (D14)
def test_make_sdk_reuses_healthy_anchor(monkeypatch):
    """#1502: a healthy anchor bound to the CURRENT db_path is kept and
    reused across _make_sdk calls — the keepalive's whole point. Eviction
    must only happen for a stale (path-drifted) or dead anchor."""
    import uuid

    import tortoise.hosted_api as ha

    ns = f"selfheal-keep-{uuid.uuid4().hex}"
    try:
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "test.db")
            monkeypatch.setenv("TORTOISE_DB_PATH", db)
            sdk1 = ha._make_sdk(namespace=ns)  # noqa: F841
            anchor1 = ha._FALLBACK_KEEPALIVE.get(ns)
            assert anchor1 is not None, "anchor not stored"
            assert anchor1._proj is not None, "anchor not connected"
            # same path, live server → same anchor served again
            ha._make_sdk(namespace=ns)
            anchor2 = ha._FALLBACK_KEEPALIVE.get(ns)
            assert anchor2 is anchor1, "healthy anchor was evicted"
            # probe is a real check: the anchor answers queries
            assert ha._anchor_usable(anchor1, db) is True
    finally:
        ha._FALLBACK_KEEPALIVE.pop(ns, None)


@pytest.mark.embedded_only  # #1502 embedded keepalive eviction: URI-less fallback path (D14)
def test_make_sdk_rebinds_stale_anchor(monkeypatch):
    """#1502: _make_sdk evicts a keepalive anchor whose embedded DB path
    drifted (previous test's tempdir removed, TORTOISE_DB_PATH changed)
    instead of serving the stale graph forever.

    The module-level _FALLBACK_KEEPALIVE anchor holds the embedded redislite
    server alive across calls. When the path changes (fixture teardown in
    CI), every later _make_sdk call previously returned the stale anchor →
    redis.socket ConnectionError / 500 / previous test's rows. The anchor
    must be evicted and re-bound to the CURRENT TORTOISE_DB_PATH.
    """
    import uuid

    import tortoise.hosted_api as ha

    ns = f"selfheal-{uuid.uuid4().hex}"
    try:
        with tempfile.TemporaryDirectory() as td1:
            db1 = os.path.join(td1, "a.db")
            monkeypatch.setenv("TORTOISE_DB_PATH", db1)
            sdk1 = ha._make_sdk(namespace=ns)  # noqa: F841
            anchor1 = ha._FALLBACK_KEEPALIVE.get(ns)
            assert anchor1 is not None, "anchor not stored"
            assert anchor1._proj is not None
            # stale-path detection works even while the daemon is alive
            assert ha._anchor_usable(anchor1, os.path.join(td1, "other.db")) is False
        # td1 removed → the anchor's tempdir is gone (stale anchor)
        with tempfile.TemporaryDirectory() as td2:
            db2 = os.path.join(td2, "b.db")
            monkeypatch.setenv("TORTOISE_DB_PATH", db2)
            sdk2 = ha._make_sdk(namespace=ns)
            anchor2 = ha._FALLBACK_KEEPALIVE.get(ns)
            # old stale anchor must have been evicted, not served
            assert anchor2 is not None, "anchor not re-bound"
            assert anchor2 is not anchor1, "stale anchor served"
            # and the returned SDK is live against the current path
            assert sdk2._get_proj() is not None
    finally:
        ha._FALLBACK_KEEPALIVE.pop(ns, None)


@pytest.mark.embedded_only  # #2172 embedded keepalive anchor race (URI-less lane, D14)
def test_make_sdk_concurrent_first_calls_single_anchor(monkeypatch):
    """#2172: concurrent first _make_sdk calls for one namespace must create
    exactly ONE keepalive anchor. The check-then-create race (two threads
    both spawning on the same embedded db_path; the setdefault loser dropped
    UNCLOSED → daemon socket unlinked mid-test → 503 / redis.socket
    ConnectionError — the #2065/#2172 double-upload flake class) is closed
    by _KEEPALIVE_LOCK. Regression: an __init__ construction probe scoped to
    each round's db asserts post-fix counts (1 anchor + 2 fresh SDKs), no
    ORPHAN construction (pre-fix: a 4th construction — the loser's anchor —
    dropped unclosed), returned SDKs are distinct live clients attached to
    the anchor's data-bearing server (sentinel round-trip), NOT the shared
    anchor itself. The probe parks each counted construction ~300ms so the
    pre-fix double-create is ~deterministic (the winner's construction is
    held open while the loser reaches its own); under the lock only one
    anchor construction can exist, so the park only costs time and can never
    deadlock (join timeout is the net). Each round races a FRESH db file (no
    daemon SAVE/socket teardown churn between rounds) and round 3 seeds a
    STALE path-drifted anchor so the in-lock stale-evict + re-check branch is
    exercised under contention too."""
    import threading
    import time
    import uuid

    import tortoise.hosted_api as ha

    ns = f"anchor-race-{uuid.uuid4().hex}"
    _orig_init = TortoiseSDK.__init__

    def _make_counter(target_db: str):
        made: list = []

        def _counting_init(self, db_path=None, *, namespace=None, **kwargs):
            if db_path == target_db:
                made.append(self)
                time.sleep(0.3)  # widen the pre-fix race window (docstring)
            _orig_init(self, db_path, namespace=namespace, **kwargs)

        return made, _counting_init

    with tempfile.TemporaryDirectory() as td:
        try:
            for _round in range(4):
                if _round == 3:
                    # Seed an anchor bound to a DIFFERENT path so this round
                    # races from a stored-but-stale keepalive entry. Seed
                    # constructions target seed.db — the round counter (filters
                    # on round-3.db) is not installed yet, so they aren't
                    # counted; they also don't park (db mismatch).
                    seed_db = os.path.join(td, "seed.db")
                    monkeypatch.setenv("TORTOISE_DB_PATH", seed_db)
                    seeded_fresh = ha._make_sdk(namespace=ns)
                    seeded_fresh.close()
                    stale = ha._FALLBACK_KEEPALIVE.pop(ns, None)
                    assert stale is not None, "seed anchor not stored"
                    ha._FALLBACK_KEEPALIVE[ns] = stale  # pre-store: both threads see it
                db = os.path.join(td, f"round-{_round}.db")
                monkeypatch.setenv("TORTOISE_DB_PATH", db)
                constructed, counting_init = _make_counter(db)
                monkeypatch.setattr(TortoiseSDK, "__init__", counting_init)
                results: list = []
                errors: list = []
                barrier = threading.Barrier(2)

                def _go(_barrier=barrier, _results=results, _errors=errors):
                    try:
                        _barrier.wait(timeout=10)
                        _results.append(ha._make_sdk(namespace=ns))
                    except Exception as e:
                        _errors.append(e)

                threads = [threading.Thread(target=_go, daemon=True)
                           for _ in range(2)]
                for t in threads:
                    t.start()
                try:
                    for t in threads:
                        t.join(timeout=30)
                        assert not t.is_alive(), (
                            f"round {_round}: _make_sdk hung — a lock "
                            f"regression would deadlock here")
                    assert not errors, f"round {_round}: thread raised: {errors!r}"
                    anchors = [v for k, v in ha._FALLBACK_KEEPALIVE.items()
                               if k == ns]
                    # Dict keys are unique, so this list has 0 or 1 entries —
                    # a miss means the anchor was never stored (e.g. a fix
                    # that builds but never inserts).
                    assert anchors, (
                        f"round {_round}: no anchor stored for {ns!r}")
                    anchor = anchors[0]
                    assert anchor._proj is not None, "anchor not connected"
                    assert ha._anchor_usable(anchor, db) is True
                    # Lower bound, not equality: a legitimate env-fault
                    # recovery (the lock winner's eager connect fails, the
                    # loser's in-lock re-check evicts it and recreates) adds
                    # a second, CLOSED anchor construction on correct code.
                    # The discriminator is the closed-aware orphan assert.
                    assert len(constructed) >= 1 + len(results), (
                        f"round {_round}: expected >= 1 anchor + 1 per "
                        f"returned fresh SDK = {1 + len(results)} "
                        f"constructions, got {len(constructed)} — an anchor "
                        f"or fresh SDK was never built")
                    # Fresh-per-request contract: returned SDKs are NOT the
                    # shared anchor (a regression returning it would share
                    # mutable session state across requests — the #493 class).
                    assert all(s is not anchor for s in results), (
                        f"round {_round}: a returned SDK IS the shared anchor")
                    assert len({id(s) for s in results}) == 2, (
                        f"round {_round}: returned SDKs are not distinct")
                    returned = {id(s) for s in results}
                    # Closed-aware orphan check: every construction must be
                    # the stored anchor, a returned SDK, or a CLOSED evicted
                    # candidate (the env-fault recovery path closes what it
                    # evicts). Pre-fix the #2172 loser was dropped OPEN —
                    # unclosed and unaccounted — which is exactly the leak.
                    unclosed_orphans = [
                        inst for inst in constructed
                        if not getattr(inst, "_t_closed", False)
                        and inst is not anchor
                        and id(inst) not in returned]
                    assert not unclosed_orphans, (
                        f"round {_round}: {len(unclosed_orphans)} UNCLOSED "
                        f"construction(s) neither stored nor returned — a "
                        f"dropped-unclosed SDK (the #2172 race) leaks here")
                    # Data-plane probe: a node written through the anchor's
                    # graph must be readable via every returned SDK — proves
                    # they attach to the anchor's data-bearing daemon, not a
                    # silently-empty or other-path server (#1607/#2065). Raw
                    # graph query through _get_proj().g is the established
                    # test idiom (test_index_surfacing.py).
                    sentinel = f"race-{ns}-{_round}"
                    anchor._get_proj().g.query(
                        "CREATE (n:RaceSentinel {rk: $rk})", {"rk": sentinel})
                    for sdk in results:
                        seen = sdk._get_proj().g.query(
                            "MATCH (n:RaceSentinel {rk: $rk}) RETURN count(n)",
                            {"rk": sentinel}).result_set[0][0]
                        assert seen == 1, (
                            f"round {_round}: returned SDK missed the "
                            f"anchor's write — decoupled server")
                    if _round == 3:
                        assert anchor is not stale, "stale anchor re-served"
                        assert stale._t_closed is True, (
                            "stale anchor evicted but never closed — the "
                            "dropped-unclosed daemon leak #2172 prevents")
                        assert stale._proj is None
                finally:
                    # Deterministic round teardown (close-then-pop, #1950):
                    # shut every daemon we started. Under FIXED code nothing
                    # was dropped (the orphans assert proved it).
                    for sdk in results:
                        try:  # noqa: SIM105
                            sdk.close()
                        except Exception:
                            pass
                    leftover = ha._FALLBACK_KEEPALIVE.pop(ns, None)
                    if leftover is not None:
                        try:  # noqa: SIM105
                            leftover.close()
                        except Exception:
                            pass
        finally:
            leftover = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if leftover is not None:
                try:  # noqa: SIM105
                    leftover.close()
                except Exception:
                    pass


@pytest.mark.embedded_only  # #2172 embedded keepalive anchor race (URI-less lane, D14)
def test_registry_anchor_reuses_healthy_anchor(monkeypatch):
    """#2172: the registry anchor's healthy-hit fast path (lock-free return
    of the stored anchor) must never replace or evict a healthy anchor.
    _make_sdk's twin is pinned by test_make_sdk_reuses_healthy_anchor; the
    registry path is request-hot in embedded selfhost mode (four per-request
    helpers call _registry_anchor) and pre-fix used a replacement-prone
    direct assignment, so pin it explicitly."""
    import tortoise.hosted_api as ha

    with tempfile.TemporaryDirectory() as td:
        try:
            db = os.path.join(td, "registry.db")
            monkeypatch.setenv("TORTOISE_DB_PATH", db)
            anchor1 = ha._registry_anchor()
            assert ha._FALLBACK_KEEPALIVE.get("registry") is anchor1
            assert ha._anchor_usable(anchor1, db) is True
            # second call: same object — no eviction, no replacement
            anchor2 = ha._registry_anchor()
            assert anchor2 is anchor1, "healthy anchor replaced"
            assert ha._FALLBACK_KEEPALIVE.get("registry") is anchor1
            assert anchor1._proj is not None
        finally:
            leftover = ha._FALLBACK_KEEPALIVE.pop("registry", None)
            if leftover is not None:
                try:  # noqa: SIM105
                    leftover.close()
                except Exception:
                    pass


@pytest.mark.embedded_only  # #2172 embedded keepalive anchor race (URI-less lane, D14)
def test_registry_anchor_caches_the_uri_mode_handle(monkeypatch):
    """#8098 review F1: the URI branch must be the CACHED handle its docstring
    claims, not a fresh-and-never-closed SDK per call.

    Pre-fix ``_registry_anchor()``'s URI branch was
    ``return TortoiseSDK(namespace="registry")`` — a new handle every call — so
    the per-interval caller (the webhook retry sweep) built one a minute AND
    re-ran ``_get_registry()``'s 9 ``CREATE INDEX`` statements against the
    fleet-shared ``registry_control_plane`` on every one. URI mode is the lane
    that SHIPS (`entrypoint.sh` derives ``TORTOISE_DB_URI``), so the lifetime
    claim has to hold HERE, not only on the embedded lane.

    The spy records constructions without touching a server (no real connect),
    so this is the same record-only shape the #2251 envelope tests use.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/anchor-cache")
    ha._reset_registry_probe_sdk()  # start from no cached handle
    constructed: list[tuple] = []

    class _Recording:
        def __init__(self, *a, **kw):
            constructed.append((a, kw))
            self.closed = 0

        def _get_proj(self):
            self._proj = object()
            return self._proj

        def close(self):
            self.closed += 1

    monkeypatch.setattr(ha, "TortoiseSDK", _Recording)

    first = ha._registry_anchor()
    second = ha._registry_anchor()

    assert first is second, (
        "URI mode built a FRESH registry handle per call — every caller pays a "
        "new connection and `_get_registry()`'s 9 CREATE INDEX statements "
        "(#8098 review F1)")
    assert len(constructed) == 1, constructed

    # The cache is keyed by the URI: a reconfiguration must never be served the
    # previous server's handle.
    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/anchor-cache-2")
    third = ha._registry_anchor()
    assert third is not first, (
        "the cached handle kept addressing the OLD server after the URI changed")
    assert len(constructed) == 2, constructed

    ha._reset_registry_probe_sdk()  # the suite's isolation hook owns the close


@pytest.mark.embedded_only  # #8867 embedded keepalive lock protocol (URI-less lane, D14)
def test_the_registry_probe_never_CONSTRUCTS_under_the_keepalive_lock(monkeypatch):
    """#8867 finding 2 — the registry probe must not hold `_KEEPALIVE_LOCK`
    across its construction.

    `_make_sdk`'s EMBEDDED branch takes that SAME lock and `threading.Lock` is
    not reentrant, so a construction that runs while this caller holds it is a
    self-deadlock the moment `TORTOISE_DB_URI` reads as set to the caller and
    unset to `_make_sdk`'s own re-read — which the suite does continuously via
    `monkeypatch.delenv`. The probe then never releases the lock, and the hang
    cascades: `_probe_sdk` holds `_PROBE_SDK_LOCK` across its own `_make_sdk`,
    so `_probe_sdk_reset()` blocks forever and `_lifespan` never returns.

    MEASURED 2026-11-05, CI run 42025169439, required check `test (d)`: the leg
    stopped at `1253 passed` for 16 minutes and died at its 26m watchdog with
    "failure set unobservable" — pytest-timeout fired at 4m40s inside
    `tests/test_body_cap_sweep.py`'s `embedded_client` fixture, and the stack
    dump was exactly `_registry_anchor` -> `_registry_probe_sdk` -> `_make_sdk`
    blocked entering `_KEEPALIVE_LOCK`.

    The leg asks for the lock NON-BLOCKINGLY, so it reports the pre-fix
    deadlock condition as `False` instead of wedging the whole session.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/probe-lock")
    ha._reset_registry_probe_sdk()
    acquired: list[bool] = []

    class _Recording:
        def _get_proj(self):
            return object()

        def close(self):
            pass

    def _spy_make_sdk(*, namespace=None, graph_name=None):
        got = ha._KEEPALIVE_LOCK.acquire(blocking=False)
        acquired.append(got)
        if got:
            ha._KEEPALIVE_LOCK.release()
        return _Recording()

    monkeypatch.setattr(ha, "_make_sdk", _spy_make_sdk)
    try:
        ha._registry_probe_sdk()
    finally:
        ha._reset_registry_probe_sdk()

    assert acquired == [True], (
        "the registry probe built its handle while HOLDING `_KEEPALIVE_LOCK`; "
        "`_make_sdk`'s embedded branch takes that same non-reentrant lock as "
        "soon as TORTOISE_DB_URI vanishes between the two reads, so the probe "
        "self-deadlocks holding it and app startup hangs forever (#8867 f2)")


@pytest.mark.embedded_only  # #8867 embedded keepalive lock protocol (URI-less lane, D14)
def test_a_losing_builder_neither_installs_nor_LEAKS_its_handle(monkeypatch):
    """Concurrency: the pre-fix arm's stated guarantee ("two worker threads
    cannot both build one and leak the loser") must SURVIVE the lock being
    released for the construction — otherwise the fix trades a deadlock for a
    connection leak or for two live cached handles.

    Both builders are parked inside `_make_sdk` on a barrier, so both have a
    handle before either can install. The winner installs; the loser must
    return the WINNER's handle (one cached handle per identity) and close its
    own.
    """
    import threading

    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/probe-race")
    ha._reset_registry_probe_sdk()
    built: list = []
    barrier = threading.Barrier(2, timeout=30)

    class _Handle:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            return object()

        def close(self):
            self.closed += 1

    def _spy_make_sdk(*, namespace=None, graph_name=None):
        handle = _Handle()
        barrier.wait()  # both builders hold a handle before either installs
        return handle

    monkeypatch.setattr(ha, "_make_sdk", _spy_make_sdk)
    handed: dict[str, object] = {}

    def _run(tag):
        handed[tag] = ha._registry_probe_sdk()

    threads = [threading.Thread(target=_run, args=(tag,), daemon=True)
               for tag in ("a", "b")]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not any(thread.is_alive() for thread in threads), (
            "a concurrent registry probe deadlocked")
        assert handed["a"] is handed["b"], (
            "two handles were handed out for ONE cache identity — the losing "
            "builder installed its own instead of yielding to the winner")
        assert len(built) == 2, built
        losers = [handle for handle in built if handle is not handed["a"]]
        assert len(losers) == 1, (built, handed)
        assert losers[0].closed == 1, (
            "the losing builder's handle was closed neither by the install "
            "path nor by itself — an unreachable connection leak")
    finally:
        ha._reset_registry_probe_sdk()


@pytest.mark.embedded_only  # #8867 embedded keepalive lock protocol (URI-less lane, D14)
def test_a_URI_drift_DURING_the_build_is_REBUILT_not_cached_under_either_identity(
        monkeypatch):
    """A drift that lands between the identity read and the build costs one
    REBUILD, and no handle is ever cached against an identity it may not have
    been built for.

    `_make_sdk` re-reads `TORTOISE_DB_URI` immediately before it constructs, so
    a reconfiguration in that gap can bind the handle to a server this caller
    never named, while leaving it filed under the identity this caller read.
    The stability rule (pre-read == post-read) cannot tell such a handle from a
    correct one, so it REFUSES it: the first handle is closed un-installed and
    the second — built entirely under the drifted identity — is what gets
    cached. Pre-fix the first handle was cached under the POST-build identity,
    which is only right when the build itself did not drift.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/drift-old")
    ha._reset_registry_probe_sdk()
    built = []

    class _Recording:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            return object()

        def close(self):
            self.closed += 1

    def _drifting_make_sdk(*, namespace=None, graph_name=None):
        # The reconfiguration lands AFTER the caller read the identity and
        # BEFORE the handle exists — `_make_sdk` would build for the NEW URI.
        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/drift-new")
        return _Recording()

    monkeypatch.setattr(ha, "_make_sdk", _drifting_make_sdk)
    try:
        hand = ha._registry_probe_sdk()
        assert ha._REGISTRY_PROBE_URI.endswith("/drift-new"), (
            "the cached identity kept the pre-build URI, so the handle built "
            "against the NEW server is filed under the OLD one")
        assert len(built) == 2, (
            f"the ambiguous build was CACHED instead of rebuilt: {built}")
        assert hand is built[1], (
            "the handle built across the drift was installed; only the handle "
            "built entirely under the identity we cached may be")
        assert built[0].closed == 1, (
            "the discarded (ambiguous) handle was neither installed nor "
            "closed — a connection leak")
        assert ha._registry_probe_sdk() is hand, (
            "a repeat call at the identity we just recorded rebuilt the handle")
        assert len(built) == 2, built
    finally:
        ha._reset_registry_probe_sdk()


@pytest.mark.embedded_only  # #8867 embedded keepalive lock protocol (URI-less lane, D14)
def test_a_drift_during_the_BIND_never_files_the_old_graph_under_the_new_identity(
        monkeypatch):
    """REGRESSION PIN (measured, CI run 42069864951).

    The window a post-build identity read has to cover is not the microseconds
    between two reads — it is the WHOLE eager bind (`_get_proj()`: connect plus
    nine `CREATE INDEX`). A pin re-bound inside it produced a handle bound to
    the PREVIOUS test's path-derived graph and filed it under the NEW pin: the
    auth path trusts this cache, so it read a graph the test never seeded. That
    is the fail-open behind the two reds of that run —
    `tests/test_invites_http.py::TestInviteCreate::test_unknown_team_404`
    (`assert 403 == 404`, shard (g)) and the empty `GET /v1/organizations` in
    `tests/test_onboarding_endpoints.py::TestOnboardingTeam::\
    test_create_team_then_session_key_mint_registry` (shard (f)).

    The pre-fix code installed the pre-drift handle under the post-drift
    identity and left the ambiguity unclosed, so this leg reds on it: the
    pre-drift handle must be closed un-installed, and the handle handed out must
    be the one built entirely after the drift.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/bind-prev-test")
    ha._reset_registry_probe_sdk()
    built = []
    drifted: list[bool] = []

    class _Handle:
        def __init__(self, index):
            self.index = index
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            # The reconfiguration lands DURING the eager bind, i.e. AFTER
            # `_make_sdk`'s own env read — so THIS handle addresses the graph
            # that was configured when it was constructed (the previous test's),
            # never the one the new pin names.
            if not drifted:
                drifted.append(True)
                monkeypatch.setenv("TORTOISE_DB_URI",
                                   "docker://:pw@localhost:6379/bind-this-test")
            return object()

        def close(self):
            self.closed += 1

    def _make_sdk(*, namespace=None, graph_name=None):
        return _Handle(len(built))

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk)
    try:
        hand = ha._registry_probe_sdk()
        assert hand is built[-1] and hand.index == 1, (
            "the probe handed out (or cached) the handle built BEFORE the "
            "drift — it addresses the previous test's graph, and the auth path "
            "reads through this cache (#9334 :35278 class)")
        assert built[0].closed == 1, (
            "the ambiguous pre-drift handle was neither installed nor closed — "
            "the pre-fix code left it installed under the NEW identity")
        assert hand.closed == 0, "the installed handle was closed"
        assert ha._REGISTRY_PROBE_URI.endswith("/bind-this-test")
        assert ha._registry_probe_sdk() is hand, (
            "a repeat call at the recorded identity rebuilt a correctly-paired "
            "handle — the cache the probe exists for was defeated")
        assert len(built) == 2, built
    finally:
        ha._reset_registry_probe_sdk()


@pytest.mark.embedded_only  # #8867 embedded keepalive lock protocol (URI-less lane, D14)
def test_an_identity_that_never_settles_is_served_UNCACHED_never_installed(
        monkeypatch):
    """The bound on the rebuild: an identity that churns through every attempt
    must leave the cache EMPTY rather than install a pairing it cannot vouch
    for, and it must not leak the handles it refused.

    An un-cached handle can mislead only the call that built it; an installed
    one misleads every later caller on that identity, for the life of the
    process. So the retry is bounded (`_REGISTRY_PROBE_BUILD_ATTEMPTS`) and the
    last resort is "serve, do not cache" — plus a warning, because a process
    whose identity never settles is a configuration fault, not a routine miss.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/churn-0")
    ha._reset_registry_probe_sdk()
    built = []
    churn = {"n": 0}

    class _Handle:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            # EVERY build drifts, so no attempt can ever see a stable identity.
            churn["n"] += 1
            monkeypatch.setenv("TORTOISE_DB_URI",
                               f"docker://:pw@localhost:6379/churn-{churn['n']}")
            return object()

        def close(self):
            self.closed += 1

    monkeypatch.setattr(ha, "_make_sdk",
                        lambda *, namespace=None, graph_name=None: _Handle())
    try:
        hand = ha._registry_probe_sdk()
        assert hand is built[-1], "the probe did not hand back the last build"
        assert ha._REGISTRY_PROBE_SDK is None and ha._REGISTRY_PROBE_URI is None, (
            "an unvouchable pairing was INSTALLED — every later caller on that "
            "identity now reads the graph of a handle nobody could identify")
        assert len(built) == ha._REGISTRY_PROBE_BUILD_ATTEMPTS + 1, (
            f"the retry was not bounded at {ha._REGISTRY_PROBE_BUILD_ATTEMPTS} "
            f"attempts plus the un-cached fallback: {len(built)} builds")
        assert ha._REGISTRY_PROBE_SDK is None and ha._REGISTRY_PROBE_URI is None, (
            "an unvouchable pairing was INSTALLED — every later caller on that "
            "identity now reads the graph of a handle nobody could identify")
        assert [handle.closed for handle in built[:-1]] == [1] * len(built[:-1]), (
            "a discarded handle was not closed — a connection leak per churn")
        assert hand.closed == 0, "the served handle was closed before use"
    finally:
        ha._reset_registry_probe_sdk()


def test_a_TORN_cache_publication_cannot_pair_a_new_handle_with_the_OUTGOING_identity(
        monkeypatch):
    """The cache must switch identity ATOMICALLY, or the auth path gets a
    wrong-graph handle (#11001 review, P2).

    The install path used to store the handle and its identity as SEPARATE
    globals (`_REGISTRY_PROBE_SDK = sdk`, then the `(_URI, _PATH)` pair), and
    the fast path read them with no lock held. A reader landing between the two
    stores read its own identity (still the outgoing one), then the freshly
    installed handle, then the not-yet-updated identity — all three agreed, and
    it was handed a handle built for a DIFFERENT graph. This reproduces exactly
    that interleaving by seeding the state a mid-install reader would observe:
    the OLD identity on the scalars, the NEW handle already published, and the
    atomic tuple naming the pairing that handle was really built for.

    The pre-fix arm returns the poisoned handle (RED); the fix reads ONE global
    and therefore misses, builds, and serves a handle for the identity the
    process actually resolves to.
    """
    import tortoise.hosted_api as ha

    uri_a = "docker://:pw@localhost:6379/torn-a"
    uri_b = "docker://:pw@localhost:6379/torn-b"
    monkeypatch.setenv("TORTOISE_DB_URI", uri_a)
    monkeypatch.setenv("TORTOISE_DB_PATH", "")
    ha._reset_registry_probe_sdk()
    built = []

    class _Handle:
        def __init__(self, tag):
            self.tag = tag
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            return object()

        def close(self):
            self.closed += 1

    poisoned = _Handle("built-for-B")
    monkeypatch.setattr(ha, "_make_sdk",
                        lambda *, namespace=None, graph_name=None: _Handle("built-for-A"))
    try:
        # The torn state, exactly as the two-store window left it: NEW handle
        # already visible, identity scalars still naming the OUTGOING pin.
        ha._REGISTRY_PROBE_SDK = poisoned
        ha._REGISTRY_PROBE_URI = uri_a
        ha._REGISTRY_PROBE_PATH = ""
        ha._REGISTRY_PROBE_CACHE = ((uri_b, ""), poisoned)

        hand = ha._registry_probe_sdk()
        assert hand is not poisoned, (
            "the probe served a handle built for the OTHER identity — the "
            "#9334 wrong-graph class on the auth path, from a torn "
            "handle/identity publication")
        assert hand.tag == "built-for-A", hand.tag
        assert poisoned.closed == 1, (
            "the superseded handle was neither replaced-and-closed nor "
            "retired — it was simply left in the mirror")
        # After the call the cache names the identity the process resolves to.
        assert ha._REGISTRY_PROBE_CACHE is not None
        assert ha._REGISTRY_PROBE_CACHE[0] == ha._registry_probe_identity()
        assert ha._REGISTRY_PROBE_CACHE[1] is hand
        assert ha._registry_probe_sdk() is hand, (
            "a repeat call at the recorded identity rebuilt a correctly-paired "
            "handle — the cache the probe exists for was defeated")
    finally:
        ha._reset_registry_probe_sdk()


def test_the_un_cached_fallback_INSTALLS_nothing_and_LEAVES_a_pre_existing_entry_alone(
        monkeypatch):
    """The last resort declines to INSTALL — it does not empty the cache
    (#10962 round-6 obs 2).

    The two are different behaviours, and the churn leg cannot tell them apart:
    it calls `_reset_registry_probe_sdk()` first, so the cache is already `None`
    before the call, and "installed nothing" is indistinguishable from "cleared
    it". Here an entry is CACHED FIRST, at a stable identity, and only then does
    the identity churn through every attempt.

    The correct outcome is that the earlier entry SURVIVES untouched. A churning
    identity can never equal the identity that entry is filed under, so it can
    never be matched to it; evicting it would only close a handle a concurrent
    caller may still be using (#8867 finding 1's close-under-use hazard), and
    would defeat the cache for the stable identity a later request arrives on.
    The comment claimed "Cache NOTHING", which reads as an eviction; it now says
    what the code does.

    Discrimination: this reds on the plausible "fix" — clearing
    `_REGISTRY_PROBE_CACHE` in the fallthrough — measured, not assumed.
    """
    import tortoise.hosted_api as ha

    stable = "docker://:pw@localhost:6379/stable-a"
    monkeypatch.setenv("TORTOISE_DB_URI", stable)
    monkeypatch.setenv("TORTOISE_DB_PATH", "")
    ha._reset_registry_probe_sdk()
    built = []
    churn = {"on": False, "n": 0}

    class _Handle:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            if churn["on"]:
                churn["n"] += 1
                monkeypatch.setenv(
                    "TORTOISE_DB_URI",
                    f"docker://:pw@localhost:6379/churn-{churn['n']}")
            return object()

        def close(self):
            self.closed += 1

    monkeypatch.setattr(ha, "_make_sdk",
                        lambda *, namespace=None, graph_name=None: _Handle())
    try:
        first = ha._registry_probe_sdk()  # cached, at the STABLE identity
        assert ((stable, ""), first) == ha._REGISTRY_PROBE_CACHE

        # Identity churns under EVERY build, starting from an identity that
        # differs from the cached one so the fast path misses.
        churn["on"] = True
        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/stable-b")
        served = ha._registry_probe_sdk()

        assert served is built[-1], "the fallback did not serve its last build"
        assert ((stable, ""), first) == ha._REGISTRY_PROBE_CACHE, (
            "the un-cached fallback TOUCHED the cache — it must install nothing "
            "and evict nothing. The pre-existing entry's identity cannot match "
            "a churning one, so destroying it only removes a handle a "
            f"concurrent caller may be using. cache={ha._REGISTRY_PROBE_CACHE}")
        assert first.closed == 0, (
            "the pre-existing cached handle was CLOSED by a churn on a "
            "DIFFERENT identity — close-under-use (#8867 finding 1)")
        assert [h.closed for h in built[1:-1]] == [1] * len(built[1:-1]), (
            "a discarded (never-installed) handle was not closed")
        assert served.closed == 0, "the served handle was closed before use"

        # The surviving entry is still SERVED at its own identity, so the churn
        # did not cost the stable caller its handle.
        monkeypatch.setenv("TORTOISE_DB_URI", stable)
        assert ha._registry_probe_sdk() is first, (
            "the stable identity's cached handle was lost to a churn on another "
            "identity — the cache the probe exists for was defeated")
    finally:
        ha._reset_registry_probe_sdk()


@pytest.mark.embedded_only  # #2172 embedded keepalive anchor race (URI-less lane, D14)
def test_a_reset_DURING_the_build_is_not_undone_by_the_builder(monkeypatch):
    """#10962 review finding 1 — the reset is an INVALIDATION BARRIER for a build
    already in flight, not only a clear of what is cached.

    Construction runs OUTSIDE `_KEEPALIVE_LOCK` (#8867 finding 2) and lasts the
    whole `_get_proj()` (a connect plus nine `CREATE INDEX` statements), so a
    reset can COMPLETE while a builder is inside `_make_sdk`. The identity then
    still holds still (nothing rebound the env), so the stability rule passes and
    the builder's only remaining question was "does an entry match my identity?"
    — never "was the cache invalidated since I started?". On the pre-fix arm it
    therefore INSTALLS the handle it began before the reset and the cache is
    repopulated behind a teardown hook that already returned: the #5049 rule-4
    order-dependence the reset exists to prevent, on the BUILDER side.

    The reset here finds an EMPTY cache on purpose — that is the shape the old
    lock-free "nothing to close" fast path returned from, and it is exactly the
    case where a builder has installed nothing yet, so a reset that skipped the
    invalidation would leave the contract open. Discrimination: this reds on
    pre-fix `hosted_api.py` at BOTH the rebuild count and the close count.
    """
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI",
                       "docker://:pw@localhost:6379/reset-mid-build")
    monkeypatch.setenv("TORTOISE_DB_PATH", "")
    ha._reset_registry_probe_sdk()  # empty cache: nothing for the reset to clear
    built = []
    armed = {"on": True}

    class _Handle:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            return object()

        def close(self):
            self.closed += 1

    def _make_sdk(*, namespace=None, graph_name=None):
        handle = _Handle()
        if armed["on"]:
            armed["on"] = False
            # The autouse per-test teardown (`tests/conftest.py`
            # `_process_global_isolation` -> `_reset_registry_probe_sdk`) lands
            # while we are INSIDE the build. It does not wait for us: the build
            # holds no lock, which is the whole reason the in-lock mutual
            # exclusion that used to guarantee #5049 rule 4 is gone.
            ha._reset_registry_probe_sdk()
        return handle

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk)
    try:
        hand = ha._registry_probe_sdk()
        assert len(built) == 2, (
            "the builder INSTALLED the handle it began before the reset instead "
            f"of discarding it and rebuilding: built={built}, "
            f"cache={ha._REGISTRY_PROBE_CACHE}")
        assert built[0].closed == 1, (
            "the pre-reset handle was not closed un-installed — the reset "
            "returned and its effect was undone behind it (#5049 rule 4)")
        assert hand is built[1], (
            "the caller was handed a handle built BEFORE the reset returned")
        assert hand.closed == 0, "the served handle was closed before use"
        assert (
            ha._registry_probe_identity(),
            built[1],
        ) == ha._REGISTRY_PROBE_CACHE, (
            "the cache holds a handle built before the reset returned: "
            f"cache={ha._REGISTRY_PROBE_CACHE}, built={built}")
    finally:
        ha._reset_registry_probe_sdk()


def test_the_reset_clears_the_atomic_tuple_BEFORE_the_scalars():
    """The ORDER of the reset's stores is the fix, and it is not observable at
    close time — every ordering clears before `sdk.close()` — so a post-
    condition assertion cannot discriminate it (round 8, P3: the earlier one was
    green against the buggy ordering).

    Pin it where it lives. Clearing the tuple LAST (round 7's defect) leaves a
    lock-free reader being served the handle the reset is about to close: the
    fast path reads only the tuple, so the tuple's store must come FIRST.
    """
    import dis

    import tortoise.hosted_api as ha_mod

    def first_store(name):
        for ins in dis.get_instructions(ha_mod._reset_registry_probe_sdk):
            if ins.opname == "STORE_GLOBAL" and ins.argval == name:
                return ins.offset
        raise AssertionError(
            f"_reset_registry_probe_sdk never stores {name} — the teardown no "
            "longer clears it")

    tuple_at = first_store("_REGISTRY_PROBE_CACHE")
    sdk_at = first_store("_REGISTRY_PROBE_SDK")
    assert tuple_at < sdk_at, (
        "the reset stores the sdk mirror BEFORE clearing the atomic tuple "
        f"(tuple@{tuple_at} must precede sdk@{sdk_at}) — a lock-free reader "
        "keeps being served the handle this call is about to CLOSE")


def test_the_registry_probe_retry_is_BOUNDED_and_it_is_not_a_spin(
        monkeypatch):
    """A never-settling identity must make the call RETURN, not spin.

    ⛔ THIS PINS THE OUTCOME, NOT THE CONSTANT (#10962 round-6 obs 3). Its
    previous body was a single `assert 2 <= _REGISTRY_PROBE_BUILD_ATTEMPTS <= 5`
    — a restatement of a production constant, which cannot fail for any change
    to the loop and only reds on an edit to a number (a design pin, not a test).
    The property a request path actually needs is that the loop ENDS with a
    handful of builds whatever the budget happens to be; the churn leg already
    pins the exact `attempts + 1` count against the constant, which is what
    frees the constant to move here.

    `_SPIN_CEILING` is chosen independently of the constant on purpose: it is
    the behavioural ceiling this test will accept, so raising the budget by a
    little stays green while turning the retry into a spin goes red. A spin
    FAILS FAST instead of hanging — the build past the ceiling raises.
    """
    import tortoise.hosted_api as ha

    _SPIN_CEILING = 8  # deliberately NOT `_REGISTRY_PROBE_BUILD_ATTEMPTS`

    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/spin-0")
    ha._reset_registry_probe_sdk()
    built = []
    churn = {"n": 0}

    class _Handle:
        def __init__(self):
            self.closed = 0
            built.append(self)

        def _get_proj(self):
            churn["n"] += 1
            monkeypatch.setenv(
                "TORTOISE_DB_URI",
                f"docker://:pw@localhost:6379/spin-{churn['n']}")
            return object()

        def close(self):
            self.closed += 1

    def _make_sdk(*, namespace=None, graph_name=None):
        if len(built) >= _SPIN_CEILING:
            raise AssertionError(
                f"the probe is building handle #{len(built) + 1} for a "
                f"never-settling identity — the retry SPINS on the request "
                f"path instead of reaching the un-cached fallback")
        return _Handle()

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk)
    try:
        hand = ha._registry_probe_sdk()  # must RETURN, not spin and not raise
        assert hand is built[-1], "the probe did not hand back its last build"
        assert len(built) <= _SPIN_CEILING, (
            f"the retry built {len(built)} handles for a never-settling "
            f"identity — that is a spin, not a bound")
    finally:
        ha._reset_registry_probe_sdk()




@pytest.mark.embedded_only  # #2172 embedded keepalive anchor race (URI-less lane, D14)
def test_registry_anchor_concurrent_first_calls_single_anchor(monkeypatch):
    """#2172: _registry_anchor() and _make_sdk(namespace="registry") share
    the "registry" keepalive key through TWO separate check-then-set code
    paths — the lock must serialize BOTH so a concurrent cold start yields
    one anchored server. Mode 1 (registry ×2): concurrent _registry_anchor()
    calls must return the SAME object — identity is the direct check, since
    _registry_anchor returns the stored anchor itself; pre-fix the
    direct-assignment loser leaked its own unclosed anchor and each thread
    returned a different one. Mode 2 (make_sdk-vs-registry): the mixed
    cold-start race (hosted_api.py:991 pattern) must produce exactly one
    anchor plus one fresh SDK, distinct and attached to the same server.
    Mode 3 (registry-stale-race): seeds a path-drifted "registry" anchor so
    the concurrent stale-evict branch is exercised for this path too. The
    same ~300ms construction park makes the pre-fix race ~deterministic."""
    import threading
    import time

    import tortoise.hosted_api as ha

    _orig_init = TortoiseSDK.__init__

    def _make_counter(target_db: str):
        made: list = []

        def _counting_init(self, db_path=None, *, namespace=None, **kwargs):
            if db_path == target_db:
                made.append(self)
                time.sleep(0.3)  # widen the pre-fix race window (docstring)
            _orig_init(self, db_path, namespace=namespace, **kwargs)

        return made, _counting_init

    modes = (
        ("registry-x2",
         (ha._registry_anchor, ha._registry_anchor),
         True, False),
        ("make-sdk-vs-registry",
         (lambda: ha._make_sdk(namespace="registry"), ha._registry_anchor),
         False, False),
        ("registry-stale-race",
         (ha._registry_anchor, ha._registry_anchor),
         True, True),
    )
    with tempfile.TemporaryDirectory() as td:
        try:
            for label, callers, expect_identity, seed_stale in modes:
                if seed_stale:
                    # Seed an anchor on a drifted path (see test 1 round 3).
                    seed_db = os.path.join(td, f"{label}-seed.db")
                    monkeypatch.setenv("TORTOISE_DB_PATH", seed_db)
                    seeded_fresh = ha._make_sdk(namespace="registry")
                    seeded_fresh.close()
                    stale = ha._FALLBACK_KEEPALIVE.pop("registry", None)
                    assert stale is not None, "seed anchor not stored"
                    ha._FALLBACK_KEEPALIVE["registry"] = stale
                db = os.path.join(td, f"{label}.db")
                monkeypatch.setenv("TORTOISE_DB_PATH", db)
                constructed, counting_init = _make_counter(db)
                monkeypatch.setattr(TortoiseSDK, "__init__", counting_init)
                results: list = []
                errors: list = []
                barrier = threading.Barrier(2)

                def _go(fn, _barrier=barrier, _results=results,
                        _errors=errors):
                    try:
                        _barrier.wait(timeout=10)
                        _results.append(fn())
                    except Exception as e:
                        _errors.append(e)

                threads = [threading.Thread(target=_go, args=(fn,), daemon=True)
                           for fn in callers]
                for t in threads:
                    t.start()
                try:
                    for t in threads:
                        t.join(timeout=30)
                        assert not t.is_alive(), (
                            f"{label}: cold-start call hung — a lock "
                            f"regression would deadlock here")
                    assert not errors, f"{label}: thread raised: {errors!r}"
                    anchor = ha._FALLBACK_KEEPALIVE.get("registry")
                    assert anchor is not None, f"{label}: anchor not stored"
                    assert anchor._proj is not None, f"{label}: not connected"
                    assert ha._anchor_usable(anchor, db) is True
                    fresh_count = sum(1 for s in results if s is not anchor)
                    # Lower bound, not equality — a legit env-fault recovery
                    # (winner's eager connect fails; loser's in-lock re-check
                    # evicts + recreates) adds a second, CLOSED anchor
                    # construction on correct code. The discriminator is the
                    # closed-aware orphan assert below.
                    assert len(constructed) >= 1 + fresh_count, (
                        f"{label}: expected >= 1 anchor + 1 per returned "
                        f"fresh SDK = {1 + fresh_count} constructions, got "
                        f"{len(constructed)} — an anchor was never built")
                    if expect_identity:
                        if results[0] is results[1]:
                            assert results[0] is anchor, f"{label}: wrong object"
                        else:
                            # Distinct results carry two signatures.
                            # Regression: the pre-fix direct-assignment loser
                            # was dropped OPEN — two open distinct anchors.
                            # Env-fault recovery (CORRECT code): the winner's
                            # eager connect failed and the loser's in-lock
                            # re-check evicted + CLOSED it, then created the
                            # stored anchor. _t_closed disambiguates, so the
                            # test stays red on the bug and green on the
                            # fault, with a self-diagnosing message.
                            assert (
                                getattr(results[0], "_t_closed", False)
                                or getattr(results[1], "_t_closed", False)
                            ), (
                                f"{label}: two OPEN distinct anchors — the "
                                f"#2172 double-create (the env-fault recovery "
                                f"closes the evicted anchor; an open dropped "
                                f"anchor is the regression signature)")
                            assert anchor in results, (
                                f"{label}: evicted anchor not replaced")
                    else:
                        if sum(1 for s in results if s is anchor) == 1:
                            # Healthy shape: the _registry_anchor caller
                            # returned the stored anchor; the _make_sdk
                            # caller returned a distinct fresh SDK attached
                            # to the same server (sentinel proves it).
                            assert len({id(s) for s in results}) == 2, (
                                f"{label}: results not distinct")
                            fresh = next(s for s in results
                                         if s is not anchor)
                            sentinel = f"race-registry-{label}"
                            anchor._get_proj().g.query(
                                "CREATE (n:RaceSentinel {rk: $rk})",
                                {"rk": sentinel})
                            seen = fresh._get_proj().g.query(
                                "MATCH (n:RaceSentinel {rk: $rk}) "
                                "RETURN count(n)",
                                {"rk": sentinel}).result_set[0][0]
                            assert seen == 1, (
                                f"{label}: fresh SDK missed the anchor's "
                                f"write — decoupled server")
                        else:
                            # Env-fault recovery shape (mirror of the
                            # identity branch): the lock winner's eager
                            # connect failed, the loser's in-lock re-check
                            # evicted + CLOSED the winner's anchor and built
                            # the stored one — which NO caller returns
                            # (_make_sdk never returns the anchor). Results
                            # are exactly [closed evicted anchor, live fresh
                            # SDK]; the data-plane check proves the live SDK
                            # attaches to the STORED anchor's daemon.
                            evicted = [s for s in results
                                       if getattr(s, "_t_closed", False)]
                            assert len(evicted) == 1, (
                                f"{label}: stored anchor missing from "
                                f"results with {len(evicted)} closed "
                                f"result(s) — expected exactly the one "
                                f"evicted anchor (two OPEN distinct results "
                                f"would be the #2172 double-create)")
                            live = next(s for s in results
                                        if not getattr(s, "_t_closed", False))
                            assert live is not anchor, (
                                f"{label}: live result IS the stored anchor")
                            assert anchor._proj is not None
                            sentinel = f"race-registry-{label}-fault"
                            anchor._get_proj().g.query(
                                "CREATE (n:RaceSentinel {rk: $rk})",
                                {"rk": sentinel})
                            seen = live._get_proj().g.query(
                                "MATCH (n:RaceSentinel {rk: $rk}) "
                                "RETURN count(n)",
                                {"rk": sentinel}).result_set[0][0]
                            assert seen == 1, (
                                f"{label}: surviving SDK missed the stored "
                                f"anchor's write — decoupled server")
                    returned = {id(s) for s in results}
                    unclosed_orphans = [
                        inst for inst in constructed
                        if not getattr(inst, "_t_closed", False)
                        and inst is not anchor
                        and id(inst) not in returned]
                    assert not unclosed_orphans, (
                        f"{label}: {len(unclosed_orphans)} UNCLOSED "
                        f"construction(s) neither stored nor returned — a "
                        f"dropped-unclosed SDK (the #2172 race) leaks here")
                    if seed_stale:
                        assert anchor is not stale, "stale anchor re-served"
                        assert stale._t_closed is True, (
                            "stale anchor evicted but never closed — the "
                            "dropped-unclosed daemon leak #2172 prevents")
                        assert stale._proj is None
                finally:
                    for sdk in results:
                        try:  # noqa: SIM105
                            sdk.close()
                        except Exception:
                            pass
                    leftover = ha._FALLBACK_KEEPALIVE.pop("registry", None)
                    if leftover is not None:
                        try:  # noqa: SIM105
                            leftover.close()
                        except Exception:
                            pass
        finally:
            # Leave no anchored "registry" server bound to our tempdir for
            # whichever test runs next (it cold-starts its own).
            leftover = ha._FALLBACK_KEEPALIVE.pop("registry", None)
            if leftover is not None:
                try:  # noqa: SIM105
                    leftover.close()
                except Exception:
                    pass


class TestRateLimitRealClientIP:
    """#1559: the per-IP rate-limit fallback must key on the REAL client IP
    (request.state.client_ip — the Fly-Client-IP when
    TORTOISE_TRUST_FLY_CLIENT_IP=1), never request.client.host (behind Fly
    that is the proxy IP — a GLOBAL bucket shared by every session-JWT and
    unauthenticated request, which 429'd every new user's bootstrap
    session-key mint at busy moments)."""

    def _run(self, monkeypatch, scope, set_state):
        import tortoise.hosted_api as ha
        captured = {}

        async def _noop(scope, receive, send):
            pass

        mw = ha.RateLimitMiddleware(_noop, max_per_minute=100)
        mw._disabled = False  # the test env sets RATE_LIMIT_DISABLED=1

        def _capture(path, auth, client_host):
            captured["client_host"] = client_host
            return None

        monkeypatch.setattr(mw, "_bucket_key", _capture)

        async def _next(req):
            return None

        async def _call():
            await mw.dispatch(_FakeRequest(scope, set_state=set_state), _next)

        import asyncio
        asyncio.run(_call())
        return captured

    def test_dispatch_keys_on_state_client_ip_not_client_host(self, monkeypatch):
        """The primary branch: ClientIPMiddleware set state.client_ip from
        Fly-Client-IP — the bucket key uses THAT (the real user), not the
        proxy peer."""
        scope = {
            "type": "http", "method": "POST", "path": "/v1/session/key",
            "headers": [(b"authorization", b"Bearer eyJ.sess"),
                        (b"fly-client-ip", b"203.0.113.42")],
            "client": ("fly-proxy-ip", 443), "query_string": b"",
            "server": ("api.premiselabs.co", 443), "scheme": "https",
            "http_version": "1.1", "asgi": {"version": "3.0"},
        }
        captured = self._run(monkeypatch, scope, set_state=True)
        assert captured["client_host"] == "203.0.113.42", \
            "bucket key must use the REAL client IP (state.client_ip), not " \
            f"the proxy peer — got {captured['client_host']!r}"

    def test_dispatch_falls_back_to_client_host_when_state_unset(self, monkeypatch):
        """Defensive fallback: when ClientIPMiddleware did not run (state
        unset / standalone), the old client.host key is preserved — a future
        simplification must not silently drop per-IP limiting."""
        scope = {
            "type": "http", "method": "POST", "path": "/v1/session/key",
            "headers": [(b"authorization", b"Bearer eyJ.sess")],
            "client": ("10.0.0.9", 443), "query_string": b"",
            "server": ("api.premiselabs.co", 443), "scheme": "https",
            "http_version": "1.1", "asgi": {"version": "3.0"},
        }
        captured = self._run(monkeypatch, scope, set_state=False)
        assert captured["client_host"] == "10.0.0.9"


class _FakeRequest:
    """Minimal starlette-like request with a state bag (the middleware only
    touches request.state / request.url.path / request.headers)."""

    def __init__(self, scope: dict, set_state: bool = True):
        self.scope = scope
        self.state = _State()
        if set_state:
            self.state.client_ip = "203.0.113.42"  # what ClientIPMiddleware sets
        self.client = type("C", (), {"host": scope["client"][0]})()

        class _Headers(dict):
            def get(self, key, default=None):
                for k, v in self.items():
                    if k.lower() == key.lower():
                        return v
                return default

        self.headers = _Headers({
            k.decode(): v.decode() for k, v in scope["headers"]
        })

    @property
    def url(self):
        return type("U", (), {"path": self.scope["path"]})()


class _State:
    pass


# ── #1532 P4: capture-path parity (speaker / truncation / quota) ──────────

def _stored_turns(sdk):
    """[(content, speaker)] ordered by turn id — the SDK/hosted stored-turn
    byte-identity assertion (#1532 D1/D2)."""
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (t:Point {pointKind:'event'}) "
        "RETURN t.content, t.speaker ORDER BY t.id").result_set
    return [(r[0], r[1]) for r in rows]


class TestCaptureSpeakerParity:
    def test_hosted_turns_write_speaker(self, client):
        """#1532 D2: hosted turn Points carry the `speaker` property (delta 5
        parity) — previously hosted wrote no speaker tag."""
        r = client.post("/v1/sessions", json={
            "session_id": "sp-session",
            "conversation": [{"role": "user", "content": "I think auth is the top issue."}],
        })
        assert r.status_code == 200, r.text[:200]
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.speaker"
        ).result_set
        assert rows and rows[0][0] == "user", rows

    def test_hosted_role_none_normalized(self, client):
        """#1532 D2: role None stores 'unknown' (SDK normalization) — never
        None as-is (the old hosted drift)."""
        r = client.post("/v1/sessions", json={
            "session_id": "sp-none", "conversation": [{"role": None, "content": "short sentence here."}]})
        assert r.status_code == 200, r.text[:200]
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.speaker"
        ).result_set
        assert rows and rows[0][0] == "unknown", rows

    def test_hosted_non_string_role_coerced(self, client):
        """#1532 D2 (#721 class): a truthy non-string role is coerced via
        str() — never stored raw as a non-string speaker."""
        r = client.post("/v1/sessions", json={
            "session_id": "sp-123", "conversation": [{"role": 123, "content": "short sentence here."}]})
        assert r.status_code == 200, r.text[:200]
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.speaker"
        ).result_set
        assert rows and rows[0][0] == "123", rows

    def test_hosted_over_5000_truncates(self, client):
        """#1532 D1 (contract change, flagged): hosted accepts >5000-char
        turns and truncates to the stored window — the old 422 is removed
        (SDK truncation parity)."""
        content = "plain filler text. " * 300   # > 5000
        assert len(content) > 5000
        r = client.post("/v1/sessions", json={
            "session_id": "trunc-session",
            "conversation": [{"role": "user", "content": content}]})
        assert r.status_code == 200, r.text[:300]
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, _clip_capture_turn_content
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (t:Point {pointKind:'event'}) RETURN t.content"
        ).result_set
        assert rows and rows[0][0] == "[user] " + _clip_capture_turn_content(content), rows
        assert _CAPTURE_TRUNCATION_SENTINEL in rows[0][0], (
            "the hosted path must mark the cut too (#4897)")


class TestCaptureStoredTurnParity:
    def test_sdk_and_hosted_store_identical_turns(self, client, tmp_path):
        """#1532 D1/D2: identical input -> identical stored turns (content +
        speaker) on the SDK path and the hosted path — the shared window +
        role helpers keep the two loops byte-identical."""
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        from tortoise.sdk import TortoiseSDK
        conv = [{"role": "user", "content": "prefix sentence. " + "x" * 6000},
                {"role": None, "content": "short sentence here."},
                {"role": 123, "content": "y"}]
        # hosted capture
        r = client.post("/v1/sessions", json={
            "session_id": "byte-same", "conversation": conv})
        assert r.status_code == 200, r.text[:200]
        hosted_turns = _stored_turns(_HASDK(namespace=TEST_ORG_ID))
        # sdk capture of the same conversation + session_id
        sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
        sdk._capture_session(conv, session_id="byte-same")
        sdk_turns = _stored_turns(sdk)
        assert sdk_turns == hosted_turns, (
            f"SDK {sdk_turns!r} != hosted {hosted_turns!r}")


class TestV2SessionFloodGate:
    def test_v2_estimate_trips_402_where_m2_would_pass(self, client):
        """#1532 D4: the v2-shaped gate (x3 — points + operators + entities/
        events) trips 402 at a density the M2 shape (x2) would admit — the
        gate must not under-count v2 production. The estimate default IS the
        v2 shape (capture routes v2 post-P1); 50 turns x 70 sentences = 3500
        capped sentences: m2=7000 < 10000 (Free max_points) but v2=10500 >
        10000 -> only the v2 shape trips 402."""
        dense = ("we should go. " * 70)
        conversation = [{"role": "user", "content": dense}] * 50
        r = client.post("/v1/sessions", json={
            "session_id": "dense-v2-session", "conversation": conversation})
        assert r.status_code == 402, r.text[:300]
        # Zero growth: no Session node created (pre-write gate).
        from tortoise.hosted_api import TortoiseSDK as _HASDK
        rows = _HASDK(namespace=TEST_ORG_ID)._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN count(s)",
            params={"sid": "dense-v2-session"}).result_set
        assert rows[0][0] == 0


# ═══════════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 2) — Session.actor_user_id stamp via the REAL registry
# auth face. POST /v1/sessions is key-only (get_current_org_gated) — on the
# docker lane (registry CP) the two "members" are registry-seeded keys with
# distinct UUID creators (sdk._apikey_create(created_by=<uuid>)), authenticated
# with the real tt_ keys (NO DI override — an override dict bypasses the
# registry branch's created_by → actor_user_id alias + _data_sdk ContextVar
# set, so a DI-seam capture would be actor-less for the wrong reason).

_2600_UUID_A = "11111111-1111-4111-8111-111111111111"
_2600_UUID_B = "22222222-2222-4222-8222-222222222222"


# ── #3246: a TRANSIENT transport refusal is a retriable capture outcome ──────
# The measured cause of this class's flake, and of the wider full-file
# nondeterminism recorded on #8122. Under a large combined selection the
# capture in `POST /v1/sessions` exceeds the OWNER-PINNED 10 s transport wait
# bound (`mcp_auth._TRANSPORT_WAIT_BOUND_S`, mcp_auth.py:179 — a module constant
# deliberately NOT an env knob) and the route answers a 504 whose body says the
# work may still complete. Measured in a full-file run
# (`pytest tests/test_hosted_api.py`, 2026-10-13): 4 failed / 428 passed, and ALL
# FOUR failures are this one signature — `assert 504 == 200` on
# `POST /v1/sessions` — in TestDreamEndpoint, TestSessionCaptureWriteVerb,
# TestSessionDetail and TestSessionFloodGate:
#
#   WARNING tortoise.hosted_api: transport wait bound (10s) exceeded:
#                                POST /v1/sessions — refusing legibly
#   assert 504 == 200
#
# It is a TRANSPORT outcome, not an actor-stamp defect: the Session MERGE
# (`sdk._write_session_and_turns`, awaited at hosted_api.py:13109) commits the
# actor clause — first-writer-wins by `coalesce` (sdk.py:2364) — BEFORE
# extraction runs, so a refusal during extraction leaves the contract under test
# untouched.
#
# The retry below is the repo's OWN client contract for that refusal, not a
# flake mask: the refusal body instructs the caller to wait for the advertised
# delay and re-issue, and `tortoise/capture_spool.py::classify_failure`
# (capture_spool.py:304-313) calls a capture TRANSIENT because it is an
# idempotent upsert on `session_id`. Of the statuses that classifier marks
# TRANSIENT, the three refusals THIS route emits on the capture admission path
# are re-issued:
#   504  transport wait-bound breach      (Retry-After 10, mcp_auth.py:204)
#   429  capture capacity saturated       (Retry-After 30, hosted_api.py:664)
#   409  same-session-in-flight           (Retry-After 30, hosted_api.py:670;
#        the gate-2 recording-off 409 is a different refusal, not on this path)
# The 429 shares that admission path with the 409 — both are raised by
# `_reserve_capture_slot`, called from THIS route at hosted_api.py:12439 — and
# the condition that drives it is the one documented above: a 504'd sibling
# still completing server-side holds `_CAPTURE_IN_FLIGHT`, a process global the
# suite's per-test reset does not cover (tests/_verdict.py PROCESS_GLOBALS), so
# once abandoned siblings reach the cap the next capture answers 429.
#
# Deliberately NOT re-issued: every OTHER 5xx (a genuine handler error must
# still fail on the first call), and the route's 402 quota refusal (gate 5,
# hosted_api.py:12630) — TRANSIENT to the durable spool for a different purpose
# (#4714), but an org-level condition a bounded in-test re-issue cannot clear.
#
# Applied per call-site (not to the shared client fixture): a test pinning a
# FIRST-CALL refusal, or one meant to fail, must not be handed re-issues first.
# The two failing-extractor tests in TestSessionActorStamp2600 keep a bare
# `tc.post` for the same reason — they assert extractor call counts a re-issue
# would consume. Bounded, and never a pass: the LAST response is returned, so an
# exhausted retry still fails the caller's own status assertion loudly. Pinned
# by `TestCaptureTransportRetry3246`.
_CAPTURE_TRANSIENT_TRANSPORT = frozenset({504, 429, 409})

#: Cap on the `Retry-After` the helper will honour. The advertised delay is the
#: server's instruction (10 s on the wait-bound breach, 30 s on the in-flight
#: 409 and on the capacity 429); capping keeps a pathological run from parking
#: the suite, and a re-issue that is too early merely earns another transient
#: refusal.
_CAPTURE_RETRY_AFTER_CAP_S = 15.0


def _post_capture_allowing_transport_retry(tc, *, headers, payload,
                                           attempts: int = 4,
                                           sleep=time.sleep):
    """POST /v1/sessions, re-issuing the request on a TRANSIENT transport
    refusal (504 wait-bound breach / 429 capture capacity saturated / 409
    same-session-in-flight — the last two are the direct consequence of a
    504'd sibling still completing server-side and holding the admission slot).

    Returns the LAST response; a non-transient status (including the extractor
    failure shapes the other tests pin) is returned on the first call.
    """
    response = None
    budget = max(1, attempts)
    for attempt in range(budget):
        response = tc.post("/v1/sessions", headers=headers, json=payload)
        if response.status_code not in _CAPTURE_TRANSIENT_TRANSPORT:
            return response
        if attempt + 1 == budget:
            break  # exhausted: never sleep after the final attempt
        try:
            delay = float(response.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            delay = 2.0
        sleep(min(max(delay, 0.0), _CAPTURE_RETRY_AFTER_CAP_S))
    return response


class TestCaptureTransportRetry3246:
    """Falsifiable guard for ``_post_capture_allowing_transport_retry``.

    No DB and no server: the helper's contract is a transport one, so a canned
    response sequence is the whole fixture. Each case fails if the helper's
    behaviour is changed to the opposite (no retry / blanket retry / silent
    pass on exhaustion).
    """

    class _Response:
        def __init__(self, status_code, retry_after=None):
            self.status_code = status_code
            self.headers = ({} if retry_after is None
                            else {"Retry-After": str(retry_after)})
            self.text = f"status {status_code}"

    class _Client:
        def __init__(self, *responses):
            self._responses = list(responses)
            self.calls = 0

        def post(self, *_args, **_kwargs):
            self.calls += 1
            return self._responses.pop(0)

    def test_transient_refusals_are_reissued_and_the_success_returned(self):
        client = self._Client(self._Response(504, retry_after=10),
                              self._Response(409, retry_after=1),
                              self._Response(200))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 200
        assert client.calls == 3, "each transient refusal must be re-issued"
        # The ADVERTISED delay is honoured, and capped (10 is under the cap).
        assert slept == [10.0, 1.0], slept

    def test_a_capacity_429_is_reissued_like_the_other_refusals(self):
        # 429 is the third refusal this route emits on the capture admission
        # path (`_reserve_capture_slot`, hosted_api.py:664) and is TRANSIENT in
        # the cited contract. On the pre-fix set ({504, 409}) this returned the
        # 429 on the first call (calls == 1) — the `assert 429 == 200` shape
        # this helper exists to remove.
        client = self._Client(self._Response(429, retry_after=30),
                              self._Response(200))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 200
        assert client.calls == 2, "the capacity 429 must be re-issued"
        # The advertised 30 s is honoured up to the cap, not for its full span.
        assert slept == [_CAPTURE_RETRY_AFTER_CAP_S], slept

    def test_a_quota_402_is_deliberately_not_reissued(self):
        # 402 is TRANSIENT to the durable spool (#4714) but deliberately out of
        # THIS bounded in-test retry: a quota refusal is an org-level condition
        # a 15 s re-issue cannot clear, so a test pinning it must see it on the
        # first call. Pins the exclusion so adding it is a visible choice.
        client = self._Client(self._Response(402, retry_after=30))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 402
        assert client.calls == 1, "the quota 402 must not be retried"
        assert slept == [], slept

    def test_another_5xx_is_deliberately_not_reissued(self):
        # The cited contract marks EVERY 5xx TRANSIENT, and this helper does
        # not — the natural next editor, holding that classifier, would widen
        # the set to `status >= 500`. Pins the other half of the exclusion the
        # 402 case pins: a genuine handler 5xx must fail on the first call.
        client = self._Client(self._Response(503))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 503
        assert client.calls == 1, "a non-504 5xx must not be retried"
        assert slept == [], slept

    def test_a_nontransient_refusal_is_returned_without_retry(self):
        client = self._Client(self._Response(400))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 400
        assert client.calls == 1, "a genuine refusal must not be retried"
        assert slept == [], slept

    def test_an_exhausted_retry_surfaces_the_refusal_never_a_pass(self):
        client = self._Client(*(self._Response(504, retry_after=999)
                                for _ in range(4)))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, sleep=slept.append)
        assert r.status_code == 504, "exhaustion must not become a pass"
        assert client.calls == 4
        # The advertised 999 s is capped — a pathological run cannot park the
        # suite on the server's own back-off instruction.
        assert slept == [_CAPTURE_RETRY_AFTER_CAP_S] * 3, slept

    def test_the_last_refusal_is_the_one_returned_on_exhaustion(self):
        # Distinct transient statuses so a "return the FIRST response" mutant
        # cannot pass: the caller must see the LAST refusal, never an earlier
        # one (which would let an exhausted retry read as a different outcome).
        client = self._Client(self._Response(504, retry_after=0),
                              self._Response(429, retry_after=0))
        slept: list[float] = []
        r = _post_capture_allowing_transport_retry(
            client, headers={}, payload={}, attempts=2, sleep=slept.append)
        assert r.status_code == 429, "the LAST refusal must be the one returned"
        assert client.calls == 2
        assert slept == [0.0], slept


class TestSessionActorStamp2600:
    """Session MERGE actor clause — first-writer-wins coalesce + legacy
    backfill, asserted via DIRECT graph read (list_sessions does not expose
    actor_user_id until Task 5)."""

    def _data_sdk(self, org_id: str):

        """Open the TEAM data graph directly (Session nodes live in the
        namespace org_{tid} — NOT the registry projection the mint SDK
        returns)."""
        import tortoise.hosted_api as ha_mod
        return ha_mod._make_sdk(namespace=org_id)

    def _session_actor(self, org_id: str, session_id: str):
        rows = self._data_sdk(org_id)._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
            params={"sid": session_id}).result_set
        return rows[0][0] if rows else None

    def _setup(self, tmp_path):
        """Temp registry + seeded pro team + real-auth TestClient (no DI
        override). Returns (sdk, org_id, client)."""
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, "stamp.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = "team-2600-stamp"
        _seed_team_graphs(sdk, tid, "pro", None)
        try:
            with TestClient(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                yield sdk, tid, tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)

    def test_registry_member_capture_stamps_actor(self, tmp_path):
        """key minted with created_by=<uuidA> → capture (fresh session_id)
        → Session.actor_user_id == uuidA (direct graph read) + harness
        present + Session count 1."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            r = _post_capture_allowing_transport_retry(tc, headers=hA, payload={
                "conversation": [{"role": "user", "content": "we should ship actor attribution first."},
                                  {"role": "assistant", "content": "agree — stamp it at capture."}],
                "session_id": "s-stamp-2600-a", "harness": "claude"})
            assert r.status_code == 200, r.text[:300]
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id, s.harness",
                params={"sid": "s-stamp-2600-a"}).result_set
            assert rows and rows[0][0] == _2600_UUID_A, rows
            assert rows[0][1] == "claude", rows
        finally:
            gen.close()

    def test_two_members_stamp_their_own_sessions(self, tmp_path):
        """uuidA and uuidB each capture their OWN session → each Session
        carries its actor; never cross-contaminated (deterministic,
        unconditional per-session actor)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            for h, sid, _expect in ((hA, "s-stamp-2600-ba", _2600_UUID_A),
                                   (hB, "s-stamp-2600-bb", _2600_UUID_B)):
                r = _post_capture_allowing_transport_retry(tc, headers=h, payload={
                    "conversation": [{"role": "user", "content": "member capture."},
                                      {"role": "assistant", "content": "stamped."}],
                    "session_id": sid})
                assert r.status_code == 200, r.text[:300]
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session) WHERE s.id IN $sids RETURN s.id, s.actor_user_id "
                "ORDER BY s.id",
                params={"sids": ["s-stamp-2600-ba", "s-stamp-2600-bb"]}).result_set
            by_sid = {row[0]: row[1] for row in rows}
            assert by_sid == {"s-stamp-2600-ba": _2600_UUID_A,
                              "s-stamp-2600-bb": _2600_UUID_B}, by_sid
        finally:
            gen.close()

    def test_cross_actor_repost_keeps_first_writer(self, tmp_path):
        """P1-1 coalesce discriminator: A captures S; B re-POSTs the SAME
        session_id → Session.actor_user_id stays A (first-writer-wins — a
        plain SET would show B). Node count unchanged (#1727)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            conv = [{"role": "user", "content": "we should open the beta."},
                    {"role": "assistant", "content": "agreed."}]
            r1 = _post_capture_allowing_transport_retry(tc, headers=hA, payload={
                "conversation": conv, "session_id": "s-stamp-2600-fww"})
            assert r1.status_code == 200, r1.text[:300]
            r2 = _post_capture_allowing_transport_retry(tc, headers=hB, payload={
                "conversation": conv, "session_id": "s-stamp-2600-fww"})
            assert r2.status_code == 200, r2.text[:300]
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
                params={"sid": "s-stamp-2600-fww"}).result_set
            assert rows[0][0] == _2600_UUID_A, \
                f"cross-actor re-POST overwrote the first writer: {rows}"
        finally:
            gen.close()

    def test_legacy_null_actor_session_backfilled_on_repost(self, tmp_path):
        """Legacy backfill pin: seed a Session node WITHOUT actor_user_id
        (pre-#2600 shape) → member B re-POSTs it → coalesce backfills B onto
        the Session (true-retry merge); the session's legacy turn Points
        carry no actor at the EVENT level (they were written pre-stamp)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            # seed the legacy Session + its turn Point (the pre-#2600 shape:
            # no actor_user_id anywhere) in the TEAM data graph
            proj = self._data_sdk(tid)._get_proj()
            proj.g.query(
                "CREATE (s:Session {id:$sid, created_at:$now, turn_count:1, "
                "is_episodic:true})-[:CONTAINS]->"
                "(t:Point {id:$tid, content:'[user] legacy', pointKind:'event', "
                "is_operator:false, is_episodic:true})",
                params={"sid": "s-stamp-2600-legacy",
                        "now": datetime.now(UTC).isoformat(),
                        "tid": "s-stamp-2600-legacy_t0"})
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            r = _post_capture_allowing_transport_retry(tc, headers=hB, payload={
                "conversation": [{"role": "user", "content": "true-retry legacy backfill."},
                                  {"role": "assistant", "content": "ok."}],
                "session_id": "s-stamp-2600-legacy"})
            assert r.status_code == 200, r.text[:300]
            rows = proj.g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
                params={"sid": "s-stamp-2600-legacy"}).result_set
            assert rows[0][0] == _2600_UUID_B, \
                f"legacy null-actor session not backfilled on re-POST: {rows}"
        finally:
            gen.close()

    def test_actorless_key_repost_keeps_first_writer(self, tmp_path):
        """P1-1 variant: the pre-#2600 'api' class (non-UUID created_by) is
        NOT an actor — its re-POST must not erase A's stamp (missing clause
        ≠ wipe).

        The two captures ride `_post_capture_allowing_transport_retry`: this is
        the test #3246 reported as flaky under large combined selections, and
        the measured cause is the transport wait-bound 504 (not this path) — see
        that helper's comment."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            legacy = sdk._apikey_create(tid, "api")
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hL = {"Authorization": f"Bearer {legacy['api_key']}"}
            conv = [{"role": "user", "content": "attribution contract."},
                    {"role": "assistant", "content": "locked."}]
            r1 = _post_capture_allowing_transport_retry(tc, headers=hA, payload={
                "conversation": conv, "session_id": "s-stamp-2600-api"})
            assert r1.status_code == 200, r1.text[:300]
            r2 = _post_capture_allowing_transport_retry(tc, headers=hL, payload={
                "conversation": conv, "session_id": "s-stamp-2600-api"})
            assert r2.status_code == 200, r2.text[:300]
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
                params={"sid": "s-stamp-2600-api"}).result_set
            assert rows[0][0] == _2600_UUID_A, rows
        finally:
            gen.close()

    def _v2_fail_once_extractor(self, calls, *, fail_count=1):
        """A v2 extractor stub that returns errors for the first N calls
        (capture_ok=False shape) then succeeds (mirrors the #2335 hosted
        twin's _v2_fail_then_succeed)."""
        def _fake(*a, **kw):
            calls["n"] += 1
            if calls["n"] <= fail_count:
                return {
                    "session_id": kw.get("session_id", "s"),
                    "story_arc": "", "embed_list": {},
                    "search": {"mode": "embedded", "degraded": True},
                    "payload": None,
                    "chain_notes": [], "link_before_create": [],
                    "supersessions": [], "warnings": [], "minted_kinds": [],
                    "errors": ["RuntimeError: provider returned 500"],
                    "stats": {"llm": {"calls": 1}, "recovery": {}},
                    "error_census": {},
                }
            return {
                "session_id": kw.get("session_id", "s"),
                "story_arc": "story", "embed_list": {},
                "search": {"mode": "embedded", "degraded": True},
                "payload": {"entities": [], "events": [], "points": [
                    {"content": "the retry worked", "pointKind": "statement",
                     "about_entities": []}], "operators": []},
                "chain_notes": [], "link_before_create": [],
                "supersessions": [], "warnings": [], "minted_kinds": [],
                "stats": {"llm": {"calls": 1}, "recovery": {}},
                "error_census": {},
            }
        return _fake

    def test_failed_prior_true_retry_keeps_first_writer_actor(self,
                                                              tmp_path,
                                                              monkeypatch):
        """P2 shape (i): A's capture FAILS (extractor returns errors →
        capture_ok=False); B true-retries the same session → the retry
        re-runs extraction (mode != replayed) AND Session.actor_user_id
        STILL == A (coalesce first-writer — the failed attempt's stamp is
        A's, never overwritten by the successful retry)."""
        import tortoise.extractor_v2 as ev2
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            calls = {"n": 0}
            monkeypatch.setattr(ev2, "extract_session_v2",
                                self._v2_fail_once_extractor(calls))
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            conv = [{"role": "user", "content": "we decided to ship the retry contract."}]
            r1 = tc.post("/v1/sessions", headers=hA, json={
                "conversation": conv, "session_id": "s-stamp-2600-retry"})
            assert r1.status_code == 200, r1.text[:300]
            assert r1.json()["errors"], "first attempt must fail"
            # A's failed attempt DID stamp the Session (the MERGE runs
            # before extraction; capture_ok=False is recorded after).
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id, s.capture_ok",
                params={"sid": "s-stamp-2600-retry"}).result_set
            assert rows and rows[0][0] == _2600_UUID_A, rows
            assert rows[0][1] is False, rows
            # B true-retries → extraction re-runs (mode != replayed) and
            # the Session actor STAYS A.
            r2 = tc.post("/v1/sessions", headers=hB, json={
                "conversation": conv, "session_id": "s-stamp-2600-retry"})
            assert r2.status_code == 200, r2.text[:300]
            assert r2.json()["extraction_mode"] != "replayed", r2.json()
            assert calls["n"] == 2, "the true retry must re-run extraction"
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id, s.capture_ok",
                params={"sid": "s-stamp-2600-retry"}).result_set
            assert rows[0][0] == _2600_UUID_A, \
                f"true retry must keep A as first writer: {rows}"
            assert rows[0][1] is True, rows
        finally:
            gen.close()

    def test_raise_shape_repost_replays_keeps_actor(self, tmp_path,
                                                     monkeypatch):
        """P2 shape (ii): the extractor RAISES on A's capture (pre-MERGE or
        mid-run → 503 path, capture_ok=None → legacy replay) → B's re-POST
        REPLAYS (extraction skipped) and the Session keeps A (if stamped)
        or stays null-actor — never B (zero B events)."""
        import tortoise.extractor_v2 as ev2
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            calls = {"n": 0}

            def _raising(*a, **kw):
                calls["n"] += 1
                raise RuntimeError("provider exploded mid-run")

            monkeypatch.setattr(ev2, "extract_session_v2", _raising)
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            conv = [{"role": "user", "content": "raise shape capture."}]
            r1 = tc.post("/v1/sessions", headers=hA, json={
                "conversation": conv, "session_id": "s-stamp-2600-raise"})
            # A 503 OR a 500 — both leave capture_ok=None (the capture_ok
            # SET never runs on a raised extraction); accept either and
            # assert the no-re-extract + first-writer contract below.
            assert r1.status_code in (500, 503), r1.text[:300]
            # A's Session IS stamped before the extractor raise (the Session
            # MERGE runs before extraction); capture_ok stays None (legacy
            # replay shape).
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id, s.capture_ok",
                params={"sid": "s-stamp-2600-raise"}).result_set
            assert rows and rows[0][0] == _2600_UUID_A, rows
            assert rows[0][1] is None, rows
            r2 = tc.post("/v1/sessions", headers=hB, json={
                "conversation": conv, "session_id": "s-stamp-2600-raise"})
            # capture_ok=None → legacy REPLAY (extraction skipped): 200
            # replayed, the Session keeps A, extractor never re-runs.
            assert r2.status_code == 200, r2.text[:300]
            assert r2.json()["extraction_mode"] == "replayed", r2.json()
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
                params={"sid": "s-stamp-2600-raise"}).result_set
            assert rows[0][0] == _2600_UUID_A, rows
            assert calls["n"] == 1, \
                "a raise-shaped failed capture must NOT re-extract on re-POST"
        finally:
            gen.close()

    def test_actorless_legacy_key_capture_is_unattributed(self, tmp_path):
        """A key whose created_by is NOT a UUID (legacy 'api' class) is
        unattributed — its capture writes a Session with NO actor_user_id
        (strip-and-ignore documented residual: never a fabricated actor)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            legacy = sdk._apikey_create(tid, "api")
            hL = {"Authorization": f"Bearer {legacy['api_key']}"}
            r = _post_capture_allowing_transport_retry(tc, headers=hL, payload={
                "conversation": [{"role": "user", "content": "legacy key capture."},
                                  {"role": "assistant", "content": "ok."}],
                "session_id": "s-stamp-2600-legacy-key"})
            assert r.status_code == 200, r.text[:300]
            rows = self._data_sdk(tid)._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
                params={"sid": "s-stamp-2600-legacy-key"}).result_set
            assert rows and rows[0][0] is None, rows
        finally:
            gen.close()


# ═══════════════════════════════════════════════════════════════════════════════
# ── #1676: search/topic_summary offload — event-loop concurrency + thread safety

class TestSearchOffloadConcurrency:
    """The search + topic_summary SDK calls are offloaded via asyncio.to_thread
    so the event loop stays free (launch capacity, #1676). These tests prove
    the offload at the HANDLER level — TestClient serializes, so an HTTP-level
    test cannot demonstrate overlap."""

    def test_concurrent_searches_keep_the_event_loop_free(self, monkeypatch):
        """#1676: ``search`` offloads its encode, so the event loop keeps turning.

        ⛔ THE DISCRIMINATOR IS NO LONGER "two encodes overlap" (#14186). The
        seam puts every query encode behind ONE collector thread — deliberately,
        and stated in ``embed_seam``'s DEFAULT POSTURE: the encoder is pinned to
        one intra-op thread (#10296), so N concurrent encodes buy N× contention,
        not N× throughput. Two concurrent searches therefore SERIALISE their
        encodes while their WAITS still happen off the loop, so the old "~1x
        encode time" bound reddens a correct process. Measured at
        ``195139c2c3da``: 4.51 s against the 1.5 s cap — two solo encodes behind
        a barrier that was waiting for two parties, the first paying its 3 s
        timeout. (It passes on ``origin/main`` because there the two encodes run
        concurrently.)

        What #1676 actually requires, and what this row pins, is that the encode
        never runs ON the event loop: a ticker coroutine must keep getting turns
        while the encodes are in flight. Remove the offload (call the SDK inline
        instead of awaiting ``_read_offload``) and ``encode`` blocks the loop for
        its whole 0.5 s, twice, so the ticker's turns COLLAPSE — measured 6-10 of
        the 20 required, never 0, because the loop still turns between the two
        blocking reads — and this row reddens. That is the pre-fix failure the row
        exists for, and unlike the wall-time bound it does not depend on how many
        encodes run at once.

        The stub is deliberately NOT a barrier any more: a cross-encode
        rendezvous now DEADLOCKS the design it is supposed to test rather than
        detecting a missing offload.
        """
        import asyncio
        import contextlib
        import time

        import numpy as np

        import tortoise.hosted_api as ha_mod
        from tortoise.embeddings import EmbeddingModel

        encode_calls: list[int] = []

        class _SlowEmbedder:
            """Stub whose encode BLOCKS for 0.5 s, then returns one row per text.

            ⛔ ``len(texts)`` rows, not 1: the seam may hand several texts to a
            single call, and ``InProcessBacking.encode`` refuses a short answer
            loudly ("returned 1 row(s) for 2 text(s)").
            """
            def encode(self, texts, **kwargs):
                encode_calls.append(len(texts))
                time.sleep(0.5)
                return np.zeros((len(texts), 384), dtype=np.float32)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                # Sequential pre-warm (concurrency_harness split-brain rule):
                # the first _make_sdk seeds the redislite keepalive anchor and
                # EAGERLY connects (_get_proj) so the daemon socket exists
                # before the gather's worker threads construct their SDKs — a
                # raced constructor would spawn a second daemon (split-brain)
                # or hit the socket before it appears.
                pre = ha_mod._make_sdk(namespace=TEST_ORG_ID)
                pre._get_proj()  # eager: ensure the daemon socket is up
                # Install the stub AFTER the pre-warm: the pre-warm loads the
                # real model and would otherwise be answered by the 0.5 s stub
                # (slow, and one encode call that belongs to no search).
                monkeypatch.setattr(EmbeddingModel, "get",
                                    lambda: _SlowEmbedder())

                async def _run() -> list[float]:
                    ticks: list[float] = []

                    async def _ticker() -> None:
                        while True:
                            ticks.append(time.monotonic())
                            await asyncio.sleep(0.01)

                    ticker = asyncio.create_task(_ticker())
                    try:
                        from tortoise.hosted_api import search
                        await asyncio.wait_for(asyncio.gather(
                            search("falkordb traversal", limit=10, org=TEST_TEAM),
                            search("graph performance", limit=10, org=_SECOND_TEAM),
                        ), timeout=30)
                    finally:
                        ticker.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await ticker
                    return ticks

                ticks = asyncio.run(_run())
            finally:
                _restore_tortoise_sdk_init(_orig_init)

        # Anti-vacuity FIRST: both searches must actually have reached the
        # encoder. A read that degraded to keyword-only never encodes, and would
        # then satisfy the ticker assertion while proving nothing about the
        # offload. Counted in TEXTS, not calls: with a 0 ms window the collector
        # may legitimately collapse both into one batch.
        assert sum(encode_calls) >= 2, (
            f"only {sum(encode_calls)} text(s) reached the encoder "
            f"({encode_calls}) — a keyword-only degrade would pass the ticker "
            "assertion vacuously")
        # 0.5 s of blocking encode is ~50 ticks at 10 ms. 20 leaves 4x headroom
        # for a loaded runner, while a BLOCKED loop yields ~0.
        assert len(ticks) >= 20, (
            "the event loop stopped turning while search encoded "
            f"({len(ticks)} tick(s) for {encode_calls} encode call(s)) — the "
            "encode is running ON the loop, not on a ``read`` pool thread")

    def test_search_degrades_to_fts_when_embedder_unavailable(self, monkeypatch):
        """#1676: with the embedder absent (get -> None), search must return
        200 (degrade to FTS), never 500 — the _vec_reason='no_embedder' path
        (sdk.py) is preserved by the offload."""
        import asyncio

        import tortoise.hosted_api as ha_mod
        from tortoise.embeddings import EmbeddingModel

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                ha_mod._make_sdk(namespace=TEST_ORG_ID)
                monkeypatch.setattr(EmbeddingModel, "get", lambda: None)

                from tortoise.hosted_api import search
                result = asyncio.run(search("anything", limit=10,
                                            org=TEST_TEAM))
                # Empty temp DB -> FTS finds nothing; the meaningful assert is
                # 200-shaped (no HTTPException) + count == 0.
                # #8447: `truncated` is always on the body — an empty read of a
                # reachable store is COMPLETE, so it says so.
                assert result == {"results": [], "count": 0,
                                  "truncated": False}
            finally:
                _restore_tortoise_sdk_init(_orig_init)

    def test_topic_summary_offload_returns_shape(self):
        """#1676: topic_summary runs off the loop and returns the full
        materialized dict (200-shaped) with the SDK closed afterwards."""
        import asyncio

        import tortoise.hosted_api as ha_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            _orig_init = _patch_tortoise_sdk_init(db_path)
            try:
                ha_mod._make_sdk(namespace=TEST_ORG_ID)

                from tortoise.hosted_api import topic_summary
                result = asyncio.run(topic_summary(
                    "some topic", max_seeds=50, max_hops=1,
                    include_relationships=True, org=TEST_TEAM))
                # Empty DB -> empty-but-shaped summary (no 500).
                assert isinstance(result, dict)
                assert result.get("topic") == "some topic"
                assert "total_points" in result
            finally:
                _restore_tortoise_sdk_init(_orig_init)


class TestEmbedderThreadSafety:
    """#1676: concurrent encode() calls on the shared EmbeddingModel singleton
    must be correct (same input -> cosine ≈ 1), not just exception-free. Gated
    on real-model availability so embedder-less CI skips fast (no false pass)."""

    @staticmethod
    def _require_model():
        import os as _os

        from tortoise.embeddings import EmbeddingModel
        _cache = _os.path.expanduser(
            "~/.cache/huggingface/hub/models--BAAI--bge-small-en-v1.5")
        if not _os.path.isdir(_cache):
            pytest.skip("bge-small-en-v1.5 not cached — skipping thread-safety test")
        if EmbeddingModel.get() is None:
            pytest.skip("bge-small-en-v1.5 unavailable — model load timed out")

    def test_concurrent_encode_is_correct(self):
        """2+ threads encode the same input concurrently; all results must be
        cosine ≈ 1 (deterministic inference, thread-safe read-only weights)."""
        pytest.importorskip("sentence_transformers")
        self._require_model()

        import threading

        from tortoise.embeddings import EmbeddingModel

        model = EmbeddingModel.get()
        assert model is not None
        query = ("How does falkordb handle graph traversal performance "
                 "for complex queries?")
        barrier = threading.Barrier(3)
        results: list = []
        errors: list = []

        def _worker():
            try:
                barrier.wait(timeout=10)
                results.append(model.encode([query]))
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"concurrent encode raised: {errors}"
        assert len(results) == 3
        import numpy as np
        v0 = np.asarray(results[0])[0]
        for v in results[1:]:
            vi = np.asarray(v)[0]
            denom = (np.linalg.norm(v0) * np.linalg.norm(vi))
            cos = float(np.dot(v0, vi) / denom) if denom else 0.0
            assert cos > 0.999, f"concurrent encodes diverged: cos={cos}"


# ── #2032 body-sweep caps (internal + auth-gated surfaces) ─────────────────


def _oversized_chunked(n_chunks: int = 8, step: int = 8192):
    """Chunked generator, NO content-length — forces the streaming-cap path."""
    for _ in range(n_chunks):
        yield b"x" * step


class TestBodySweepCaps:
    def test_provision_tenant_oversized_413(self, internal_client, monkeypatch):
        """/internal/provision — oversized chunked body → 413 (registry lane;
        in Supabase mode the 503 gate precedes the read, so the cap is
        unreachable there by design)."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_BODY_MAX_BYTES", 256)
        r = internal_client.post(
            "/internal/provision", content=_oversized_chunked(),
            headers={"Authorization": f"Bearer {_INTERNAL_KEY}"})
        assert r.status_code == 413
        assert r.json()["detail"] == ha_mod._BODY_413_DETAIL

    def test_create_demo_graph_oversized_413(self, internal_client, monkeypatch):
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_BODY_MAX_BYTES", 256)
        r = internal_client.post(
            "/internal/demo", content=_oversized_chunked(),
            headers={"Authorization": f"Bearer {_INTERNAL_KEY}"})
        assert r.status_code == 413

    def test_create_api_key_oversized_413(self, internal_client, monkeypatch):
        """create_api_key — auth runs before the cap (401 first); the 413
        must NOT be swallowed into the name=None catch-all."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setattr(ha_mod, "_BODY_MAX_BYTES", 256)
        r = internal_client.post(
            "/v1/team/keys", content=_oversized_chunked(),
            headers={"content-type": "application/json"})
        assert r.status_code == 413
        assert r.json()["detail"] == ha_mod._BODY_413_DETAIL

    def test_create_api_key_valid_body_still_mints(self, internal_client):
        """An under-cap body still mints a key (the capped read is
        byte-transparent)."""
        r = internal_client.post(
            "/v1/team/keys", json={"name": "sweep-label"})
        assert r.status_code == 200, r.text
        assert r.json()["key"].startswith("tt_")


# ═══════════════════════════════════════════════════════════════════════════════
# C2 (#2111): provisioning service + graph lifecycle
# ═══════════════════════════════════════════════════════════════════════════════

def _seed_capture_team_node(ha_mod, org_id: str = TEST_ORG_ID) -> None:
    """Provision the Team node the session-capture consent seed writes onto."""
    ha_mod._make_sdk(namespace="registry")._get_registry().query(
        "CREATE (t:Team {id:$id, onboarding_state:$st})",
        params={"id": org_id, "st": "{}"},
    )


def _seed_team_graphs(sdk, org_id: str, tier: str, max_graphs,
                      max_api_keys: int = 20) -> None:
    """Seed a Team node with the C1/C2 quota columns (registry mode) PLUS
    the kind='default' Graph node (team_create creates it in production —
    registry graph_count starts at 1 (the default slot), mirroring the
    Supabase seam's 1 + count(custom active))."""
    sdk._get_registry().query(
        "CREATE (t:Team {id:$id, tier:$tier, max_graphs:$mg, "
        "max_api_keys:$mak, graph_name: $gn})",
        params={"id": org_id, "tier": tier, "mg": max_graphs,
                "mak": max_api_keys, "gn": f"org_{org_id}"},
    )
    sdk._graph_create(org_id, "default", kind="default")


def _mint_caller_key(sdk, org_id: str, *, scopes: list | None,
                     deleg: int | None = None) -> dict:
    """Mint an OWNER-level caller key (deleg NULL) with the given scopes —
    the provisioning endpoint's caller credential."""
    return sdk._apikey_create(org_id, "owner-test", scopes=scopes,
                             delegation_depth=deleg)


class TestProvisioningService:
    """The ONE provisioning service (E2E-1/3/7) — key-driven + session alias."""

    def _setup(self, tmp_path, tier, max_graphs, max_api_keys=20):
        """Temp registry + seeded team. Returns (sdk, org_id, client)."""
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, "test.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = f"team-{tier}-{abs(hash(tier)) % 100000}"
        _seed_team_graphs(sdk, tid, tier, max_graphs, max_api_keys)
        try:
            with _verdict_client(ha_mod.app, raise_server_exceptions=False) as tc:
                yield sdk, tid, tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)

    def test_key_driven_mint_201_envelope(self, tmp_path):
        """E2E-1: a graphs:create-scoped owner key mints a graph + per-graph
        key with the 201 envelope; plaintext revealed once; key is tk_."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = tc.post(f"/v1/organizations/{tid}/graphs",
                        json={"name": "acme-prod",
                              "scopes": ["graphs:read", "graphs:write"]},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["revealed_once"] is True
            assert body["key_plaintext"].startswith("tk_")
            assert body["graph"]["name"] == "acme-prod"
            assert body["graph"]["kind"] == "custom"
            assert body["key"]["scopes"] == ["graphs:read", "graphs:write"]
            assert body["key"]["graph_id"] == body["graph"]["id"]
            # Reveal-once: the registry NODES never carry plaintext. Read the
            # nodes, not a projection — #4282 deleted `apikey_list`, and this
            # assertion is about what the store holds, so a whole-node read is
            # strictly stronger than the old 10-column projection was.
            nodes = sdk._get_registry().query(
                "MATCH (k:APIKey {org_id:$tid}) RETURN properties(k)",
                params={"tid": tid}).result_set
            assert nodes, "the reveal-once assertion had no rows to read"
            for (props,) in nodes:
                assert "key_plaintext" not in props
            # minted key has deleg=0 (one-level-deep by construction)
            gid = body["graph"]["id"]
            node = sdk._get_registry().query(
                "MATCH (k:APIKey {graph_id:$gid}) RETURN k.delegation_depth, "
                "k.scopes, k.graph_id, k.id",
                params={"gid": gid}).result_set[0]
            assert node[0] == 0
            assert node[1] == ["graphs:read", "graphs:write"]
            assert node[2] == gid
            # Envelope key.id matches the ACTUAL registry node id (C3
            # revoke/shrink-by-id must hit the real node).
            assert body["key"]["id"] == node[3]
            # Envelope plaintext VERIFIES against the stored hash (a
            # revealed key must actually work — registry apikey_create
            # generates its own plaintext).
            from tortoise.auth import verify_api_key
            node_row = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$kid}) RETURN k.key_hash",
                params={"kid": node[3]}).result_set
            assert verify_api_key(body["key_plaintext"], node_row[0][0]) is True
            assert node[2] == gid
        finally:
            gen.close()

    def test_mint_succeeds_when_the_acl_layer_is_declared_off(self, tmp_path,
                                                              monkeypatch):
        """#8617 rulings 1/3: on a lane that DECLARES the per-graph ACL layer
        unavailable (`TORTOISE_ACL_LAYER=off`, which `fly.toml` sets for the
        hosted app), a graph mint is NOT rolled back for the credential we are
        not allowed to use.

        The refusal is simulated, not discovered: on FalkorDB Cloud every mint
        reaches a credential that lacks `+ACL` (measured on production,
        e1e3e80 — see #8617), and this test must not depend on a live Cloud
        call. The SAME refusal is then replayed with the layer left at its
        default `strict`, which is the self-hosted posture: there the mint still
        rolls back and 503s (no graph without its ACL user), so this test also
        pins that the change did not disarm the self-hosted lane.

        Mutation behind this test: drop `_acl_layer_declared_strict()` from the
        hook's strict arm — the declared-off create below 503s with the graph
        rolled back, i.e. the exact production defect this issue is.
        """
        import tortoise.hosted_api as ha_mod
        from tortoise.acl_graph_users import AclLayerError

        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            contacted: list[str] = []

            def _cloud_refusal(graph_id, org_id, **kw):
                # `**kw` because #15138 added the DECLARED `namespace=` the hook now passes:
                # the ACL must govern the graph the WRITER opens (`graphs.namespace`),
                # not a re-derivation from the ids. Without it this fake raised
                # `TypeError`, the hook's fail-soft `except Exception` swallowed it, and
                # the seam never ran — the very "wrong reason" the assertion below
                # names. `test_dr_endpoints.py`'s sibling fake was updated and this one
                # was missed.
                contacted.append(graph_id)
                raise AclLayerError(
                    "ACL SETUSER refused for graph org_x (user=tenant_x): "
                    "NOPERM this user has no permissions to run the "
                    "'acl|setuser' command")

            monkeypatch.setattr("tortoise.acl_graph_users.create_acl_user",
                                _cloud_refusal)
            monkeypatch.setattr(ha_mod, "_ACL_ABSENCE_ANNOUNCED", set())
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            headers = {"Authorization": f"Bearer {key['api_key']}"}

            # (a) DECLARED OFF — the refusal is recorded and the mint proceeds.
            monkeypatch.setenv("TORTOISE_ACL_LAYER", "off")
            r = tc.post(f"/v1/organizations/{tid}/graphs",
                        json={"name": "acl-off"}, headers=headers)
            assert r.status_code == 201, r.text
            gid = r.json()["graph"]["id"]
            assert gid in contacted, (
                "the ACL create seam never ran — this would pass for the "
                "wrong reason (a dormant hook, not a declared-off layer)")
            # The graph is NOT rolled back (ruling 3) and its key is usable.
            rows = sdk._get_registry().query(
                "MATCH (g:Graph {id:$gid, org_id:$tid}) RETURN g.status",
                params={"gid": gid, "tid": tid}).result_set
            assert rows and rows[0][0] != "deleted", rows
            assert r.json()["key_plaintext"].startswith("tk_")

            # (b) The same refusal with the default (strict) posture is still a
            # rollback: self-hosted behaviour is unchanged (ruling 2).
            monkeypatch.delenv("TORTOISE_ACL_LAYER", raising=False)
            r = tc.post(f"/v1/organizations/{tid}/graphs",
                        json={"name": "acl-strict"}, headers=headers)
            assert r.status_code == 503, r.text
            assert "TORTOISE_ACL_LAYER=off" in r.json()["detail"], r.json()
            rolled = sdk._get_registry().query(
                "MATCH (g:Graph {org_id:$tid}) RETURN g.name",
                params={"tid": tid}).result_set
            assert "acl-strict" not in {row[0] for row in rolled}, \
                "the strict lane must still roll back — no graph without its " \
                "ACL user (self-hosted behaviour is unchanged)"
        finally:
            gen.close()

    def test_child_policy_strips_escalation_scopes(self, tmp_path):
        """W1: graphs:create requested on the MINTED key is stripped (child
        policy) — the minted key can never escalate."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = tc.post(f"/v1/organizations/{tid}/graphs",
                        json={"name": "g1",
                              "scopes": ["graphs:read", "graphs:create",
                                         "keys:manage"]},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 201, r.text
            gid = r.json()["graph"]["id"]
            node = sdk._get_registry().query(
                "MATCH (k:APIKey {graph_id:$gid}) RETURN k.scopes",
                params={"gid": gid}).result_set[0][0]
            assert node == ["graphs:read"]  # escalation stripped
        finally:
            gen.close()

    def test_duplicate_name_409(self, tmp_path):
        """E2E-1: 409 on a duplicate active name."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            hdr = {"Authorization": f"Bearer {key['api_key']}"}
            assert tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "dup"},
                           headers=hdr).status_code == 201
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "dup"},
                        headers=hdr)
            assert r.status_code == 409, r.text
            assert "already exists" in r.json()["detail"]
        finally:
            gen.close()

    def test_graph_display_names_free_text_and_control_hygiene(self, tmp_path, monkeypatch):
        """#16812: graph display names accept apostrophes/punctuation/Unicode,
        reject control characters, and cap at 200 code points."""
        monkeypatch.setenv("TORTOISE_ACL_LAYER", "off")
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            hdr = {"Authorization": f"Bearer {key['api_key']}"}
            r = tc.post(f"/v1/organizations/{tid}/graphs",
                        json={"name": "Ben O'Hara — Q4 (Europe)"}, headers=hdr)
            assert r.status_code == 201, r.text
            assert r.json()["graph"]["name"] == "Ben O'Hara — Q4 (Europe)"
            for bad in ("bad\x00name", "bad\nname", "bad\u202ename", "g" * 201):
                r = tc.post(f"/v1/organizations/{tid}/graphs",
                            json={"name": bad}, headers=hdr)
                assert r.status_code == 422, (bad, r.text)
        finally:
            gen.close()

    def test_free_tier_402_upgrade_cta(self, tmp_path):
        """E2E-3: free (max 1, default fills slot) → 402 upgrade-CTA FIRST."""
        gen = self._setup(tmp_path, "free", 1)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "x"},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 402, r.text
            detail = r.json()["detail"]
            assert "Upgrade" in detail["message"]
            assert detail["code"] == "tier_required"
            assert detail["feature"] == "custom_graphs"
            assert r.headers.get("X-Upgrade-CTA") == "pro"
        finally:
            gen.close()

    def test_solo_first_custom_allowed_third_409(self, tmp_path):
        """E2E-3: solo (max 2) provisions its 1st custom (201); a 3rd →
        409 + X-Graph-Quota header."""
        gen = self._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            hdr = {"Authorization": f"Bearer {key['api_key']}"}
            r1 = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "c1"},
                         headers=hdr)
            assert r1.status_code == 201, r1.text
            r2 = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "c2"},
                         headers=hdr)
            assert r2.status_code == 409, r2.text  # 2 of 2 reached
            assert r2.headers.get("X-Graph-Quota") == "2/2"
        finally:
            gen.close()

    def test_cross_team_key_404(self, tmp_path):
        """P1 #6: a team-A key hitting /v1/organizations/B/graphs → 404 (no
        existence oracle, no privilege confusion)."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = tc.post("/v1/organizations/team-other-000/graphs",
                        json={"name": "x"},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 404, r.text
        finally:
            gen.close()

    def test_minted_key_cannot_provision_403(self, tmp_path):
        """E2E-4-negative: a minted key (deleg=0) is one-level-deep — it can
        never provision (403), even if scopes were somehow granted."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            # Mint a deleg=0 key WITH graphs:create via the raw registry (the
            # app mint strips it, but the endpoint must 403 regardless).
            import uuid

            from tortoise.auth import hash_api_key
            token = "tk_" + uuid.uuid4().hex
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'x', graph_id:'g_x', "
                "scopes:['graphs:create'], delegation_depth:0})",
                params={"id": "minted-key", "tid": tid,
                        "kh": hash_api_key(token), "kp": token[:10]},
            )
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "x"},
                        headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 403, r.text
        finally:
            gen.close()

    def test_minted_key_cannot_mint_team_key_403(self, tmp_path):
        """Review P1-1 (code-review gate): a minted (deleg=0) key must not
        mint an OWNER-level team key via POST /v1/team/keys — the child
        policy covers capability surfaces, not just scope columns (the DB
        CHECK constrains deleg=0 scopes; it cannot see this endpoint)."""
        import uuid
        gen = TestProvisioningService()._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            from tortoise.auth import hash_api_key
            token = "tk_" + uuid.uuid4().hex
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'x', graph_id:'g_x', "
                "scopes:['graphs:read'], delegation_depth:0})",
                params={"id": "minted-key2", "tid": tid,
                        "kh": hash_api_key(token), "kp": token[:10]},
            )
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 403, r.text
            # The centralized deleg gate in get_current_org_session fires
            # (KEY_NOT_USER_MINTED) — minted keys cannot manage the team.
            detail = r.json()["detail"]
            if isinstance(detail, dict):
                assert detail.get("error_code") == "KEY_NOT_USER_MINTED", \
                    detail
            else:
                assert "minted" in detail.lower(), detail
        finally:
            gen.close()

    def test_minted_key_activated_with_data_scope(self, tmp_path):
        """C5 #2114 (D-C5-7 — replaces the C2/C3 dormancy pin): a MINTED
        deleg=0 key with a DATA scope activates on the bound graph — but
        ONLY its own graph (app-layer isolation, ACL OFF), and NEVER beyond
        its scopes: a graphs:read child reads its custom graph, cannot read
        the team default's points (cross-graph denied by _data_sdk's
        ownership pre-check), cannot WRITE (graphs:read lacks graphs:write →
        _require_scope 403), and a deleg=0 key without any data scope stays
        dormant (KEY_NOT_USER_MINTED)."""
        import uuid
        gen = TestProvisioningService()._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            from tortoise.auth import hash_api_key
            # A real custom graph the child binds to (registry Graph node
            # with the derived namespace — the ownership pre-check reads it).
            g = sdk._graph_create(tid, "minted-g", kind="custom")
            gid = g["graph_id"]
            # Write a point to the DEFAULT graph (the cross-graph probe: the
            # child must never see it).
            sdk._create_point("default-only", content="default only")
            token = "tk_" + uuid.uuid4().hex
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'x', graph_id:$gid, "
                "scopes:['graphs:read'], delegation_depth:0})",
                params={"id": "minted-active", "tid": tid,
                        "kh": hash_api_key(token), "kp": token[:10],
                        "gid": gid},
            )
            h = {"Authorization": f"Bearer {token}"}
            # 1) reads ITS graph: the custom graph is empty → [] (the
            #    default graph's point must NOT surface — cross-graph).
            r = tc.get("/v1/points", headers=h)
            assert r.status_code == 200, r.text
            body = r.json()
            names = [p if isinstance(p, str)
                     else (p.get("name") or p.get("id")) for p in body]
            assert "default-only" not in names, (
                "minted child saw the default graph's points (cross-graph): "
                f"{names}")
            # 2) graphs:read ≠ write → 403 INSUFFICIENT_SCOPE on a write.
            r = tc.post("/v1/points",
                        json={"content": "child-write"}, headers=h)
            assert r.status_code == 403, r.text
            detail = r.json()["detail"]
            if isinstance(detail, dict):
                assert detail.get("error_code") == "INSUFFICIENT_SCOPE", \
                    detail
            # 3) a deleg=0 key bound to a VANISHED graph fails closed (404 —
            #    never widens onto the default) .
            dead = "tk_" + uuid.uuid4().hex
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'x', graph_id:'g_ghost', "
                "scopes:['graphs:read'], delegation_depth:0})",
                params={"id": "minted-ghost", "tid": tid,
                        "kh": hash_api_key(dead), "kp": dead[:10]},
            )
            r = tc.get("/v1/points",
                       headers={"Authorization": f"Bearer {dead}"})
            assert r.status_code in (403, 404), r.text
            # 4) a deleg=0 key with NO data scope stays dormant on data.
            nodata = "tk_" + uuid.uuid4().hex
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'x', graph_id:$gid, "
                "scopes:['keys:manage'], delegation_depth:0})",
                params={"id": "minted-nodata", "tid": tid,
                        "kh": hash_api_key(nodata), "kp": nodata[:10],
                        "gid": gid},
            )
            r = tc.get("/v1/points",
                       headers={"Authorization": f"Bearer {nodata}"})
            assert r.status_code == 403, r.text
            detail = r.json()["detail"]
            if isinstance(detail, dict):
                assert detail.get("error_code") == "KEY_NOT_USER_MINTED", \
                    detail
        finally:
            gen.close()

    def test_session_alias_201(self, tmp_path):
        """E2E-12 API-side: the session alias (POST /v1/graphs) routes
        through the ONE service — same envelope, same gates; minted key is
        tk_ and the session user is recorded as creator."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides[ha_mod.get_current_user] = \
                lambda: {"user_id": "session-owner", "email": "o@x.com"}
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:'session-owner', org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"tid": tid},
            )
            try:
                r = tc.post("/v1/graphs",
                            json={"org_id": tid, "name": "from-dash"})
                assert r.status_code == 201, r.text
                assert r.json()["key_plaintext"].startswith("tk_")
                assert r.json()["revealed_once"] is True
                # Registry mint records the session user as creator
                # (session_user_id threading — #1511 parity).
                kid = r.json()["key"]["id"]
                node = sdk._get_registry().query(
                    "MATCH (k:APIKey {id:$kid}) RETURN k.created_by",
                    params={"kid": kid}).result_set
                assert node[0][0] == "session-owner", node
            finally:
                app.dependency_overrides.pop(ha_mod.get_current_user, None)
        finally:
            gen.close()

    def test_minted_key_session_login_403(self, tmp_path):
        """Review P1-2 (code-review gate): a minted (deleg=0) key must NOT
        drive the /v1/session/login exchange — it carries created_by = the
        minting session user, so allowing the exchange would let any holder
        of a least-privilege per-graph key sign in as the owner.

        Supabase-mode only (the exchange resolves against the control
        plane); seeds a deleg=0 api_keys row + a healthy team and asserts
        the 403 KEY_NOT_USER_MINTED BEFORE the exchange tree runs."""
        import uuid  # noqa: I001
        import os
        import tortoise.supabase_control as sc_mod
        from tests.fake_control_plane import FakeControlPlane
        from tests.test_supabase_control import FREE_TEAM, _membership_row
        from tortoise.auth import lookup_hash as _lh
        os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
        os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
        fake = FakeControlPlane({
            "organizations": [], "api_keys": [], "org_memberships": [],
            "invitations": [],
        })
        # #2670: dashboard_key_login now DEFAULTS to false for human-created
        # teams — seed it ON here so the FORCED dashboard-login gate passes
        # and the minted-key guard below is the guard actually under test.
        # (Without this, the exchange 403s dashboard_login_disabled first and
        # the P1-2 minted-key property is never exercised.)
        fake.seed("organizations", [dict(FREE_TEAM, dashboard_key_login=True)])
        fake.seed("org_memberships",
                  [_membership_row(user_id=_U1, org_id="team-free-001")])
        # #8694: the delegated child's LINEAGE must resolve (a child is only as
        # live as the key that minted it), so the caller it names is a real
        # row. Without it the resolve 401s before the minted-key guard below
        # can run, and the property under test would never be exercised.
        fake.seed("api_keys", [{
            "id": "k-caller", "org_id": "team-free-001",
            "lookup_hash": _lh("tt_" + uuid.uuid4().hex), "key_prefix": "tt_call",
            "created_via": "provisioned", "created_by": _U1,
            "created_at": "2026-09-02T00:00:00Z", "revoked_at": None,
            "expires_at": None, "graph_id": None, "scopes": [],
            "created_by_key_id": None, "delegation_depth": None,
        }])
        token = "tk_" + uuid.uuid4().hex
        fake.seed("api_keys", [{
            "id": "mk-1", "org_id": "team-free-001",
            "lookup_hash": _lh(token), "key_prefix": token[:10],
            "created_via": "provisioned",
            "created_by": _U1,  # the minting session user (owner)
            "created_at": "2026-09-02T00:00:00Z", "revoked_at": None,
            "expires_at": None, "graph_id": "g_1", "scopes": [],
            "created_by_key_id": "k-caller", "delegation_depth": 0,
        }])
        _orig_cp = sc_mod.get_control_plane
        sc_mod.get_control_plane = lambda: fake
        try:
            # hosted_api imported get_control_plane from supabase_control
            # lazily per call — the module-level monkeypatch above covers
            # it; also patch ha_mod's reference if any.

            import tortoise.hosted_api as ha_mod
            with _verdict_client(ha_mod.app) as tc:
                r = tc.post("/v1/session/login", json={"api_key": token})
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["error_code"] == \
                "KEY_NOT_USER_MINTED", r.text
        finally:
            sc_mod.get_control_plane = _orig_cp
            os.environ.pop("SUPABASE_URL", None)
            os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)

    def test_no_orphan_on_key_cap(self, tmp_path):
        """D4/E2E-7: key-mint failure at max_api_keys rolls back the graph —
        no graph-without-key, no orphan (409)."""
        gen = self._setup(tmp_path, "pro", None, max_api_keys=0)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "orphan-test"},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 409, r.text
            graphs = sdk.list_memory_graphs(tid)
            assert not any(g["name"] == "orphan-test" for g in graphs), \
                "graph minted despite key-cap failure — orphan!"
        finally:
            gen.close()

    def test_revoke_caller_key_401(self, tmp_path):
        """A revoked caller key cannot provision (401 — resolve rejects)."""
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            sdk._apikey_revoke(key["id"])
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "x"},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code in (401, 403), r.text
        finally:
            gen.close()

    def test_forced_graph_write_failure_rolls_back_no_orphan(self,
                                                            tmp_path,
                                                            monkeypatch):
        """D11 drill (code-review P1): a mint failure AFTER the graph write
        must roll back — 500, no graph node, and NO orphan key bound to the
        graph id (the graph-scoped revoke catches keys whose mint raised
        after the key write committed, where the returned dict never
        materialized)."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            # Force the KEY MINT to fail AFTER the graph write (the risky
            # window: minted is None, so only graph-scoped revocation can
            # clean up the half-landed key). Registry mode: make
            # apikey_create raise after creating the node by breaking the
            # BELONGS_TO edge query via a bad team lookup on the audit
            # path is fragile — instead monkeypatch apikey_create to do the
            # real write THEN raise.
            orig = ha_mod.TortoiseSDK._apikey_create

            def _failing_mint(self, org_id, created_by, **kw):
                # Do the REAL mint (node + edge land), then raise —
                # simulating an exception between the key write and the
                # helper's return.
                orig(self, org_id, created_by, **kw)  # real mint lands first
                raise RuntimeError("simulated post-write mint failure")

            # #12901 wave 2: the public `apikey_create` door closed and the body
            # survives as the PRIVATE seam `_apikey_create`, so the patch targets
            # the seam the hosted route actually calls.
            monkeypatch.setattr(ha_mod.TortoiseSDK, "_apikey_create",
                                _failing_mint)
            try:
                r = tc.post(f"/v1/organizations/{tid}/graphs",
                            json={"name": "doomed"},
                            headers={"Authorization":
                                     f"Bearer {key['api_key']}"})
                assert r.status_code == 500, r.text
            finally:
                monkeypatch.undo()
            # Graph rolled back (no node named doomed)
            graphs = sdk.list_memory_graphs(tid)
            assert not any(g["name"] == "doomed" for g in graphs), \
                "graph survived a failed mint — orphan!"
            # No ACTIVE key minted by the caller survives: the failing
            # apikey_create DID land a key (created_by_key_id = caller
            # key id) before raising — graph-scoped revocation must have
            # revoked it. Revoked keys stay listed (revoked_at set), so
            # assert revocation, not absence.
            caller_key_id = key["id"]
            # #4282 deleted `apikey_list`; the two props this assertion reads
            # are read straight off the registry nodes it projected.
            orphans = [row[0] for row in sdk._get_registry().query(
                "MATCH (k:APIKey {org_id:$tid}) "
                "WHERE k.created_by_key_id = $ck AND k.revoked_at IS NULL "
                "RETURN k.id",
                params={"tid": tid, "ck": caller_key_id}).result_set]
            assert not orphans, \
                f"active orphan key(s) after failed mint: {orphans}"
        finally:
            gen.close()


class TestGraphLifecycle:
    """E2E-8 — delete soft-tombstone + cascade + quota release + name reuse
    + default-guard; GET /v1/graphs status/key_count."""

    def _provision(self, tc, tid, key, name):
        return tc.post(f"/v1/organizations/{tid}/graphs", json={"name": name},
                       headers={"Authorization": f"Bearer {key['api_key']}"})

    def test_delete_cascade_release_reuse(self, tmp_path):
        """Full E2E-8: delete → 204 → key 401 → slot freed (provision
        succeeds) → same-name recreate 201 → default delete 403."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            # 1st custom (2 of 2 reached)
            r = self._provision(tc, tid, key, "g1")
            assert r.status_code == 201, r.text
            gid = r.json()["graph"]["id"]
            minted_plaintext = r.json()["key_plaintext"]
            # Envelope key.id is a REAL key (listable — the registry node id)
            # #4282 deleted `apikey_list`; list the ids off the nodes it read.
            listed = [row[0] for row in sdk._get_registry().query(
                "MATCH (k:APIKey {org_id:$tid}) RETURN k.id",
                params={"tid": tid}).result_set]
            assert r.json()["key"]["id"] in listed
            # Delete with a graphs:delete-scoped key
            delkey = _mint_caller_key(sdk, tid, scopes=["graphs:delete"])
            r = tc.delete(f"/v1/graphs/{gid}?org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {delkey['api_key']}"})
            assert r.status_code == 204, r.text
            # Key 401 on next use (revoked cascade)
            r = tc.get("/v1/points",
                       headers={"Authorization":
                                f"Bearer {minted_plaintext}"})
            assert r.status_code == 401, r.text
            # Same-name recreate after delete → 201 (tombstone doesn't squat;
            # the freed slot is reused by the SAME name first — solo allows
            # 1 custom, so this must come before the new-name provision).
            r = self._provision(tc, tid, key, "g1")
            assert r.status_code == 201, r.text
            gid2 = r.json()["graph"]["id"]
            assert gid2 != gid  # recreate = new node (tombstone kept)
            # Delete the RECREATED graph → slot freed → new-name provision
            r = tc.delete(f"/v1/graphs/{gid2}?org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {delkey['api_key']}"})
            assert r.status_code == 204, r.text
            r = self._provision(tc, tid, key, "g2")
            assert r.status_code == 201, r.text
            # Default graph delete → 403
            r = tc.delete(f"/v1/graphs/default?org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {delkey['api_key']}"})
            assert r.status_code == 403, r.text
        finally:
            gen.close()

    def test_registry_default_node_by_gid_403(self, tmp_path):
        """The registry kind='default' node carries a RANDOM gid (not the
        literal 'default') — deleting by that gid must 403 via the kind
        lookup (not fall through to 404)."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            delkey = _mint_caller_key(sdk, tid, scopes=["graphs:delete"])
            default = next(g for g in sdk.list_memory_graphs(tid)
                           if g["kind"] == "default")
            r = tc.delete(f"/v1/graphs/{default['graph_id']}?org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {delkey['api_key']}"})
            assert r.status_code == 403, r.text
            # Unknown gid → 404
            r = tc.delete(f"/v1/graphs/g_ghost{abs(hash('x'))%1000000}?"
                          f"org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {delkey['api_key']}"})
            assert r.status_code == 404, r.text
        finally:
            gen.close()

    def test_list_gains_status_and_key_count(self, tmp_path):
        """E2E-8 list half: GET /v1/graphs rows gain status + key_count;
        point_count gone; default first."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            import tortoise.hosted_api as ha_mod
            app.dependency_overrides[ha_mod.get_current_user] = \
                lambda: {"user_id": "list-owner", "email": "o@x.com"}
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:'list-owner', org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"tid": tid},
            )
            try:
                key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
                r = self._provision(tc, tid, key, "listed")
                assert r.status_code == 201, r.text
                r = tc.get(f"/v1/graphs?org_id={tid}")
                assert r.status_code == 200, r.text
                rows = r.json()
                assert rows[0]["kind"] == "default"  # default first
                custom = next(x for x in rows if x["name"] == "listed")
                assert custom["status"] == "active"
                assert custom["key_count"] == 1
                assert "point_count" not in custom
            finally:
                app.dependency_overrides.pop(ha_mod.get_current_user, None)
        finally:
            gen.close()

    def test_missing_scope_delete_403(self, tmp_path):
        """§6.2: 403 missing graphs:delete scope."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = self._provision(tc, tid, key, "g1")
            gid = r.json()["graph"]["id"]
            readkey = _mint_caller_key(sdk, tid, scopes=["graphs:read"])
            r = tc.delete(f"/v1/graphs/{gid}?org_id={tid}",
                          headers={"Authorization":
                                   f"Bearer {readkey['api_key']}"})
            assert r.status_code == 403, r.text
        finally:
            gen.close()

    def test_default_row_key_count_counts_real_id_bound_keys(self, tmp_path):
        """#2306 (revised #17295, registry lane): GET /v1/graphs counts active
        keys bound to the default node's real g_<hex> id, including the
        kind='default' row; org-wide (graph_id NULL) keys stay separate; a
        revoked bound key is excluded; a custom graph's meter is unaffected.
        The bound-default key stays listable and revocable via the API-Keys
        tab read."""
        import uuid as _uuid

        import tortoise.hosted_api as ha_mod
        from tortoise.auth import hash_api_key
        gen = TestProvisioningService()._setup(tmp_path, "pro", None)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides[ha_mod.get_current_user] = \
                lambda: {"user_id": "list-owner", "email": "o@x.com"}
            app.dependency_overrides[get_current_org] = \
                lambda: dict(TEST_TEAM, org_id=tid)
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:'list-owner', org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"tid": tid},
            )
            default = next(g for g in sdk.list_memory_graphs(tid)
                           if g["kind"] == "default")
            token = "tt_bd_" + _uuid.uuid4().hex[:16]
            kid = "bd-key-" + _uuid.uuid4().hex[:12]
            revoked_token = "tt_bdr_" + _uuid.uuid4().hex[:15]
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:'legacy', graph_id:$gid}), "
                "(kr:APIKey {id:$rid, org_id:$tid, key_hash:$rkh, "
                "key_prefix:$rkp, created_by:'legacy', graph_id:$gid, "
                "revoked_at:'2026-09-01T00:00:00Z'}), "
                "(ow:APIKey {id:$oid, org_id:$tid, key_hash:$okh, "
                "key_prefix:$okp, created_by:'legacy'})",
                params={"id": kid, "tid": tid, "kh": hash_api_key(token),
                        "kp": token[:10], "gid": default["graph_id"],
                        "rid": "bd-revoked", "rkh": hash_api_key(revoked_token),
                        "rkp": revoked_token[:10],
                        "oid": "org-wide", "okh": hash_api_key("tt_ow"),
                        "okp": "tt_ow"},
            )
            r = tc.get(f"/v1/graphs?org_id={tid}")
            assert r.status_code == 200, r.text
            rows = r.json()
            dflt = next(x for x in rows if x["kind"] == "default")
            assert dflt["key_count"] == 1, rows  # active real-id bind counted
            # A custom graph's per-graph meter is unaffected (still counts).
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            r = self._provision(tc, tid, key, "metered")
            assert r.status_code == 201, r.text
            custom_gid = r.json()["graph"]["id"]
            r = tc.get(f"/v1/graphs?org_id={tid}")
            custom = next(x for x in r.json() if x["graph_id"] == custom_gid)
            assert custom["key_count"] == 1
            # Manageability: the bound-default key appears on the UNFILTERED
            # key list (the API-Keys tab's read)…
            kr = tc.get(f"/v1/team/keys?org_id={tid}")
            assert kr.status_code == 200, kr.text
            listed = [k for k in kr.json()["keys"]
                      if k.get("graph_id") == default["graph_id"]]
            assert kid in [k["id"] for k in listed]
            assert "bd-revoked" in [k["id"] for k in listed]
            # …and revoking it by id from the API-Keys tab works.
            dr = tc.delete(f"/v1/team/keys/{kid}?org_id={tid}")
            assert dr.status_code == 200, dr.text
            assert dr.json()["revoked"] is True
            assert dr.json()["key_id"] == kid
        finally:
            app.dependency_overrides.pop(ha_mod.get_current_user, None)
            app.dependency_overrides.pop(get_current_org, None)
            gen.close()


class TestProvisioningConcurrency:
    """E2E-11 — concurrent provisioning never oversubscribes."""

    @staticmethod
    def _burst_mint(tc, tid, key, n):
        """n genuinely-concurrent mints (thread pool — Starlette TestClient
        is thread-safe per-request; the app's per-team asyncio.Lock
        serializes count-then-insert across the interleaved requests).
        Returns the list of Response objects."""
        from concurrent.futures import ThreadPoolExecutor

        def _mint(i):
            return tc.post(
                f"/v1/organizations/{tid}/graphs", json={"name": f"c{i}"},
                headers={"Authorization": f"Bearer {key['api_key']}"})

        with ThreadPoolExecutor(max_workers=n) as ex:
            return list(ex.map(_mint, range(n)))

    def test_8_concurrent_on_1_free_slot(self, tmp_path):
        """solo at 2/2 (default + 1 custom) → 8 concurrent mints → exactly 0
        succeed (at cap) — graph_count never exceeds max. Genuinely
        concurrent (thread pool — a sequential loop never contends the
        lock; this exercises the steady-state 409 path under interleave)."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            # Fill the free slot: 1st custom (2 of 2)
            r = tc.post(f"/v1/organizations/{tid}/graphs", json={"name": "full"},
                        headers={"Authorization": f"Bearer {key['api_key']}"})
            assert r.status_code == 201, r.text

            results = self._burst_mint(tc, tid, key, 8)
            statuses = [r.status_code for r in results]
            assert statuses.count(201) == 0, f"oversubscribed: {statuses}"
            assert statuses.count(409) == 8, statuses
            assert sdk._graph_count(tid) <= 2
        finally:
            gen.close()

    def test_8_concurrent_on_1_free_slot_gap(self, tmp_path):
        """E2E-11 race: solo at 1/2 (default only — ONE free slot) → 8
        concurrent mints → EXACTLY ONE 201, seven 409 (the per-team lock
        serializes count-then-insert + the post-insert re-count backstop
        rolls back any interleave over the cap; no oversubscription)."""
        gen = TestProvisioningService()._setup(tmp_path, "solo", 2)
        sdk, tid, tc = next(gen)
        try:
            key = _mint_caller_key(sdk, tid, scopes=["graphs:create"])
            results = self._burst_mint(tc, tid, key, 8)
            statuses = [r.status_code for r in results]
            assert statuses.count(201) == 1, f"expected exactly 1 win: " \
                f"{statuses}"
            assert statuses.count(409) == 7, statuses
            assert sdk._graph_count(tid) <= 2
        finally:
            gen.close()


# ═══════════════════════════════════════════════════════════════════════════════
# C3 (#2112): key lifecycle — scoped mint (D13), list enrichment, shrink-only
# PATCH, deleg=0 dormancy on management (E2E-4 half / E2E-9 / E2E-12)

class TestC3KeyLifecycle:
    """C3 (#2112) key lifecycle (registry lane). E2E-9 scoped-key matrix,
    E2E-12 shrink surfaces, E2E-4 minted-key-cannot-manage half. Session
    mints ride the client fixture's auth override (session_user_id None →
    created_by "api"); key-driven mints pop the override and authenticate
    with the real minted token (registry resolve)."""

    def _setup(self, tmp_path, max_api_keys: int = 20):
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, "test.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = f"team-c3-{abs(hash(tmp_path.name)) % 100000}"
        _seed_team_graphs(sdk, tid, "pro", None, max_api_keys=max_api_keys)
        try:
            with _verdict_client(ha_mod.app, raise_server_exceptions=False) as tc:
                yield sdk, tid, tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)
            # C3 hygiene: this class bypasses the module client fixture, so
            # nothing else clears dependency_overrides — a leaked
            # get_current_user/get_current_org override would bleed into the
            # NEXT test file in the same pytest process (dashboard_login's
            # Supabase-mode owner check 403s on the stale user).
            app.dependency_overrides.clear()

    def _session_mint(self, tc, tid, body):
        """Session-face mint: the client fixture override supplies the team
        dict with key_id REMOVED (a session JWT face — key_id None →
        owner-class session mint; TEST_TEAM carries a key_id by default)."""
        org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1)
        org_dict.pop("key_id", None)
        org_dict.pop("delegation_depth", None)
        app.dependency_overrides[get_current_org] = lambda: org_dict
        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace="registry")
        sdk._get_registry().query(
            "MERGE (m:Membership {user_id:$uid, org_id:$tid, status:'active'}) "
            "SET m.role='owner'",
            params={"uid": _U1, "tid": tid},
        )
        return tc.post("/v1/team/keys", json=body)

    def test_session_mint_scoped_owner_key_201(self, tmp_path):
        """E2E-9 setup: an owner-session mint carries scopes incl. escalation
        (deleg NULL — owner class), tk_ prefix, and the envelope echoes the
        scope state + reveal-once plaintext."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            r = self._session_mint(tc, tid, {
                "name": "devops",
                "scopes": ["graphs:create", "graphs:delete",
                           "team:manage", "keys:manage"],
            })
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tk_")
            assert sorted(body["scopes"]) == sorted(
                ["graphs:create", "graphs:delete", "team:manage", "keys:manage"])
            assert body["delegation_depth"] is None  # owner class
            assert body["graph_id"] is None  # team-wide
            # Minted once, hash-only stored (verify against the stored hash).
            rows_h = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.key_hash",
                params={"id": body["id"]},
            ).result_set
            from tortoise.auth import verify_api_key
            assert verify_api_key(body["key"], rows_h[0][0]) is True
            # Registry node carries the scopes + owner delegation.
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.scopes, k.delegation_depth",
                params={"id": body["id"]},
            ).result_set
            assert sorted(rows[0][0]) == sorted(
                ["graphs:create", "graphs:delete", "team:manage", "keys:manage"])
            assert rows[0][1] is None
        finally:
            gen.close()

    def test_scoped_key_mint_deleg0_child(self, tmp_path):
        """E2E-9/J7: a keys:manage-scoped owner key mints a deleg=0 child —
        scopes ∩ child policy (no escalation), created_by_key_id = caller,
        tk_ prefix."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            # Owner key WITH keys:manage (mint capability).
            owner = sdk._apikey_create(
                tid, "owner-test", scopes=["keys:manage", "graphs:read"],
            )["api_key"]
            app.dependency_overrides.pop(get_current_org, None)  # real key auth
            # #17317: a read-only issuer cannot mint a write child.
            esc = tc.post("/v1/team/keys",
                          headers={"Authorization": f"Bearer {owner}"},
                          json={"scopes": ["graphs:read", "graphs:write"]})
            assert esc.status_code == 403, esc.text
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {owner}"},
                        json={"scopes": ["graphs:read"]})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tk_")
            assert body["delegation_depth"] == 0  # child
            assert sorted(body["scopes"]) == ["graphs:read"]
            # created_by_key_id lineage recorded on the node.
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.created_by_key_id, "
                "k.delegation_depth",
                params={"id": body["id"]},
            ).result_set
            assert rows[0][0] is not None  # caller key id
            assert rows[0][1] == 0
        finally:
            gen.close()

    def test_escalation_request_from_key_403(self, tmp_path):
        """E2E-4/E2E-9: a key-minted path requesting escalation scopes → 403
        (never silently stripped — §6.3)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            owner = sdk._apikey_create(
                tid, "owner-test", scopes=["keys:manage", "graphs:read"],
            )["api_key"]
            app.dependency_overrides.pop(get_current_org, None)
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {owner}"},
                        json={"scopes": ["graphs:read", "keys:manage"]})
            assert r.status_code == 403, r.text
            assert "escalation" in r.text.lower()
        finally:
            gen.close()

    def test_key_without_keys_manage_cannot_mint_403(self, tmp_path):
        """J2: a scoped deleg-NULL key WITHOUT keys:manage may not mint."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            reader = sdk._apikey_create(
                tid, "owner-test", scopes=["graphs:read"],
            )["api_key"]
            app.dependency_overrides.pop(get_current_org, None)
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {reader}"},
                        json={"scopes": ["graphs:read"]})
            assert r.status_code == 403, r.text
            assert "keys:manage" in r.text
        finally:
            gen.close()

    def test_unknown_scope_422_and_unknown_graph_404(self, tmp_path):
        """422 on an off-allowlist scope; 404 on a graph-bound mint to an
        unknown graph OR the literal "default" sentinel. #17295: the default
        graph's REAL g_<hex> id IS bindable (active kind='default' row)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            r = self._session_mint(tc, tid, {"scopes": ["graphs:explode"]})
            assert r.status_code == 422, r.text
            r = self._session_mint(tc, tid, {
                "graph_id": "g_no_such_graph", "scopes": ["graphs:read"],
            })
            assert r.status_code == 404, r.text
            # Literal "default" is not a graph id (still refused).
            r = self._session_mint(tc, tid, {
                "graph_id": "default", "scopes": ["graphs:read"],
            })
            assert r.status_code == 404, r.text
            # The default row's REAL g_<hex> id is accepted.
            default = next(g for g in sdk.list_memory_graphs(tid)
                           if g["kind"] == "default")
            assert default["graph_id"] != "default"
            r = self._session_mint(tc, tid, {
                "graph_id": default["graph_id"], "scopes": ["graphs:read"],
            })
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tk_")
            assert body["graph_id"] == default["graph_id"]
            assert body["scopes"] == ["graphs:read"]
        finally:
            gen.close()

    def test_graph_bound_mint_requires_active_status(self, tmp_path):
        """#17295: _ensure_graph_exists requires an ACTIVE row, not merely a
        non-deleted one — a suspended graph is refused 404."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            g = sdk._graph_create(tid, "suspended", kind="custom")
            sdk._get_registry().query(
                "MATCH (g:Graph {id:$gid, org_id:$tid}) "
                "SET g.status = 'suspended'",
                params={"gid": g["graph_id"], "tid": tid},
            )
            r = self._session_mint(tc, tid, {
                "graph_id": g["graph_id"], "scopes": ["graphs:read"],
            })
            assert r.status_code == 404, r.text
        finally:
            gen.close()

    def test_graph_bound_empty_scopes_422(self, tmp_path):
        """SECOND-MODEL-GATE S2 pin: a graph-bound mint with an EXPLICIT
        empty scopes array would mint a deleg-NULL scopes=[] key that
        resolution derives legacy_full_access=True (FULL access) while the
        response echoes scopes:[] — the F2 footgun on the mint path. 422."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            g = sdk._graph_create(tid, "acme", kind="custom")
            r = self._session_mint(tc, tid, {
                "graph_id": g["graph_id"], "scopes": [],
            })
            assert r.status_code == 422, r.text
            assert "at least one scope" in r.text
        finally:
            gen.close()

    def test_legacy_body_mint_unchanged_tt(self, tmp_path):
        """D15/R2: a {} body still mints the byte-identical legacy tt_ key —
        the C3 fields are ABSENT because create_api_key conditionally adds
        them only when scoped_request or child_mint (not via a response
        model)."""
        gen = self._setup(tmp_path)
        _sdk, tid, tc = next(gen)
        try:
            r = self._session_mint(tc, tid, {})
            assert r.status_code == 200, r.text
            assert r.json()["key"].startswith("tt_")
            assert "scopes" not in r.json()
            assert "delegation_depth" not in r.json()
            assert "graph_id" not in r.json()
            assert "name" in r.json()  # pre-C3 field kept (None when unset)
        finally:
            gen.close()

    def test_list_enriches_and_filters_by_graph(self, tmp_path):
        """E2E-12: list rows carry the C1 tenancy columns; ?graph_id= narrows."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            # Custom graph + two keys (one bound to it).
            g = sdk._graph_create(tid, "acme", kind="custom")
            gid = g["graph_id"]
            app.dependency_overrides[get_current_org] = \
                lambda: dict(TEST_TEAM, org_id=tid, session_user_id=_U1, key_id=None)
            # #2297 POLICY A: the SESSION face is owner/admin-gated — seed the
            # owner Membership (pre-#2297 the mint had no role check, so this
            # override never needed it; same pattern as _session_mint).
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            r1 = tc.post("/v1/team/keys", json={"scopes": ["graphs:read"]})
            assert r1.status_code == 200, r1.text
            kid_teamwide = r1.json()["id"]
            r2 = tc.post("/v1/team/keys",
                         json={"graph_id": gid, "scopes": ["graphs:read"]})
            assert r2.status_code == 200, r2.text
            kid_graphbound = r2.json()["id"]
            listed = tc.get("/v1/team/keys").json()["keys"]
            by_id = {k["id"]: k for k in listed}
            assert by_id[kid_teamwide]["graph_id"] is None
            assert by_id[kid_graphbound]["graph_id"] == gid
            assert by_id[kid_teamwide]["scopes"] == ["graphs:read"]
            assert "delegation_depth" in by_id[kid_teamwide]
            assert "created_by_key_id" in by_id[kid_teamwide]
            # graph_id filter narrows to the bound key only.
            filtered = tc.get("/v1/team/keys",
                              params={"graph_id": gid}).json()["keys"]
            assert [k["id"] for k in filtered] == [kid_graphbound]
        finally:
            gen.close()

    def test_shrink_scopes_and_expand_422(self, tmp_path):
        """E2E-12: PATCH {scopes} shrinks (write → read subset reflected in
        the row); an expand-attempt → 422 (revoke+recreate semantics)."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides[get_current_org] = \
                lambda: dict(TEST_TEAM, org_id=tid, session_user_id=_U1, key_id=None)
            import tortoise.hosted_api as ha_mod
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            app.dependency_overrides[get_current_user] = \
                lambda: {"user_id": _U1, "email": "owner@example.com"}
            r = tc.post("/v1/team/keys", json={
                "scopes": ["graphs:read", "graphs:write"]})
            kid = r.json()["id"]
            # Shrink: read+write → read.
            r = tc.patch(f"/v1/team/keys/{kid}", json={"scopes": ["graphs:read"]})
            assert r.status_code == 200, r.text
            assert r.json()["scopes"] == ["graphs:read"]
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.scopes",
                params={"id": kid},
            ).result_set
            assert rows[0][0] == ["graphs:read"]
            # Expand attempt → 422.
            r = tc.patch(f"/v1/team/keys/{kid}",
                         json={"scopes": ["graphs:read", "graphs:write"]})
            assert r.status_code == 422, r.text
            # Unknown scope in a shrink → 422.
            r = tc.patch(f"/v1/team/keys/{kid}", json={"scopes": ["team:manage"]})
            assert r.status_code == 422, r.text
        finally:
            gen.close()

    def test_minted_deleg0_key_cannot_manage_403(self, tmp_path):
        """E2E-4 half: a deleg=0 child key hitting mint/revoke → 403 (the
        central deleg gate in get_current_org_session fires first). Shrink
        is session-gated (E2E-12 surface — get_current_user dep), so a key
        face 401s there rather than reaching the deleg gate; E2E-4's
        management set is create/delete/mint/revoke — shrink is not in it."""
        gen = self._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            owner = sdk._apikey_create(
                tid, "owner-test", scopes=["keys:manage", "graphs:read"],
            )["api_key"]
            app.dependency_overrides.pop(get_current_org, None)
            child = tc.post("/v1/team/keys",
                            headers={"Authorization": f"Bearer {owner}"},
                            json={"scopes": ["graphs:read"]}).json()["key"]
            # Child mint → 403 (deleg gate).
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {child}"},
                        json={"scopes": ["graphs:read"]})
            assert r.status_code == 403, r.text
            # Child revoke → 403.
            other = sdk._apikey_create(tid, "owner-test")["api_key"]
            r = tc.delete(f"/v1/team/keys/{other}",
                          headers={"Authorization": f"Bearer {child}"})
            assert r.status_code == 403, r.text
        finally:
            gen.close()


class TestC3KeyCapAndEscalationBackstop:
    """C3 (#2112): max_api_keys 409 on the scoped mint (D3 asymmetry — the
    legacy {} owner mint keeps its historical 402), plus the registry SDK
    escalation backstop (mirror of the Supabase DB CHECK)."""

    def test_scoped_mint_at_cap_409_legacy_402(self, tmp_path):
        """D3 pin: a SCOPED mint at max_api_keys → 409; the legacy {} owner
        mint → 402 (its historical _check_team_limit semantic)."""
        gen = TestC3KeyLifecycle()._setup(tmp_path, max_api_keys=1)
        sdk, tid, tc = next(gen)
        try:
            # One key already exists (fills the cap of 1).
            sdk._apikey_create(tid, "owner-test")
            org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1)
            org_dict.pop("key_id", None)
            app.dependency_overrides[get_current_org] = lambda: org_dict
            # #2297 POLICY A: the SESSION face is owner/admin-gated — seed the
            # owner Membership (pre-#2297 the mint had no role check, so this
            # override never needed it; same pattern as _session_mint).
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            # Scoped mint → 409 (the _KeyCapExceeded semantic).
            r = tc.post("/v1/team/keys",
                        json={"scopes": ["graphs:read"]})
            assert r.status_code == 409, r.text
            # Legacy {} mint → 402 (historical 402 semantic preserved).
            r = tc.post("/v1/team/keys", json={})
            assert r.status_code == 402, r.text
        finally:
            gen.close()

    def test_registry_apikey_create_escalation_backstop(self, tmp_path):
        """C2 #2b registry backstop: apikey_create(deleg=0 + escalation
        scope) raises ControlPlaneError — selfhost parity with the Supabase
        DB CHECK chk_minted_key_no_escalation."""
        from tortoise.exceptions import ControlPlaneError
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, _tc = next(gen)
        try:
            with pytest.raises(ControlPlaneError, match="escalation"):
                sdk._apikey_create(tid, "owner-test",
                                  delegation_depth=0,
                                  scopes=["graphs:read", "keys:manage"])
            # deleg NULL + escalation scopes is the OWNER class — allowed.
            ok = sdk._apikey_create(tid, "owner-test", scopes=["keys:manage"])
            assert ok["api_key"].startswith("tt_")
        finally:
            gen.close()

    def test_scoped_key_legacy_body_mint_403_or_deleg0(self, tmp_path):
        """D13 row-3/4 P1 regression (VGATE #2112): a deleg-NULL SCOPED key
        cannot mint a full-access owner key via the legacy {} body. Without
        keys:manage → 403 (row 4). WITH keys:manage → a deleg=0 child with
        lineage (created_by_key_id + deleg=0) and the child-policy default
        scope — never an escalation to the owner class."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)  # key auth
            # Reader key (graphs:read only) → {} mint 403 (no mint capability).
            reader = sdk._apikey_create(
                tid, "owner-test", scopes=["graphs:read"])["api_key"]
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {reader}"},
                        json={})
            assert r.status_code == 403, r.text
            assert "keys:manage" in r.text
            # keys:manage key → {} mint yields a deleg=0 child, NOT a
            # full-access owner key.
            mgr = sdk._apikey_create(
                tid, "owner-test", scopes=["keys:manage", "graphs:read"])
            mgr_id = mgr["id"]
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {mgr['api_key']}"},
                        json={})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tk_")
            assert body["delegation_depth"] == 0
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.created_by_key_id, "
                "k.delegation_depth, k.scopes",
                params={"id": body["id"]},
            ).result_set
            assert rows[0][0] == mgr_id  # lineage stamped
            assert rows[0][1] == 0
            assert rows[0][2] == ["graphs:read"]  # child-policy default
        finally:
            gen.close()

    def test_legacy_full_access_key_legacy_mint_ok(self, tmp_path):
        """D13 row 2 back-compat: a legacy full-access key (deleg NULL,
        scopes=[]) is the owner class — its legacy {} mint still mints a
        full-access owner key (E2E-5)."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)  # key auth
            legacy = sdk._apikey_create(tid, "owner-test")  # {} default = legacy
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {legacy['api_key']}"},
                        json={})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tt_")  # byte-identical legacy
            assert "delegation_depth" not in body  # owner class, no C3 fields
        finally:
            gen.close()

    def test_legacy_full_access_key_scoped_mint_owner_deleg_null(self, tmp_path):
        """D13 row 2 scoped-body cell (VGATE F1 pin): a legacy full-access
        key minting a SCOPED body gets the OWNER-class deleg-NULL mint with
        the requested allowlisted scope — NOT a deleg=0 child / 403. Escalation
        scopes ride too (owner class, like a session mint)."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)  # key auth
            legacy = sdk._apikey_create(tid, "owner-test")
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {legacy['api_key']}"},
                        json={"scopes": ["graphs:create", "graphs:write"]})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["key"].startswith("tk_")
            assert body["delegation_depth"] is None  # owner class
            assert sorted(body["scopes"]) == ["graphs:create", "graphs:write"]
            # Escalation scope allowed for owner-class callers.
            r = tc.post("/v1/team/keys",
                        headers={"Authorization": f"Bearer {legacy['api_key']}"},
                        json={"scopes": ["keys:manage"]})
            assert r.status_code == 200, r.text
            assert r.json()["delegation_depth"] is None
            assert r.json()["scopes"] == ["keys:manage"]
        finally:
            gen.close()

    def test_shrink_to_empty_deleg_null_422(self, tmp_path):
        """VGATE F2 pin: emptying a deleg-NULL scoped key's scopes would
        reclassify it legacy full-access (scopes=[] + deleg NULL →
        legacy_full_access) — a capability EXPANSION via the shrink endpoint.
        422, both deleg-NULL and deleg=0 targets stay safe."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)  # key auth
            # deleg-NULL scoped owner key.
            scoped = sdk._apikey_create(
                tid, "owner-test", scopes=["graphs:read", "graphs:write"])
            # shrink to [] via session face (owner admin).
            org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1,
                             key_id=None)
            app.dependency_overrides[get_current_org] = lambda: org_dict
            app.dependency_overrides[get_current_user] = lambda: {
                "user_id": _U1, "email": "owner@example.com"}
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            r = tc.patch(f"/v1/team/keys/{scoped['id']}",
                         json={"scopes": []})
            assert r.status_code == 422, r.text
            assert "legacy full-access" in r.text or "Cannot empty" in r.text
            # A real shrink (write→read) still works.
            r = tc.patch(f"/v1/team/keys/{scoped['id']}",
                         json={"scopes": ["graphs:read"]})
            assert r.status_code == 200, r.text
            assert r.json()["scopes"] == ["graphs:read"]
        finally:
            gen.close()

    def test_legacy_full_access_key_within_cap_ok(self, tmp_path):
        """Sanity: the legacy {} gate + cap asymmetry leaves the pinned
        legacy 402 intact (max_api_keys=1; owner-class {} mint hits 402, not
        a spurious 403 from the caller-class gate)."""
        gen = TestC3KeyLifecycle()._setup(tmp_path, max_api_keys=1)
        sdk, tid, tc = next(gen)
        try:
            sdk._apikey_create(tid, "owner-test")  # fill cap
            org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1,
                             key_id=None)
            app.dependency_overrides[get_current_org] = lambda: org_dict
            # #2297 POLICY A: the SESSION face is owner/admin-gated — seed the
            # owner Membership (pre-#2297 the mint had no role check, so this
            # override never needed it; same pattern as _session_mint).
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            r = tc.post("/v1/team/keys", json={})
            assert r.status_code == 402, r.text
        finally:
            gen.close()


class TestC3ReviewGatePins:
    """Code-review fix pins (PR #2196 round 1): deleg-NULL SCOPED keys are
    least-privilege — revoke/list require keys:manage (P1/P2); the shrink
    PATCH validates all scopes before applying enabled/name (no partial
    application); the unknown-scope 422 survives non-str members (no 500)."""

    def test_scoped_reader_key_cannot_revoke_or_list(self, tmp_path):
        """P1 pin: a deleg-NULL graphs:read-only key (NOT owner class) cannot
        revoke another team key nor enumerate the key inventory. Legacy
        full-access keys and keys:manage scoped keys still can."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)  # key auth
            owner = sdk._apikey_create(tid, "owner-test")  # legacy full-access
            reader = sdk._apikey_create(
                tid, "owner-test", scopes=["graphs:read"])["api_key"]
            mgr = sdk._apikey_create(
                tid, "owner-test", scopes=["keys:manage"])["api_key"]
            victim = sdk._apikey_create(tid, "owner-test")
            # Reader cannot revoke the victim key.
            r = tc.delete(f"/v1/team/keys/{victim['id']}",
                          headers={"Authorization": f"Bearer {reader}"})
            assert r.status_code == 403, r.text
            assert "keys:manage" in r.text
            # Reader cannot list the team's key inventory.
            r = tc.get("/v1/team/keys",
                       headers={"Authorization": f"Bearer {reader}"})
            assert r.status_code == 403, r.text
            # Victim still alive.
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.revoked_at",
                params={"id": victim["id"]},
            ).result_set
            assert rows[0][0] is None
            # Legacy full-access key CAN revoke (owner class, back-compat).
            r = tc.delete(f"/v1/team/keys/{victim['id']}",
                          headers={"Authorization": f"Bearer {owner['api_key']}"})
            assert r.status_code == 200, r.text
            # keys:manage deleg-NULL key CAN list.
            r = tc.get("/v1/team/keys",
                       headers={"Authorization": f"Bearer {mgr}"})
            assert r.status_code == 200, r.text
            assert len(r.json()["keys"]) >= 3
        finally:
            gen.close()

    def test_shrink_422_is_noop_for_enabled_and_name(self, tmp_path):
        """P2 partial-application pin: a PATCH body with a superset scopes
        array + enabled:false + name must 422 WITHOUT persisting ANY of them
        (validation runs before any mutation). Registry lane: enabled is a
        no-op echo (no column) so the discriminating mutation is the name
        write — pre-fix code persisted k.name before the scopes 422; the
        post-fix code validates scopes first."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        sdk, tid, tc = next(gen)
        try:
            app.dependency_overrides.pop(get_current_org, None)
            scoped = sdk._apikey_create(
                tid, "owner-test", scopes=["graphs:read"])
            # session face owner
            org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1,
                             key_id=None)
            app.dependency_overrides[get_current_org] = lambda: org_dict
            app.dependency_overrides[get_current_user] = lambda: {
                "user_id": _U1, "email": "owner@example.com"}
            sdk._get_registry().query(
                "MERGE (m:Membership {user_id:$uid, org_id:$tid, "
                "status:'active'}) SET m.role='owner'",
                params={"uid": _U1, "tid": tid},
            )
            r = tc.patch(f"/v1/team/keys/{scoped['id']}", json={
                "enabled": False,
                "name": "scratch",
                "scopes": ["graphs:read", "graphs:write"],  # superset → 422
            })
            assert r.status_code == 422, r.text
            # Nothing persisted: scopes AND name unchanged (pre-fix registry
            # code wrote k.name before the 422 — this assert catches it).
            rows = sdk._get_registry().query(
                "MATCH (k:APIKey {id:$id}) RETURN k.scopes, k.name",
                params={"id": scoped["id"]},
            ).result_set
            assert rows[0][0] == ["graphs:read"]
            assert rows[0][1] != "scratch"
        finally:
            gen.close()

    def test_unknown_scope_nonstr_422_not_500(self, tmp_path):
        """P2 TypeError pin: a crafted body with a non-str scope member must
        422 (never 500 from sorted() over mixed types)."""
        gen = TestC3KeyLifecycle()._setup(tmp_path)
        _sdk, tid, tc = next(gen)
        try:
            r = self._session_mint_owner(tc, tid,
                                         {"scopes": ["graphs:read", 123]})
            assert r.status_code == 422, r.text
        finally:
            gen.close()

    def _session_mint_owner(self, tc, tid, body):
        import tortoise.hosted_api as ha_mod
        org_dict = dict(TEST_TEAM, org_id=tid, session_user_id=_U1)
        org_dict.pop("key_id", None)
        app.dependency_overrides[get_current_org] = lambda: org_dict
        sdk = ha_mod._make_sdk(namespace="registry")
        sdk._get_registry().query(
            "MERGE (m:Membership {user_id:$uid, org_id:$tid, status:'active'}) "
            "SET m.role='owner'",
            params={"uid": _U1, "tid": tid},
        )
        return tc.post("/v1/team/keys", json=body)


# ── #2251 embedded path/namespace divergence regression ─────────────────────
# Scoped plan: docs/epics/2026-09-05-2251-path-divergence/plan.md (A2).
# Markerless (an embedded_only marker would dead-run: skipped in the docker
# slow leg AND excluded from the D14 -k subset). Env-control per test via the
# test_register_journals_minted_team_graph shape. Record-only __init__ spy
# never delegates to the real ctor (no real DB opens, no EmbeddedStoreBusyError
# on the shared matrix). Tests that mint the "registry" anchor close+clear it.


def _record_only_sdk_init_spy(monkeypatch, ha_mod):
    """Record (db_path, namespace, graph_name) on every TortoiseSDK
    construction WITHOUT delegating to the real __init__ (no real DB opens).
    Returns the record list; the spy is auto-undone by monkeypatch."""
    records = []

    def _spy(self, db_path=None, *, namespace=None, graph_name=None, **kw):
        records.append((db_path, namespace, graph_name))

    monkeypatch.setattr(ha_mod.TortoiseSDK, "__init__", _spy)
    return records


def _pin_hermetic_default_store(monkeypatch, tmp_path):
    """Point the bare-construction default (config.DEFAULT_DB_PATH, bound at
    import via expanduser — a HOME redirect does NOT move it) at a tmp store
    so ANY construction that resolves the ~/.tortoise default (pre-fix bare
    ctors, or a future bare-construction regression) lands hermetically and
    never touches/creates the developer's real ~/.tortoise (#2251 stray-DB
    side effect). resolve_db_path reads the module global at call time, so
    the monkeypatch is effective post-import. The parent dir is created so a
    pre-fix bare open SUCCEEDS against the empty store (returns the absent-
    graph verdict) instead of failing open on a missing parent — the false-
    green the guard must prevent. Returns the pinned path."""
    import tortoise.config as tconfig

    pinned = str(tmp_path / "home" / ".tortoise" / "tortoise.db")
    os.makedirs(os.path.dirname(pinned), exist_ok=True)
    monkeypatch.setattr(tconfig, "DEFAULT_DB_PATH", pinned)
    return pinned


class TestEmbeddedRegistryPathDivergence:
    """#2251: _iter_registered_teams + _graph_has_team_namespace must read the
    SAME embedded db + registry graph the writers use (registry_control_plane
    via _make_sdk(namespace="registry")), not ns-less control_plane on
    ~/.tortoise. Plan tests 1-4."""

    def test_iter_registered_teams_reads_registry_control_plane(
            self, monkeypatch, tmp_path):
        """Graph-name leg (namespace fix) — discriminates even with paths
        pinned: a Team seeded via the writer seam (ns=registry) must be
        enumerated. Pre-fix: queries ns-less control_plane → []."""
        import tortoise.hosted_api as ha_mod

        # Force the registry branch (selfhost/registry control-plane mode).
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "conv.db"))
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        # is_supabase_enabled reads TORTOISE_CONTROL_PLANE=registry → False;
        # belt-and-braces against ambient creds:
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        try:
            writer = ha_mod._make_sdk(namespace="registry")
            writer._get_registry().query(
                "CREATE (t:Team {id:$id, name:$name, deleted_at:null})",
                params={"id": "2251-team-1", "name": "T2251"},
            )
            # Falsy-id row must be skipped (site-1 guard).
            writer._get_registry().query(
                "CREATE (t:Team {id:$id, name:$name, deleted_at:null})",
                params={"id": "", "name": "Falsy"},
            )
            teams = ha_mod._iter_registered_orgs()
            writer.close()
        finally:
            _close_keepalive_anchors(ha_mod)
        assert {"org_id": "2251-team-1", "name": "T2251"} in teams, teams
        assert all(t["org_id"] for t in teams), teams

    def test_graph_has_team_namespace_probes_writer_db(
            self, monkeypatch, tmp_path):
        """Path leg — isolated env (URI + TORTOISE_DB_PATH unset, the bare-
        construction default pointed at a tmp store): writer seam and both
        site reads record ONE identical db_path + namespace='registry'.
        Pre-fix: bare sites record db_path=None (real ctor never runs under
        the spy) → mismatch vs writer's real path + namespace=None."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        # config.DEFAULT_DB_PATH is bound at import time (expanduser) — a HOME
        # redirect does NOT move it (resolve_db_path reads the module global at
        # call time, so patching the attribute IS hermetic). Point it at a tmp
        # store so a pre-fix bare-construction red run never touches the real
        # ~/.tortoise (#2251's stray-DB side effect).
        _pin_hermetic_default_store(monkeypatch, tmp_path)
        records = _record_only_sdk_init_spy(monkeypatch, ha_mod)
        ha_mod._FALLBACK_KEEPALIVE.clear()
        try:
            ha_mod._make_sdk(namespace="registry")  # writer shape
            assert records, "writer seam constructed nothing"
            writer_records = list(records)
            records.clear()
            ha_mod._iter_registered_orgs()
            sweep_records = list(records)
            assert sweep_records, "_iter_registered_teams constructed nothing"
            records.clear()
            ha_mod._graph_has_org_namespace("team-2251-x")
            probe_records = list(records)
            assert probe_records, "_graph_has_team_namespace constructed nothing"
        finally:
            ha_mod._FALLBACK_KEEPALIVE.clear()
        # EVERY construction in the embedded leg must carry the resolved
        # db_path (a bare/unanchored construction records db_path=None — the
        # ~/.tortoise resolution happens inside the never-run real ctor). Do
        # NOT filter None out: the path-divergence half is exactly the bug
        # where the sites' constructions differ from the writer's path.
        all_records = writer_records + sweep_records + probe_records
        assert all(db is not None for db, _ns, _gn in all_records), \
            f"bare (db_path=None) construction recorded: {all_records}"
        paths = {db for db, _ns, _gn in all_records}
        assert len(paths) == 1, f"divergent db_paths recorded: {all_records}"
        (shared_path,) = paths
        # Guard (b): the shared embedded path must not resolve under the
        # bare-construction default store (tmp/home/.tortoise). Subpath check
        # — dirname(shared_path) == .../.tortoise, never .../home itself.
        assert str(tmp_path / "home") not in shared_path, all_records
        for phase in (writer_records, sweep_records, probe_records):
            assert all(ns == "registry" for _db, ns, _gn in phase), phase
            assert all(gn is None for _db, _ns, gn in phase), phase

    def test_iter_registered_teams_never_raises_on_sweep_failure(
            self, monkeypatch, tmp_path):
        """Site-1 best-effort contract: a raising _make_sdk (e.g.
        EmbeddedStoreBusyError on a cross-process-held DB) must degrade to []
        — never raise into _lifespan's boot path (plan surface map)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        # Hermetic red-run default: any construction resolving the bare
        # ~/.tortoise default lands on a tmp store, never the real home.
        _pin_hermetic_default_store(monkeypatch, tmp_path)

        def _busy(namespace=None, graph_name=None):
            raise RuntimeError("embedded store busy")

        monkeypatch.setattr(ha_mod, "_make_sdk", _busy)
        assert ha_mod._iter_registered_orgs() == []

    def test_graph_has_team_namespace_real_verdict(self, monkeypatch, tmp_path):
        """Consumer-visible verdict on a REAL embedded store: a minted
        org_{tid} graph on the anchored/writer store → True; an unminted id
        → False. Pre-fix the bare construction probed resolve_db_path()'s
        default store (pointed at a tmp home here for hermeticity) → False
        for the present graph (acceptance (e)(ii) re-enables the FLOW leg)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        # Hermetic bare-construction default: pre-fix (red) runs probe
        # resolve_db_path()'s store — point it at a tmp home so the run never
        # touches the real ~/.tortoise (#2251 stray-DB side effect).
        _pin_hermetic_default_store(monkeypatch, tmp_path)
        # Confine the post-fix writer/probe store to a per-test tmp file (the
        # env-unset fallback would otherwise be the process-shared
        # tempfile.gettempdir()/tortoise.db — cross-suite busy-probe risk,
        # #1502/#1950 class). The discriminator survives: pre-fix never calls
        # _resolve_embedded_db_path (inline policy), so its probe still hits
        # the patched DEFAULT_DB_PATH tmp-home store ≠ this tmp store.
        monkeypatch.setattr(
            ha_mod, "_resolve_embedded_db_path",
            lambda: str(tmp_path / "store.db"), raising=False)
        tid = "team-2251-verdict"
        try:
            # Mint the team graph via the anchored writer seam (a real graph
            # on the writers' /data-or-tempdir store).
            ha_mod._make_sdk(namespace=tid)._get_proj()
            # Post-fix: both sites resolve the SAME anchored store → True for
            # a present graph, False for an absent one. Pre-fix this probed
            # the (empty) default store → False for the present graph.
            assert ha_mod._graph_has_org_namespace(tid) is True
            assert ha_mod._graph_has_org_namespace("team-absent-999") is False
        finally:
            # Close every anchor minted (registry + the team graph) — the
            # #1950 close-then-drop pattern.
            _close_keepalive_anchors(ha_mod)

    def test_iter_registered_teams_uri_mode_registry_namespace(
            self, monkeypatch, tmp_path):
        """Bug (a) is mode-independent: in URI mode the sweep must STILL
        construct namespace='registry' (registry_control_plane), not bare
        (control_plane). Record-spy: exactly one (db_path=None,
        namespace='registry') construction; no real server touched."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv(
            "TORTOISE_DB_URI", "docker://:pw@localhost:6379/2251_uri_ns")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        records = _record_only_sdk_init_spy(monkeypatch, ha_mod)
        ha_mod._FALLBACK_KEEPALIVE.clear()
        try:
            teams = ha_mod._iter_registered_orgs()
        finally:
            ha_mod._FALLBACK_KEEPALIVE.clear()
        # URI-branch _make_sdk returns a fresh TortoiseSDK(namespace="registry")
        # with no db_path. The stub's _get_registry() raises → fail-open [].
        assert teams == [], teams
        assert records == [(None, "registry", None)], records

    def test_supabase_mode_never_constructs_registry_sdk(
            self, monkeypatch, tmp_path):
        """Invariant guard (NOT a pre-fix discriminator — the early return
        already exists): Supabase mode enumerates via the control plane and
        must never construct the registry SDK (post-#669 no-recreate)."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://2251.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-2251")
        fake = FakeControlPlane()
        fake.seed("organizations", [{"id": "supa-team-1", "name": "Supa T",
                             "deleted_at": None}])
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        records = _record_only_sdk_init_spy(monkeypatch, ha_mod)
        ha_mod._FALLBACK_KEEPALIVE.clear()
        try:
            teams = ha_mod._iter_registered_orgs()
        finally:
            ha_mod._FALLBACK_KEEPALIVE.clear()
        assert teams == [{"org_id": "supa-team-1", "name": "Supa T",
                          "graph_name": None}], teams
        # `graph_name` is the #10180 addition: the page already selects it so the
        # event-retention sweep can resolve each org's DEFAULT graph without a
        # second read per org. Pinned exactly (not a subset) so a future field
        # cannot arrive on this dict unnoticed by the consumers that unpack it.
        assert records == [], f"Supabase mode constructed {len(records)} SDKs"

    def test_iter_registered_teams_supabase_query_failure_returns_empty(
            self, monkeypatch, tmp_path):
        """Supabase-mode boot contract: a control-plane query failure at boot
        (transient PostgREST outage) must degrade to [] — never crash
        _lifespan (the branch that runs in hosted production)."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://2251b.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-2251b")
        fake = FakeControlPlane()

        def _query_boom(table, **kw):
            raise RuntimeError("PostgREST transient outage")

        monkeypatch.setattr(fake, "query", _query_boom)
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        records = _record_only_sdk_init_spy(monkeypatch, ha_mod)
        assert ha_mod._iter_registered_orgs() == []
        assert records == [], "registry SDK must never be built in Supabase mode"

    def test_graph_has_team_namespace_uri_mode_parity(
            self, monkeypatch, tmp_path):
        """URI-mode envelope: with TORTOISE_DB_URI set, _graph_has_team_namespace
        constructs exactly one (db_path=None, namespace='registry') SDK and
        does NOT populate _FALLBACK_KEEPALIVE — URI construction semantics
        unchanged (plan test 4)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv(
            "TORTOISE_DB_URI", "docker://:pw@localhost:6379/2251_parity")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        records = _record_only_sdk_init_spy(monkeypatch, ha_mod)
        ha_mod._FALLBACK_KEEPALIVE.clear()
        try:
            ha_mod._graph_has_org_namespace("team-2251-uri")
            # The no-anchor URI contract the docstring claims: URI mode must
            # never populate the keepalive dict.
            assert ha_mod._FALLBACK_KEEPALIVE.get("registry") is None
        finally:
            ha_mod._FALLBACK_KEEPALIVE.clear()
        # URI-mode constructions carry no db_path (server mode). Under the
        # record-only spy the stub SDK's _get_proj() raises → the fail-open
        # except returns True deterministically (the success path is
        # unreachable with a stub) — assert the exact construction record.
        assert records == [(None, "registry", None)], records


class TestOrgGraphNameRoundTrip:
    """#3543 code review (P1) — a stored graph name must round-trip to the
    SAME graph.

    `_org_namespace` returned a prefix-STRIPPED namespace for
    `_make_sdk(namespace=...)` to re-prefix. When #3543 changed the SDK's
    namespace rule from `team_{ns}` to `org_{ns}`, a stored `team_{x}` stripped
    to `x` and was re-prefixed into `org_{x}` — a different, ABSENT graph, i.e.
    an empty dump with HTTP 200, the exact #873 failure the stored-name rule
    exists to prevent. And `_graph_has_org_namespace` returning True on a
    `team_*` hit while its caller opened `org_*` minted a spurious empty graph
    — the pin-4 read-path write. Both are pinned here.
    """

    def test_stored_name_is_returned_verbatim(self):
        import tortoise.hosted_api as ha_mod

        assert ha_mod._org_graph_name({"graph_name": "team_x"}, "o1") == "team_x"
        assert ha_mod._org_graph_name({"graph_name": "org_x"}, "o1") == "org_x"
        # custom sub-graph: the full `org_{tid}_{gid}` must survive too
        assert ha_mod._org_graph_name(
            {"graph_name": "org_t1_g9"}, "o1") == "org_t1_g9"
        # fallback only when nothing is stored
        assert ha_mod._org_graph_name({}, "o1") == "org_o1"
        assert ha_mod._org_graph_name({"graph_name": None}, "o1") == "org_o1"

    def test_open_org_graph_sdk_addresses_the_listed_name(
            self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        monkeypatch.setattr(ha_mod, "_registry_existing_graphs",
                            lambda: {"org_o1", "team_o2"})
        monkeypatch.setattr(ha_mod, "_make_sdk", lambda **kw: ("sdk", kw))
        # canonical → the namespace form is preserved (embedded keepalive key
        # and every downstream sdk._namespace consumer stay identical)
        assert ha_mod._open_org_graph_sdk("o1") == ("sdk", {"namespace": "o1"})
        # legacy → the FULL name, verbatim. Opening `namespace="o2"` here
        # would resolve to `org_o2`: a different graph, minted on read.
        assert ha_mod._open_org_graph_sdk("o2") == (
            "sdk", {"graph_name": "team_o2"})
        # neither listed → None (caller keeps its inline fallback)
        assert ha_mod._open_org_graph_sdk("o3") is None
        # probe failed → also None; the caller's `or _make_sdk(namespace=)`
        # restores the fail-open read that ends in 'unavailable' markers
        monkeypatch.setattr(ha_mod, "_registry_existing_graphs", lambda: None)
        assert ha_mod._open_org_graph_sdk("o1") is None

    def test_has_org_namespace_accepts_both_and_fails_open(
            self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        monkeypatch.setattr(ha_mod, "_registry_existing_graphs",
                            lambda: {"team_o9"})
        assert ha_mod._graph_has_org_namespace("o9") is True
        monkeypatch.setattr(ha_mod, "_registry_existing_graphs",
                            lambda: {"org_o9"})
        assert ha_mod._graph_has_org_namespace("o9") is True
        monkeypatch.setattr(ha_mod, "_registry_existing_graphs",
                            lambda: set())
        assert ha_mod._graph_has_org_namespace("o9") is False
        # graph-up-unknown stays fail-open (never-raise contract, #2251)
        monkeypatch.setattr(ha_mod, "_registry_existing_graphs", lambda: None)
        assert ha_mod._graph_has_org_namespace("o9") is True


class TestResolveEmbeddedDbPath:
    """_resolve_embedded_db_path corner tests (#2251 plan tests 5)."""

    def test_unset_env_defaults_to_data(self, monkeypatch):
        import tortoise.hosted_api as ha_mod
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        import os as _os

        def _makedirs_ok(_path, **kw):
            return None  # pretend /data is writable

        monkeypatch.setattr(_os, "makedirs", _makedirs_ok)
        assert ha_mod._resolve_embedded_db_path() == "/data/tortoise.db"

    def test_env_honored_verbatim(self, monkeypatch):
        import os as _os

        import tortoise.hosted_api as ha_mod
        monkeypatch.setenv("TORTOISE_DB_PATH", "/x/y/custom.db")

        def _makedirs_ok(_path, **kw):
            return None

        monkeypatch.setattr(_os, "makedirs", _makedirs_ok)
        assert ha_mod._resolve_embedded_db_path() == "/x/y/custom.db"

    def test_env_relative_honored_verbatim_not_absified(self, monkeypatch):
        """The resolver returns the env value verbatim — a RELATIVE path
        WITH a directory component is NOT cwd-abs-ified (the deliberate
        divergence from config.resolve_db_path, which _abs()-ifies). The
        directory component is load-bearing: a bare filename has dirname("")
        → makedirs("") raises, so it would fall through to the tempdir
        fallback under a real os.makedirs; "relative/sub/custom.db" has a
        non-empty dirname, so the verbatim claim holds with or without the
        patch below."""
        import os as _os

        import tortoise.hosted_api as ha_mod
        monkeypatch.setenv("TORTOISE_DB_PATH", "relative/sub/custom.db")

        def _makedirs_ok(_path, **kw):
            return None

        monkeypatch.setattr(_os, "makedirs", _makedirs_ok)
        assert ha_mod._resolve_embedded_db_path() == "relative/sub/custom.db"

    def test_unwritable_data_falls_back_to_tempdir(self, monkeypatch):
        import os as _os

        import tortoise.hosted_api as ha_mod
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        # dirname-is-a-file: real makedirs raises FileExistsError (an OSError)
        # deterministically — no /data assumption.
        monkeypatch.setattr(_os, "makedirs", _raise_file_exists)
        result = ha_mod._resolve_embedded_db_path()
        assert os.path.dirname(result) == tempfile.gettempdir()
        assert result.endswith("tortoise.db")

    def test_empty_env_falls_back_to_tempdir(self, monkeypatch):
        import os as _os

        import tortoise.hosted_api as ha_mod
        # dirname("") == "" → makedirs("") raises FileNotFoundError (OSError).
        monkeypatch.setattr(_os, "makedirs", _raise_file_exists)
        monkeypatch.setenv("TORTOISE_DB_PATH", "")
        result = ha_mod._resolve_embedded_db_path()
        assert os.path.dirname(result) == tempfile.gettempdir()
        assert result.endswith("tortoise.db")


def _raise_file_exists(path, **kw):
    if path == "":
        raise FileNotFoundError(f"no such dir: {path!r}")
    raise FileExistsError(f"blocked: {path!r}")


class TestRegistryExistingGraphs:
    """_registry_existing_graphs probe-before-purge helper (#2251 review P2).

    The retention sweep must not purge an ABSENT org_{tid} graph (an orphan
    registry row from a partial provision) — the purge query would
    materialize an empty graph. The helper lists the server-wide existing
    graphs via the registry seam and returns None on probe failure so the
    caller skips the cycle (best-effort)."""

    def test_success_returns_set_of_graph_names(self, monkeypatch):
        """A successful probe returns the graph names as a set — the sweep
        gate then skips teams whose org_{tid} graph was never minted.

        Pinned to EMBEDDED mode: the fresh-probe-and-close shape is the
        embedded (#2251) contract. URI mode does NOT close per probe —
        `TestUriRegistryProbeConnectionReuse` pins that half (#4661)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

        class _FakeDb:
            @staticmethod
            def list_graphs():
                return ["registry_control_plane", "team_a", "team_b"]

        class _FakeProj:
            db = _FakeDb()

        closed = []

        class _Sdk:
            def _get_proj(self):
                return _FakeProj()

            def close(self):
                closed.append(True)

        monkeypatch.setattr(
            ha_mod, "_make_sdk",
            lambda namespace=None, graph_name=None: _Sdk())
        assert ha_mod._registry_existing_graphs() == {
            "registry_control_plane", "team_a", "team_b"}
        assert closed == [True], "the probe SDK must be closed"

    def test_probe_exception_returns_none(self, monkeypatch):
        """A probe failure (list_graphs raise) → None — the caller skips the
        sweep this cycle instead of purging blind (best-effort contract)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

        class _BoomProj:
            class _db:
                @staticmethod
                def list_graphs():
                    raise RuntimeError("list_graphs boom")

            db = _db()

        class _Sdk:
            def _get_proj(self):
                return _BoomProj()

            def close(self):
                return None

        monkeypatch.setattr(
            ha_mod, "_make_sdk",
            lambda namespace=None, graph_name=None: _Sdk())
        assert ha_mod._registry_existing_graphs() is None

    def test_sdk_close_runs_when_list_graphs_raises(self, monkeypatch):
        """close() runs on the exception path (finally) — no leaked probe
        handle on the embedded keepalive daemon (mirror of the site-2
        close-on-exception leak fix)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

        closed = []

        class _BoomProj:
            class _db:
                @staticmethod
                def list_graphs():
                    raise RuntimeError("boom")

            db = _db()

        class _Sdk:
            def _get_proj(self):
                return _BoomProj()

            def close(self):
                closed.append(True)

        monkeypatch.setattr(
            ha_mod, "_make_sdk",
            lambda namespace=None, graph_name=None: _Sdk())
        assert ha_mod._registry_existing_graphs() is None
        assert closed == [True], "close() must run on the exception path"


class TestUriRegistryProbeConnectionReuse:
    """#4661: in URI mode the registry probe REUSES one FalkorDB connection.

    `_registry_existing_graphs()` sits on the onboarding projection's read
    path (the MCP gate, GET /v1/onboarding/state). Pre-fix every probe built
    a fresh `_make_sdk(namespace="registry")` and closed it, so in URI mode —
    production: FalkorDB Cloud over TLS — each probe paid a TCP connect + TLS
    handshake (`ssl.create_default_context` → `load_default_certs` re-parsing
    the CA bundle) + `Is_Sentinel`'s INFO. py-spy on the live box caught the
    thread inside that handshake for seconds at a time while reads blew the
    10 s transport bound.

    The LISTING must stay live; only the CONNECTION is cached.
    """

    @staticmethod
    def _install(monkeypatch, graphs):
        """Fake `_make_sdk` recording constructions/closures.

        ``graphs`` is a MUTABLE list the fake projection reads at call time,
        so a test can prove the listing is re-read (not cached) while the
        connection is reused."""
        import tortoise.hosted_api as ha_mod

        constructed: list[dict] = []
        closed: list[bool] = []

        class _Db:
            @staticmethod
            def list_graphs():
                return list(graphs)

        class _Proj:
            db = _Db()

        class _Sdk:
            def _get_proj(self):
                return _Proj()

            def close(self):
                closed.append(True)

        def _make_sdk(*, namespace=None, graph_name=None):
            constructed.append({"namespace": namespace,
                                "graph_name": graph_name})
            return _Sdk()

        monkeypatch.setattr(ha_mod, "_make_sdk", _make_sdk)
        return constructed, closed

    def test_two_probes_construct_one_connection(self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-reuse")
        constructed, closed = self._install(monkeypatch, ["org_a"])

        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert ha_mod._registry_existing_graphs() == {"org_a"}

        assert constructed == [{"namespace": "registry",
                                "graph_name": None}], (
            f"built {len(constructed)} registry SDKs for two probes — the "
            f"per-probe connection/TLS handshake (#4661) is back")
        assert closed == [], (
            "the process-lifetime probe handle was closed between calls — "
            "the next probe then pays a new TCP+TLS handshake (#4661)")

    def test_the_listing_is_still_live(self, monkeypatch):
        """Only the CONNECTION is cached: a graph minted after the first
        probe must be visible to the next one (probe-before-purge / pin-4)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-live")
        graphs = ["org_a"]
        constructed, _closed = self._install(monkeypatch, graphs)

        assert ha_mod._registry_existing_graphs() == {"org_a"}
        graphs.append("org_b")
        assert ha_mod._registry_existing_graphs() == {"org_a", "org_b"}, (
            "the LISTING was cached — a probe answer on stale graph state "
            "would defeat probe-before-purge and the pin-4 open guard")
        assert len(constructed) == 1

    def test_a_changed_uri_rebuilds_instead_of_probing_the_old_server(
            self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/one")
        constructed, closed = self._install(monkeypatch, ["org_a"])
        ha_mod._registry_existing_graphs()

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/two")
        ha_mod._registry_existing_graphs()

        assert len(constructed) == 2, (
            "the cached handle kept addressing the OLD server after the "
            "configured URI changed")
        assert closed == [True], "the replaced handle must be closed"

    def test_probe_failure_stays_fail_open_and_reuses_the_connection(
            self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-boom")

        class _BoomProj:
            class _db:
                @staticmethod
                def list_graphs():
                    raise RuntimeError("boom")

            db = _db()

        constructed: list[str | None] = []

        class _Sdk:
            def _get_proj(self):
                return _BoomProj()

            def close(self):
                pass

        def _make_sdk(*, namespace=None, graph_name=None):
            constructed.append(namespace)
            return _Sdk()

        monkeypatch.setattr(ha_mod, "_make_sdk", _make_sdk)

        assert ha_mod._registry_existing_graphs() is None
        assert ha_mod._registry_existing_graphs() is None
        assert len(constructed) == 1, (
            "a failed `list_graphs` re-built the connection — a transient "
            "error must not cost a TLS handshake per probe")

    def test_a_failed_construction_is_not_cached(self, monkeypatch):
        """The never-raise contract survives, and a half-built handle is not
        cached: the next probe retries (a cached failed handle would make one
        outage permanent for the whole process)."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-up")
        attempts: list[str | None] = []
        closed: list[bool] = []

        class _Sdk:
            def _get_proj(self):
                raise RuntimeError("handshake failed")

            def close(self):
                closed.append(True)

        def _make_sdk(*, namespace=None, graph_name=None):
            attempts.append(namespace)
            return _Sdk()

        monkeypatch.setattr(ha_mod, "_make_sdk", _make_sdk)

        assert ha_mod._registry_existing_graphs() is None
        assert ha_mod._registry_existing_graphs() is None
        assert attempts == ["registry", "registry"], (
            "a failed construction was cached — the process never retries")
        assert closed == [True, True], (
            "a failed, un-cached handle must be closed, not leaked")

    def test_reset_closes_and_clears_the_cache(self, monkeypatch):
        """The suite's per-test isolation hook (`_reset_registry_probe_sdk`)
        must actually CLOSE the cached handle — a reset that only drops the
        reference leaks one connection per test in the docker lane."""
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-reset")
        constructed, closed = self._install(monkeypatch, ["org_a"])
        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert len(constructed) == 1 and closed == []

        ha_mod._reset_registry_probe_sdk()

        assert closed == [True], (
            "the reset dropped the cached handle WITHOUT closing it — a "
            "connection leak per test in the URI lane")
        assert ha_mod._REGISTRY_PROBE_SDK is None
        # The post-condition below guards "the tuple is never cleared" only —
        # every ordering clears it before the close, so the ORDER itself is
        # pinned by its own leg (`test_the_reset_clears_the_atomic_tuple_BEFORE_
        # the_scalars`). Stated here so a green assertion is not mistaken for an
        # order guard (round 8, P3).
        assert ha_mod._REGISTRY_PROBE_CACHE is None, (
            "the reset left the ATOMIC publication in place — the fast path reads "
            "that tuple (not the mirror) and would keep serving the handle this "
            "call just closed")
        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert len(constructed) == 2, "the reset did not clear the cache"

    def test_a_changed_path_pin_rebuilds_the_handle(self, monkeypatch):
        """#9334: the URI is NOT the probe's whole identity.

        Under the epic-#1647 redirect a construction's graph is derived from
        `sha1(session + path + graph_name)`, and the per-test fixtures re-bind
        `TORTOISE_DB_PATH` per test while the URI string stays constant. A
        URI-only cache key therefore handed the AUTH path a handle resolved
        against the PREVIOUS test's path-derived graph: `_user_memberships`
        (a fresh `_make_sdk`) found the seeded rows while
        `_org_node`/`_membership_role` (this cache) found none — the empty
        auth-path read behind `test_registry_mint_blocks_while_team_lock_held`
        and the empty `GET /v1/organizations` in
        `test_create_team_then_session_key_mint_registry`, both deterministic
        when one process ran both files. Production never rebinds the pin, so
        the extra key is inert there.
        """
        import tortoise.hosted_api as ha_mod

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@localhost:6379/probe-path")
        constructed, closed = self._install(monkeypatch, ["org_a"])

        monkeypatch.setenv("TORTOISE_DB_PATH", "/nonexistent/lane-a/t.db")
        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert len(constructed) == 1

        # SAME URI, DIFFERENT path pin -> a different derived graph.
        monkeypatch.setenv("TORTOISE_DB_PATH", "/nonexistent/lane-b/t.db")
        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert len(constructed) == 2, (
            "the cache key ignored TORTOISE_DB_PATH — the probe reused a handle "
            "derived under the previous path, i.e. the auth path reads a store "
            "the test never seeded")
        assert closed == [True], "the stale handle was dropped without closing it"

        # An UNCHANGED identity must still be reused (the fix must not defeat
        # the cache it exists to keep).
        assert ha_mod._registry_existing_graphs() == {"org_a"}
        assert len(constructed) == 2, "an unchanged identity rebuilt the handle"


class TestOnboardingProjectionSamplesTheRegistryOnce:
    """#4661: the projection probes the registry ONCE, and opens the name it
    sampled.

    `_get_onboarding_projection` needs the listing twice — once for the
    existence verdict, once to decide WHICH tenant name to open (pin 4). Each
    leg used to run its own `_registry_existing_graphs()`, so a URI-mode
    projection paid two separate connections; the owner's own increment on
    this issue: "two callers, one probe, re-probed per invocation".
    """

    def test_one_probe_and_the_open_follows_it(self, monkeypatch):
        import tortoise.hosted_api as ha_mod

        org_id = "org-4661-probe-once"
        probes: list[int] = []
        listings = [{f"team_{org_id}"}, {f"org_{org_id}"}]

        def _probe():
            probes.append(len(probes))
            # A DIFFERENT snapshot per call: the second probe lists the
            # canonical name the first did not.
            return listings[min(len(probes) - 1, len(listings) - 1)]

        opened: list[dict] = []
        closed: list[dict] = []

        class _Sdk:
            def __init__(self, handle):
                self.handle = handle

            def _get_registry(self):
                # #15816: the projection now reads `Team.auto_inject` through a
                # registry handle BEFORE it opens the org graph, so this fake
                # must model that collaborator. Without it the projection's own
                # cleanup raised `AttributeError` and the row never reached what
                # it defends. A read FAILURE is the realistic shape here (the
                # helper is fail-open), and it keeps this row about the
                # projection rather than about the auto-inject value.
                class _Reg:
                    @staticmethod
                    def query(*_a, **_kw):
                        raise RuntimeError("registry read is not under test")

                return _Reg()

            def _get_proj(self):
                return object()

            def close(self):
                closed.append(dict(self.handle))
                if self.handle["namespace"] == "registry":
                    # A release that FAILS must not escape the projection: the
                    # fail-open guard around `sdk.close()` is what swallows it.
                    raise RuntimeError("close failed")

        def _make_sdk(*, namespace=None, graph_name=None):
            handle = {"namespace": namespace, "graph_name": graph_name}
            opened.append(handle)
            return _Sdk(handle)

        monkeypatch.setattr(ha_mod, "_registry_existing_graphs", _probe)
        monkeypatch.setattr(ha_mod, "_get_onboarding_state", lambda o: {})
        monkeypatch.setattr(ha_mod, "_make_sdk", _make_sdk)
        monkeypatch.setattr(ha_mod._os, "read_onboarding_node",
                            lambda proj, org: None)

        state = ha_mod._get_onboarding_projection(org_id)

        assert probes == [0], (
            f"the projection probed the registry {len(probes)} times — the "
            f"existence verdict and the graph open must share ONE listing "
            f"(#4661)")
        # The ORG open is the one this row is about (#4661 pin 4). The registry
        # handle the #15816 `Team.auto_inject` read constructs is a different
        # question, asserted on its own below — asserting it INSIDE this list
        # pinned the incidental count of `_make_sdk` calls, not the open.
        org_opens = [h for h in opened if h["namespace"] != "registry"]
        assert org_opens == [{"namespace": None,
                              "graph_name": f"team_{org_id}"}], (
            "the projection opened a name its own existence verdict never "
            "sampled (pin 4) — pre-fix the SECOND probe decided the open")
        # #15816: ONE registry handle per projection (a second is a second
        # FalkorDB connection on the read path) and it IS released.
        assert [h for h in opened if h["namespace"] == "registry"] == [
            {"namespace": "registry", "graph_name": None}], (
            "the projection built the `Team.auto_inject` registry handle "
            "more than once — one read per fact (#15816)")
        assert {"namespace": "registry", "graph_name": None} in closed, (
            "the projection leaked the registry handle the #15816 "
            "`Team.auto_inject` read opened")
        # The node-absent path still returns FLOW defaults (the probe change
        # must not alter what the read serves). The auto-inject read failed and
        # its cleanup FAILED too, so this also pins the fail-open contract: a
        # raise out of `close()` would kill the projection here instead.
        assert state["auto_inject"] is True, (
            "a failed `Team.auto_inject` read must fail OPEN (allow), not "
            "propagate — #15816")
        assert state["fork"] is None
        assert state["completed_steps"] == []


class TestGraphHasTeamNamespaceExceptionPath:
    """Site-2 close-on-exception leak fix: the fresh SDK is closed even when
    list_graphs raises (finally), and the never-raise fail-open contract is
    preserved when the construction itself raises. Env-isolated + hermetic
    default store so a future bare-construction refactor cannot fall through
    to the real ~/.tortoise behind the monkeypatch (#2251 stray-DB guard)."""

    def test_close_runs_when_list_graphs_raises(self, monkeypatch, tmp_path):
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _pin_hermetic_default_store(monkeypatch, tmp_path)

        class _RaisingProj:
            class _db:
                @staticmethod
                def list_graphs():
                    raise RuntimeError("list_graphs boom")

            db = _db()

        closed = []

        class _Sdk:
            def _get_proj(self):
                return _RaisingProj()

            def close(self):
                closed.append(True)

        monkeypatch.setattr(
            ha_mod, "_make_sdk",
            lambda namespace=None, graph_name=None: _Sdk())
        assert ha_mod._graph_has_org_namespace("team-leak") is True
        assert closed == [True], "close() must run on the exception path"

    def test_construction_raise_keeps_fail_open(self, monkeypatch, tmp_path):
        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        _pin_hermetic_default_store(monkeypatch, tmp_path)

        def _boom(namespace=None, graph_name=None):
            raise RuntimeError("embedded store busy")

        monkeypatch.setattr(ha_mod, "_make_sdk", _boom)
        assert ha_mod._graph_has_org_namespace("team-busy") is True


class TestSupabaseLaneV2AcceptErrorShape:
    """W7 merge review P2 (supabase lane): the v2 mismatch accept's OTP
    reject must return the DOCUMENTED invite_otp_invalid dict shape on the
    supabase lane too — the seam's reachable wrong-code message is
    "Invalid or expired verification code" (lowercase "verification"), and
    a case-sensitive matcher on the capital-V defense-branch text missed it,
    so a supabase-hosted wrong code fell through to a plain-string 403
    (diverging from the registry lane's dict, which the HTTP fusion tests
    pin). Registry-lane coverage exists in test_invite_fusion_http.py; the
    supabase lane had none — this pins the mapping directly."""

    def test_wrong_code_maps_to_invite_otp_invalid_dict(self, monkeypatch):
        """Drive _accept_mismatch_v2 in supabase mode with a seam that
        raises the reachable lowercase-message InvitationError — the handler
        must translate it to the documented {error_code: invite_otp_invalid}
        HTTP 403 dict (not a plain-string detail)."""
        import asyncio

        import tortoise.supabase_control as sc_mod
        from tortoise.hosted_api import _accept_mismatch_v2
        from tortoise.supabase_control import InvitationError

        def _sb_accept_v2_stub(*args, **kwargs):
            # the REACHABLE supabase OTP reject (lowercase "verification")
            raise InvitationError("Invalid or expired verification code",
                                  status=403)

        async def _run():
            return await _accept_mismatch_v2(
                {"path": "fuse", "otp": "000000",
                 "token": "tok-race"},
                request=None,  # error path never touches request
                user={"user_id": _U2, "email": "alice@example.com"},
                invite={"email": "bob@example.com", "token": "tok-race"})

        # _accept_mismatch_v2 binds _sb_accept_v2 / get_control_plane /
        # is_supabase_enabled lazily from tortoise.supabase_control at call
        # time — patch the SOURCE module, not ha_mod.
        monkeypatch.setattr(sc_mod, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(sc_mod, "get_control_plane",
                            lambda: object())
        monkeypatch.setattr(sc_mod, "invitation_accept", _sb_accept_v2_stub)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as ei:
            asyncio.run(_run())
        assert ei.value.status_code == 403
        detail = ei.value.detail
        assert isinstance(detail, dict), (
            f"supabase-lane OTP reject must be the dict shape, got: {detail!r}")
        assert detail["error_code"] == "invite_otp_invalid"
        assert "verification code" in detail["message"].lower()

    def test_code_required_defense_branch_also_dict(self, monkeypatch):
        """The seam's other OTP 403 (capital-V "Verification code required"
        defense-in-depth text) maps to the same dict shape — case-insensitive
        matcher covers both messages."""
        import asyncio

        import tortoise.supabase_control as sc_mod
        from tortoise.hosted_api import _accept_mismatch_v2
        from tortoise.supabase_control import InvitationError

        def _sb_accept_v2_stub(*args, **kwargs):
            raise InvitationError(
                "Verification code required to accept on a mismatched email",
                status=403)

        async def _run():
            return await _accept_mismatch_v2(
                {"path": "fuse", "otp": "000000",
                 "token": "tok-race"},
                request=None,
                user={"user_id": _U2, "email": "alice@example.com"},
                invite={"email": "bob@example.com", "token": "tok-race"})

        monkeypatch.setattr(sc_mod, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(sc_mod, "get_control_plane",
                            lambda: object())
        monkeypatch.setattr(sc_mod, "invitation_accept", _sb_accept_v2_stub)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as ei:
            asyncio.run(_run())
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "invite_otp_invalid"


# ═══════════════════════════════════════════════════════════════════════════
# #2600 Phase 1 Task 4 — REST boundary pin: forged actor claims in a raw JSON
# body are SILENTLY DROPPED (Pydantic extra="ignore" on CreatePointRequest —
# verified the model has NO model_config → v2 default extra="ignore"). The
# store never gains the forged key and the response is 2xx, never 422.

class TestCreatePointForgedActorSilentlyDropped:
    """E2E-3 negative (REST leg, no model_config change)."""

    def test_forged_actor_field_dropped_not_rejected(self, client):
        """A raw JSON body carrying top-level actor keys → 2xx (never a 422);
        the forged keys never reach the store; the point is created normally."""
        import tortoise.hosted_api as ha_mod
        r = client.post("/v1/points", json={
            "content": "forged actor boundary pin",
            "kind": "statement",
            # forged top-level claims — Pydantic extra="ignore" drops them
            "actor_user_id": "forged-actor-0000",
            "owner": "forged-owner",
        })
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) RETURN p.actor_user_id, p.owner",
            params={"id": pid}).result_set
        assert rows and list(rows[0]) == [None, None], \
            f"forged fields must never reach the store: {rows}"

    def test_forged_actor_field_absent_still_creates(self, client):
        """Control: without the forged fields the request shape is unchanged
        (2xx + point present) — the drop is additive."""
        import tortoise.hosted_api as ha_mod
        r = client.post("/v1/points", json={
            "content": "clean boundary control",
            "kind": "statement",
        })
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        sdk = ha_mod._make_sdk(namespace=TEST_ORG_ID)
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) RETURN count(p)",
            params={"id": pid}).result_set
        assert rows and rows[0][0] == 1, rows


# ═══════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 5) — list_sessions/get_session_detail actor read path.
# These are real-auth REGISTRY-lane tests (docker CP; minted tt_ keys — no
# DI override). The registry lane carries NO membership email seam, so the
# actor display contract here is RAW-ID-ONLY (email never appears on the
# docker lane — the supabase email branch is pinned in
# TestActorDisplayMap2600 directly against the shared helper + a
# FakeControlPlane). Where a session must carry an actor, it is seeded
# DIRECTLY in the team data graph namespace (Session + CONTAINS decision
# Point) — the read surface does not care how the actor landed.

class TestSessionActorReadPath2600:
    """Read path: rows expose actor_user_id + harness + actor_display
    (raw id on the registry lane); ?actor_user_id filter excludes legacy
    null-actor rows; malformed filter → 422; value-level r[0..5] mapping
    regression; one _actor_display_map call per request, zero when every
    row is legacy."""

    def _data_sdk(self, org_id: str):
        import tortoise.hosted_api as ha_mod
        return ha_mod._make_sdk(namespace=org_id)

    def _setup(self, tmp_path, tag: str):
        """Temp registry + seeded pro team + real-auth TestClient. Returns
        (sdk, org_id, client, proj) with a FRESH team per call."""
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, f"rd_{tag}.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = f"team-2600-rd-{tag}"
        _seed_team_graphs(sdk, tid, "pro", None)
        proj = self._data_sdk(tid)._get_proj()
        try:
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                yield sdk, tid, tc, proj
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)

    def _seed_session(self, proj, sid: str, *, actor: str | None,
                      created_at: str, turn_count: int = 1,
                      harness: str | None = None,
                      with_claim: bool = False) -> None:
        """Seed a Session (+ optional CONTAINS decision Point for the
        extracted count) directly in the team data graph."""
        sets = f"created_at:$now, turn_count:$tc, is_episodic:true" \
               f"{', actor_user_id:$uid' if actor else ''}" \
               f"{', harness:$har' if harness else ''}"
        params: dict = {"sid": sid, "now": created_at, "tc": turn_count}
        if actor:
            params["uid"] = actor
        if harness:
            params["har"] = harness
        if with_claim:
            pid = f"{sid}_c0"
            proj.g.query(
                f"CREATE (s:Session {{id:$sid, {sets}}})"
                "-[:CONTAINS]->(p:Point {id:$pid, pointKind:'decision', "
                "is_episodic:true})",
                params={**params, "pid": pid})
        else:
            proj.g.query(
                f"CREATE (s:Session {{id:$sid, {sets}}})", params=params)

    def test_list_value_level_regression_all_six_bindings(self, tmp_path):
        """Seed an attributed session with KNOWN created_at/turn_count/
        harness + one decision claim and a legacy null-actor session; GET
        /v1/sessions; assert id/created_at/turns/extracted/actor_user_id/
        harness all equal the graph on the SAME row dict (catches an
        off-by-N RETURN reshuffle) + actor_display == raw id (registry)."""
        gen = self._setup(tmp_path, "vreg")
        sdk, tid, tc, proj = next(gen)
        try:
            now = "2026-09-09T12:00:00.000000+00:00"
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            self._seed_session(proj, "s-rd-vreg-a", actor=_2600_UUID_A,
                               created_at=now, turn_count=2,
                               harness="claude", with_claim=True)
            self._seed_session(proj, "s-rd-vreg-leg", actor=None,
                               created_at="2026-09-09T11:00:00.000000+00:00",
                               turn_count=1)
            r = tc.get("/v1/sessions", headers=h)
            assert r.status_code == 200, r.text
            rows = {s["id"]: s for s in r.json()["sessions"]}
            a = rows["s-rd-vreg-a"]
            assert a["created_at"] == now
            assert a["turns"] == 2
            assert a["extracted"] == 1
            assert a["actor_user_id"] == _2600_UUID_A
            assert a["harness"] == "claude"
            # registry lane: raw-id display, never an email
            assert a["actor_display"] == _2600_UUID_A
            leg = rows["s-rd-vreg-leg"]
            assert leg["actor_user_id"] is None
            assert leg["actor_display"] is None
            assert leg["harness"] is None
            assert leg["turns"] == 1 and leg["extracted"] == 0
        finally:
            gen.close()

    def test_filter_returns_only_that_actor_and_excludes_legacy(
            self, tmp_path):
        gen = self._setup(tmp_path, "filt")
        sdk, tid, tc, proj = next(gen)
        try:
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            self._seed_session(proj, "s-rd-fil-a", actor=_2600_UUID_A,
                               created_at="2026-09-09T12:00:00.000000+00:00")
            self._seed_session(proj, "s-rd-fil-b", actor=_2600_UUID_B,
                               created_at="2026-09-09T13:00:00.000000+00:00")
            self._seed_session(proj, "s-rd-fil-leg", actor=None,
                               created_at="2026-09-09T14:00:00.000000+00:00")
            r = tc.get("/v1/sessions", headers=h,
                       params={"actor_user_id": _2600_UUID_A})
            assert r.status_code == 200, r.text
            got = {s["id"] for s in r.json()["sessions"]}
            assert got == {"s-rd-fil-a"}, got
            # a legacy null-actor session NEVER appears under any filter
            assert "s-rd-fil-leg" not in got
            # other UUID → empty
            r2 = tc.get("/v1/sessions", headers=h,
                        params={"actor_user_id":
                                "33333333-3333-4333-8333-333333333333"})
            assert r2.status_code == 200 and r2.json()["sessions"] == [], r2.text
        finally:
            gen.close()

    def test_filter_malformed_422(self, tmp_path):
        gen = self._setup(tmp_path, "badf")
        sdk, tid, tc, _proj = next(gen)
        try:
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            for bad in ("email@example.com", "api", "garbage",
                        "urn:uuid:11111111-1111-4111-8111-111111111111"):
                r = tc.get("/v1/sessions", headers=h,
                           params={"actor_user_id": bad})
                assert r.status_code == 422, (bad, r.text)
        finally:
            gen.close()

    def test_display_resolution_called_once_per_request(self, tmp_path,
                                                       monkeypatch):
        """3 sessions with DISTINCT actors → the membership fetch
        (_actor_display_map) is called EXACTLY ONCE per list request (never
        per row)."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup(tmp_path, "once")
        sdk, tid, tc, proj = next(gen)
        try:
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            third = "33333333-3333-4333-8333-333333333333"
            calls: list[list[str]] = []
            _orig = ha_mod._actor_display_map

            def _spy(actor_ids, org_id):
                calls.append(list(actor_ids))
                return _orig(actor_ids, org_id)

            monkeypatch.setattr(ha_mod, "_actor_display_map", _spy)
            for i, uid in enumerate((_2600_UUID_A, _2600_UUID_B, third)):
                self._seed_session(proj, f"s-rd-once-{i}", actor=uid,
                                   created_at=f"2026-09-09T1{i}:00:00.000000+00:00")
            r = tc.get("/v1/sessions", headers=h)
            assert r.status_code == 200, r.text
            assert len(calls) == 1, f"expected ONE display fetch, got {len(calls)}"
            assert set(calls[0]) == {_2600_UUID_A, _2600_UUID_B, third}, calls
        finally:
            gen.close()

    def test_legacy_all_null_suppresses_display_fetch(self, tmp_path,
                                                      monkeypatch):
        """All rows null-actor (the universal legacy state at ship time) →
        the display helper is NOT fired at all; response stays 200 with
        actor_display: null (the any-actor gate in the shared helper)."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup(tmp_path, "legall")
        sdk, tid, tc, proj = next(gen)
        try:
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            calls = []
            _orig = ha_mod._actor_display_map
            monkeypatch.setattr(
                ha_mod, "_actor_display_map",
                lambda actor_ids, org_id: (
                    calls.append(list(actor_ids)), _orig(actor_ids, org_id))[1])
            for i in range(2):
                self._seed_session(proj, f"s-rd-legall-{i}", actor=None,
                                   created_at=f"2026-09-09T1{i}:00:00.000000+00:00")
            r = tc.get("/v1/sessions", headers=h)
            assert r.status_code == 200, r.text
            # the any-actor gate lives at the CALLER too: a legacy-only row
            # set never invokes the display helper (never a CP fetch)
            assert calls == [], calls
            for s in r.json()["sessions"]:
                assert s["actor_display"] is None
        finally:
            gen.close()

    def test_detail_carries_actor_and_display(self, tmp_path, monkeypatch):
        """get_session_detail: attributed session carries actor_user_id +
        harness + actor_display (raw id on registry); the shared display
        helper is called exactly once (never N) — and NOT called at all on
        a null-actor detail."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup(tmp_path, "det")
        sdk, tid, tc, proj = next(gen)
        try:
            key = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {key['api_key']}"}
            now = "2026-09-09T12:00:00.000000+00:00"
            self._seed_session(proj, "s-rd-det-a", actor=_2600_UUID_A,
                               created_at=now, turn_count=2, harness="pi",
                               with_claim=True)
            self._seed_session(proj, "s-rd-det-leg", actor=None,
                               created_at="2026-09-09T11:00:00.000000+00:00")
            calls = []
            _orig = ha_mod._actor_display_map
            monkeypatch.setattr(
                ha_mod, "_actor_display_map",
                lambda actor_ids, org_id: (
                    calls.append(list(actor_ids)), _orig(actor_ids, org_id))[1])
            ra = tc.get("/v1/sessions/s-rd-det-a", headers=h)
            assert ra.status_code == 200, ra.text
            body = ra.json()
            assert body["actor_user_id"] == _2600_UUID_A
            assert body["harness"] == "pi"
            assert body["actor_display"] == _2600_UUID_A
            assert body["turns"] == 2 and body["extracted"] == 1
            # attributed detail → helper called ONCE with that actor
            assert calls == [[_2600_UUID_A]], calls
            calls.clear()
            rl = tc.get("/v1/sessions/s-rd-det-leg", headers=h)
            assert rl.status_code == 200, rl.text
            assert rl.json()["actor_user_id"] is None
            assert rl.json()["actor_display"] is None
            # null-actor detail → helper NOT called (any-actor gate)
            assert calls == [], calls
        finally:
            gen.close()

    def test_list_explain_index_seek_on_actor_filter(self, tmp_path):
        """E2E-8 EXPLAIN bound: the actor-filtered read is a Node By Index
        Scan on Session.actor_user_id (never an All Node Scan). FILTER-FIRST
        probe shape (no ORDER BY — a tiny graph could otherwise
        label-scan+sort). Literal-inlined predicate (in-repo EXPLAIN
        convention — test_indexes.py)."""
        gen = self._setup(tmp_path, "explain")
        _sdk, _tid, _tc, proj = next(gen)
        try:
            self._seed_session(proj, "s-rd-exp-a", actor=_2600_UUID_A,
                               created_at="2026-09-09T12:00:00.000000+00:00")
            self._seed_session(proj, "s-rd-exp-leg", actor=None,
                               created_at="2026-09-09T11:00:00.000000+00:00")
            plan = str(proj.g.explain(
                "MATCH (s:Session {actor_user_id:'" + _2600_UUID_A +
                "'}) RETURN s.id"))
            assert "Node By Index Scan" in plan, plan
            assert "All Node Scan" not in plan, plan
            # REAL-QUERY drift pin: the parameterized list shape with the
            # actor filter substituted (OPTIONAL MATCH + ORDER BY + LIMIT
            # intact) — the actor predicate still plans as an index seek
            # (the sort rides above it; on a tiny seeded graph the planner
            # does not demote the seek).
            real = str(proj.g.explain(
                "MATCH (s:Session) WHERE s.actor_user_id = '" + _2600_UUID_A +
                "' OPTIONAL MATCH (s)-[:CONTAINS]->(p:Point) "
                # #3555: the literal must track the real query, or this pin
                # stops pinning the shape that ships.
                "WHERE (p.pointKind IS NULL OR p.pointKind <> 'event') "
                "RETURN s.id, s.created_at, s.turn_count, count(p), "
                "s.actor_user_id, s.harness "
                "ORDER BY s.created_at DESC LIMIT 50"))
            assert "Node By Index Scan" in real, real
            assert "All Node Scan" not in real, real
        finally:
            gen.close()

    def test_graph_bound_key_never_resolves_member_email(self, tmp_path,
                                                       monkeypatch):
        """#2664 code-review P2 #3: graph-bound keys (team dict carries
        graph_id) must NOT resolve member emails (PII over-read) —
        list_sessions falls back to the raw actor_user_id and never fires
        _actor_display_map. The registry lane has no email seam, so the
        spy call-count is the discriminator: team-wide key → 1 fetch,
        graph-bound key → 0."""
        import tortoise.hosted_api as ha_mod
        from tortoise.auth import hash_api_key
        gen = self._setup(tmp_path, "gateg")
        sdk, tid, tc, proj = next(gen)
        try:
            # seed one attributed session in the team default graph
            self._seed_session(proj, "s-gate-2600", actor=_2600_UUID_A,
                               created_at="2026-09-09T12:00:00.000000+00:00")
            # graph-bound key: registry APIKey with graph_id set + a Graph
            # node whose namespace == the team default graph (bound default).
            gid = "g_gate2600000000000000000000000"
            gtoken = "tk_gatebound_26000000001"
            sdk._get_registry().query(
                "CREATE (k:APIKey {id:$kid, org_id:$tid, key_hash:$kh, "
                "key_prefix:$kp, created_by:$cb, graph_id:$gid, "
                "scopes:['graphs:read'], created_via:'provisioned'})",
                params={"kid": "k-gate2600", "tid": tid,
                        "kh": hash_api_key(gtoken),
                        "kp": gtoken[:10], "cb": _2600_UUID_A,
                        "gid": gid})
            sdk._get_registry().query(
                "CREATE (g:Graph {id:$gid, org_id:$tid, name:'default', "
                "kind:'default', namespace:$ns})",
                params={"gid": gid, "tid": tid,
                        "ns": f"org_{tid}"})
            calls: list[list[str]] = []
            _orig = ha_mod._actor_display_map

            def _spy(actor_ids, org_id_arg):
                calls.append(list(actor_ids))
                return _orig(actor_ids, org_id_arg)

            monkeypatch.setattr(ha_mod, "_actor_display_map", _spy)
            # graph-bound key → list_sessions must NOT fire the email lookup
            hg = {"Authorization": f"Bearer {gtoken}"}
            rg = tc.get("/v1/sessions", headers=hg)
            assert rg.status_code == 200, rg.text[:300]
            row = rg.json()["sessions"][0]
            assert row["actor_user_id"] == _2600_UUID_A, row
            assert row["actor_display"] == _2600_UUID_A, row  # raw-id fallback
            assert calls == [], f"graph-bound key must NOT resolve emails: {calls}"
            # team-wide key (same team graph) → the email lookup fires once
            key = sdk._apikey_create(tid, _2600_UUID_A)
            ht = {"Authorization": f"Bearer {key['api_key']}"}
            rt = tc.get("/v1/sessions", headers=ht)
            assert rt.status_code == 200, rt.text[:300]
            assert len(calls) == 1, f"team-wide key should fire ONE fetch, got {calls}"
        finally:
            gen.close()


class TestActorDisplayMap2600:
    """Direct unit coverage of the SHARED _actor_display_map helper — the
    registry-lane HTTP tests above exercise only the raw-id branch (docker
    CP has no membership email). These pin the SUPABASE email seam against
    FakeControlPlane rows of the REAL org_members output shape, the
    any-actor gate, and full fail-soft — without an HTTP round trip."""

    def test_registry_lane_returns_empty(self, monkeypatch):
        """is_supabase_enabled() False (registry CP / no creds) → {} always
        (no email seam for members) → caller falls back to raw id."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        monkeypatch.setattr(sc_mod, "is_supabase_enabled", lambda: False)
        assert ha_mod._actor_display_map([_2600_UUID_A], "team-x") == {}

    def test_empty_actor_ids_never_touches_cp(self, monkeypatch):
        """The any-actor gate: [] returns BEFORE any CP read (all-legacy row
        sets never fire the fetch)."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        boom = RuntimeError("CP must not be touched for []")
        monkeypatch.setattr(sc_mod, "is_supabase_enabled",
                            lambda: (_ for _ in ()).throw(boom))
        assert ha_mod._actor_display_map([], "team-x") == {}

    def test_supabase_email_seam_real_shape(self, monkeypatch):
        """FakeControlPlane rows of the REAL org_members output shape:
        accepted-invite ACTIVE row that retained invited_email → email
        shown; active row WITHOUT invited_email → not in map (raw id);
        invite-pending row (user_id None) → filtered (raw id); unknown id →
        not in map (raw id)."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        from tests.fake_control_plane import FakeControlPlane
        fake = FakeControlPlane()
        fake.seed("org_memberships", [
            {"org_id": "team-x", "user_id": _2600_UUID_A, "identity": None,
             "role": "owner", "status": "active",
             "invited_email": "ada@example.com"},
            {"org_id": "team-x", "user_id": _2600_UUID_B, "identity": None,
             "role": "member", "status": "active", "invited_email": None},
            {"org_id": "team-x", "user_id": None, "identity": "anon-1",
             "role": "agent", "status": "invited",
             "invited_email": "pending@example.com"},
        ])
        monkeypatch.setattr(sc_mod, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(sc_mod, "get_control_plane", lambda: fake)
        got = ha_mod._actor_display_map(
            [_2600_UUID_A, _2600_UUID_B,
             "33333333-3333-4333-8333-333333333333"], "team-x")
        assert got == {_2600_UUID_A: "ada@example.com"}, got
        # B (no email) + unknown id absent → caller falls back to raw id

    def test_fail_soft_members_fetch_raising(self, monkeypatch):
        """org_members raising (CP outage) → {} (never a doomed call, never
        a 500) → caller falls back to raw id."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        monkeypatch.setattr(sc_mod, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(sc_mod, "get_control_plane",
                            lambda: (_ for _ in ()).throw(RuntimeError("cp down")))
        assert ha_mod._actor_display_map([_2600_UUID_A], "team-x") == {}

    def test_fail_soft_supabase_disabled_raise(self, monkeypatch):
        """is_supabase_enabled itself raising (env flip mid-flight) → {}."""
        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        monkeypatch.setattr(
            sc_mod, "is_supabase_enabled",
            lambda: (_ for _ in ()).throw(RuntimeError("mode flip")))
        assert ha_mod._actor_display_map([_2600_UUID_A], "team-x") == {}


# ═══════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 6) — E2E-4 lane matrix (b1 supabase / b2 registry),
# E2E-3 REST attribution negative + E2E-6 REST revocation. All drive the
# REAL auth faces (minted keys with UUID creators / supabase api_keys rows)
# — never the DI override (an override dict bypasses the registry/supabase
# created_by → actor_user_id alias + _data_sdk ContextVar set, so a
# DI-seam write would be actor-less for the wrong reason).

class TestRestAttributionE2E2600:
    """REST create_point via a REAL member-minted key → the :GraphEvent
    PointAdded payload carries the key's server-resolved actor; a forged
    actor claim in the raw JSON body is silently dropped (Pydantic
    extra="ignore") — never stored, never a 422 (E2E-3 negative REST leg)."""

    def _graph_point_added(self, org_id: str):
        """Read :GraphEvent PointAdded payloads from the team data graph."""
        import json

        import tortoise.hosted_api as ha_mod
        sdk = ha_mod._make_sdk(namespace=org_id)
        rows = sdk._get_proj().g.query(
            "MATCH (e:GraphEvent {type:'PointAdded'}) RETURN e.payload "
            "ORDER BY e.seq").result_set
        return [json.loads(r[0]) for r in rows]

    def test_b2_registry_key_create_point_carries_actor(self, tmp_path):
        """Registry CP: key minted with created_by=<uuidA> → REST
        create_point → GraphEvent PointAdded payload actor == uuidA; a
        forged actor_user_id in the raw body is dropped (2xx, node clean)."""
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, "e24b2.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = "team-2600-e24b2"
        _seed_team_graphs(sdk, tid, "pro", None)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {keyA['api_key']}"}
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                r = tc.post("/v1/points", headers=h, json={
                    "content": "b2 registry attributed point"})
                assert r.status_code == 200, r.text
                pid = r.json()["id"]
                # forged claim in the raw body — silently dropped, 2xx
                r2 = tc.post("/v1/points", headers=h, json={
                    "content": "b2 forged body point",
                    "actor_user_id": "forged-actor-xyz"})
                assert r2.status_code == 200, r2.text
                forged_pid = r2.json()["id"]
            adds = self._graph_point_added(tid)
            assert adds, "PointAdded events must exist on the team graph"
            by_id = {a["id"]: a for a in adds}
            assert by_id[pid]["actor_user_id"] == _2600_UUID_A, by_id[pid]
            # the forged write still carries the SERVER-resolved actor (never
            # the forged value — E2E-3: stored actor == server actor)
            assert by_id[forged_pid]["actor_user_id"] == _2600_UUID_A, \
                by_id[forged_pid]
            # node never carries the forged key
            proj = ha_mod._make_sdk(namespace=tid)._get_proj()
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) RETURN p.actor_user_id",
                params={"id": forged_pid}).result_set
            assert rows and rows[0][0] is None, \
                f"forged key must never reach the node: {rows}"
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)

    def test_b1_supabase_key_create_point_carries_actor(self, tmp_path,
                                                        monkeypatch):
        """Supabase CP (FakeControlPlane): api_keys.created_by=<uuidA> →
        REST create_point → GraphEvent PointAdded actor == uuidA; forged
        body claim silently dropped. Real tt_ key auth (no DI override)."""
        import uuid as _uuid

        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        from tests.fake_control_plane import FakeControlPlane
        from tests.test_supabase_control import FREE_TEAM, _membership_row
        from tortoise.auth import lookup_hash as _lh

        db_path = os.path.join(tmp_path, "e24b1.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://e24b1.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-e24b1")
        fake = FakeControlPlane({
            "organizations": [], "api_keys": [], "org_memberships": [],
            "invitations": [],
        })
        fake.seed("organizations", [dict(FREE_TEAM)])
        fake.seed("org_memberships",
                  [_membership_row(user_id=_2600_UUID_A,
                                   org_id="team-free-001")])
        token = "tt_" + _uuid.uuid4().hex
        fake.seed("api_keys", [{
            "id": "k-e24b1", "org_id": "team-free-001",
            "lookup_hash": _lh(token), "key_prefix": token[:10],
            "created_via": "provisioned", "created_by": _2600_UUID_A,
            "created_at": "2026-09-02T00:00:00Z", "revoked_at": None,
            "expires_at": None, "graph_id": None, "scopes": [],
            "created_by_key_id": None, "delegation_depth": None,
        }])
        monkeypatch.setattr(sc_mod, "get_control_plane", lambda: fake)
        try:
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                h = {"Authorization": f"Bearer {token}"}
                r = tc.post("/v1/points", headers=h, json={
                    "content": "b1 supabase attributed point"})
                assert r.status_code == 200, r.text
                pid = r.json()["id"]
                r2 = tc.post("/v1/points", headers=h, json={
                    "content": "b1 forged body point",
                    "owner": "forged-owner"})
                assert r2.status_code == 200, r2.text
                forged_pid = r2.json()["id"]
            adds = self._graph_point_added("team-free-001")
            by_id = {a["id"]: a for a in adds}
            assert by_id[pid]["actor_user_id"] == _2600_UUID_A, by_id[pid]
            assert by_id[forged_pid]["actor_user_id"] == _2600_UUID_A, \
                by_id[forged_pid]
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
            monkeypatch.delenv("SUPABASE_URL", raising=False)
            monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
            _restore_tortoise_sdk_init(_orig)

    def test_e26_revoke_rest_write_401_keeps_prior_actor(self, tmp_path):
        """E2E-6 (REST lane): revoke the key → subsequent REST writes 401 →
        no orphaned attribution; the PRE-revocation PointAdded event keeps
        its actor (the event store is not touched by revocation)."""
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, "e26.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = "team-2600-e26"
        _seed_team_graphs(sdk, tid, "pro", None)
        try:
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            h = {"Authorization": f"Bearer {keyA['api_key']}"}
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                # pre-revocation write → PointAdded with actor
                r = tc.post("/v1/points", headers=h, json={
                    "content": "pre-revoke attributed write"})
                assert r.status_code == 200, r.text
                # revoke keyA via a SECOND owner key (session lane is
                # unavailable on the registry CP docker face — key-auth
                # revoke requires keys:manage, owner class passes)
                keyB = sdk._apikey_create(tid, _2600_UUID_B)
                hB = {"Authorization": f"Bearer {keyB['api_key']}"}
                kid = keyA["id"]
                rr = tc.delete(f"/v1/team/keys/{kid}", headers=hB)
                assert rr.status_code == 200, rr.text
                # post-revoke write → 401 (key resolved per request; no
                # cache on the REST lane)
                r2 = tc.post("/v1/points", headers=h, json={
                    "content": "post-revoke must 401"})
                assert r2.status_code == 401, r2.text
            # pre-revocation event keeps its actor
            adds = self._graph_point_added(tid)
            assert adds and all(
                a.get("actor_user_id") == _2600_UUID_A for a in adds), adds
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)


# ═══════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 6, Step 2) — E2E-5 dedup keeps BOTH actors (REAL
# hosted auth faces). POST /v1/sessions is key-only; two members =
# registry-seeded keys with distinct UUID creators authenticated through the
# REAL registry auth face (sdk._apikey_create — NOT the DI override seam).
# A FRESH PRIVATE team per test (final-verification P1: the mock v2 seam
# mints a suite-wide constant claim, so a shared team namespace would make
# A's own capture dedup-hit a pre-existing canonical — red for the wrong
# reason). Assert: per-session actor via direct graph read + list read-back;
# the shared claim has exactly ONE PointAdded GraphEvent (A's — B's
# identical write returns the canonical and emits nothing).

class TestE2E5TwoActorDedup2600:
    def _data_sdk(self, org_id: str):
        import tortoise.hosted_api as ha_mod
        return ha_mod._make_sdk(namespace=org_id)

    def _setup(self, tmp_path, tag: str):
        import tortoise.hosted_api as ha_mod
        db_path = os.path.join(tmp_path, f"e25_{tag}.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        sdk = ha_mod._make_sdk(namespace="registry")
        tid = f"team-2600-e25-{tag}"
        _seed_team_graphs(sdk, tid, "pro", None)
        try:
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                yield sdk, tid, tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            _restore_tortoise_sdk_init(_orig)

    def _session_actor(self, org_id: str, session_id: str):
        rows = self._data_sdk(org_id)._get_proj().g.query(
            "MATCH (s:Session {id:$sid}) RETURN s.actor_user_id",
            params={"sid": session_id}).result_set
        return rows[0][0] if rows else None

    def _point_added_events(self, org_id: str):
        import json
        rows = self._data_sdk(org_id)._get_proj().g.query(
            "MATCH (e:GraphEvent {type:'PointAdded'}) RETURN e.payload "
            "ORDER BY e.seq").result_set
        return [json.loads(r[0]) for r in rows]

    def test_two_members_shared_claim_keeps_both_actors(self, tmp_path):
        """A captures session_A (claim minted, DEDUP_NEW) → B captures
        session_B with the SAME conversation (dedup-hit canonical, no new
        PointAdded). Session_A.actor == A, Session_B.actor == B; exactly
        ONE PointAdded GraphEvent for the shared claim content_hash — A's
        (B emits nothing)."""
        gen = self._setup(tmp_path, "dedup")
        sdk, tid, tc = next(gen)
        try:
            # freshness precondition: zero Points on this FRESH team
            proj = self._data_sdk(tid)._get_proj()
            pre = proj.g.query("MATCH (p:Point) RETURN count(p)").result_set
            assert pre and pre[0][0] == 0, pre
            keyA = sdk._apikey_create(tid, _2600_UUID_A)
            keyB = sdk._apikey_create(tid, _2600_UUID_B)
            hA = {"Authorization": f"Bearer {keyA['api_key']}"}
            hB = {"Authorization": f"Bearer {keyB['api_key']}"}
            # the conversation the mock v2 seam deterministically turns into
            # the suite-wide constant claim (dedup-keyed by content_hash)
            conv = [
                {"role": "user", "content": "we should invest in the strategy."},
                {"role": "assistant", "content": "agreed — durable."},
            ]
            r1 = tc.post("/v1/sessions", headers=hA, json={
                "conversation": conv, "session_id": "e25-2600-a"})
            assert r1.status_code == 200, r1.text[:300]
            b1 = r1.json()
            r2 = tc.post("/v1/sessions", headers=hB, json={
                "conversation": conv, "session_id": "e25-2600-b"})
            assert r2.status_code == 200, r2.text[:300]
            # per-session actor (deterministic, unconditional)
            assert self._session_actor(tid, "e25-2600-a") == _2600_UUID_A
            assert self._session_actor(tid, "e25-2600-b") == _2600_UUID_B
            # B's capture dedup-hit the canonical claim(s) — zero net-new
            # PointAdded events beyond A's (the seam mints the same claims
            # for the same conversation; B's writes return canonicals)
            adds = self._point_added_events(tid)
            if b1.get("points"):
                # event leg fires (mock seam determinism) → assert the
                # two-actor dedup negative: no PointAdded carries B
                assert adds, "seam minted claims, so PointAdded must exist"
                assert all(a.get("actor_user_id") != _2600_UUID_B for a in adds), \
                    f"B's dedup-hit must not mint PointAdded events: {adds}"
                assert any(a.get("actor_user_id") == _2600_UUID_A
                           for a in adds), adds
                # exactly as many PointAdded as net-new claims (no dup)
                assert len(adds) == len(b1["points"]), \
                    f"PointAdded count must equal A's net-new claims: {adds}"
            # list read-back (Task 5 surface) exposes both actors
            keyA_r = tc.get("/v1/sessions", headers=hA).json()["sessions"]
            by_sid = {s["id"]: s for s in keyA_r}
            assert by_sid["e25-2600-a"]["actor_user_id"] == _2600_UUID_A, by_sid
            assert by_sid["e25-2600-b"]["actor_user_id"] == _2600_UUID_B, by_sid
        finally:
            gen.close()


# ═══════════════════════════════════════════════════════════════════════════
# #2600 (Phase 1, Task 6, Step 3) — E2E-10 read-path attribution display,
# ENDPOINT-PINNED on the SUPABASE lane (the registry lane is raw-id-only;
# the email case is structurally impossible there). Drives list_sessions +
# get_session_detail through the REAL supabase auth face (FakeControlPlane
# + a real tt_ key minted in api_keys) and seeds Sessions directly in the
# team graph. The email seam shape is the REAL one org_members produces:
# an accepted-invite ACTIVE row that retained invited_email → email shown;
# a row without invited_email / an unknown id → raw id; legacy null-actor →
# actor_display null.

class TestE2E10ReadPathDisplaySupabase2600:
    def _setup_supabase(self, tmp_path, monkeypatch, *, members,
                        key_creator=_2600_UUID_A, org_id="team-2600-e10",
                        seed_sessions=None):
        """Supabase-mode env + FakeControlPlane (team + membership rows +
        api_keys with a UUID creator) + real-auth TestClient. Sessions are
        seeded into the team graph namespace by the CALLER-supplied
        seed_sessions(sdk) hook (so each test controls Session actor
        shapes). Returns (tid, token, tc)."""
        import uuid as _uuid

        import tortoise.hosted_api as ha_mod
        import tortoise.supabase_control as sc_mod
        from tests.fake_control_plane import FakeControlPlane
        from tortoise.auth import lookup_hash as _lh

        db_path = os.path.join(tmp_path, "e10.db")
        _orig = _patch_tortoise_sdk_init(db_path)
        os.environ["TORTOISE_DB_PATH"] = db_path
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://e10.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-e10")
        fake = FakeControlPlane({
            "organizations": [], "api_keys": [], "org_memberships": [],
            "invitations": [],
        })
        fake.seed("organizations", [{"id": org_id, "name": "E10", "tier": "pro",
                             "deleted_at": None}])
        fake.seed("org_memberships", members)
        token = "tt_" + _uuid.uuid4().hex
        fake.seed("api_keys", [{
            "id": "k-e10", "org_id": org_id,
            "lookup_hash": _lh(token), "key_prefix": token[:10],
            "created_via": "provisioned", "created_by": key_creator,
            "created_at": "2026-09-02T00:00:00Z", "revoked_at": None,
            "expires_at": None, "graph_id": None, "scopes": [],
            "created_by_key_id": None, "delegation_depth": None,
        }])
        monkeypatch.setattr(sc_mod, "get_control_plane", lambda: fake)
        try:
            with _verdict_client(ha_mod.app,
                            raise_server_exceptions=False) as tc:
                yield org_id, token, tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
            monkeypatch.delenv("SUPABASE_URL", raising=False)
            monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
            _restore_tortoise_sdk_init(_orig)

    def test_list_and_detail_show_email_for_accepted_invite_member(
            self, tmp_path, monkeypatch):
        """(i) Attributed session whose actor is an accepted-invite ACTIVE
        member that retained invited_email → actor_user_id present AND
        actor_display == the retained email on BOTH list_sessions and
        get_session_detail (endpoint-pinned)."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup_supabase(
            tmp_path, monkeypatch,
            members=[{"org_id": "team-2600-e10", "user_id": _2600_UUID_A,
                      "identity": None, "role": "owner", "status": "active",
                      "invited_email": "ada@example.com"}])
        tid, token, tc = next(gen)
        try:
            sdk = ha_mod._make_sdk(namespace=tid)
            proj = sdk._get_proj()
            proj.g.query(
                "CREATE (s:Session {id:$sid, created_at:$now, turn_count:2, "
                "actor_user_id:$uid, is_episodic:true})",
                params={"sid": "s-e10-email",
                        "now": "2026-09-09T12:00:00.000000+00:00",
                        "uid": _2600_UUID_A})
            h = {"Authorization": f"Bearer {token}"}
            rl = tc.get("/v1/sessions", headers=h)
            assert rl.status_code == 200, rl.text
            row = rl.json()["sessions"][0]
            assert row["actor_user_id"] == _2600_UUID_A
            assert row["actor_display"] == "ada@example.com", row
            rd = tc.get("/v1/sessions/s-e10-email", headers=h)
            assert rd.status_code == 200, rd.text
            assert rd.json()["actor_display"] == "ada@example.com", rd.json()
            assert rd.json()["actor_user_id"] == _2600_UUID_A, rd.json()
        finally:
            gen.close()

    def test_list_shows_raw_id_when_membership_has_no_email(self, tmp_path,
                                                            monkeypatch):
        """(ii) Attributed session whose actor's membership row has NO
        invited_email (the structurally common active-member shape) → raw
        id display, never a fabricated email."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup_supabase(
            tmp_path, monkeypatch,
            members=[{"org_id": "team-2600-e10", "user_id": _2600_UUID_B,
                      "identity": None, "role": "member", "status": "active",
                      "invited_email": None}],
            key_creator=_2600_UUID_B)
        tid, token, tc = next(gen)
        try:
            sdk = ha_mod._make_sdk(namespace=tid)
            sdk._get_proj().g.query(
                "CREATE (s:Session {id:$sid, created_at:$now, turn_count:1, "
                "actor_user_id:$uid, is_episodic:true})",
                params={"sid": "s-e10-raw",
                        "now": "2026-09-09T12:00:00.000000+00:00",
                        "uid": _2600_UUID_B})
            h = {"Authorization": f"Bearer {token}"}
            r = tc.get("/v1/sessions", headers=h)
            assert r.status_code == 200, r.text
            row = r.json()["sessions"][0]
            assert row["actor_user_id"] == _2600_UUID_B
            # no email seam → raw id (never an empty/None display)
            assert row["actor_display"] == _2600_UUID_B, row
        finally:
            gen.close()

    def test_legacy_null_actor_display_null_on_supabase_lane(self, tmp_path,
                                                             monkeypatch):
        """(iii) Legacy null-actor session → actor_user_id null →
        actor_display null on the supabase lane too (the API contract is
        lane-independent; the client renders '—')."""
        import tortoise.hosted_api as ha_mod
        gen = self._setup_supabase(
            tmp_path, monkeypatch,
            members=[{"org_id": "team-2600-e10", "user_id": _2600_UUID_A,
                      "identity": None, "role": "owner", "status": "active",
                      "invited_email": "ada@example.com"}])
        tid, token, tc = next(gen)
        try:
            sdk = ha_mod._make_sdk(namespace=tid)
            sdk._get_proj().g.query(
                "CREATE (s:Session {id:$sid, created_at:$now, turn_count:1, "
                "is_episodic:true})",
                params={"sid": "s-e10-legacy",
                        "now": "2026-09-09T12:00:00.000000+00:00"})
            h = {"Authorization": f"Bearer {token}"}
            rl = tc.get("/v1/sessions", headers=h)
            assert rl.status_code == 200, rl.text
            row = rl.json()["sessions"][0]
            assert row["actor_user_id"] is None
            assert row["actor_display"] is None, row
            rd = tc.get("/v1/sessions/s-e10-legacy", headers=h)
            assert rd.status_code == 200, rd.text
            assert rd.json()["actor_display"] is None, rd.json()
        finally:
            gen.close()


class _StubProbe:
    """Minimal ``HealthProbe`` stand-in.

    Needs ``reset()`` because the autouse probe fixture resets the three real
    coordinators at teardown (``_HEALTH_PROBE`` / ``_READY_PROBE`` /
    ``_CONTROL_PLANE_PROBE``) and cannot tell that this one was swapped in.
    """

    def __init__(self, result=None, exc: Exception | None = None):
        self.result = result if result is not None else {
            "ok": True, "latency_ms": 1.0, "error": None}
        self.exc = exc
        self.calls = 0

    async def run(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result

    def reset(self) -> None:
        pass


class TestFirstContactPrewarm:
    """#3284 Move A + the HTTP-level bound on the cold-start first request.

    ``session_auth`` owns the JWKS cache and its hard fetch bound; this class
    pins the two things ``hosted_api`` owes it: the warm-up is SCHEDULED (as a
    background task, behind the listener) and the bounded failure reaches the
    client as a real HTTP response — JSON body + ``Retry-After`` — never a
    zero-byte hang.
    """

    def test_lifespan_schedules_the_prewarm_as_a_task(self, client):
        """The task must exist on app.state (it is a task because uvicorn
        binds only after the startup half returns — #2953)."""
        import tortoise.hosted_api as ha_mod

        task = getattr(ha_mod.app.state, "_first_contact_task", None)
        assert task is not None, "lifespan did not schedule the first-contact pre-warm"

    def test_prewarm_warms_jwks_and_the_control_plane_in_supabase_mode(
            self, monkeypatch):
        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        calls = {"jwks": 0, "control": 0}

        async def _fake_fetch() -> bytes:
            calls["jwks"] += 1
            return b'{"keys": [{"kid": "kid-1", "kty": "EC"}]}'

        class _Probe(_StubProbe):
            pass

        probe = _Probe()
        monkeypatch.setattr(sa, "_fetch_jwks", _fake_fetch)
        monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", probe)

        asyncio.run(ha_mod._first_contact_prewarm())

        assert calls["jwks"] == 1
        assert probe.calls == 1
        assert sa._jwks._keys == {"kid-1": {"kid": "kid-1", "kty": "EC"}}

    def test_prewarm_is_inert_in_registry_mode(self, monkeypatch):
        """No Supabase session auth / no control plane → no network at boot.
        The FalkorDB plane is already pre-paid by the health refresher."""
        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        calls = {"jwks": 0}

        async def _fake_fetch() -> bytes:
            calls["jwks"] += 1
            return b'{"keys": []}'

        probe = _StubProbe(exc=AssertionError(
            "control plane probed in registry mode"))

        monkeypatch.setattr(sa, "_fetch_jwks", _fake_fetch)
        monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", probe)

        asyncio.run(ha_mod._first_contact_prewarm())
        assert calls["jwks"] == 0
        assert probe.calls == 0
        assert sa._jwks._keys is None

    def test_prewarm_never_raises_when_the_probe_explodes(self, monkeypatch):
        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        async def _boom() -> bytes:
            raise RuntimeError("jwks unreachable")

        monkeypatch.setattr(sa, "_fetch_jwks", _boom)
        monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE",
                            _StubProbe(exc=RuntimeError("control plane unreachable")))

        asyncio.run(ha_mod._first_contact_prewarm())  # must not raise

    def test_empty_key_set_prewarm_log_is_not_a_transport_503(
            self, monkeypatch, caplog):
        """#2922: an empty 200 body must not be logged as a transport 503.

        The reviewer's probe: a 200 with ``{"keys": []}`` was logged as
        "pre-warm failed (None) — the first request will answer a bounded 503",
        which is wrong twice over (the reason was None, and the request
        actually answers 401 "Unknown signing key").
        """
        import logging as _logging

        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        async def _empty_fetch() -> bytes:
            return b'{"keys": []}'

        monkeypatch.setattr(sa, "_fetch_jwks", _empty_fetch)
        monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", _StubProbe())

        with caplog.at_level(_logging.WARNING):
            asyncio.run(ha_mod._first_contact_prewarm())

        text = caplog.text
        assert "EMPTY key set" in text, text
        assert "NOT a transport outage" in text, text
        assert "bounded 503" not in text, (
            "an empty key body answers 401, not 503: " + text)
        assert sa._jwks._last_failure_at is None

    def test_stale_serve_prewarm_log_is_not_ready(self, monkeypatch, caplog):
        """#2922: a warm-up that served last-good keys must not log "ready".

        With last-good keys cached, a raising fetch makes ``get()`` log
        "serving stale" and return the OLD set, so the pre-fix empty-check is
        false and the boot log said "JWKS pre-warm ready … (N keys)" for a down
        upstream. The log must say the warm-up did NOT refresh.
        """
        import logging as _logging

        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        async def _boom() -> bytes:
            raise OSError("jwks unreachable")

        cache = sa._JWKSCache()
        cache._keys = {"kid-1": {"kid": "kid-1", "kty": "EC"}}
        monkeypatch.setattr(sa, "_jwks", cache)
        monkeypatch.setattr(sa, "_fetch_jwks", _boom)
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", _StubProbe())

        with caplog.at_level(_logging.WARNING):
            asyncio.run(ha_mod._first_contact_prewarm())

        text = caplog.text
        assert "JWKS pre-warm ready" not in text, (
            "a stale serve must not be logged as ready: " + text)
        assert "did NOT refresh" in text, text
        assert "last-good" in text, text
        assert "jwks unreachable" in text, text

    def test_empty_cache_transport_error_prewarm_log_is_not_an_empty_rotation(
            self, monkeypatch, caplog):
        """#2922/#3144: a RAISING fetch with an EMPTY cache is not a rotation.

        ``_jwks`` is a module global that is NOT reset per lifespan, so a
        previous empty 200 (or previous lifespan) leaves ``_keys == {}``. A
        transport failure then takes the raise path — which returns the empty
        set PLUS the real reason. Keyed off ``if not keys`` first, the report
        said ``outcome="empty"`` and the boot log told the operator "NOT a
        transport outage" during a real transport outage: the exact misreport
        #2922 exists to prevent.
        """
        import logging as _logging

        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        async def _boom() -> bytes:
            raise OSError("network down")

        cache = sa._JWKSCache()
        cache._keys = {}  # NOT cold (None): what a prior empty 200 leaves behind
        monkeypatch.setattr(sa, "_jwks", cache)
        monkeypatch.setattr(sa, "_fetch_jwks", _boom)
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", _StubProbe())

        with caplog.at_level(_logging.WARNING):
            asyncio.run(ha_mod._first_contact_prewarm())

        text = caplog.text
        assert "NOT a transport outage" not in text, text
        assert "EMPTY key set" not in text, text
        assert "network down" in text, text
        # An EMPTY (not cold) cache answers 401, never 503: the log must not
        # promise a 503-only outcome for a keyless set.
        assert "401 'Unknown signing key' from an empty cached set" in text, text
        assert cache._last_failure_at is None

    @pytest.mark.parametrize(
        "cached_keys", [None, {}], ids=["cold-cache", "empty-cache"])
    def test_cooldown_blocked_prewarm_log_does_not_promise_a_fetch_attempt(
            self, monkeypatch, caplog, cached_keys):
        """#3284 P2: with a cooldown ALREADY armed, "the first request will
        make its own bounded fetch attempt" is FALSE — the request path is
        answered from the cooldown with ZERO fetches.

        ``_jwks._last_failure_at`` is a module global that survives across
        lifespans, so a boot warm-up can meet a cooldown armed by an EARLIER
        lifespan (the warm-up's own ``arm_cooldown=False`` stops it ARMING the
        cooldown, it does not stop it READING one). The boot log asserted a
        request-path fetch that the cooldown short-circuits. The report's
        ``error`` already carries the real reason verbatim; only the sentence
        overpromised.
        """
        import logging as _logging
        import time as _time

        import tortoise.hosted_api as ha_mod
        import tortoise.session_auth as sa
        import tortoise.supabase_control as sc

        fetches = {"n": 0}

        async def _boom() -> bytes:
            fetches["n"] += 1
            raise OSError("network down")

        cache = sa._JWKSCache()
        cache._keys = cached_keys
        # Armed by an EARLIER lifespan, before this boot warm-up runs.
        cache._last_failure_at = _time.monotonic()
        monkeypatch.setattr(sa, "_jwks", cache)
        monkeypatch.setattr(sa, "_fetch_jwks", _boom)
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(ha_mod, "_CONTROL_PLANE_PROBE", _StubProbe())

        with caplog.at_level(_logging.WARNING):
            asyncio.run(ha_mod._first_contact_prewarm())

        text = caplog.text
        assert "JWKS pre-warm failed" in text, text
        assert "cooldown" in text, (
            "the sentence must state the cooldown that blocks the attempt: "
            + text)
        # ``error`` is never ``None`` on the ``else`` (transport_error) branch:
        # the cold case reports the bounded-503 HTTPException, the empty case
        # the cooldown reason. Check the real reason is present, not a bare
        # ``(None)``.
        expected_reason = (
            "HTTPException 503" if cached_keys is None
            else "refetch not attempted")
        assert expected_reason in text, text
        assert "(None)" not in text, text
        assert "will make its own bounded fetch attempt" not in text, (
            "an armed cooldown short-circuits the request-path fetch, so this "
            "claim is false: " + text)
        assert fetches["n"] == 0, "the boot warm-up was blocked by the cooldown"

        # Prove the claim was false ON THE FIRST REQUEST: the request path
        # (kid miss -> the force path ``verify_session_jwt`` takes) is answered
        # from the cooldown with no fetch at all. Cold cache -> bounded 503;
        # empty cache -> the keyless 401 path.
        from fastapi import HTTPException
        if cached_keys is None:
            with pytest.raises(HTTPException) as ei:
                asyncio.run(cache.get(force=True, kid="kid-1"))
            assert ei.value.status_code == 503, ei.value
        else:
            assert asyncio.run(cache.get(force=True, kid="kid-1")) == {}, (
                "an empty cached set is served as-is")
        assert fetches["n"] == 0, (
            "the first request DID fetch — the cooldown short-circuit the log "
            "omitted would not have happened")

    def test_slow_dead_jwks_still_yields_a_bounded_503_with_retry_after(
            self, unauth_client, monkeypatch):
        """The #3284 regression on the REAL HTTP surface.

        A session-authenticated request (``Bearer eyJ…`` → the session-auth
        lane) against a JWKS endpoint that outlives its budget must come back
        as a bounded 503 carrying a JSON body and ``Retry-After`` — the exact
        contract the issue asks for, and the one a client with a 10s budget can
        act on. Pre-fix the request waited the fetch out (unbounded).
        """
        import time as _time

        import tortoise.session_auth as sa
        from tests import _session_jwt_utils as _jwt

        # raising=False: pre-fix the knob does not exist, so this test fails on
        # the BEHAVIOUR (the request waits the fetch out, and the 503 carries
        # no Retry-After) rather than on a missing attribute.
        monkeypatch.setattr(sa, "_JWKS_FETCH_TOTAL_S", 0.25, raising=False)
        monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())

        async def _slow_dead_fetch() -> bytes:
            await asyncio.sleep(5.0)  # far past every budget
            raise OSError("jwks unreachable")

        monkeypatch.setattr(sa, "_fetch_jwks", _slow_dead_fetch)
        priv, _pub = _jwt.make_ec_keypair()
        token = _jwt.mint_es256_token(priv, "kid-1", {
            "sub": "user-3144", "aud": "authenticated", "email": "u@example.com",
            "exp": int(_time.time()) + 600, "iat": int(_time.time()),
        })

        t0 = _time.monotonic()
        r = unauth_client.get(
            "/v1/onboarding/state",
            headers={
                "Authorization": f"Bearer {token}",
                # A browser origin: the dashboard must be able to READ the
                # Retry-After header. It is not CORS-safelisted, so the
                # response needs Access-Control-Expose-Headers (#3284 P2).
                "Origin": "https://app.premiselabs.co",
            })
        elapsed = _time.monotonic() - t0

        assert r.status_code == 503, r.text[:300]
        assert elapsed < 1.0, f"cold request took {elapsed:.3f}s — not bounded"
        assert r.content, "zero-byte response body"
        assert r.json().get("detail"), r.text[:200]
        assert int(r.headers["Retry-After"]) >= 1
        assert r.headers["access-control-allow-origin"] == "https://app.premiselabs.co"
        exposed = r.headers.get("access-control-expose-headers", "")
        assert "Retry-After" in exposed, (
            "a browser client cannot read Retry-After without "
            f"Access-Control-Expose-Headers (got {exposed!r})")


# ── #4625: the capture path must not compute the projection it discards ──────
#
# `_update_onboarding_state` computes the merged projection as its RETURN VALUE
# (the GET/PATCH writer-echo contract). That projection is not free: it samples
# `_registry_existing_graphs()` (ONCE since #4661; twice before it), and in URI
# mode each probe used to build a fresh `_make_sdk(namespace="registry")` and
# open a NEW FalkorDB connection — TCP + TLS handshake + `Is_Sentinel`'s INFO +
# `list_graphs` — executed ON the event loop; #4661 makes that connection
# process-lifetime.
#
# An AGENT capture — the fleet case — calls the router TWICE (the receipt
# write, then the last-error clear) and discards both returns: four synchronous
# TLS handshakes per capture. (A no-harness session-JWT capture makes one call,
# since it has no last-error key.) With ~46 lanes capturing per turn that stalls the
# loop for seconds at a time, every read in flight blows the 10s transport
# bound, and the agent's `tools/list` returns 504 with an EMPTY toolbelt.
# Reproduced live by py-spy: loop thread in `do_handshake (ssl.py:1319)` <-
# `_registry_existing_graphs` <- `_get_onboarding_projection` <-
# `_record_capture_last_error` <- `_capture_session_impl` <- `capture_session`.
#
# These tests pin the write-only contract and the echo the GET/PATCH callers
# depend on. They fail if `_echo=False` stops being honoured (i.e. if the
# projection is computed again on the discard path).


class TestCapturePathSkipsDiscardedProjection:
    """#4625 — write-only onboarding writes must not compute the echo."""

    @staticmethod
    def _spy(monkeypatch):
        """Replace the projection + jsonb legs; record what ACTUALLY ran."""
        proj_calls: list[str] = []
        writes: list[tuple] = []

        def _spy_projection(org_id):
            proj_calls.append(org_id)
            return {}

        def _spy_write(org_id, state):
            writes.append((org_id, dict(state)))

        monkeypatch.setattr(_ha_mod, "_get_onboarding_projection", _spy_projection)
        monkeypatch.setattr(_ha_mod, "_get_onboarding_state", lambda org_id: {})
        # #3553: the write leg now goes through `_write_jsonb_fields_cas`, which
        # reads via `_read_onboarding_state_and_version` — stub it too, or the
        # test opens a real registry graph and only reaches `_spy_write` through
        # the version-None fallback. Same fix as tests/test_telemetry_registration.py.
        monkeypatch.setattr(_ha_mod, "_read_onboarding_state_and_version",
                            lambda org_id: ({}, None))
        monkeypatch.setattr(_ha_mod, "_write_onboarding_state", _spy_write)
        return proj_calls, writes

    def test_write_only_skips_the_projection(self, monkeypatch):
        _ha = _ha_mod
        proj_calls, writes = self._spy(monkeypatch)
        key = _ha._capture_last_error_key("codex")
        assert key is not None, "fixture requires a registered harness key"

        _ha._update_onboarding_state("org-4625", _echo=False, **{key: "boom"})

        # Non-vacuous: the write must still have happened.
        assert writes, "the write must still happen when the echo is skipped"
        assert proj_calls == [], (
            "the write-only path computed the onboarding projection — that is "
            "the #4625 event-loop stall (two fresh FalkorDB TLS handshakes)")

    def test_default_still_returns_the_echo(self, monkeypatch):
        """GET/PATCH writer-echo contract must be unchanged."""
        _ha = _ha_mod
        proj_calls, _writes = self._spy(monkeypatch)
        key = _ha._capture_last_error_key("codex")
        assert key is not None

        reversed_echo = _ha._update_onboarding_state("org-4625", **{key: "boom"})

        assert proj_calls == ["org-4625"], (
            "the default path must still compute the echo")
        assert isinstance(reversed_echo, dict)
        # overlay: the just-written field wins over the projection's value
        assert reversed_echo.get(key) == "boom"

    def test_record_capture_last_error_is_write_only(self, monkeypatch):
        """The per-capture hot path — called on 2xx AND non-2xx.

        Asserts the WRITE, not just the absence of a projection call: an
        early return inside ``_record_capture_last_error`` (e.g. an
        unresolvable harness key) would satisfy ``proj_calls == []``
        vacuously and pin nothing.
        """
        _ha = _ha_mod
        proj_calls, writes = self._spy(monkeypatch)
        key = _ha._capture_last_error_key("codex")
        assert key is not None, "fixture requires a registered harness key"

        _ha._record_capture_last_error("org-4625", "codex", "capture boom")

        assert writes, (
            "_record_capture_last_error never reached the write — the absence "
            "of a projection call would then prove nothing")
        assert writes[0][1].get(key) == "capture boom", (
            "the last-error detail must be written")
        assert proj_calls == [], (
            "_record_capture_last_error computed the projection it discards — "
            "this is the per-capture hot path across the fleet")

    def test_record_capture_last_error_flattens_a_structured_refusal(
            self, monkeypatch):
        """#4614: a dict 402 detail reaches the dashboard as the message.

        Since the quota refusal became the structured house shape, this is the
        LIVE path — the capture 402 handler passes ``e.detail`` straight in —
        and the dashboard renders the stored value as
        ``Last attempt — <detail>`` (`harnesses.js`). A Python repr
        (``{'code': ...}``) would leak structure into that sentence, and a
        naive ``str(detail)`` is what the flattening exists to prevent.
        """
        _ha = _ha_mod
        _, writes = self._spy(monkeypatch)
        key = _ha._capture_last_error_key("codex")
        assert key is not None, "fixture requires a registered harness key"

        _ha._record_capture_last_error("org-4614", "codex", {
            "code": "quota_exceeded", "resource": "points",
            "used": 24965, "limit": 25000,
            "message": "Team points limit reached: 24965 in use + 1044 "
                       "estimated for this capture exceeds 25000. "
                       "Upgrade your plan.",
        })

        written = writes[0][1].get(key)
        assert isinstance(written, str), (
            f"the dashboard sub-line is text — a dict leaked through: {written!r}")
        assert written.startswith("Team points limit reached: "), written
        assert "code" not in written and "{" not in written, (
            f"a Python repr leaked structure into the failure sentence: {written!r}")

    def test_record_capture_last_error_survives_a_dict_without_a_message(
            self, monkeypatch):
        """A structured detail with no ``message`` must still write text.

        The flattening falls back to ``str(detail)`` in that case; the point
        of pinning it is that the write stays a STRING (the dashboard renders
        it inside a sentence) even for a shape we do not emit today.
        """
        _ha = _ha_mod
        _, writes = self._spy(monkeypatch)
        key = _ha._capture_last_error_key("codex")

        _ha._record_capture_last_error("org-4614", "codex", {"code": "weird"})

        written = writes[0][1].get(key)
        assert isinstance(written, str) and written, written


# ── #3124: the shared per-IP bucket primitive's store is bounded ─────────────
# The old shape inserted the bucket BEFORE the 429 check and pruned only
# *stale* buckets, so a fresh-key flood grew the store unbounded and scanned
# it O(n) per request once over max_entries. These pin the replacement policy:
# stated cap + reclaim-inactive + reject-new/shared-overflow + O(1) hot path.

class _BucketCountingStore(dict):
    """A dict that measures store-wide iteration WORK, not just calls.

    ``scans`` counts wholesale iteration entry points (``.items()`` /
    ``.keys()`` / ``.values()`` — the O(n) surface the old code ran on every
    request once over ``max_entries``). ``yielded`` counts the KEYS produced
    by ``__iter__`` and ``__reversed__``, so the O(1) one-head inspection
    reclaim does (one key) is distinguishable from a full-store scan (n
    keys): counting CALLS would let a `list(store)` full scan hide behind a
    single ``__iter__``. ``__reversed__`` is measured too because
    `_bucket_touch` peeks at the insertion-order tail with
    ``next(reversed(store))`` — a full scan written as
    ``for k in reversed(store)`` must not bypass the seam (it did before,
    #3124 review).
    """

    def __init__(self):
        super().__init__()
        self.scans = 0
        self.yielded = 0

    def __iter__(self):
        for key in super().__iter__():
            self.yielded += 1
            yield key

    def __reversed__(self):
        for key in super().__reversed__():
            self.yielded += 1
            yield key

    def items(self):
        self.scans += 1
        return super().items()

    def keys(self):
        self.scans += 1
        return super().keys()

    def values(self):
        self.scans += 1
        return super().values()


def _bucket_req(host: str = "1.2.3.4"):
    from starlette.requests import Request
    return Request({"type": "http", "method": "POST", "path": "/x",
                    "headers": [], "query_string": b"",
                    "client": (host, 1234)})


async def _drive_bucket_check(store, lock, keys, **kw):
    """Drive the primitive over `keys` in ONE event loop; return status codes."""
    out = []
    for k in keys:
        try:
            await _ha_mod._check_ip_bucket_rate_limit(
                _bucket_req(), buckets=store, lock=lock, key=k, **kw)
            out.append(200)
        except _ha_mod.HTTPException as exc:
            out.append(exc.status_code)
    return out


class _IpLimiterReq:
    """Minimal request-like for the IP-keyed limiters: `state.client_ip`
    drives the real-IP chain and `client.host` is the peer fallback."""

    class _Client:
        def __init__(self, host):
            self.host = host

    class _State:
        client_ip = None

    def __init__(self, client_ip=None, peer="1.2.3.4"):
        self.state = self._State()
        self.state.client_ip = client_ip
        self.client = self._Client(peer)


class TestIpv6PrefixBucketKey:
    """#5490 — a per-IP bucket identity aggregates a NATIVE IPv6 address to
    its /64, so one client holding a delegated /64 cannot mint 2**64 buckets
    (and therefore 2**64 budgets) by rotating within it."""

    def test_helper_aggregates_native_ipv6_and_leaves_ipv4_alone(self):
        k = _ha_mod._ip_bucket_key
        # IPv4 and every IPv4-mapped spelling are unchanged (#1081 contract).
        assert k("1.2.3.4") == "1.2.3.4"
        assert k("::ffff:1.2.3.4") == "1.2.3.4"
        assert k("::FFFF:1.2.3.4") == "1.2.3.4"
        assert k("0:0:0:0:0:ffff:1.2.3.4") == "1.2.3.4"
        # ONE /64 → ONE key while rotating anywhere inside it.
        a = k("2001:db8:aaaa:1::1")
        b = k("2001:db8:aaaa:1::ffff:ffff")
        assert a == b == "2001:db8:aaaa:1::/64"
        # A different /64 stays independent.
        assert k("2001:db8:aaaa:2::1") == "2001:db8:aaaa:2::/64"
        assert a != k("2001:db8:aaaa:2::1")
        # A malformed address → ONE constant, never the raw string.
        assert k("not-an-ip") == _ha_mod._IP_BUCKET_MALFORMED_KEY
        assert k("") == _ha_mod._IP_BUCKET_MALFORMED_KEY
        assert k("garbage") == k("other-garbage")
        # Non-str keys (composite tuples) and None pass through — the
        # primitive's key contract stays OPAQUE.
        assert k(("invite-accept", "ip", "1.2.3.4")) == \
            ("invite-accept", "ip", "1.2.3.4")
        assert k(None) is None

    def test_prefix_is_env_tunable_and_a_bad_value_falls_back(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_IP_BUCKET_IPV6_PREFIX", "48")
        # two /64s inside one /48 collapse to the same bucket key
        assert _ha_mod._ip_bucket_key("2001:db8:aaaa:1::1") == \
            _ha_mod._ip_bucket_key("2001:db8:aaaa:2::1") == \
            "2001:db8:aaaa::/48"
        monkeypatch.setenv("TORTOISE_IP_BUCKET_IPV6_PREFIX", "0")
        assert _ha_mod._ip_bucket_key("2001:db8:aaaa:1::1") == \
            "2001:db8:aaaa:1::/64"  # invalid → default, never a /0

    def test_primitive_default_path_rotating_within_a_64_is_one_bucket(
            self, monkeypatch):
        """The Request-default arm (no caller key) is definitionally an IP:
        rotating inside one /64 exhausts ONE bucket at `limit`."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            codes = []
            for host in ("2001:db8:aaaa:1::1", "2001:db8:aaaa:1::2",
                         "2001:db8:aaaa:2::1"):
                try:
                    await _ha_mod._check_ip_bucket_rate_limit(
                        _bucket_req(host), buckets=store, lock=lock,
                        limit=1, window_s=3600, detail="x")
                    codes.append(200)
                except _ha_mod.HTTPException as exc:
                    codes.append(exc.status_code)
            return store, codes

        store, codes = asyncio.run(_run())
        assert codes == [200, 429, 200], codes
        assert set(store) == {"2001:db8:aaaa:1::/64",
                              "2001:db8:aaaa:2::/64"}, store

    def test_signup_limiter_rotating_within_a_64_cannot_reset_budget(
            self, monkeypatch):
        """An IP-keyed CALL SITE (bare-IP key) aggregates before the tuple/
        string key reaches the primitive."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        _ha_mod._SIGNUP_BUCKETS.clear()

        async def _run():
            codes = []
            for host in ("2001:db8:aaaa:1::1", "2001:db8:aaaa:1::2",
                         "2001:db8:aaaa:1::3"):
                try:
                    await _ha_mod._check_signup_ip_rate_limit(
                        _IpLimiterReq(client_ip=host))
                    codes.append(200)
                except _ha_mod.HTTPException as exc:
                    codes.append(exc.status_code)
            return codes

        try:
            codes = asyncio.run(_run())
        finally:
            _ha_mod._SIGNUP_BUCKETS.clear()
        assert codes == [200, 200, 429], codes  # default 2/24h

    def test_claim_limiter_rotating_within_a_64_cannot_reset_budget(
            self, monkeypatch):
        """The 8th site (issue comment): the claim limiter owns its own store
        and must aggregate too — /v1/claim is ATO-adjacent."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        monkeypatch.setenv("TORTOISE_CLAIM_MAX_PER_24H", "2")
        _ha_mod._CLAIM_BUCKETS.clear()

        async def _run():
            codes = []
            for host in ("2001:db8:aaaa:1::1", "2001:db8:aaaa:1::2",
                         "2001:db8:aaaa:1::3"):
                try:
                    await _ha_mod._check_claim_rate_limit(
                        _IpLimiterReq(client_ip=host))
                    codes.append(200)
                except _ha_mod.HTTPException as exc:
                    codes.append(exc.status_code)
            return codes

        try:
            codes = asyncio.run(_run())
            keys = set(_ha_mod._CLAIM_BUCKETS)
        finally:
            _ha_mod._CLAIM_BUCKETS.clear()
        assert codes == [200, 200, 429], codes
        assert keys == {"2001:db8:aaaa:1::/64"}, keys

    def test_sensitive_op_budget_is_one_per_64_and_charge_key_matches(
            self, monkeypatch):
        """A TUPLE-keyed IP site: rotating inside a /64 must share the
        `(ip, op)` budget, and the deferred charge key must be the SAME
        aggregated tuple the check used — a mismatch charges a bucket the
        check never read and fails OPEN."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        monkeypatch.setattr(_ha_mod, "_SENSITIVE_OP_LIMITS", {"export": 1})
        _ha_mod._SENSITIVE_BUCKETS.clear()

        async def _run():
            keys = []
            for host in ("2001:db8:aaaa:1::1", "2001:db8:aaaa:1::2"):
                keys.append(await _ha_mod._check_sensitive_op_rate_limit(
                    _IpLimiterReq(client_ip=host), "export",
                    defer_charge=True))
            return keys

        try:
            keys = asyncio.run(_run())
        finally:
            _ha_mod._SENSITIVE_BUCKETS.clear()
        assert keys[0] == keys[1] == ("2001:db8:aaaa:1::/64", "export"), keys

    def test_middleware_ip_fallback_aggregates_ipv6_64(self):
        mw = _ha_mod.RateLimitMiddleware(lambda *_: None, max_per_minute=100)
        assert mw._bucket_key("/v1/x", "", "2001:db8:aaaa:1::1") == \
            "ip:2001:db8:aaaa:1::/64"
        assert mw._bucket_key("/v1/x", "", "2001:db8:aaaa:1::2") == \
            "ip:2001:db8:aaaa:1::/64"
        assert mw._bucket_key("/v1/x", "", "2001:db8:aaaa:2::1") == \
            "ip:2001:db8:aaaa:2::/64"
        assert mw._bucket_key("/v1/x", "", "1.2.3.4") == "ip:1.2.3.4"
        assert mw._bucket_key("/v1/x", "Bearer tt_abc", "1.2.3.4") == \
            "tt_abc"

    def test_dcr_store_key_shares_the_same_aggregation(self, monkeypatch):
        """#5490 refactor: the DCR store key delegates to the SHARED helpers,
        so its /64 aggregation cannot drift from the primitive's."""
        monkeypatch.setenv("TORTOISE_OAUTH_DCR_IPV6_PREFIX", "64")
        assert _ha_mod._oauth_dcr_store_key("2001:db8:aaaa:1::7") == \
            "2001:db8:aaaa:1::/64"
        assert _ha_mod._oauth_dcr_store_key("1.2.3.4") == "1.2.3.4"
        assert _ha_mod._oauth_dcr_store_key("bogus") == \
            _ha_mod._OAUTH_DCR_MALFORMED_KEY
        assert _ha_mod._OAUTH_DCR_MALFORMED_KEY == \
            _ha_mod._IP_BUCKET_MALFORMED_KEY


class TestBoundedIpBucketStore:
    """#3124 — the capacity policy for `_check_ip_bucket_rate_limit`."""

    _KW = dict(limit=1, window_s=3600, detail="flood")  # noqa: RUF012

    def test_fresh_key_flood_is_bounded_by_the_store_cap(self, monkeypatch):
        """#3124 repro: max_entries=8 + many distinct keys in one window.

        Old shape: the store reached the number of keys (20+) and the prune
        deleted nothing. New shape: owned keys stay ≤ 8, one shared overflow
        bucket absorbs the next key, and further new keys get a documented
        429 (the deliberate store-overflow class).
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            codes = await _drive_bucket_check(
                store, lock, [f"10.0.0.{i}" for i in range(50)],
                max_entries=8, **self._KW)
            return store, codes

        store, codes = asyncio.run(_run())
        assert _ha_mod._bucket_owned_count(store) <= 8, \
            f"store grew past max_entries: {len(store)} keys"
        assert len(store) <= 9, f"store not bounded: {len(store)} keys"
        assert codes[:9] == [200] * 9, codes[:9]
        assert codes[9:] == [429] * 41, codes[9:]

    def test_reclaim_never_evicts_an_active_key(self, monkeypatch):
        """An attacker flood must not reset a victim's consumed budget.

        Fill the owned cap with ACTIVE keys, then admit a fresh key: it goes to
        the overflow (never evicting an active key). Only a fully-expired head
        is reclaimable — and the overflow-routed key is itself never handed a
        second budget while its charge is in-window (per-key sticky), even when
        a slot has just freed.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            import time
            store, lock = {}, asyncio.Lock()
            keys = [f"k{i}" for i in range(8)]
            await _drive_bucket_check(store, lock, keys, max_entries=8,
                                      **self._KW)
            active = set(store)
            await _drive_bucket_check(store, lock, ["fresh-1"],
                                      max_entries=8, **self._KW)
            survived = [k for k in active if k in store]
            ov = _ha_mod._BUCKET_OVERFLOW_KEY
            assert ov in store and any(e[1] == "fresh-1" for e in store[ov]), \
                store
            # Expire the head only; reclaim frees exactly that slot.
            head = next(iter(store))
            store[head] = [time.time() - 10_000]
            # A key with NO overflow charges takes the freed slot...
            freed = await _drive_bucket_check(store, lock, ["fresh-2"],
                                              max_entries=8, **self._KW)
            # ...while the overflow-routed key stays in the overflow (its own
            # in-window charge is not orphaned into a second budget).
            stuck = await _drive_bucket_check(store, lock, ["fresh-1"],
                                              max_entries=8, **self._KW)
            return store, active, survived, head, freed, stuck

        store, active, survived, head, freed, stuck = asyncio.run(_run())
        assert survived == list(active), \
            f"reclaim evicted active keys: {set(active) - set(survived)}"
        assert head not in store, "an expired head must be reclaimable"
        assert freed == [200], freed
        assert "fresh-2" in store, "a freed slot must admit a fresh key"
        assert stuck == [429], (
            "an overflow-routed key was handed a second budget after a slot "
            f"freed: {stuck}")
        assert "fresh-1" not in store
        assert _ha_mod._bucket_owned_count(store) <= 8

    def test_sticky_overflow_blocks_a_second_budget(self, monkeypatch):
        """#3124 review P1: an overflow-routed key must not get a SECOND budget.

        The shared overflow carries no per-key attribution, so if a key could
        graduate to an owned bucket as soon as ANY slot freed, its overflow
        charges would be orphaned and it would be admitted up to 2x its limit
        in one window — a fail-open regression against the pre-#3124 per-key
        behaviour, reachable for every client-keyed store. Reproduced against
        the previous implementation at cap=1/limit=2/window=100: key B was
        admitted at t=10,11 (overflow) and again at t=101,102 (owned) — 4
        admissions for a limit of 2. This test fails on that implementation.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        clock = {"t": 0.0}
        monkeypatch.setattr(_ha_mod.time, "time", lambda: clock["t"])

        async def _run():
            store, lock = {}, asyncio.Lock()

            async def check(key, t):
                clock["t"] = t
                try:
                    await _ha_mod._check_ip_bucket_rate_limit(
                        _bucket_req(), buckets=store, lock=lock, key=key,
                        limit=2, window_s=100, detail="x", max_entries=1)
                    return 200
                except _ha_mod.HTTPException as exc:
                    return exc.status_code

            a = await check("A", 1)        # A takes the only owned slot
            b10 = await check("B", 10)     # B -> shared overflow
            b11 = await check("B", 11)     # B -> shared overflow
            b12 = await check("B", 12)     # overflow at limit=2 -> refused
            b101 = await check("B", 101)   # A expired: B must NOT graduate
            b102 = await check("B", 102)   # ...and must stay refused
            b111 = await check("B", 111)   # window drained -> fresh budget
            return store, (a, b10, b11, b12, b101, b102, b111)

        store, codes = asyncio.run(_run())
        assert codes == (200, 200, 200, 429, 429, 429, 200), codes
        assert _ha_mod._bucket_owned_count(store) <= 1
        assert len(store) <= 2

    def test_fresh_key_below_cap_admitted_while_overflow_is_warm(
            self, monkeypatch):
        """#3124 review P1: stickiness must be PER KEY, never store-wide.

        `_bucket_route` briefly held EVERY fresh key in the shared overflow
        while it was warm, so once a transient flood seeded the overflow a
        legitimate new key was refused (429) for the rest of the window — even
        with an empty owned store, i.e. up to 86 400 s of onboarding denial on
        the signup limiter. Fails on the store-wide shape.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            import time
            store, lock = {}, asyncio.Lock()
            kw = dict(limit=2, window_s=3600, detail="x", max_entries=2)
            await _drive_bucket_check(store, lock, ["k0", "k1"], **kw)
            # A transient flood seeds the shared overflow (store at cap).
            await _drive_bucket_check(store, lock, ["flood-a", "flood-b"],
                                      **kw)
            seeded = list(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            # Expire the owned keys so the store has room again.
            for k in ("k0", "k1"):
                store[k] = [time.time() - 10_000]
            # A key with NO overflow charges must take a freed owned slot.
            legit = await _drive_bucket_check(store, lock, ["legit-new"], **kw)
            return store, seeded, legit

        store, seeded, legit = asyncio.run(_run())
        assert len(seeded) == 2 and all(
            isinstance(e, tuple) and len(e) == 2 for e in seeded), seeded
        assert legit == [200], (
            "a fresh key with no overflow charges was refused below cap — the "
            "stickiness leaked from per-key to store-wide")
        assert "legit-new" in store
        assert _ha_mod._bucket_owned_count(store) <= 2

    def test_forget_refunds_only_the_callers_own_overflow_entry(self):
        """#3124 review: the overflow refund is per-key attributed.

        A forget for a key that was never charged must pop NOTHING. Before
        attribution it popped an arbitrary in-window entry belonging to another
        key, which re-opened that key's budget inside its own window (a
        count-NEGATIVE refund and a per-key fail-open). Fails on the
        `overflow.pop()` shape.
        """
        sentinel = _ha_mod._BUCKET_OVERFLOW_KEY
        store = {sentinel: [(1.0, "other-key"), (2.0, "mine")]}
        _ha_mod._forget_bucket_charge(store, "mine")
        assert store[sentinel] == [(1.0, "other-key")], store[sentinel]
        # A never-charged key refunds nothing.
        _ha_mod._forget_bucket_charge(store, "never-charged")
        assert store[sentinel] == [(1.0, "other-key")], store[sentinel]
        # A present-but-empty owned bucket still short-circuits first.
        store2 = {sentinel: [(1.0, "other")], "k": []}
        _ha_mod._forget_bucket_charge(store2, "k")
        assert store2[sentinel] == [(1.0, "other")], store2[sentinel]
        # The reserved sentinel itself must never pop a foreign entry: an owned
        # lookup for it returns the shared overflow list (#3124 review).
        store3 = {sentinel: [(1.0, "victim-a"), (2.0, "victim-b")]}
        _ha_mod._forget_bucket_charge(store3, sentinel)
        assert store3[sentinel] == [(1.0, "victim-a"), (2.0, "victim-b")], (
            f"a sentinel-keyed forget popped a foreign entry: {store3[sentinel]}")

    def test_reserved_sentinel_key_cannot_poison_the_overflow(
            self, monkeypatch):
        """#3124 review: a key equal to the reserved sentinel must not own it.

        If it could, the store would hold bare floats under
        `_BUCKET_OVERFLOW_KEY`, and the next fresh-key scan (`entry[1]` on a
        float) would raise TypeError -> 500 for the whole window. Unreachable
        over HTTP (h11's field grammar forbids NUL in a header value) — this
        pins the structural guard, not a transport guarantee.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        sentinel = _ha_mod._BUCKET_OVERFLOW_KEY
        kw = dict(limit=1, window_s=3600, detail="x", max_entries=8)

        async def _run():
            store, lock = {}, asyncio.Lock()
            codes = await _drive_bucket_check(store, lock, [sentinel] * 3, **kw)
            # A NORMAL key must still be routed without raising.
            codes += await _drive_bucket_check(store, lock, ["normal"], **kw)
            return store, codes

        store, codes = asyncio.run(_run())
        overflow = store.get(sentinel, [])
        assert all(isinstance(e, tuple) and len(e) == 2 for e in overflow), (
            f"a malformed (bare-float) entry poisoned the overflow: {overflow}")
        assert codes[0] == 200, codes
        assert codes[3] == 200, codes
        assert len(overflow) <= 1, overflow  # limit=1

    def test_sentinel_cannot_collide_with_a_client_key(self):
        """The reserved overflow sentinel must be unreachable from a request.

        If a client-controlled key could equal `_BUCKET_OVERFLOW_KEY` it could
        address — and drain — the shared overflow directly. The middleware's
        key is a prefixed `tt_`/`tk_` API key or `ip:<host>`; the primitive's
        keys are IP strings, `(dimension, ...)` tuples, or server-side token
        hashes; and a raw NUL cannot appear in an HTTP header value (h11
        rejects it), so no request path can manufacture the sentinel.
        """
        sentinel = _ha_mod._BUCKET_OVERFLOW_KEY
        assert sentinel == "\x00overflow"
        mw = _ha_mod.RateLimitMiddleware(lambda *_: None, max_per_minute=100)
        for auth in ("Bearer tt_abc", "Bearer tk_abc", "Bearer " + sentinel,
                     "Bearer x", "Bearer ", ""):
            for host in ("1.2.3.4", "2001:db8::1", "::ffff:1.2.3.4", None):
                assert mw._bucket_key("/v1/x", auth, host) != sentinel, (
                    auth, host)
        # The prefix gate never treats the sentinel as an API key.
        assert mw._bucket_key("/v1/x", "Bearer " + sentinel, None) is None
        # The primitive's key shapes / normalization cannot manufacture it.
        for key in ("1.2.3.4", "::ffff:1.2.3.4", "::1", "not-an-ip",
                    ("invite-accept", "global"),
                    ("invite-accept", "ip", "1.2.3.4")):
            assert _ha_mod._normalize_mapped_ipv6(key) != sentinel, key

    def test_hot_path_does_not_scan_the_store(self, monkeypatch):
        """Per-request work must not scale with store size.

        Old shape: once `len(buckets) > max_entries` EVERY request ran
        `for ip, b in buckets.items()`. New shape: a tracked key does no
        store-wide iteration at all; a fresh key at an all-live cap inspects
        at most one head.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = _BucketCountingStore(), asyncio.Lock()
            await _drive_bucket_check(store, lock, [f"k{i}" for i in range(12)],
                                      max_entries=8, **self._KW)
            over_cap = len(store)
            store.scans = store.yielded = 0
            tracked = await _drive_bucket_check(store, lock, ["k0"],
                                                max_entries=8, **self._KW)
            tracked_scans, tracked_yielded = store.scans, store.yielded
            store.scans = store.yielded = 0
            fresh = await _drive_bucket_check(store, lock, ["brand-new"],
                                              max_entries=8, **self._KW)
            fresh_scans, fresh_yielded = store.scans, store.yielded
            return (over_cap, tracked, tracked_scans, tracked_yielded,
                    fresh, fresh_scans, fresh_yielded)

        (over_cap, tracked, tracked_scans, tracked_yielded, fresh, fresh_scans,
         fresh_yielded) = asyncio.run(_run())
        assert over_cap > 8, "the test must exercise the OVER-cap path"
        assert tracked == [429]
        assert tracked_scans == 0 and tracked_yielded == 0, (
            f"a tracked key scanned the store: scans={tracked_scans} "
            f"yielded={tracked_yielded}")
        assert fresh == [429]  # overflow already full at limit=1
        assert fresh_scans == 0, f"the fresh path ran {fresh_scans} scan(s)"
        assert fresh_yielded <= 1, \
            f"the fresh-key path inspected {fresh_yielded} keys (must be ≤1)"

    def test_defer_charge_creates_no_store_entry(self, monkeypatch):
        """#1719 preserved and strengthened: a 5xx must consume no budget.

        The deferred check charged nothing before and must not even create an
        empty bucket now — otherwise a store-saturating flood of 5xx-ing
        requests would still grow the store.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            codes = await _drive_bucket_check(
                store, lock, ["new-key"], max_entries=8,
                limit=5, window_s=3600, detail="d", defer_charge=True)
            return store, codes

        store, codes = asyncio.run(_run())
        assert codes == [200]
        assert store == {}, f"deferred check wrote to the store: {store}"

    def test_charge_re_admits_and_is_bounded_at_cap(self, monkeypatch):
        """`_charge_ip_bucket` (the deferred writer) shares the same bound.

        A terminal charge for a key the deferred check could not track must
        land in the shared overflow (never grow the owned key space), and the
        overflow obeys the #1738 burst bound at `limit`.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            await _drive_bucket_check(store, lock, [f"k{i}" for i in range(8)],
                                      max_entries=8, **self._KW)
            await _ha_mod._charge_ip_bucket(
                store, lock, "brand-new", limit=1, window_s=3600,
                max_entries=8)
            owned_after_first = _ha_mod._bucket_owned_count(store)
            in_store = "brand-new" in store
            ov_len = len(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            await _ha_mod._charge_ip_bucket(
                store, lock, "brand-new-2", limit=1, window_s=3600,
                max_entries=8)
            ov_len_2 = len(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            return (store, owned_after_first, in_store, ov_len, ov_len_2)

        store, owned_after_first, in_store, ov_len, ov_len_2 = asyncio.run(_run())
        assert in_store is False, "the charge grew the owned key space"
        assert owned_after_first <= 8
        assert len(store) <= 9
        assert ov_len == 1, "the terminal charge must land in the overflow"
        assert ov_len_2 == 1, "the overflow must obey the #1738 limit bound"

    def test_recharge_moves_a_key_to_the_tail_so_the_true_oldest_head_is_reclaimed(
            self, monkeypatch):
        """Last-charge ordering is what makes `_bucket_reclaim` correct.

        An INACTIVE bucket behind an ACTIVE insertion-order head is *not*
        reclaimable (reclaim stops at the head — the no-active-eviction
        invariant). Re-charging the head must move it to the tail so the
        genuinely-oldest key becomes the head and its slot is freed. Without
        `_bucket_touch` the store would route the next new key to the shared
        overflow and never reclaim the expired slot.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        kw = dict(limit=2, window_s=3600, detail="x", max_entries=4)

        async def _run():
            import time as _time
            store, lock = {}, asyncio.Lock()
            await _drive_bucket_check(
                store, lock, ["k0", "k1", "k2", "k3"], **kw)
            # k1 is expired but NOT the head; k0 is the active head.
            store["k1"] = [_time.time() - 10_000]
            # Re-charging k0 (room for a 2nd entry) must move k0 to the tail,
            # exposing k1 as the head.
            second = await _drive_bucket_check(store, lock, ["k0"], **kw)
            fresh = await _drive_bucket_check(store, lock, ["k9"], **kw)
            return store, second, fresh

        store, second, fresh = asyncio.run(_run())
        assert second == [200], second
        assert fresh == [200], fresh
        assert "k1" not in store, "the expired head was not reclaimed"
        assert "k9" in store, "the freed slot did not admit a new key"
        assert _ha_mod._bucket_owned_count(store) <= 4

    def test_mixed_limit_overflow_is_fail_closed(self, monkeypatch):
        """One store can carry several `limit`s (`_SENSITIVE_BUCKETS` is
        20/5/5/5 per op).

        The overflow bucket is shared, so a HIGH-limit key class can fill it
        and a fresh LOW-limit key then sees `len >= its limit` and is refused.
        That is strictly more restrictive than the key's own budget — never
        more permissive — so the coupling is fail-closed and reachable only in
        the genuine store-overflow regime. This test pins that direction so a
        future lane cannot make it fail-open.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            # Fill the owned cap (2) with active keys.
            await _drive_bucket_check(store, lock, ["a", "b"], max_entries=2,
                                      limit=20, window_s=3600, detail="hi")
            # New keys are routed to the shared overflow, filling it at the
            # HIGH limit's cap (20).
            await _drive_bucket_check(
                store, lock, [f"hi{i}" for i in range(20)], max_entries=2,
                limit=20, window_s=3600, detail="hi")
            ov = len(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            # A fresh LOW-limit key (5) must not be admitted past its budget.
            low = await _drive_bucket_check(
                store, lock, ["low"], max_entries=2,
                limit=5, window_s=3600, detail="lo")
            return store, ov, low

        store, ov, low = asyncio.run(_run())
        assert ov == 20, ov
        assert low == [429], low
        assert _ha_mod._bucket_owned_count(store) <= 2
        assert len(store) <= 3, len(store)

    def test_forget_does_not_pop_overflow_for_an_empty_owned_bucket(self):
        """A present-but-EMPTY owned bucket means nothing was charged for the
        key, so `_forget_bucket_charge` must not touch the shared overflow
        (whose entries may belong to another key)."""
        store = {_ha_mod._BUCKET_OVERFLOW_KEY: [(1.0, "other"), (2.0, "x")],
                 "k": []}
        _ha_mod._forget_bucket_charge(store, "k")
        assert store[_ha_mod._BUCKET_OVERFLOW_KEY] == [(1.0, "other"),
                                                       (2.0, "x")]
        assert store["k"] == []

    def test_singleton_global_dimension_never_overflows(self, monkeypatch):
        """A server-fixed singleton key can never hit the store cap, so the
        overflow path must not engage for it (global invite budgets)."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            codes = await _drive_bucket_check(
                store, lock, ["global"] * 5, max_entries=1,
                limit=2, window_s=3600, detail="g")
            return store, codes

        store, codes = asyncio.run(_run())
        assert codes == [200, 200, 429, 429, 429], codes
        assert list(store) == ["global"]
        assert _ha_mod._BUCKET_OVERFLOW_KEY not in store

    def test_below_cap_budgets_stay_independent(self, monkeypatch):
        """Preserved semantics: below the cap each key keeps its OWN window.

        Key A exhausting its budget must not refuse key B, and a request that
        is allowed must still be charged (the 429 boundary stays at limit).
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            a = await _drive_bucket_check(store, lock, ["A", "A", "A"],
                                          max_entries=8, limit=2,
                                          window_s=3600, detail="x")
            b = await _drive_bucket_check(store, lock, ["B"],
                                          max_entries=8, limit=2,
                                          window_s=3600, detail="x")
            return store, a, b

        store, a, b = asyncio.run(_run())
        assert a == [200, 200, 429], a
        assert b == [200], b
        assert len(store["A"]) == 2 and len(store["B"]) == 1

    def test_forget_rolls_back_an_overflow_charge(self, monkeypatch):
        """An overflow-routed successful accept must roll back count-neutral.

        `_forget_invite_accept` popped only the owned bucket, so an
        overflow-routed accept would leak its charge for the whole window.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

        async def _run():
            store, lock = {}, asyncio.Lock()
            await _drive_bucket_check(
                store, lock, [("tok", i) for i in range(8)], max_entries=8,
                limit=1, window_s=900, detail="x")
            key = ("invite-accept", "token", "fresh")
            await _ha_mod._charge_ip_bucket(
                store, lock, key, limit=1, window_s=900, max_entries=8)
            before = list(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            _ha_mod._forget_bucket_charge(store, key)
            after = list(store.get(_ha_mod._BUCKET_OVERFLOW_KEY, []))
            return before, after, key

        before, after, key = asyncio.run(_run())
        assert len(before) == 1, before
        assert before[0][1] == key, (
            f"the overflow entry must carry the charged key: {before}")
        assert after == [], "the overflow charge was not rolled back"

    def test_forget_invite_accept_does_not_refund_a_skipped_check(
            self, monkeypatch):
        """#3124 review: an accept whose check opted out must refund NOTHING.

        `_check_ip_bucket_rate_limit` returns early — charging nothing — on
        `RATE_LIMIT_DISABLED=1` and on a missing client host. Because the
        refund is per-key attributed, the absent keys match no overflow entry
        and nothing is popped. This exercises the REAL call path (all three
        invite stores, via `_forget_invite_accept`); it fails if the refund
        reverts to popping an arbitrary overflow entry.
        """
        from starlette.requests import Request
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        stores = (_ha_mod._INVITE_ACCEPT_TOKEN_BUCKETS,
                  _ha_mod._INVITE_ACCEPT_IP_BUCKETS,
                  _ha_mod._INVITE_ACCEPT_GLOBAL_BUCKETS)
        saved = [(s, dict(s)) for s in stores]

        def _seed():
            for s in stores:
                s.clear()
                s[_ha_mod._BUCKET_OVERFLOW_KEY] = [(1.0, "foreign"),
                                                   (2.0, "other")]

        def _assert_untouched(label):
            for s in stores:
                assert s[_ha_mod._BUCKET_OVERFLOW_KEY] == [(1.0, "foreign"),
                                                           (2.0, "other")], (
                    f"{label}: a skipped check's forget popped a foreign "
                    f"overflow entry: {s}")

        try:
            # case 1 — no client host (the check's 2nd early return)
            _seed()
            no_client = Request({"type": "http", "method": "POST",
                                 "path": "/x", "headers": [],
                                 "query_string": b"", "client": None})
            _ha_mod._forget_invite_accept(no_client, "tok")
            _assert_untouched("no client")

            # case 2 — limiter disabled (the check's 1st early return)
            _seed()
            monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
            _ha_mod._forget_invite_accept(_bucket_req(), "tok")
            _assert_untouched("limiter disabled")
        finally:
            for s, snapshot in saved:
                s.clear()
                s.update(snapshot)


class TestBoundedMiddlewareStore:
    """#3124 — `RateLimitMiddleware._buckets` gets a hard key cap."""

    class _MwReq:
        def __init__(self):
            import types

            class _Url:
                path = "/v1/things"

            class _Headers:
                def get(self, _key, default=None):
                    return ""

            self.url = _Url()
            self.headers = _Headers()
            self.state = types.SimpleNamespace()
            self.client = types.SimpleNamespace(host="10.0.0.1")

    def _middleware(self, monkeypatch, max_buckets):
        async def _noop(scope, receive, send):
            pass

        mw = _ha_mod.RateLimitMiddleware(_noop, max_per_minute=1,
                                        max_buckets=max_buckets)
        mw._disabled = False
        keys = iter([f"ip:10.0.0.{i}" for i in range(500)])
        monkeypatch.setattr(mw, "_bucket_key", lambda *a, **kw: next(keys))

        async def _next(_req):
            return "ok"

        return mw, _next

    def test_middleware_store_is_bounded_under_rotating_keys(self, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        mw, _next = self._middleware(monkeypatch, max_buckets=8)

        async def _run():
            codes = []
            for _ in range(50):
                resp = await mw.dispatch(self._MwReq(), _next)
                codes.append(getattr(resp, "status_code", 200))
            return codes

        codes = asyncio.run(_run())
        assert _ha_mod._bucket_owned_count(mw._buckets) <= 8, len(mw._buckets)
        assert len(mw._buckets) <= 9, len(mw._buckets)
        assert 429 in codes, "an all-live cap must produce the overflow 429"

    def test_middleware_has_no_periodic_full_scan(self, monkeypatch):
        """#3124: the old 60 s wholesale `.items()` prune is gone — a tracked
        key must do no store-wide iteration, on ANY dispatch."""
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        mw, _next = self._middleware(monkeypatch, max_buckets=100)
        assert not hasattr(mw, "_last_cleanup"), (
            "the 60 s sweep's deadline attribute is back — a periodic O(n) "
            "prune has been reintroduced")
        mw._buckets = _BucketCountingStore()
        now = _ha_mod.time.time()
        # Pre-seed several OTHER keys so a full reversed()/items() sweep would
        # be visible (a 1-key store cannot distinguish a scan from the O(1)
        # tail peek `_bucket_touch` does with next(reversed(store))).
        for i in range(5):
            mw._buckets[f"ip:9.9.9.{i}"] = [now - 10_000]
        keys = iter(["ip:1.1.1.1", "ip:1.1.1.1"])
        monkeypatch.setattr(mw, "_bucket_key", lambda *a, **kw: next(keys))

        async def _run():
            await mw.dispatch(self._MwReq(), _next)  # create the bucket
            mw._buckets.scans = mw._buckets.yielded = 0
            await mw.dispatch(self._MwReq(), _next)  # tracked key
            return mw._buckets.scans, mw._buckets.yielded

        scans, yielded = asyncio.run(_run())
        assert scans == 0, f"middleware scanned the whole store: scans={scans}"
        assert yielded <= 1, (
            f"middleware iterated {yielded} keys on the tracked hot path "
            f"(store holds {len(mw._buckets)} keys) — a full reversed() scan "
            "must not pass; only the O(1) tail peek may yield one key")


# ── #5425: every over-limit refusal offers the HUMAN path ──────────────────
#
# Owner ruling (2026-10-08): "we should just have rate-limits and if they want
# more they need to speak with us". The route for a customer at a ceiling is a
# CONVERSATION, so every refusal that tells a customer about a limit must also
# tell them they can talk to us.
#
#: builder call -> the POSITION of its message argument. `_key_limit_refusal`
#: takes it first; `_cmd_fail(json_mode, error, message)` takes it THIRD. The
#: earlier `args[:1]` form examined `json_mode` for every `_cmd_fail` call,
#: found no string, and skipped the CLI entirely — the guard passed while
#: claiming to cover it.
_REFUSAL_MESSAGE_ARG = {"_key_limit_refusal": 0, "_cmd_fail": 2}

# ⚠️ The FIRST version of this guard enumerated three literal phrases in one
# file and was therefore invariant to any surface worded or sited differently —
# it passed on a tree that missed SIX real refusals (the shared quota gate, the
# graph/custom-graph/backups/org-purchase/free-team-join ceilings), and a
# reviewer then showed it could pass on a tree missing two MORE (the
# `InvitationError` member-limit refusal and the CLI's hardcoded 402). It is now
# DERIVED, and its boundary is stated rather than implied: it judges LITERAL
# messages at the point a refusal is constructed. A `detail=str(exc)` passthrough
# cannot be judged here — the raise site that built that exception is what this
# covers, which is why the raise-site classes below are in the universe.


class TestOverLimitSurfacesOfferTheHumanPath:
    """Universe = a **construct** AND a **property**.

    construct — how a refusal message is constructed:
      * ``HTTPException(detail=<literal>)``,
      * a refusal-builder call (``_key_limit_refusal`` / ``_cmd_fail``),
      * ``raise <RefusalError>(<literal>, ...)`` — the raise-site form the
        earlier version could not see at all (``InvitationError``,
        ``ControlPlaneError``, ``QuotaExceededError``);
    property — the message is ABOUT A LIMIT (a WORD SET, not phrases, so a
      surface worded differently still lands in the universe).

    Compliance is the SEAM (``with_limit_contact(...)``), not a mention of a
    constant: the seam also terminates the sentence, and 15 of 22 hand-written
    concatenations got that wrong.

    BOUNDARY (round 4, P2 — a claim, not a hope). This guard reads PYTHON
    source in ``MODULES``. It CANNOT see a ceiling rendered in the dashboard,
    which was a real gap: ``website/apps/dashboard/src/{keyAllowance,nodeUsage,
    main.jsx}`` build their own limit copy and DISCARD the server's ``detail``,
    so every assertion here passed while a customer hitting a cap in the UI
    was never told. That side is now covered by
    ``website/apps/dashboard/src/limitContact.test.js`` — a name that says what
    it is, because the omission here was silent for two rounds.
    """


    REFUSAL_ERRORS = ("QuotaExceededError", "QuotaCheckError", "InvitationError",
                      "ControlPlaneError")
    #: Refusal classes declared in MODULES itself. A raise site naming one of
    #: these is in the universe even when the class is not literally in
    #: REFUSAL_ERRORS — round 4 found ``CohortCostCapExceeded``
    #: (:mod:`tortoise.cohort_cost`), a ``QuotaExceededError`` SUBCLASS, raising
    #: a customer-facing limit message that a name-only rule could not see. The
    #: relation is derived by walking the bases, and this tuple is asserted
    #: non-vacuous below so a rename cannot silently empty it.
    REFUSAL_SUBCLASSES = ("CohortCostCapExceeded",)
    MODULES = ("tortoise/hosted_api.py", "tortoise/quota.py",
               "tortoise/cohort_cost.py", "tortoise/supabase_control.py",
               "tortoise/sdk.py", "tortoise/__main__.py",
               # #9567: DECLARED on purpose, not forgotten. This module holds the
               # only real 402 allowance ceiling (`allowance_gate.py:772`, the
               # over-allowance `QuotaExceededError`, correctly wrapped in
               # `with_limit_contact`) plus the fail-closed refusals around it.
               # Leaving it out made the boundary implicit: a future edit that
               # dropped the seam on the ceiling would have reddened nothing.
               "tortoise/allowance_gate.py")
    # Whole words, matched with word boundaries (#16641): the earlier substring
    # rule treated "frontier" as "tier" and "unlimited"/"rate-limited" as
    # "limit", pulling unrelated validation errors into the #5425 universe.
    LIMIT_WORDS = ("limit", "quota", "upgrade", "cap", "plan", "tier",
                   "maximum", "max", "allowance", "ceiling",
                   # round 5: a ceiling worded as a COUNT. "You can only have
                   # one free organization" is a limit with none of the words
                   # above — the property is ABOUT A CEILING, not the noun.
                   "only have")

    #: Reasons a message does NOT need the contact path. Each names a CATEGORY,
    #: so an exemption is a deliberate act rather than a silent pass: a
    #: fail-closed SERVER fault is not a customer ceiling, a TECHNICAL cap's
    #: remedy is a smaller input, and a THROTTLE already names its next step.
    NO_CONTACT_NEEDED = (
        "Quota check failed", "unknown quota resource", "team limits missing",
        "quota count failed", "team limits max_points invalid",
        # #4051: a limit that cannot be READ from the org's own source is the
        # SAME fail-closed SERVER-fault category as "team limits missing" /
        # "quota count failed" above — corrupt state on our side, not a
        # customer ceiling. Offering the upgrade path here would promise a
        # plan that cannot lift a data fault.
        "unreadable for resource",
        # #9567: the allowance GATE could not be IMPORTED. That is the same
        # fail-closed SERVER-fault category as "unreadable for resource"
        # above — a deploy/drift fault on our own side. No plan a customer
        # could buy lifts an ImportError, so offering "need more? contact
        # support" here would promise an upgrade path that cannot exist.
        # (Precedent: f8970b536 added the "unreadable for resource" message
        # and THIS exemption together, for exactly this reason.)
        "the allowance gate could not be loaded",
        "the allowance gate is unavailable",
        # #9567: the allowance module's OWN fail-closed refusals. Each is a
        # fault on OUR side that no plan can lift, so the contact path would be
        # the false promise this list exists to prevent:
        #   - the resolver faulted trying to carry the allowance keys;
        #   - the configured limit value is unreadable;
        #   - a dimension declared BLOCKED (our meter contract forbids capping
        #     on it — `graph_storage`'s HNSW under-report, `postgres_storage`'s
        #     DB-grain attribution) was configured anyway;
        #   - a configured allowance has NO reading from its meter.
        # The CUSTOMER ceiling is `allowance_gate.py:772`'s QuotaExceededError,
        # which carries the seam itself — and now that the module is in MODULES,
        # dropping that seam reds this gate instead of passing silently.
        "the team allowances could not be resolved for",
        "unreadable for dimension",
        # #13084: a NEGATIVE configured amount is the SAME corrupt-state category
        # as "unreadable for dimension" directly above. The artifact spells
        # "unset" as `0` (free/anon); a negative is a hand-edited figure on OUR
        # side that no plan a customer buys can lift — and it is refused instead
        # of being folded into "unset", because folding it would leave the tier
        # silently UNCAPPED. Registered as a CATEGORY entry, never by rewording
        # the message (the #10142 rule the "pricing.json tier" row below follows).
        "is negative for dimension",
        # #13084: the ARMING seam's own fail-closed arm — a hand-edited or
        # truncated ``pricing.json`` amount that `int()` cannot read. It is the
        # SAME category as "unreadable for dimension" two lines above (the
        # configured limit VALUE is unreadable, i.e. corrupt state on OUR side),
        # and the reason it needs its own row is structural, not stylistic: this
        # guard reads the raise site's LITERAL, and this message is built in
        # `quota._arm_graph_storage` from an f-string whose text reads
        # "pricing.json tier … is unreadable (…)" — the word "tier" puts it in
        # the universe, and no other row matches it. Registered as a CATEGORY
        # entry, never by rewording the message (the rule #10142/f8970b536 set).
        "pricing.json tier",
        # #16641: the stored-limit coercion fault (`quota.coerce_limit`) —
        # corrupt state on OUR side, the same fail-closed SERVER-fault category
        # as "unreadable for resource" above. No plan a customer buys lifts a
        # stored limit that cannot be read as an int.
        " unreadable (",
        "has an allowance configured for team",
        "usage has no reading for team",
        # #15647: the three fail-closed arms whose bodies used to interpolate the
        # FOREIGN fault — a control-plane RPC name and its upstream host/port
        # (`cp-internal.supabase.internal`, `port=5432`) reached a tenant through
        # `Quota check failed: {e}`. Each now answers CURATED text and logs the
        # fault at ERROR with its traceback, so the customer reads the category
        # and the operator reads the cause. Same SERVER-fault category as
        # "quota count failed" / "has an allowance configured" above: no plan a
        # customer buys lifts a datastore fault, so the contact path here would
        # be the false promise this list exists to prevent. Registered as three
        # CATEGORY entries, never by rewording the messages (#10142, f8970b536).
        # Entered the universe on "unlimited"/"ceiling" in their own prose.
        "usage could not be counted for this team",
        "cost cohort could not be resolved",
        "usage could not be measured for team",
        # #4051 (this lane): the gate builds the SDK whose graph it counts
        # (`quota._resolve_count_sdk` calls the `sdk_factory`), so a
        # CONSTRUCTION fault is now a reachable fail-closed arm — the third of
        # the same SERVER-fault category as "quota count failed" directly above
        # (that is the arm `_count_resource` raises when the count itself fails;
        # this is the arm that fires one step earlier, when the handle a
        # graph-scoped count reads through cannot be made) and "unreadable for
        # resource" (corrupt state on our side, never a customer ceiling — no
        # plan lifts it).
        # `_check_org_limit` wraps it as "Quota check failed: ...", which IS the
        # exempted prefix — but this guard reads raise-site LITERALS, and the wrap
        # happens at the HTTPException site in another module, so the literal here
        # needs its own entry or the arm reads as an unregistered ceiling refusal.
        # Registered the same way the previous arm was (#10142, f8970b536): a new
        # fail-closed arm gets a category entry, not a rewritten message.
        "quota count sdk unavailable",
        # #10967: the CAPTURE door's own 503 when the allowance carry misses its
        # control-plane bound (`hosted_api._capture_control_plane_unavailable`).
        # Same category as "the team allowances could not be resolved for" a few
        # lines above, and for the same reason: the customer hit no ceiling — WE
        # failed to READ their allowance, and the message says exactly that
        # ("this team's plan limits could not be read"). No plan a customer could
        # buy lifts a control-plane stall, so the retry it advertises is the only
        # true remedy and the contact path would promise an upgrade that cannot
        # exist. Registered as a category entry, not a rewritten message, which is
        # this list's own rule (#10142, f8970b536).
        "this team's plan limits could not be read",
        # #10015 row 28: the ACCOUNT read's store-MISMATCH refusal, the same
        # fail-closed SERVER-fault category as "unreadable for resource" and
        # "the team allowances could not be resolved for" above. The account row
        # exists in this SDK's own control plane but not in the registry the
        # plan's WRITE gates resolve (`quota.resolve_org_limits` reads
        # TORTOISE_DB_URI / TORTOISE_DB_PATH, never the caller's handle), so the
        # read refuses rather than substituting another store's cap onto the
        # money surface. The customer hit no ceiling — no plan they could buy
        # lifts a deployment pointing at two stores — and the message's own
        # remedy is to point the process at the store the gates read.
        # Registered as a CATEGORY entry, not a rewritten message, which is this
        # list's own rule (#10142, f8970b536): the sentence carries the only
        # true remedy, and appending the contact path would promise an upgrade
        # that cannot exist. Measured: without this row the raise at
        # `tortoise/sdk.py` reds `test-slow (c)` on the merge tree.
        "get_organisation_account cannot answer for",
        # #14415 (this lane, measured red on `test-slow (b)` at `af2e482c4317`):
        # the BATCH estimate's two 503 arms — `_graph_offload`/`_usage_reader`
        # reported `read_error`/`period_error`, and the reader RAISED. Both
        # refuse retryably (`Retry-After: 30`) *in order to* keep the `$1.50/1M`
        # overage from being priced against a figure we could not read (owner
        # #14275 §4: "so the overage is never discovered on the bill"). That is
        # the fail-closed SERVER-fault category of "unreadable for resource"
        # above, not a customer ceiling: no plan a customer buys lifts a metering
        # blip, so the contact path here would promise an upgrade that cannot
        # exist — and the sentence already carries the only true remedy
        # (re-send in a few seconds). Entered the universe on the word
        # "allowance" in "the batch's allowance impact cannot be priced
        # honestly". Registered as a CATEGORY entry, never by rewording the
        # message — this list's own rule (#10142, f8970b536).
        "could not read this team's extraction usage",
        "resolve_org_limits requires a org_id", "cohort is larger than the",
        "cannot bound anything", "cannot be evaluated",
        "an unscoped cap would apply", "Import artifact exceeds the size cap",
        "Artifact exceeds the team graph size cap", "Session turn cap exceeded",
        # ⚠️ `Too many registration attempts` is RETAINED while NO refusal's
        # prose matches it any more (#12992 review P3, measured). The `/v1/signup/email`
        # 429 builds `detail={"message": …, "error_code": "over_request_rate_limit_ip"}`
        # and used to enter this universe on the VALUE of `error_code`,
        # which contains "limit" — the guard was asking its one question of a field
        # name. Now that a dict's prose is its `message` value, that sentence names
        # its next step and carries no `LIMIT_WORDS`, so the site is OUTSIDE the
        # universe and this row exempts nothing. Kept rather than deleted because
        # it is this registry's normal state for a THROTTLE (the seam-body row below
        # is unmatched for the same reason) and because deleting it would silently
        # re-arm: a future edit that gave that message limit prose would then be a
        # RED demanding a fresh decision, which is the correct outcome, whereas an
        # inert row plus this note is the one that a reader can audit.
        "Too many registration attempts", "Signup is rate-limited right now",
        # #3514: the demand surface's two THROTTLES. Each names its next step
        # ("retry shortly", plus the `Retry-After` header), so there is no
        # ceiling to buy out of and nothing for the human path to resolve — the
        # same category as the two signup throttles above. The rate cap bounds
        # RATE and the cardinality cap bounds DISTINCT KEYS; neither is a
        # plan/quota limit, so offering an upgrade would be a false promise.
        "demand rate cap exceeded",
        "integration-key cardinality cap reached",
        # #16641: whole-word matching put three messages that mention a cap in
        # the universe that the old space-padded substrings skipped. Each is a
        # category already covered above, not a customer ceiling:
        #   - the claim-attempt throttle names its next step and returns 429
        #     with Retry-After (same THROTTLE category as the two signup rows);
        #   - the DERIVED-cap encoder fault is an internal gap, not a refusal of
        #     the caller (the write gate DOES enforce the cap);
        #   - a malformed cohort start is an operator misconfiguration refused
        #     fail-closed before it can silently disarm the cap.
        "Too many claim attempts",
        "has a DERIVED cap",
        "is not ISO-8601",
        # the seam's own body: it IS the contact path (and must not recurse)
        "Need more? Contact support@premiselabs.co.",
    )

    @classmethod
    def _mentions_limit(cls, text):
        """True when ``text`` names a limit as a whole word (plural allowed)."""
        for word in cls.LIMIT_WORDS:
            pattern = rf"\b{re.escape(word)}s?\b" if " " not in word \
                else rf"\b{re.escape(word)}\b"
            if re.search(pattern, text, re.IGNORECASE):
                return True
        return False

    def _refusal_class_names(self, trees):
        """Every class name in MODULES that IS or SUBCLASSES a refusal error.

        Round 4: a raise site naming a refusal SUBCLASS was invisible to a rule
        that compared against :attr:`REFUSAL_ERRORS` by name (``in``, not
        ``issubclass``). Walk the declared bases across every module so
        ``class CohortCostCapExceeded(QuotaExceededError)`` counts.
        """
        bases, all_names = {}, set()
        for tree in trees.values():
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    all_names.add(node.name)
                    bases[node.name] = {
                        b.id if isinstance(b, ast.Name) else
                        (b.attr if isinstance(b, ast.Attribute) else "")
                        for b in node.bases}
        names = set(self.REFUSAL_ERRORS)
        changed = True
        while changed:          # transitive: a subclass of a subclass counts
            changed = False
            for cls, bs in bases.items():
                if cls not in names and bs & names:
                    names.add(cls)
                    changed = True
        # A name in REFUSAL_SUBCLASSES that is NOT declared anywhere is a
        # pinned expectation going stale — surface it, never skip it.
        for pinned in self.REFUSAL_SUBCLASSES:
            if pinned not in all_names:
                names.add(pinned)
        return names

    def _detail_builders(self, trees):
        """Module-level functions that RETURN a detail dict, name → [value nodes].

        Round 5: a raise site written ``HTTPException(detail=_some_builder(...))``
        has no string literal in its own argument subtree, so a rule that only
        reads literals skipped it entirely — ``_one_free_org_detail`` (a
        customer-facing free-org ceiling) escaped the universe that way. Resolve
        the callee instead: any module-level function whose ``return`` is a dict
        literal carrying a ``message`` key contributes that value.
        """
        out = {}
        for tree in trees.values():
            for node in tree.body if isinstance(tree, ast.Module) else []:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                vals = [v for ret in ast.walk(node)
                        if isinstance(ret, ast.Return) and isinstance(ret.value, ast.Dict)
                        for k, v in zip(ret.value.keys, ret.value.values, strict=True)
                        if isinstance(k, ast.Constant) and k.value == "message"]
                if vals:
                    out.setdefault(node.name, []).extend(vals)
        return out

    def _str_constants(self, trees):
        """Module-level ``NAME = <str>`` text, per module: ``rel -> {name: text}``.

        A customer-facing refusal message is now routinely written as ONE shared
        constant so the raise site and the surface that reports it cannot drift
        (`_CAPTURE_CAPACITY_CODE` is read by both `_reserve_capture_slot` and
        `/health`'s capture block — the MESSAGE constant is NOT: `_capture_health`
        publishes the code and the retry-after only, so naming it here would
        claim a drift-protection that does not exist). A name resolves to no literal of its own, and
        what happens next depends on the SHAPE of the `detail=` node — so state both
        instead of one consequence (#12992 review, P3: an earlier cut of this
        docstring claimed the only outcome was INVISIBILITY, which is the wrong
        omission mode for the dict shapes this map exists for):

        * a **plain-str** detail that is a bare name — `detail=_SOME_MESSAGE` —
          renders to `""` and the site falls into the documented "non-literal" skip
          below: genuinely INVISIBLE, which is the case this map rescues;
        * a **dict** detail — `detail={"code": _CODE, "message": _MSG, …}` — is not
          skipped: `_prose` finds the `message` key, the unresolved `Name` renders to
          `""`, and the whole-subtree fallback then yields the dict's KEYS. That is
          non-empty, it contains "limit", so the site is IN-UNIVERSE and FAILS the
          human-path question rather than vanishing — the false red this PR's
          `MEMORY.md` entry records (measured: the capacity 429 was reported
          uncompliant). Resolving the constant removes that false red; it is not what
          keeps the site visible.

        ⛔ Resolution is PER MODULE, never one cross-module map: two modules may
        spell the same name differently, and a shared map would bind one
        module's prose to another module's raise site.

        Only a plain ``NAME = "..."`` / ``NAME: str = "..."`` is resolved. A
        computed value has no prose to read and stays with the non-literal skip,
        stated rather than guessed at.
        """
        out = {}
        for rel, tree in trees.items():
            consts = {}
            for node in tree.body if isinstance(tree, ast.Module) else []:
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, ast.AnnAssign):
                    targets, value = [node.target], node.value
                else:
                    continue
                if not (isinstance(value, ast.Constant)
                        and isinstance(value.value, str)):
                    continue
                for tgt in targets:
                    if isinstance(tgt, ast.Name):
                        consts[tgt.id] = value.value
            out[rel] = consts
        return out

    @staticmethod
    def _render(node, consts):
        """The string constants a node contributes, with `Name`s resolved.

        Joined with a space so independent fragments stay separate words: the
        old concatenation fabricated tokens like "usedlimitunit" across dict
        keys, which whole-word limit matching would mistake for prose (#16641).
        """
        parts = []
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                if child.value:
                    parts.append(child.value)
            elif isinstance(child, ast.Name) and child.id in consts \
                    and consts[child.id]:
                parts.append(consts[child.id])
        return " ".join(parts)

    @classmethod
    def _prose(cls, val, consts):
        """The customer-facing PROSE of a ``detail=`` value.

        ⛔ FOR A DICT THE PROSE IS THE ``message`` VALUE — never every string
        constant in the subtree. ``ast.walk`` over
        ``detail={"code": …, "message": …}`` yields the KEYS, so a typed
        refusal whose values are module constants produced the "prose"
        ``codemessageretry_afterin_flightlimit``. That string CONTAINS "limit",
        so the refusal entered this universe carrying none of the sentence the
        customer is shown, and the one thing this file exists to check (does the
        sentence offer the human path) was asked of the field names (#12992:
        the capacity 429 in ``_reserve_capture_slot`` was reported as an
        uncompliant over-limit refusal, with its `detail` printed as its own
        keys).

        ⛔ THE `message` READING MUST NOT BE ABLE TO MAKE A REFUSAL INVISIBLE
        *BY RESOLVING TO NOTHING*, which is why it is a PREFERENCE with a fallback
        and not a substitution (measured, #12992 review P1). ⛔ **The scope of that
        guarantee is exactly "resolves to nothing", and saying more would be false**
        (this PR's own review, P3): the fallback cannot rescue a dict whose LIMIT
        vocabulary lives in `code` / `error_code` while its `message` is ordinary
        prose — that site MOVES OUT OF THE UNIVERSE on the message reading. Measured
        example, in the product module this guard scans: the `/v1/signup/email` 429 (the
        shared register limiter's refusal ENRICHED on the signup surface — `/v1/register`'s
        own consumption of that limiter still raises a bare-string detail) used to enter on the
        `error_code` value `over_request_rate_limit_ip`, and under the message-preferred reading
        it is outside the universe and the row that cites it exempts nothing (the row
        is kept, and says so). No site is LOST here today — the class's own population
        `_refusal_messages()` is 76 rows at this head (36 compliant, 40
        category-exempt, 0 missed), with the capacity 429 correctly out of it (an
        earlier cut of this sentence said 41 rows, a count from a much earlier
        base; re-derive it rather than carrying it) — so this is a stated RESIDUAL of the
        reading, not a live gap: a refusal is invisible only if it never becomes
        in-universe, which is the direction this guard cannot see. That is the
        boundary the class's own note below records. `_ingest_rate_limited`
        (``hosted_api.py:11061``) builds ``"message": with_limit_contact(message)``
        — a CALL, so the message-only reading resolves to the empty string and
        the generic non-literal skip below swallowed the site ENTIRELY. It was
        in-universe and COMPLIANT before (it entered on the keys and its source
        segment carries the seam), i.e. the one shape that proves a dict refusal
        CAN carry the human path stopped being checked at all — and a removal of
        its `with_limit_contact` seam then stayed green. So: read the `message`
        value when it yields prose; when it yields NOTHING (a call, a bare
        variable, a nested expression) fall back to the whole subtree, which is
        the reading that site had before. A dict with no ``message`` key takes
        the same fallback.

        A ``Name`` is resolved through the module's own string constants (see
        `_str_constants`); anything else contributes nothing to `_render` and is
        left to the non-literal skip.
        """
        if isinstance(val, ast.Dict):
            for k, v in zip(val.keys, val.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "message":
                    keyed = cls._render(v, consts)
                    if keyed.strip():
                        return keyed
        return cls._render(val, consts)

    def _refusal_messages(self):
        """Yield (module, line, construct, text, compliant) per refusal."""
        root = pathlib.Path(__file__).resolve().parent.parent
        trees = {}
        for rel in self.MODULES:
            path = root / rel
            if path.exists():
                trees[rel] = ast.parse(path.read_text(encoding="utf-8"))
        refusal_classes = self._refusal_class_names(trees)
        detail_builders = self._detail_builders(trees)
        str_constants = self._str_constants(trees)
        for rel in self.MODULES:
            path = root / rel
            if not path.exists():       # a module move must not silently skip
                yield rel, 0, "MISSING MODULE", rel, False
                continue
            src = path.read_text(encoding="utf-8")
            for node in ast.walk(trees[rel]):
                pairs = []
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = fn.id if isinstance(fn, ast.Name) else (
                        fn.attr if isinstance(fn, ast.Attribute) else "")
                    if name == "HTTPException":
                        pairs = [("HTTPException", kw.value)
                                 for kw in node.keywords if kw.arg == "detail"]
                        # round 5: a detail BUILDER holds no literal of its own.
                        for _c, val in list(pairs):
                            if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) \
                                    and val.func.id in detail_builders:
                                pairs += [(f"detail {val.func.id}", v)
                                          for v in detail_builders[val.func.id]]
                    elif name in _REFUSAL_MESSAGE_ARG:
                        idx = _REFUSAL_MESSAGE_ARG[name]
                        if len(node.args) > idx:
                            pairs = [(name, node.args[idx])]
                elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    fn = node.exc.func
                    name = fn.id if isinstance(fn, ast.Name) else ""
                    if name in refusal_classes:
                        pairs = [(f"raise {name}", a) for a in node.exc.args[:1]]
                for construct, val in pairs:
                    text = self._prose(val, str_constants.get(rel, {}))
                    if not text.strip():
                        continue    # non-literal (e.g. str(exc)) — see class doc
                    if not self._mentions_limit(text):
                        continue    # not about a limit — outside the universe
                    seg = ast.get_source_segment(src, val) or ""
                    yield rel, node.lineno, construct, text, (
                        "with_limit_contact" in seg)

    def test_the_message_reading_cannot_make_a_refusal_invisible(self):
        """A dict's `message` may be an EXPRESSION — and then the reader must not go blind.

        MUTATION THAT REDS THIS: make `_prose` return the `message` reading
        unconditionally (i.e. drop the whole-subtree fallback) -> this assertion
        fails on the first leg and, at tree level, the second leg loses
        `_ingest_rate_limited` entirely. Measured on the intermediate state of
        this very change (#12992 review P1): the site was IN-UNIVERSE and
        COMPLIANT before, and became invisible — so removing its
        `with_limit_contact` seam stayed GREEN, which is the one regression this
        file exists to catch.

        Why it happens: `_ingest_rate_limited` (``hosted_api.py:11061``) builds
        ``"message": with_limit_contact(message)`` — a CALL, so `ast.walk`
        yields no `Constant` and no resolvable `Name`, and the message-only
        reading is the empty string that the generic non-literal skip discards.
        """
        import ast as _ast
        # leg 1 — the SHAPE, in isolation: a dict whose message is a call.
        call = _ast.parse(
            'f(status_code=429, detail={"code": "ingest_rate_limited", '
            '"message": with_limit_contact(m)})').body[0].value
        val = next(kw.value for kw in call.keywords if kw.arg == "detail")
        assert self._prose(val, {}) != "", (
            "a dict detail whose `message` is a CALL resolved to empty prose — "
            "the message-only reading must fall back to the whole subtree, or "
            "the site is silently skipped as 'non-literal'")
        # leg 2 — the REAL site, where the cost lands: it must still be found AND
        # still be compliant (its source segment carries the seam).
        ingest = [r for r in self._refusal_messages() if "ingest_rate_limited" in r[3]]
        assert ingest, (
            "the `429 ingest_rate_limited` refusal is no longer in the universe — "
            "a dict detail whose message is an expression was made invisible "
            "(#12992 review P1)")
        assert all(ok for *_r, ok in ingest), (
            f"a compliance check was LOST, not re-verdicted: {ingest}")

    def test_limit_matching_is_whole_word_and_separates_read_errors(self):
        """#16641: "frontier" is not a tier, and an unreadable limit is not a
        customer ceiling; genuine over-limit refusals must still be in-universe."""
        assert not self._mentions_limit(
            "sync_cursor on an analytic connector cannot be forged or regressed "
            "— it must match the latest contiguous committed frontier cursor")
        assert not self._mentions_limit("the figure as unlimited")
        assert not self._mentions_limit("Signup is rate-limited right now")
        for genuine in (
            "Team points limit reached (1). Upgrade your plan to increase it.",
            "API key limit reached.",
            "You can only have one free organization",
            "Team limits reached for this plan tier.",
        ):
            assert self._mentions_limit(genuine), genuine
        rows = list(self._refusal_messages())
        assert not any("frontier cursor" in text for _r, _l, _c, text, _ok in rows), (
            "the analytic-connector cursor validation re-entered the over-limit "
            "universe (#16641)")
        unreadable = [text for _r, _l, _c, text, _ok in rows
                      if "team limit" in text and "unreadable" in text]
        assert unreadable and all(
            any(x in text for x in self.NO_CONTACT_NEEDED) for text in unreadable
        ), f"unreadable stored limit is not exempt as a server fault: {unreadable}"

    def test_every_over_limit_refusal_offers_the_human_path(self):
        missed = [f"{rel}:{line} [{c}] {t[:66]!r}"
                  for rel, line, c, t, ok in self._refusal_messages()
                  if not ok and not any(x in t for x in self.NO_CONTACT_NEEDED)]
        assert missed == [], (
            "an over-limit refusal does not tell the customer they can talk to "
            "us (#5425): " + "; ".join(missed))

    def test_the_guard_is_not_vacuous(self):
        """A guard that cannot fail is not a guard (#4872's own lesson): the
        derivation must FIND the surfaces it claims to check, across the real
        raise-site forms, and some of them must be compliant."""
        found = list(self._refusal_messages())
        assert len(found) >= 12, f"the derivation found only {len(found)} refusals"
        assert sum(1 for *_r, ok in found if ok) >= 8, (
            "no over-limit refusal carries the contact path — the guard is "
            "asserting over an empty set")
        constructs = {c for _r, _l, c, _t, _ok in found}
        assert "_cmd_fail" in constructs, (
            "the CLI branch is not being exercised — `_cmd_fail`'s message is "
            "argument 2, and indexing it as argument 0 skips it silently")
        assert "raise InvitationError" in constructs, (
            "the raise-site form is not being seen — the member-limit refusal "
            "(the canonical 'more seats' case) would slip through")
        assert "raise CohortCostCapExceeded" in constructs, (
            "the raise-site rule is matching class NAMES only — a refusal "
            "SUBCLASS (CohortCostCapExceeded is a QuotaExceededError) raising "
            "a customer-facing limit message is then invisible, which is "
            "exactly the round-4 finding")
        assert "detail _one_free_org_detail" in constructs, (
            "the detail-BUILDER form is not being resolved — a raise site "
            "written HTTPException(detail=_builder(...)) has no literal in its "
            "argument subtree, so the free-org ceiling escapes the universe "
            "(the round-5 finding)")

    def test_the_punctuation_join_is_a_seam_not_a_hand_append(self):
        """Every append goes through the seam, and the seam is TERMINAL.

        Two defects this pins, both observed: (a) hand-appending the fragment
        produced malformed prose at 15 sites ('...invite more Need more? ...'),
        and (b) the scripted rewrite that introduced the seam rewrote the seam
        itself into a recursive call.
        """
        import tortoise.quota as q
        # The leading space is LOAD-BEARING: without it the customer reads
        # "...invite more.Need more? ..." — the malformed-prose class this seam
        # exists to eliminate. The assertion must therefore be EXACT; the
        # earlier form (a `x if c else x or True` conditional) could never fail.
        assert q.LIMIT_CONTACT.startswith(" ")
        for msg in ("Member limit reached — upgrade to invite more",
                    "API key limit reached.",
                    "Want more?",
                    "Team at max users (2). Upgrade to add more."):
            base = msg.rstrip()
            term = "" if base[-1] in ".!?" else "."
            out = q.with_limit_contact(msg)
            assert out == base + term + q.LIMIT_CONTACT, repr(out)
            assert ".." not in out and "! ." not in out and "? ." not in out
        # the seam terminates the sentence before appending
        assert q.with_limit_contact("a limit").startswith("a limit.")
        assert q.with_limit_contact("a limit.").startswith("a limit.")
        # No site may bypass the seam. The ONLY legal hand-append is the seam's
        # own body — so count, rather than assert absence (the earlier form
        # flagged the seam itself, which is a guard bug, not a product defect).
        root = pathlib.Path(__file__).resolve().parent.parent
        for rel in self.MODULES:
            src = (root / rel).read_text(encoding="utf-8")
            by_hand = src.count("+ LIMIT_CONTACT") + src.count("+ _LIMIT_CONTACT")
            expected = 1 if rel == "tortoise/quota.py" else 0
            assert by_hand == expected, (
                f"{rel} hand-appends the fragment {by_hand}x (expected "
                f"{expected}: only the seam may, once)")

    def test_the_seam_is_terminal_and_not_recursive(self):
        import tortoise.quota as q
        src = pathlib.Path(q.__file__).read_text(encoding="utf-8")
        import ast as _ast
        for node in _ast.walk(_ast.parse(src)):
            if isinstance(node, _ast.FunctionDef) and node.name == "with_limit_contact":
                body = _ast.get_source_segment(src, node) or ""
                # drop the SIGNATURE line first: it legitimately names the fn
                after_sig = body.split("\n", 1)[1] if "\n" in body else ""
                assert "with_limit_contact(" not in after_sig, (
                    "the seam calls itself — infinite recursion")
                break
        else:
            raise AssertionError("with_limit_contact is gone")

    def test_the_shared_quota_gate_carries_it(self):
        """The gate every resource refusal flows through (points/graphs/keys/
        sessions/users/documents) — the surface the first pass missed."""
        import tortoise.quota as q
        err = q.QuotaExceededError(
            "Team points limit reached (1). Upgrade your plan to increase it."
            + q.LIMIT_CONTACT)
        payload = q.quota_refusal_payload(err)
        assert "support@premiselabs.co" in payload["message"]
        # and the #4614 contract survives: the payload message IS the prose the
        # raise site wrote, verbatim — so the append never moves into the builder
        assert payload["message"] == str(err)

    def test_key_limit_refusal_default_carries_it(self):
        """The DEFAULT argument depends on the seam, and 4 call sites use it
        with no argument at all — a regression there is invisible to a
        source scan of the call sites, so pin the runtime default."""
        import tortoise.hosted_api as ha
        assert "support@premiselabs.co" in ha._key_limit_refusal()["message"]


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8582: the deterministic refusal pin for this module's client seam.

    ``POST /v1/sessions`` is the route the 2026-10-13 full-file run failed on
    (4 failed / 428 passed, every one ``assert 504 == 200``), and it is not
    exempt from the bound. No load and no wall-clock wait are involved: the
    bound is forced to 0 s, so the refusal is produced by the REAL
    ``WaitBoundMiddleware`` the production request meets. The plain-client
    control is the non-vacuity leg — it goes RED if the route is ever exempted
    (the middleware stops refusing, so the control's 504 assertion fails), so
    the conversion cannot silently become dead code.
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    assert ("POST", "/v1/sessions") not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post("/v1/sessions", json={}).status_code == 504
    with _verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post("/v1/sessions", json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/sessions answered" in message


# ── #8447 (C2): the four boundary cases, per bounded surface ──────────────
#
# The contract (`docs/architecture/BOUNDED-OPERATION-CONTRACT.md` §1):
#
#   A bounded operation must either return complete results, or mark the
#   result as incomplete and say why. It must never return a silently
#   truncated result that is indistinguishable from a complete one.
#
# ⛔ EVERY TEST BELOW ASSERTS THE MARKER, not merely the row count: "returned
# 3" passes on a silent truncation, which is the defect. The four cases the
# issue names — exactly-at-limit, limit+1, page 2 of 2, cursor exhaustion —
# are asserted per surface, and where a surface HAS no cursor the test says so
# and asserts the positive-complete marker instead (a missing instrument must
# be a recorded fact, never an untested absence).


class TestBoundedPointsListBoundaries:
    """`GET /v1/points` — limit-capped list, NO offset and NO cursor.

    Rows past the cap are unreachable by any follow-up call, so the marker is
    the ONLY completeness instrument this surface can have (#8447).
    """

    def _seed(self, client, n):
        for i in range(n):
            r = client.post("/v1/points", json={"content": f"bounded {i}"})
            assert r.status_code == 200, r.text

    def test_exactly_at_limit_is_marked_complete(self, client):
        """Boundary 1 — `limit == matches` is COMPLETE, and says so.

        The opposite failure is just as damaging: a marker that fires at
        exactly-at-limit trains every caller to ignore it (contract §4.3).
        """
        self._seed(client, 3)
        body = client.get("/v1/points", params={"limit": 3}).json()
        assert body["count"] == 3
        assert body["truncated"] is False
        assert "total_available" not in body

    def test_limit_plus_one_is_marked_incomplete(self, client):
        """Boundary 2 — one row past the cap must flip the marker, visibly."""
        self._seed(client, 4)
        body = client.get("/v1/points", params={"limit": 3}).json()
        assert body["truncated"] is True
        # The delivered page is still exactly the caller's bound ...
        assert body["count"] == 3
        assert len(body["points"]) == 3
        # ... and `count` keeps its prior meaning (rows delivered), so a caller
        # that ignores the new field is unaffected; the marker is the instrument.
        # A total would need a second COUNT over the whole graph, and publishing
        # the probe's own limit+1 would be a lower bound wearing a total's
        # clothes, so the third state (incomplete, total unknown) is the honest one.
        assert "total_available" not in body

    def test_there_is_no_page_two_so_the_marker_is_the_only_instrument(self, client):
        """Boundary 3 — "page 2 of 2" CANNOT exist here, and that is the point.

        A caller asking again gets the same three rows: the fourth is
        unreachable forever. So the response must carry the marker rather than a
        pagination field, and it must NOT pretend to carry a cursor (#8447's
        "does an exhausted cursor return an empty page, or signal completion?").
        """
        self._seed(client, 4)
        body = client.get("/v1/points", params={"limit": 3}).json()
        for absent in ("next_cursor", "cursor", "offset", "has_more", "hasMore"):
            assert absent not in body, (
                f"{absent!r} would promise a page 2 this route does not have")
        again = client.get("/v1/points", params={"limit": 3}).json()
        assert [p["id"] for p in again["points"]] == \
            [p["id"] for p in body["points"]], "the dropped row is unreachable"
        assert body["truncated"] is True

    def test_a_complete_page_says_complete_because_no_cursor_can_drain(self, client):
        """Boundary 4 — cursor exhaustion is N/A: completeness is POSITIVE.

        With no cursor there is nothing to exhaust, so "no more rows" cannot be
        expressed by an empty follow-up page. That makes the positive
        `truncated: false` load-bearing: silence would be indistinguishable
        from a truncation nobody marked.
        """
        self._seed(client, 2)
        body = client.get("/v1/points", params={"limit": 50}).json()
        assert body["truncated"] is False
        assert body["count"] == 2


class TestBoundedEventCursorBoundaries:
    """`GET /v1/events` — a real cursor (`next_cursor`), the AIP-158 case.

    ⚠️ MEASURED PROPERTY, pinned here rather than assumed: `next_cursor` is
    NEVER empty — not even on the page after the last event. So on this seam
    the completion instrument is the EMPTY `events` list, not a drained cursor.
    That is a deliberate departure from AIP-158's *"next_page_token must be
    empty at end-of-collection"* (recorded in the contract doc §3), and a
    client that loops on `while next_cursor` never terminates — which is why
    the empty-page case is asserted below instead of being left to inference.
    """

    # Every poll passes ``types=PointAdded``: the population these tests bound is
    # "the events one point-create emits", declared rather than assumed. Without
    # it a second event type on a point create would change what "exactly at
    # limit" measures, and the failure would blame the cursor.
    def _seed(self, client, n):
        for i in range(n):
            r = client.post("/v1/points", json={"content": f"event {i}"})
            assert r.status_code == 200, r.text
            assert r.json().get("id")

    def test_exactly_at_limit_is_indistinguishable_until_the_next_page(self, client):
        """Boundary 1 — a full page proves nothing; the follow-up page does."""
        self._seed(client, 3)
        page = client.get("/v1/events", params={"limit": 3, "types": "PointAdded"}).json()
        assert len(page["events"]) == 3          # full page — could be more
        assert page["next_cursor"]                # cursor never empties here
        beyond = client.get(
            "/v1/events", params={"limit": 3, "types": "PointAdded", "after": page["next_cursor"]}).json()
        assert beyond["events"] == [], "at-limit must be PROVED by an empty page"
        assert beyond["next_cursor"], "the cursor is non-empty even when drained"

    def test_limit_plus_one_needs_and_gets_a_page_two(self, client):
        """Boundary 2 — the row past the cap is REACHABLE (this is not truncation)."""
        self._seed(client, 4)
        first = client.get("/v1/events", params={"limit": 3, "types": "PointAdded"}).json()
        assert len(first["events"]) == 3
        second = client.get(
            "/v1/events", params={"limit": 3, "types": "PointAdded", "after": first["next_cursor"]}).json()
        assert len(second["events"]) == 1
        assert second["events"][0]["event_id"] not in {
            e["event_id"] for e in first["events"]}

    def test_page_two_of_two_is_short_and_that_is_the_signal(self, client):
        """Boundary 3 — page 2 of 2: short in THIS population, and PROVED complete.

        Scoped to the population these tests declare (four `PointAdded` events,
        no duplicate ids). A short page is NOT in general a completion signal —
        `tortoise/event_store.py::read_after` says so explicitly: a duplicate
        `event_id` is dropped AFTER the query's `LIMIT`, so a page of `limit`
        rows can legitimately come back with fewer distinct rows while more
        remain beyond it. What makes completion a claim HERE is the follow-up
        page, not the row count.
        """
        self._seed(client, 4)
        first = client.get("/v1/events", params={"limit": 3, "types": "PointAdded"}).json()
        second = client.get(
            "/v1/events", params={"limit": 3, "types": "PointAdded", "after": first["next_cursor"]}).json()
        assert len(second["events"]) < 3
        # The completion instrument is the EMPTY follow-up page, not the short
        # count: one more poll must find nothing rather than a row the short
        # page silently dropped. A short page alone proves nothing about a
        # drained stream (`read_after`'s duplicate-drop window).
        third = client.get(
            "/v1/events", params={"limit": 3, "types": "PointAdded", "after": second["next_cursor"]}).json()
        assert third["events"] == []

    def test_cursor_exhaustion_returns_an_empty_page_not_a_completion_signal(
            self, client):
        """Boundary 4 — exhausted cursor: empty page, cursor still non-empty.

        Pinned as a DEPARTURE, not a fix: emptying `next_cursor` at
        end-of-collection is AIP-158's shape and would change the value of a
        documented response field, so it needs a design decision (recorded as
        REMAINING on #8447). What is enforced here is that the empty page is a
        STABLE, idempotent answer — polling the same exhausted cursor forever
        returns nothing rather than replaying or erroring.
        """
        self._seed(client, 2)
        page = client.get("/v1/events", params={"limit": 2, "types": "PointAdded"}).json()
        drained = client.get(
            "/v1/events", params={"limit": 2, "types": "PointAdded", "after": page["next_cursor"]}).json()
        assert drained["events"] == []
        again = client.get(
            "/v1/events", params={"limit": 2, "types": "PointAdded", "after": drained["next_cursor"]}).json()
        assert again["events"] == []
        assert again["next_cursor"] == drained["next_cursor"]


def test_onboarding_registry_lane_genericises_all_control_plane_faults(monkeypatch):
    """#15356/#16821: display names are non-unique, so a ControlPlaneError
    from ``_org_create`` is a registry fault, never a duplicate-name 409.

    Every message (including a legacy 'already exists' text) must stay on the
    genericising path — a 400 whose only handle is the ``err_`` reference —
    with the fault's own text kept server-side.
    """
    import asyncio

    import tortoise.hosted_api as ha_mod
    from tortoise.exceptions import ControlPlaneError

    def _lane_raises(exc):
        class _Sdk:
            def _org_create(self, *_a, **_kw):
                raise exc

        # `_get_onboarding_state` reads through the SAME `_make_sdk`, so it must
        # be stubbed too or the fake SDK is what the state query gets.
        monkeypatch.setattr(ha_mod, "_get_onboarding_state", lambda _oid: {})
        monkeypatch.setattr(ha_mod, "_make_sdk", lambda **_kw: _Sdk())
        org = {"org_id": "org-1", "created_by": "user-1",
               "session_user_id": "user-1"}
        with pytest.raises(ha_mod.HTTPException) as excinfo:
            asyncio.run(
                ha_mod._create_onboarding_org_lane(org, "Duplicado", "user-1"))
        return excinfo.value

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: False)

    for _text in (
        "Team 'Duplicado' already exists",
        "postgresql://cp-db:5432/control_plane relation \"teams\" does not exist",
    ):
        fault = _lane_raises(ControlPlaneError(_text))
        assert fault.status_code == 400, fault
        assert "err_" in str(fault.detail), fault.detail
        assert "cp-db" not in str(fault.detail), fault.detail
        assert "already exists" not in str(fault.detail).lower(), fault.detail



# ── #16026 — the hosted multi-tenant error boundary (REST surfaces) ──────────
#
# A hosted response must not carry an upstream provider's or the server's own
# failure text. One test per declared threat class on the REST side; the MCP
# half lives in `tests/test_mcp_http.py`.


def _assert_hosted_ref(value) -> None:
    """The #15356 customer contract is the `err_` PREFIX, not the id's width.

    #16026 review: pinning `err_[0-9a-f]{12}` across ~20 assertions makes widening
    the id a twenty-site edit for a behaviour that did not change — the shape-pin
    the repo's test rule exists to stop.
    """
    assert isinstance(value, str) and value.startswith("err_"), value
    assert len(value) > len("err_") + 3, value


class TestHostedErrorBoundary16026:
    """Threat classes 1, 2, 6 and 7 on `POST /v1/sessions` and the job bodies."""

    _UPSTREAM_ERROR = ("OpenRouter 402 Payment Required — Key limit exceeded at "
                       "https://openrouter.ai/api/v1/chat/completions")
    _LATE_WARNING = ("RuntimeError: upstream https://api.deepseek.com/v1 "
                     "returned 402 Payment Required")

    def test_receipt_and_subline_fail_closed_including_a_LATE_warning(
            self, client, monkeypatch, caplog):
        """The receipt, the per-harness sub-line and the log correlation at once.

        The raw text is planted in BOTH the extractor's errors AND the warning
        appended at the last possible moment before the receipt is built (the
        connection nudge) — the shape a single early sanitization would miss.
        """
        import tortoise.extractor_v2 as ev2

        def _v2_out(*a, **kw):
            return {
                "session_id": kw.get("session_id", "s"),
                "story_arc": "", "embed_list": {},
                "search": {"mode": "embedded", "degraded": True},
                "payload": None,
                "chain_notes": [], "link_before_create": [], "supersessions": [],
                "warnings": [], "minted_kinds": [],
                "errors": [self._UPSTREAM_ERROR],
                # ⛔ The extractor folds a RAW exception into its telemetry on
                # exactly this failure (`extractor_v2` gap-fill), and the receipt
                # copies `stats` verbatim — so this is the sibling field the
                # boundary must reach (review cycle 1, P1).
                "stats": {"llm": {"calls": 1}, "recovery": {},
                          "partial_gap_fill": {
                              "armed": True, "fired": False,
                              "error": "ConnectError: 402 Payment Required at "
                                       "https://api.deepseek.com/v1",
                              # #11002 sibling key: the grounding-gate crash
                              # marker must be scrubbed too if it ever carries
                              # raw text (today it is a bool, but the boundary
                              # covers the key).
                              "sourcing_check_error": "ValueError: leak "
                                                      "fixture-provider-secret"},
                          "renarrate": {
                              "fired": False,
                              "retry_failed": "ConnectError: leaked "
                                              "fixture-renarrate-secret at "
                                              "https://api.deepseek.com/v1"}},
                "error_census": {"upstream_payment_required": 1},
            }

        monkeypatch.setattr(ev2, "extract_session_v2", _v2_out)
        # The LAST append before `resp` is built (see `_report_capture`).
        monkeypatch.setattr(_ha_mod, "_capture_connection_warning",
                            lambda *a, **k: self._LATE_WARNING)

        r = client.post("/v1/sessions", json={
            "harness": "claude", "session_id": "boundary-16026",
            "conversation": [{"role": "user", "content": "Let's use PostgreSQL."}]})
        assert r.status_code == 200, r.text
        body = r.json()

        # 1. The receipt carries NO provider text, anywhere. (`report_url` is the
        # one `https://` the receipt is SUPPOSED to carry — it is our curated
        # bug-report link, and the per-leak assertions below never match it.)
        for leak in ("Payment Required", "Key limit exceeded", "openrouter.ai",
                     "api.deepseek.com", "RuntimeError", "openrouter",
                     "fixture-provider-secret", "fixture-renarrate-secret"):
            assert leak not in r.text, (leak, r.text)
        assert body["diagnostics"] == [], body["diagnostics"]
        ref = body["error_ref"]
        _assert_hosted_ref(ref)
        # The unmapped extractor error has no curated headline → the generic
        # sentence, carrying the ref.
        assert any(hosted_err_sentence.format(ref=ref) in e
                   for e in body["errors"]), body["errors"]
        # The late warning became the post-step sentence, under the SAME ref.
        assert any(hosted_warn_sentence.format(ref=ref) in w
                   for w in body["warnings"]), body["warnings"]
        # ...and so did the extractor's own telemetry: `stats` is copied onto the
        # receipt verbatim, so the raw `TypeName: …` the gap-fill stage records
        # there had to be reached too (review cycle 1, P1).
        assert "partial_gap_fill" in body["stats"], body["stats"]
        gap_error = body["stats"]["partial_gap_fill"].get("error")
        assert gap_error == hosted_warn_sentence.format(ref=ref), gap_error

        # 2. The dashboard sub-line is built from the SANITIZED errors.
        state = _ha_mod._get_onboarding_state(TEST_ORG_ID)
        last_error = state.get("session_capture_last_error_claude")
        assert last_error and ref in last_error, (last_error, state)
        for leak in ("Payment Required", "openrouter", "https://"):
            assert leak not in last_error, (leak, last_error)

        # 3. The operator's half: the raw text is in the server log beside the
        #    SAME ref, so a support ticket quoting it reaches the failure.
        logged = [rec.getMessage() for rec in caplog.records
                  if ref in rec.getMessage()]
        assert any("Payment Required" in m for m in logged), logged

    def test_batch_status_and_cancel_never_publish_a_raw_item_reason(
            self, client, monkeypatch):
        """Threat class 6: BOTH batch doors sanitize; curated reasons survive."""
        from tortoise import batch_ingest as bi

        store = bi.InMemoryBatchStore()
        monkeypatch.setattr(_ha_mod, "_batch_store_for", lambda org: store)
        monkeypatch.setattr(_ha_mod._BATCH_WORKER, "submit",
                            lambda fn, *a, **k: True)

        r = client.post("/v1/batches", json={"items": [
            {"ref": "/d/curated.md"}, {"ref": "/d/raw.md"}]})
        assert r.status_code == 201, r.text
        batch_id = r.json()["batch_id"]
        items = store.items(TEST_ORG_ID, batch_id)
        coord = bi.BatchCoordinator(store)
        reasons = ["non-UTF-8 content (decode failure)",
                   "RuntimeError: 402 Payment Required at "
                   "https://api.deepseek.com"]
        for item, reason in zip(items, reasons, strict=True):
            coord.advance(TEST_ORG_ID, item, bi.BatchItemState.EXTRACTING,
                          attempt=True)
            coord.advance(TEST_ORG_ID, item, bi.BatchItemState.FAILED,
                          reason=reason)

        # The status door is POLLED: the ref must be the same on every read of one
        # unchanged failure, or the customer's quotable id changes under them and
        # every poll re-logs the fault (review cycle 1, P2).
        first = client.get(f"/v1/batches/{batch_id}").json()
        second = client.get(f"/v1/batches/{batch_id}").json()
        raw_first = {i["ref"]: i["reason"] for i in first["items"]}["/d/raw.md"]
        raw_second = {i["ref"]: i["reason"] for i in second["items"]}["/d/raw.md"]
        assert raw_first == raw_second, (raw_first, raw_second)

        for door in ("get", "cancel"):
            resp = (client.get(f"/v1/batches/{batch_id}") if door == "get"
                    else client.post(f"/v1/batches/{batch_id}/cancel"))
            assert resp.status_code == 200, (door, resp.text)
            payload = json.dumps(resp.json())
            for leak in ("Payment Required", "deepseek", "RuntimeError",
                         "https://"):
                assert leak not in payload, (door, leak, payload)
            by_ref = {i["ref"]: i for i in resp.json()["items"]}
            assert by_ref["/d/curated.md"]["reason"].startswith("non-UTF-8"), door
            assert re.search(r"err_[0-9a-zA-Z]+", by_ref["/d/raw.md"]["reason"]), \
                door

    def test_github_index_job_separates_customer_fetch_errors_from_infra_faults(
            self, monkeypatch):
        """Threat classes 2 and 6 for the GitHub walk.

        A per-item error from the indexer's own loop is sanitized (the raw one
        replaced, a quota prompt kept), and an unexpected exception on the walk
        fails closed. A `GitHubFetchError` about the CUSTOMER's own token is the
        control: it stays readable, because four live lifecycle tests depend on
        that sentence reaching the customer.
        """
        from tortoise.indexer.github_indexer import GitHubFetchError

        # ── the control: a customer-actionable fetch error stays readable ────
        job = self._run_index_job(
            monkeypatch,
            fetch_error=GitHubFetchError(
                "GitHub API 401 Unauthorized for acme/api — re-connect GitHub"))
        assert job["status"] == "failed", job
        assert "401 Unauthorized" in job["error"], job
        assert "re-connect GitHub" in job["error"], job

        # ── per-item errors: raw text replaced, the quota prompt kept ────────
        job = self._run_index_job(monkeypatch, extra_errors=[
            "acme/api#7: RuntimeError: connect to "
            "postgres://admin:hunter2@db.internal:5432 failed",
            # A quota-COUNT failure, not a quota refusal: it names our tables, so
            # the allowlist must be the PROMPT vocabulary, not the word "quota".
            "acme/api#8: quota check failed: could not read table plans_v2",
            "Team points limit reached: upgrade your plan."])
        assert job["status"] == "completed", job
        joined = json.dumps(job["errors"])
        assert "postgres://" not in joined and "hunter2" not in joined, joined
        assert "db.internal" not in joined, joined
        assert "Team points limit reached" in joined, joined
        assert "plans_v2" not in joined, joined
        assert re.search(r"err_[0-9a-zA-Z]+", joined), joined

        # ── the wrapped fault: the same class, carrying server-side text ─────
        wrapped = self._run_index_job(
            monkeypatch,
            fetch_error=GitHubFetchError(
                "docs staging failed for acme/api: TORTOISE_INGEST_BASE_DIR is "
                "not set"))
        assert wrapped["status"] == "failed", wrapped
        for leak in ("docs staging failed", "TORTOISE_INGEST_BASE_DIR"):
            assert leak not in wrapped["error"], (leak, wrapped)
        assert re.search(r"err_[0-9a-zA-Z]+", wrapped["error"]), wrapped

    def test_docs_index_job_payload_never_echoes_a_foreign_exception(
            self, monkeypatch, caplog):
        """#15568: every docs-job failure arm publishes a ref, not the exception.

        The three arms that can carry a foreign exception's own text: the walk's
        `docs staging failed for …` wrapper (per-repo `errors`), the corpus-ingest
        `except Exception`, and the outer catch-all. Each is forced with a fault
        carrying a `host:port`, an absolute path, an `s3://` key and a credential —
        the polled job body must carry NONE of them plus a quotable `err_…`, while
        the operator's log keeps the text under that same ref (indicator 2).
        """
        from tortoise.indexer.github_indexer import GitHubFetchError

        leak = ("s3://secret-bucket", "db.internal:5432", "/var/lib",
                "hunter2", "RuntimeError")
        fault = ("s3://secret-bucket/key db.internal:5432 /var/lib/tortoise "
                 "hunter2")

        # ── the walk's own wrapper: per-repo error, the walk continues ───────
        job = self._run_docs_job(monkeypatch, walk_error=GitHubFetchError(
            f"docs staging failed for acme/api: {fault}"))
        assert job["status"] == "completed", job
        blob = json.dumps(job)
        for marker in (*leak, "docs staging failed for"):
            assert marker not in blob, (marker, job)
        assert any(re.search(r"err_[0-9a-zA-Z]+", e)
                   for e in job["errors"]), job

        # ── corpus ingest: OUR words + a ref, not the extractor's text ───────
        class _Sdk:
            def index_sources_from_directory(self, *a, **k):
                raise RuntimeError(fault)

        job = self._run_docs_job(monkeypatch, sdk=_Sdk())
        assert job["status"] == "completed", job
        blob = json.dumps(job)
        for marker in leak:
            assert marker not in blob, (marker, job)
        assert any(e.startswith("corpus ingest (err_")
                   for e in job["errors"]), job

        # ── the outer catch-all: terminal failure, ref-carrying sentence ─────
        job = self._run_docs_job(monkeypatch,
                                 resolve_error=RuntimeError(fault))
        assert job["status"] == "failed", job
        blob = json.dumps(job)
        for marker in leak:
            assert marker not in blob, (marker, job)
        ref = job["error"].split("(")[1].split(")")[0]
        _assert_hosted_ref(ref)
        # Indicator 2: the raw text is in the operator's log beside that ref.
        assert any(ref in rec.getMessage() and "s3://secret-bucket" in rec.getMessage()
                   for rec in caplog.records), [r.getMessage() for r in caplog.records]

        # ── control: a customer-actionable GitHubFetchError stays readable ───
        job = self._run_docs_job(monkeypatch, resolve_error=GitHubFetchError(
            "GitHub org/user 'acme' not found or no access"))
        assert job["status"] == "failed", job
        assert "no access" in job["error"], job

    def test_every_capture_catch_all_arm_fails_closed_with_a_ref(
            self, client, monkeypatch):
        """The three catch-alls the plan names, in one coarse test.

        Both `QuotaCheckError` arms (the points count and the cohort cost cap) and
        the outer unexpected-exception arm. Each must answer a ref-carrying
        sentence with none of the store/plan/provider text, and the per-harness
        sub-line must carry the same ref (it is the surface the dashboard paints).
        """
        from tortoise.quota import QuotaCheckError

        conv = {"conversation": [
            {"role": "user", "content": "I think auth is the top issue."}]}

        # ── arm 1: the points count ──────────────────────────────────────────
        def _boom_count(*_a, **_k):
            raise QuotaCheckError(
                "quota count failed: could not read plan table limits_v2")

        import tortoise.quota as quota_mod
        # Keep the fixture's offline extractor active across arms. A global
        # undo sends keyless CI down the store-only path before the cost cap.
        with monkeypatch.context() as arm:
            arm.setattr(quota_mod, "count_org_usage", _boom_count)
            r = client.post("/v1/sessions", json={"harness": "claude", **conv})
        assert r.status_code == 500, r.text
        detail = r.json()["detail"]
        for leak in ("limits_v2", "plan table", "QuotaCheckError", "quota count"):
            assert leak not in r.text, (leak, r.text)
        assert "err_" in detail, detail
        sub = _ha_mod._get_onboarding_state(TEST_ORG_ID).get(
            "session_capture_last_error_claude")
        assert sub and "err_" in sub, (sub, r.text)

        # ── arm 2: the cohort cost cap ───────────────────────────────────────
        import tortoise.cohort_cost as cc

        def _boom_cap(_org):
            raise QuotaCheckError("cohort ledger unreadable: table cohort_spend")

        with monkeypatch.context() as arm:
            arm.setattr(cc, "enforce_cohort_cost_cap", _boom_cap)
            r = client.post("/v1/sessions",
                            json={"harness": "claude", "session_id": "arm2", **conv})
        assert r.status_code == 500, r.text
        assert "cohort_spend" not in r.text and "err_" in r.json()["detail"]

        # ── arm 3: an unexpected exception, straight out of the route ────────

        def _boom_slot(*_a, **_k):
            raise RuntimeError(
                "admission failed: connect to postgres://u:pw@db.internal/db")

        monkeypatch.setattr(_ha_mod, "_reserve_capture_slot", _boom_slot)
        with _verdict_client(app, raise_server_exceptions=False) as tc:
            r = tc.post("/v1/sessions",
                        json={"harness": "claude", "session_id": "arm3", **conv})
        assert r.status_code == 500, r.text
        sub = _ha_mod._get_onboarding_state(TEST_ORG_ID).get(
            "session_capture_last_error_claude")
        assert sub and "err_" in sub, sub
        for leak in ("db.internal", "postgres://", "RuntimeError", "pw"):
            assert leak not in (sub or ""), (leak, sub)

    def test_the_curated_disclosures_are_preserved_and_nothing_rides_along(
            self):
        """#16026: the three curated capture disclosures — a RECORDED RULING, not
        "a setting the customer can change" — survive the boundary verbatim, and a
        sentence that merely EMBEDS one of them does not.
        """
        from tortoise.hosted_errors import sanitize_hosted_capture_warnings
        from tortoise.sdk import (
            _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
            _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
            _CAPTURE_NO_PROVIDER_WARNING,
        )

        kept = [_CAPTURE_NO_PROVIDER_WARNING,
                _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
                _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING]
        out, ref = sanitize_hosted_capture_warnings(
            kept, org_id=TEST_ORG_ID, session_id="s")
        assert out == kept, out
        assert ref is None, ref

        # ⛔ THE DISCRIMINATING CASE: the curated sentence PLUS our internals. An
        # equality test replaces it; a `contains`/prefix test would preserve the
        # whole thing and leak the path — so this is what pins "equality, never a
        # contains" (review cycle 1 on this follow-up).
        smuggled = (_CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING
                    + " — TORTOISE_INGEST_BASE_DIR=/var/lib/tortoise/ingest")
        out, ref = sanitize_hosted_capture_warnings(
            [smuggled], org_id=TEST_ORG_ID, session_id="s")
        assert out and smuggled not in out, out
        assert "/var/lib" not in " ".join(out), out
        _assert_hosted_ref(ref)

    def test_a_fault_is_scrubbed_before_it_reaches_sentry(self, monkeypatch):
        """Threat class 7: the report channel is a sink too.

        `record_hosted_fault` reuses `security.redact_for_publication(…,
        redact_paths=False)` — the ONE scrubber (#15352) — and does it BEFORE the
        500-char truncation, so neither Sentry nor the log carries a credential.
        """
        from tortoise import sentry
        from tortoise.hosted_errors import record_hosted_fault

        captured: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            sentry, "capture_message",
            lambda msg, level="warning", tags=None: captured.append((msg, tags)))

        ref = record_hosted_fault(
            surface="boundary_test",
            raw=("db refused: postgres://admin:hunter2@db.internal:5432/x and "
                 "https://s3/bucket?X-Amz-Signature=deadbeefcafe failed"),
            org_id=TEST_ORG_ID)
        assert captured, "the fault must reach the report channel"
        msg, tags = captured[0]
        assert ref in msg, (ref, msg)
        assert tags["error_ref"] == ref and tags["surface"] == "boundary_test"
        assert "hunter2" not in msg and "deadbeefcafe" not in msg, msg
        assert "db.internal" in msg, "the host must survive for diagnosis"

    # ── the job rigs: in-memory only (no DB, no network) ────────────────────
    #
    # The JOB BODY is the surface under test; the walk's inputs are stubbed
    # because "does the walk fetch GitHub correctly" is what the lifecycle suite
    # already proves. `_start_index_job` is the real single-flight mint, so the
    # owner token `_job` checks is the production one.

    @staticmethod
    async def _offload_now(fn, *a, **k):
        """`await _cp_offload(lambda, op=…)`, run inline."""
        return fn()

    @staticmethod
    async def _off_loop_now(executor, fn, *a, **k):
        """`await _run_off_loop(executor, fn, *args)`, run inline."""
        return fn(*a)

    def _common_job_patches(self, monkeypatch):
        import tortoise.crypto as crypto
        import tortoise.quota as quota

        monkeypatch.setattr(_ha_mod, "_github_credentials",
                            lambda org_id: ("enc", "acme"))
        monkeypatch.setattr(crypto, "decrypt_token", lambda enc: "tok")
        monkeypatch.setattr(_ha_mod, "_cp_offload", self._offload_now)
        monkeypatch.setattr(_ha_mod, "_run_off_loop", self._off_loop_now)
        monkeypatch.setattr(_ha_mod, "_org_default_graph",
                            lambda org_id: ("acme", None))
        monkeypatch.setattr(_ha_mod, "_org_sdk_from_name",
                            lambda org_id, name: object())
        monkeypatch.setattr(_ha_mod, "_bind_default_graph_record_tenant",
                            lambda *a, **k: None)
        monkeypatch.setattr(_ha_mod, "_update_onboarding_state",
                            lambda *a, **k: None)
        monkeypatch.setattr(quota, "resolve_org_limits", lambda org_id: {})
        monkeypatch.setattr(quota, "enforce_org_limit", lambda *a, **k: None)

    def _run_index_job(self, monkeypatch, *, fetch_error=None,
                       extra_errors=()):
        def _indexer_cls(token):
            class _Indexer:
                def __init__(self):
                    self.token = token

                def backfill_legacy_closed(self, *_a, **_k):
                    return 0

                async def resolve_repos(self, org, allow_user_fallback=False):
                    return ["acme/api"]

                async def index_repo(self, sdk, repo, cursor=None,
                                     on_progress=None):
                    if fetch_error is not None:
                        raise fetch_error
                    return {"points_created": 0, "statements_superseded": 0,
                            "events_minted": 0, "issues_beyond_window": 0,
                            "errors": list(extra_errors), "cursor": None}

            return _Indexer()

        self._common_job_patches(monkeypatch)
        monkeypatch.setattr(_ha_mod, "_get_onboarding_state",
                            lambda org_id: {"github_legacy_backfill_done": True})
        monkeypatch.setattr(_ha_mod, "_relink_sessions_after_index",
                            lambda org_id: None)
        import tortoise.indexer.github_indexer as gi
        monkeypatch.setattr(gi, "GitHubIndexer", _indexer_cls)

        job_id, _is_new = _ha_mod._start_index_job(
            TEST_ORG_ID, kind="github")
        try:
            asyncio.run(_ha_mod._run_indexing(
                job_id, TEST_ORG_ID, "acme", None))
            return dict(_ha_mod._INDEX_JOBS.get(job_id) or {})
        finally:
            _ha_mod._INDEX_JOBS.pop(job_id, None)
            _ha_mod._INDEX_JOB_OWNERS.pop(job_id, None)

    def _run_docs_job(self, monkeypatch, *, walk_error=None,
                      resolve_error=None, sdk=None):
        class _Docs:
            def __init__(self, token=None):
                self.token = token

            @staticmethod
            def org_root(org_id):
                return f"/tmp/{org_id}"

            async def resolve_repos(self, org, allow_user_fallback=False):
                if resolve_error is not None:
                    raise resolve_error
                return ["acme/api"]

            async def walk_repo(self, org_id, repo, branch="main"):
                if walk_error is not None:
                    raise walk_error
                return {"blobs_fetched": 0, "skipped_binary": 0,
                        "skipped_oversized": 0}

        self._common_job_patches(monkeypatch)
        if sdk is not None:
            monkeypatch.setattr(_ha_mod, "_org_sdk_from_name",
                                lambda org_id, name: sdk)
        monkeypatch.setattr(_ha_mod, "_cleanup_legacy_docs_corpus",
                            lambda *a, **k: None)
        monkeypatch.setenv("TORTOISE_INGEST_BASE_DIR", "/tmp/ingest-16026")
        import tortoise.indexer.github_docs as gd
        monkeypatch.setattr(gd, "GitHubDocsIndexer", _Docs)

        job_id, _is_new = _ha_mod._start_index_job(
            TEST_ORG_ID, kind="docs")
        try:
            asyncio.run(_ha_mod._run_docs_indexing(
                job_id, TEST_ORG_ID, "acme", None))
            return dict(_ha_mod._INDEX_JOBS.get(job_id) or {})
        finally:
            _ha_mod._INDEX_JOBS.pop(job_id, None)
            _ha_mod._INDEX_JOB_OWNERS.pop(job_id, None)


def test_install_probe_cas_runs_off_the_event_loop(client, monkeypatch):
    """#13722: POST /v1/sessions/install-probe runs its onboarding CAS off-loop.

    The install probe is the session-start hook path; its
    `_mutate_jsonb_state_cas` loop is synchronous PostgREST/graph I/O and must
    not run on the single uvicorn loop. The response fields and the persisted
    state stay byte-compatible.
    """
    seen: list[tuple[str, bool]] = []
    real_read = _ha_mod._read_onboarding_state_and_version

    def _record(org_id):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append((threading.current_thread().name, on_loop))
        return real_read(org_id)

    monkeypatch.setattr(_ha_mod, "_read_onboarding_state_and_version", _record)
    r = client.post("/v1/sessions/install-probe",
                    json={"harness": "pi", "scope": "workspace",
                          "workspace_id": "ws_13722"})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["harness"] == "pi", body
    assert body["scope"] == "workspace", body
    assert body["installed_scopes"] == "repo-only", body
    assert body["workspace_count"] == 1, body
    assert body["record_off_stamped"] is False, body
    assert seen, "install-probe CAS read never ran — this run proves nothing"
    assert all(not on_loop for _name, on_loop in seen), seen
    state = _ha_mod._get_onboarding_state(TEST_ORG_ID)
    assert state.get("install_probe_pi") == body["probe_at"]
