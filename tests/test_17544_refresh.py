"""#17544 (AD6c) — write-side EP refresh scheduler.

Covers the write-side half of AD6c:
  * the common SDK seam every write door funnels through (`_mark_dirty` ->
    `_notify_write_refresh`) and its batch deferral;
  * the hosted debounced enqueue (burst coalescing into ONE dream pass) wired
    through a thread-safe loop hand-off, including the MCP-lane fallback;
  * the bounded post-commit local EP pass for local stdio MCP sessions;
  * the periodic stale-first persisted dirty-root recovery sweep;
  * #7927 non-:Point dirty marking across the request/process boundary;
  * #15792 status transitions: draft->live marks and drains, live->terminal
    advances the epoch without stranding a root.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
from types import SimpleNamespace

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest

from tortoise import backup_sweep
from tortoise import hosted_api as ha
from tortoise import sdk as sdk_mod
from tortoise.sdk import TortoiseSDK

# ── helpers ───────────────────────────────────────────────────────────────

@pytest.fixture
def db_path():
    dbdir = tempfile.mkdtemp(prefix="tt_17544_")
    try:
        yield os.path.join(dbdir, "t.db")
    finally:
        shutil.rmtree(dbdir, ignore_errors=True)


def _graph_dirty(sdk: TortoiseSDK) -> set[str]:
    rows = sdk._get_proj().g.query(
        "MATCH (n) WHERE n.ep_dirty = true RETURN n.id").result_set
    return {r[0] for r in rows}


def _chain(sdk: TortoiseSDK) -> tuple[str, str]:
    p1 = sdk._create_point("statement", "c1-17544", dedup=False,
                           status="live")["id"]
    sdk._set_point_baseline(p1, 1, 1)
    p2 = sdk._create_point("statement", "c2-17544", dedup=False,
                           status="live")["id"]
    sdk._set_point_baseline(p2, 1, 1)
    sdk._create_operator("IMPL", p1, [p2], direction="bidirectional")
    return p1, p2


def _raw_node(sdk: TortoiseSDK, label: str, node_id: str) -> str:
    sdk._get_proj().g.query(
        f"CREATE (n:{label} {{id:$id, name:$id}})", params={"id": node_id})
    return node_id


# ── the common SDK write seam ─────────────────────────────────────────────

def test_sdk_write_seam_notifies_sink_with_persisted_roots(db_path):
    sdk = TortoiseSDK(db_path)
    calls: list[list[str]] = []
    try:
        sdk._bind_write_refresh_sink(lambda _sdk, roots: calls.append(list(roots)))
        pid = sdk._create_point("statement", "seam-17544", dedup=False)["id"]
        assert calls, "the write seam never notified the sink"
        assert pid in calls[-1]
        # The hosted sink is a hand-off, never a synchronous pass: the write
        # did not dream and left its dirty roots in place.
        assert pid in sdk._dirty_roots
        assert _graph_dirty(sdk) >= {pid}
    finally:
        sdk.close()


def test_batch_deferral_coalesces_into_one_notification(db_path):
    sdk = TortoiseSDK(db_path)
    calls: list[list[str]] = []
    try:
        sdk._bind_write_refresh_sink(lambda _sdk, roots: calls.append(list(roots)))
        with sdk._defer_write_refresh():
            a = sdk._create_point("statement", "batch-a-17544", dedup=False)["id"]
            b = sdk._create_point("statement", "batch-b-17544", dedup=False)["id"]
            assert calls == [], "deferred marks must not notify per write"
        assert len(calls) == 1, f"expected one coalesced notification, got {calls}"
        assert {a, b} <= set(calls[0])
        # After the outermost context exits the seam notifies again.
        sdk._create_point("statement", "batch-c-17544", dedup=False)
        assert len(calls) == 2
    finally:
        sdk.close()


# ── bounded post-commit local EP pass (local stdio MCP sessions) ──────────

def test_refresh_flags_preserve_transport_and_recovery_defaults(monkeypatch):
    from tortoise._write_refresh import local_refresh_enabled
    from tortoise.transport import _stdio_transport

    for stdio in (False, True):
        token = _stdio_transport.set(stdio)
        try:
            for raw, expected in ((" OFF ", False), (" Yes ", True), ("unknown", None)):
                monkeypatch.setenv("TORTOISE_LOCAL_EP_REFRESH", raw)
                monkeypatch.setenv("TORTOISE_DREAM_RECOVERY_SWEEP", raw)
                assert local_refresh_enabled() is (stdio if expected is None else expected)
                assert ha._dream_recovery_enabled() is (True if expected is None else expected)
        finally:
            _stdio_transport.reset(token)


def test_local_stdio_write_runs_bounded_post_commit_pass(db_path, monkeypatch):
    monkeypatch.delenv("TORTOISE_LOCAL_EP_REFRESH", raising=False)
    from tortoise.transport import _stdio_transport

    sdk = TortoiseSDK(db_path)
    tok = _stdio_transport.set(True)
    try:
        p1, p2 = _chain(sdk)
        assert sdk._dream_metrics["pass_count"] >= 1, (
            "local stdio mode did not run a post-commit local EP pass")
        assert not sdk._dirty_roots, (
            "the bounded local pass must converge and sweep its roots")
        assert _graph_dirty(sdk) == set()
        assert p1 and p2
    finally:
        _stdio_transport.reset(tok)
        sdk.close()


def test_local_pass_is_bounded_and_reentrant_guarded(db_path, monkeypatch):
    monkeypatch.delenv("TORTOISE_LOCAL_EP_REFRESH", raising=False)
    monkeypatch.setenv("TORTOISE_LOCAL_DREAM_BUDGET", "77")
    from tortoise.transport import _stdio_transport

    sdk = TortoiseSDK(db_path)
    tok = _stdio_transport.set(True)
    try:
        calls: list[dict] = []
        def spy(**kw):
            calls.append(kw)
            if len(calls) == 1:
                sdk._notify_write_refresh(["nested"])

        monkeypatch.setattr(sdk, "_dream", spy)
        sdk._create_point("statement", "One local write", dedup=False)
        assert calls == [{"dirty_only": True, "mode": "local", "budget": 77}]
    finally:
        _stdio_transport.reset(tok)
        sdk.close()


def test_no_automatic_pass_without_local_stdio_or_knob(db_path, monkeypatch):
    monkeypatch.delenv("TORTOISE_LOCAL_EP_REFRESH", raising=False)
    monkeypatch.delenv("TORTOISE_DREAM_DEBOUNCE_MS", raising=False)
    sdk = TortoiseSDK(db_path)
    try:
        sdk._bind_write_refresh_sink(lambda _sdk, roots: None)
        _chain(sdk)
        assert sdk._dirty_roots, "control: a hosted/library write stays dirty"
        assert sdk._dream_metrics["pass_count"] == 0
    finally:
        sdk.close()


# ── hosted seam: per-request sink + debounced queue coalescing ────────────

def test_hosted_write_refresh_sink_schedules_enqueue(db_path, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(
        ha, "_enqueue_dream",
        lambda org_id, roots, **kw: seen.append((org_id, list(roots), kw)))
    sdk = TortoiseSDK(db_path)
    try:
        ha._bind_write_refresh(sdk, {"org_id": "t1", "graph_id": None,
                                     "graph_namespace": None})

        async def _scenario():
            ha._DREAM_ENQUEUE_LOOP = asyncio.get_running_loop()
            pid = sdk._create_point("statement", "hosted-seam-17544",
                                    dedup=False)["id"]
            await asyncio.sleep(0)
            return pid

        try:
            pid = asyncio.run(_scenario())
        finally:
            ha._DREAM_ENQUEUE_LOOP = None
    finally:
        sdk.close()
    assert len(seen) == 1, seen
    org_id, roots, kw = seen[0]
    assert org_id == "t1"
    assert pid in roots
    assert kw["graph_namespace"] is None


def test_custom_graph_sink_carries_its_graph_namespace(db_path, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(
        ha, "_enqueue_dream",
        lambda org_id, roots, **kw: seen.append((org_id, list(roots), kw)))
    sdk = TortoiseSDK(db_path)
    try:
        ha._bind_write_refresh(sdk, {"org_id": "t1", "graph_id": "g_abc",
                                     "graph_namespace": "org_t1_g_abc"})

        async def _scenario():
            ha._DREAM_ENQUEUE_LOOP = asyncio.get_running_loop()
            sdk._create_point("statement", "custom-graph-17544", dedup=False)
            await asyncio.sleep(0)

        try:
            asyncio.run(_scenario())
        finally:
            ha._DREAM_ENQUEUE_LOOP = None
    finally:
        sdk.close()
    assert len(seen) == 1 and seen[0][2]["graph_namespace"] == "org_t1_g_abc"


def test_hosted_mcp_fallback_reads_request_context(db_path, monkeypatch):
    import tortoise.mcp_auth as ma

    seen: list[tuple] = []
    monkeypatch.setattr(
        ha, "_enqueue_dream",
        lambda org_id, roots, **kw: seen.append((org_id, list(roots), kw)))
    sdk = TortoiseSDK(db_path)
    tok_org = ma._current_org_id.set("t-mcp")
    tok_ns = ma._current_graph_namespace.set("team_t-mcp")
    tok_gid = ma._current_graph_id.set(None)
    try:
        async def _scenario():
            ha._DREAM_ENQUEUE_LOOP = asyncio.get_running_loop()
            assert ha._hosted_write_refresh_fallback(sdk, ["r1"]) is True
            await asyncio.sleep(0)

        try:
            asyncio.run(_scenario())
        finally:
            ha._DREAM_ENQUEUE_LOOP = None
    finally:
        ma._current_org_id.reset(tok_org)
        ma._current_graph_namespace.reset(tok_ns)
        ma._current_graph_id.reset(tok_gid)
        sdk.close()
    assert len(seen) == 1, seen
    assert seen[0][0] == "t-mcp" and seen[0][1] == ["r1"]
    assert seen[0][2]["default_graph_name"] is None


def test_burst_of_25_writes_coalesces_into_one_debounced_pass(monkeypatch):
    org = "org-burst-17544"
    key = org
    calls = {"dream": [], "mark": []}

    class _FakeSDK:
        def _mark_dirty(self, roots):
            calls["mark"].append(list(roots))

        def _dream(self, **kw):
            calls["dream"].append(dict(kw))
            return {"mode": kw.get("mode"), "affected_claims": [],
                    "converged": True}

        def _bind_record_tenant(self, *a):
            pass

        def close(self):
            pass

    async def _no_dispatch(*a, **kw):
        return None

    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK())
    monkeypatch.setattr(ha, "_dispatch_webhooks", _no_dispatch)
    monkeypatch.setattr(ha, "_precompute_why_blocks", lambda sdk, result: None)
    monkeypatch.setattr(ha, "_DREAM_DEBOUNCE_S", 0.02)

    async def _scenario():
        for i in range(25):
            ha._enqueue_dream(org, [f"root-{i}"])
            # The burst spans several windows without a quiet interval.
            await asyncio.sleep(0.003)
        await asyncio.wait_for(ha._DREAM_TASKS[key], timeout=2)
        assert len(calls["dream"]) == 1
        ha._enqueue_dream(org, [str(i) for i in range(ha._DREAM_BATCH_MAX + 1)])
        while key in ha._DREAM_TASKS:
            await asyncio.wait_for(ha._DREAM_TASKS[key], timeout=2)

    try:
        asyncio.run(_scenario())
    finally:
        ha._DREAM_QUEUES.pop(key, None)
        ha._DREAM_TASKS.pop(key, None)
        ha._DREAM_RECORD_TENANTS.pop(key, None)
        ha._DREAM_DRAIN_GRAPHS.pop(key, None)

    assert list(map(len, calls["mark"])) == [25, ha._DREAM_BATCH_MAX, 1]
    assert calls["dream"][0].get("mode") == "local"
    assert len(calls["mark"][0]) == 25


# ── periodic stale-first persisted dirty-root recovery ────────────────────

def test_recovery_targets_gate_on_persisted_dirty_and_existence(monkeypatch):
    class _FakeGraph:
        def __init__(self, dirty: bool):
            self.dirty = dirty

        def query(self, cypher, params=None):
            return SimpleNamespace(result_set=[["x"]] if self.dirty else [])

    class _FakeDb:
        def __init__(self, graphs, dirty):
            self.graphs = graphs
            self.dirty = set(dirty)
            self.selected = []

        def list_graphs(self):
            return list(self.graphs)

        def select_graph(self, name):
            self.selected.append(name)
            return _FakeGraph(name in self.dirty)

    db = _FakeDb({"g_dirty", "g_clean"}, {"g_dirty"})
    held = SimpleNamespace(closed=0)
    held.close = lambda: setattr(held, "closed", held.closed + 1)
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (held, db))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", lambda: object())
    monkeypatch.setattr(backup_sweep, "enumerate_orgs", lambda _s: ["t1"])
    monkeypatch.setattr(
        backup_sweep, "_sweep_graph_list",
        lambda _s, _o: [
            {"graph_id": "default", "kind": "default",
             "namespace": "g_dirty", "graph_name": "g_dirty"},
            {"graph_id": "g_clean", "kind": "custom",
             "namespace": "g_clean", "graph_name": "g_clean"},
            {"graph_id": "g_ghost", "kind": "custom",
             "namespace": "g_ghost", "graph_name": "g_ghost"},
        ])
    monkeypatch.delenv("TORTOISE_DREAM_RECOVERY_MAX_GRAPHS", raising=False)

    targets = ha._dream_recovery_targets()
    assert [t["graph_name"] for t in targets] == ["g_dirty"], targets
    assert "g_ghost" not in db.selected, (
        "an absent graph must never be selected (probe-before-touch, #2251)")
    assert held.closed == 1

    # A graph that stays dirty must not starve the next graph after a restart.
    monkeypatch.setenv("TORTOISE_DREAM_RECOVERY_MAX_GRAPHS", "1")
    monkeypatch.setattr(ha, "_DREAM_RECOVERY_CURSOR", "")
    db.dirty.add("g_clean")
    assert [ha._dream_recovery_targets()[0]["graph_name"] for _ in range(2)] == [
        "g_clean", "g_dirty"]


def test_recovery_sweep_runs_stale_first_and_clears_persisted_roots(
        db_path, monkeypatch):
    sdk = TortoiseSDK(db_path)
    _chain(sdk)
    assert _graph_dirty(sdk), "fixture must leave persisted dirty roots"
    sdk.close()

    opened: list[TortoiseSDK] = []

    def _make_sdk(graph_name=None, namespace=None, **_kw):
        s = TortoiseSDK(db_path)
        opened.append(s)
        return s

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk)
    monkeypatch.setattr(ha, "_dream_recovery_targets", lambda: [
        {"org_id": "t1", "graph_name": "g_1", "graph_id": "default",
         "record_tenant": None}])
    started = threading.Event()
    release = threading.Event()
    modes: list[str | None] = []
    orig_dream = sdk_mod.TortoiseSDK._dream

    def _spy_dream(self, *a, **kw):
        assert ha._dream_lock(ha._dream_key("t1", self._resolved_graph_name())).locked()
        modes.append(kw.get("mode"))
        started.set()
        assert release.wait(10)
        return orig_dream(self, *a, **kw)

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_dream", _spy_dream)
    async def overlap():
        first = asyncio.create_task(ha._dream_recovery_sweep_pass())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            other = await asyncio.wait_for(ha._dream_recovery_sweep_pass(), 2)
            assert other["skipped"] == 1 and other["passes"] == 0
        finally:
            release.set()
            result = await first
        return result

    summary = asyncio.run(overlap())
    assert summary["passes"] == 1, summary
    assert summary["affected"] >= 2, summary
    assert modes == ["stale-first"], modes
    assert opened and all(s._t_closed for s in opened), (
        "the recovery pass must close the SDK it opened")

    fresh = TortoiseSDK(db_path)
    try:
        assert _graph_dirty(fresh) == set(), (
            "the recovery pass must sweep the persisted dirty roots")
        assert not fresh._dirty_roots
    finally:
        fresh.close()


# ── #7927: non-Point dirty marking across the process boundary ────────────

def test_non_point_operator_factor_persists_hydrates_and_sweeps(db_path):
    sdk = TortoiseSDK(db_path)
    sub = _raw_node(sdk, "Subject", "sub-17544")
    obj = _raw_node(sdk, "Object", "obj-17544")
    sdk._create_operator("IMPL", sub, [obj], direction="bidirectional")
    assert {sub, obj} <= _graph_dirty(sdk), (
        "a non-:Point factor participant must be graph-persisted (#7927)")
    sdk.close()

    fresh = TortoiseSDK(db_path)
    try:
        assert {sub, obj} <= fresh._hydrate_dirty_roots()
        result = fresh._dream(mode="local", require_calibration=False)
        assert result["converged"]
        assert {sub, obj} <= set(result["affected_claims"])
        assert _graph_dirty(fresh) == set(), (
            "a converged pass must sweep the non-:Point roots")
        assert not fresh._dirty_roots
        fresh._mark_dirty([sub])
        assert fresh._retry_cap_verdict(sub, fresh._ep_epoch() - 1)[0] == "retained"
        assert sub in _graph_dirty(fresh)
        assert fresh._retry_cap_verdict(sub, fresh._ep_epoch())[0] == "retired"
        assert sub not in _graph_dirty(fresh)
    finally:
        fresh.close()


# ── #15792: status transitions ────────────────────────────────────────────

def test_status_flip_draft_to_live_marks_and_drains(db_path):
    sdk = TortoiseSDK(db_path)
    try:
        p_draft = sdk._create_point("statement", "draft-17544", dedup=False,
                                    status="draft")["id"]
        sdk._set_point_baseline(p_draft, 1, 1)
        p_live = sdk._create_point("statement", "live-17544", dedup=False,
                                   status="live")["id"]
        sdk._set_point_baseline(p_live, 1, 1)
        sdk._create_operator("IMPL", p_draft, [p_live],
                             direction="bidirectional")
        # Clean slate: a draft claim's factor is stripped, so the pre-flip
        # roots can never be affected; clear them explicitly and start from a
        # drained graph (the draft input itself is never sweepable pre-flip).
        sdk._get_proj().g.query(
            "MATCH (n) WHERE n.ep_dirty = true "
            "SET n.ep_dirty = null, n.ep_dirty_at = null")
        sdk._dirty_roots.clear()
        epoch_before = sdk._ep_epoch()

        sdk.update_knowledge(p_draft, status="live")

        assert sdk._ep_epoch() > epoch_before, (
            "a draft->live flip must advance the EP epoch")
        assert p_draft in _graph_dirty(sdk), (
            "a draft->live flip must mark the claim dirty")

        result = sdk._dream(mode="local", require_calibration=False)
        assert result["converged"]
        assert not sdk._dirty_roots, "the marked claim must drain"
        assert _graph_dirty(sdk) == set()
    finally:
        sdk.close()


def test_status_terminalization_advances_epoch_without_stranding_root(db_path):
    sdk = TortoiseSDK(db_path)
    try:
        p1, p2 = _chain(sdk)
        assert sdk._dream(mode="local", require_calibration=False)["converged"]
        assert not sdk._dirty_roots
        epoch_before = sdk._ep_epoch()

        sdk.update_knowledge(p2, status="deprecated")

        assert sdk._ep_epoch() > epoch_before, (
            "terminalization must invalidate epoch-keyed reuse caches")
        assert p2 not in sdk._dirty_roots, (
            f"a terminalized claim must never become a dirty root: "
            f"{sdk._dirty_roots}")
        assert not sdk._dirty_roots, (
            f"terminalization stranded a root: {sdk._dirty_roots}")
        assert p2 not in _graph_dirty(sdk) and p1 not in _graph_dirty(sdk)

        # Second passes stay clean: no degenerate-factor permanent root.
        assert sdk._dream(mode="local", require_calibration=False)["converged"]
        assert not sdk._dirty_roots
        assert sdk._dream(mode="local", require_calibration=False)["converged"]
        assert not sdk._dirty_roots
    finally:
        sdk.close()


@pytest.mark.parametrize("failure", [None, "body", "startup"])
def test_hosted_lifespan_runs_and_stops_recovery(db_path, monkeypatch, failure):
    from tests._http_fixtures import patched_tortoise_sdk
    from tortoise.connectors import analytic_base

    async def exercise():
        ran = asyncio.Event()
        stopped = asyncio.Event()

        async def sweep():
            ran.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(ha, "_dream_recovery_interval_s", lambda: 0.01)
        monkeypatch.setattr(ha, "_dream_recovery_sweep_pass", sweep)
        error = RuntimeError("lifespan failure")

        def fail_mount(app):
            raise error

        if failure == "startup":
            monkeypatch.setattr(analytic_base, "mount_analytic_routers", fail_mount)
        try:
            async with ha._lifespan(ha.app):
                assert ha._CAPTURE_LIFESPANS == 1
                await asyncio.wait_for(ran.wait(), 3)
                if failure == "body":
                    raise error
        except* RuntimeError as exc:
            # FastMCP's task group wraps failures from the hosted lifespan.
            assert failure and exc.exceptions == (error,)
        else:
            assert failure is None
        assert ha._CAPTURE_LIFESPANS == 0
        task = ha.app.state._dream_recovery_sweep_task
        assert task.get_loop() is asyncio.get_running_loop()
        assert task.done()
        if failure != "startup":
            assert stopped.is_set()

    with patched_tortoise_sdk(db_path):
        asyncio.run(exercise())


@pytest.fixture
def isolated_dream_queues(monkeypatch):
    # asyncio.run owns a new loop. A previous hosted lifespan may have
    # scheduled tasks on another loop, which this test must never await.
    monkeypatch.setattr(ha, "_DREAM_ENQUEUE_LOOP", None)
    for name in ("_DREAM_TASKS", "_DREAM_QUEUES", "_DREAM_DRAIN_GRAPHS",
                 "_DREAM_RECORD_TENANTS", "_DREAM_LAST_WRITE"):
        monkeypatch.setattr(ha, name, {})


@pytest.mark.usefixtures("isolated_dream_queues")
def test_default_graph_recovery_serializes_with_explicit_mcp_write(monkeypatch):
    from tortoise import mcp_auth

    entered, release, opened, concurrent = (threading.Event() for _ in range(4))
    modes = []

    class Worker:
        def _resolved_graph_name(self):
            return "org_o"

        def _hydrate_dirty_roots(self):
            self._dirty_roots = {"r"}

        def _bind_record_tenant(self, *args):
            pass

        def _mark_dirty(self, roots):
            pass

        def _dream(self, mode, **kwargs):
            modes.append(mode)
            if mode == "stale-first":
                entered.set()
                assert release.wait(10)
            elif not release.is_set():
                concurrent.set()
            return {"converged": True}

        def close(self):
            pass

    def make(**kwargs):
        if entered.is_set():
            opened.set()
        return Worker()

    async def noop(*a, **kw):
        pass

    monkeypatch.setattr(ha, "_dream_recovery_targets", lambda: [
        {"org_id": "o", "graph_name": "org_o", "graph_id": "default"}])
    monkeypatch.setattr(ha, "_make_sdk", make)
    monkeypatch.setattr(ha, "_precompute_why_blocks", lambda *a: None)
    monkeypatch.setattr(ha, "_dispatch_webhooks", noop)

    async def overlap():
        mcp_auth._current_org_id.set("o")
        mcp_auth._current_graph_namespace.set("org_o")
        mcp_auth._current_graph_id.set("explicit-default")
        first = asyncio.create_task(ha._dream_recovery_sweep_pass())
        try:
            assert await asyncio.to_thread(entered.wait, 4)
            assert ha._hosted_write_refresh_fallback(Worker(), ["r"])
            assert await asyncio.to_thread(opened.wait, 4)
            assert not await asyncio.to_thread(concurrent.wait, 0.2)
        finally:
            release.set()
            await first
            await asyncio.gather(*list(ha._DREAM_TASKS.values()))
        assert modes == ["stale-first", "local"]

    asyncio.run(overlap())


def test_recovery_retry_cap_survives_disposable_sdks(db_path, monkeypatch):
    monkeypatch.setattr(ha, "_DREAM_RETRIES", {})
    sdk = TortoiseSDK(db_path)
    roots = set(_chain(sdk))
    sdk.close()
    seen = []
    monkeypatch.setattr(ha, "_dream_recovery_targets", lambda: [
        {"org_id": "retry-org", "graph_name": "retry-graph", "graph_id": "default"}])
    def open_sdk(**kwargs):
        sdk = TortoiseSDK(db_path)
        sdk._retry_clock = lambda: len(seen) * 100.0
        return sdk

    monkeypatch.setattr(ha, "_make_sdk", open_sdk)
    monkeypatch.setattr(ha, "_precompute_why_blocks", lambda *a: None)

    def fail(self, **kw):
        if seen:
            assert set(self._retry_backoff_until) == roots
        self._register_failed_attempt(set(self._dirty_roots), run_ep=self._ep_epoch())
        seen.append((dict(self._retry_attempts), set(self._stale_unresolved)))
        return {"converged": False}

    monkeypatch.setattr(TortoiseSDK, "_dream", fail)
    for _ in range(5):
        asyncio.run(ha._dream_recovery_sweep_pass())
    # The cap permits three retries after the initial failure.
    assert seen[:-1] == [(dict.fromkeys(roots, n), set()) for n in (1, 2, 3)]
    assert seen[-1] == ({}, roots)
    fresh = TortoiseSDK(db_path)
    try:
        assert not fresh._hydrate_dirty_roots()
    finally:
        fresh.close()


def test_real_recovery_backoff_retirement_and_readback(monkeypatch):
    from tests.epic903_fixtures import f3_nonconvergent
    from tortoise.mcp_v2 import _plain_confidence

    f = f3_nonconvergent()
    claim = f.claims["a"]
    roots = _graph_dirty(f.sdk)
    assert claim in roots and f.operators["nand"] in roots
    f.sdk.close()
    now = 0
    org = {"org_id": "f3", "scopes": ["graphs:read"]}

    def open_graph(**kwargs):
        sdk = TortoiseSDK(f.db_path)
        sdk._retry_clock = lambda: now
        return sdk

    async def reader(org):
        return open_graph()

    monkeypatch.setattr(ha, "_DREAM_RETRIES", {})
    monkeypatch.setattr(ha, "_dream_recovery_targets", lambda: [
        {"org_id": "f3", "graph_name": "org_f3", "graph_id": "default"}])
    monkeypatch.setattr(ha, "_make_sdk", open_graph)
    monkeypatch.setattr(ha, "_data_sdk_offloaded", reader)
    for attempt in range(1, 5):
        assert asyncio.run(ha._dream_recovery_sweep_pass())["passes"] == 1
        assert asyncio.run(ha._dream_recovery_sweep_pass())["passes"] == 0
        health = asyncio.run(ha.dream_health(org))
        assert health["region_attempts"][claim] == attempt
        now += 100
    assert asyncio.run(ha._dream_recovery_sweep_pass())["passes"] == 0
    before = asyncio.run(ha.dream_health(org))["region_attempts"]
    ha._DREAM_RETRIES.clear()
    assert asyncio.run(ha.dream_health(org))["region_attempts"] == before
    sdk = open_graph()
    try:
        assert not sdk._hydrate_dirty_roots()
        row = sdk._get_point(claim)
        assert row["stale_unresolved"]
        assert _plain_confidence(row)["confidence_freshness"] == "pending"
        for op in f.operators["impl"][1:]:
            sdk._delete_point(op)
        sdk._mark_dirty([claim])
    finally:
        sdk.close()
    assert asyncio.run(ha._dream_recovery_sweep_pass())["passes"] == 1
    remaining = asyncio.run(ha.dream_health(org))["region_attempts"]
    assert claim not in remaining
    assert not set(f.operators["impl"][1:]).intersection(remaining)
    sdk = open_graph()
    try:
        assert not sdk._get_point(claim).get("stale_unresolved")
        assert _plain_confidence(sdk._get_point(claim))["confidence_freshness"] == "fresh"
        persisted = sdk._get_proj().g.query(
            "MATCH (n) WHERE n.stale_unresolved = true RETURN n.id").result_set
        assert set(remaining) == {r[0] for r in persisted}
    finally:
        sdk.close()


def test_health_keeps_actual_retirement_count_after_epoch_race(db_path, monkeypatch):
    monkeypatch.setattr(ha, "_DREAM_RETRIES", {})
    org = {"org_id": "race", "scopes": ["graphs:read"]}

    async def reader(org):
        return TortoiseSDK(db_path)

    monkeypatch.setattr(ha, "_data_sdk_offloaded", reader)
    sdk = TortoiseSDK(db_path)
    try:
        with ha._dream_scope(sdk, org["org_id"]):
            _, root = _chain(sdk)
            for _ in range(3):
                sdk._register_failed_attempt({root}, run_ep=sdk._ep_epoch())
            old = sdk._ep_epoch()
            sdk._mark_dirty([root])
            sdk._register_failed_attempt({root}, run_ep=old)
            assert sdk._retry_attempts[root] == 4 and root in _graph_dirty(sdk)
            sdk._register_failed_attempt({root}, run_ep=sdk._ep_epoch())
            assert root not in _graph_dirty(sdk)
    finally:
        sdk.close()
    assert asyncio.run(ha.dream_health(org))["region_attempts"][root] == 5
    ha._DREAM_RETRIES.clear()
    assert asyncio.run(ha.dream_health(org))["region_attempts"][root] == 5

    # Another worker has a separate retry budget and retires the same root.
    peer = TortoiseSDK(db_path)
    try:
        peer._mark_dirty([root])
        for _ in range(4):
            peer._register_failed_attempt({root}, run_ep=peer._ep_epoch())
        assert peer._stale_unresolved[root]["attempts"] == 4
    finally:
        peer.close()
    assert asyncio.run(ha.dream_health(org))["region_attempts"][root] == 4


@pytest.mark.usefixtures("isolated_dream_queues")
def test_default_promotion_keeps_pending_drains_with_original_tenants(monkeypatch):
    drains = []

    class Worker:
        def __init__(self, graph_name):
            self.name = graph_name

        def _bind_record_tenant(self, org, graph):
            self.tenant = (org, graph)

        def _mark_dirty(self, roots):
            self.roots = list(roots)

        def _dream(self, **kwargs):
            drains.append((self.name, self.tenant, self.roots))
            return {"converged": True}

        def close(self):
            pass

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(ha, "_make_sdk", Worker)
    monkeypatch.setattr(ha, "_dispatch_webhooks", noop)
    monkeypatch.setattr(ha, "_precompute_why_blocks", lambda *args: None)
    monkeypatch.setattr(ha, "_DREAM_DEBOUNCE_S", 0.1)

    async def promote():
        for graph in ("old", "new"):
            ha._enqueue_dream("t1", [f"{graph}-root"], default_graph_name=f"org_t1_{graph}",
                              record_tenant=("t1", graph))
            await asyncio.sleep(0.01)
        await asyncio.gather(*list(ha._DREAM_TASKS.values()))

    asyncio.run(promote())
    assert sorted(drains) == [(f"org_t1_{g}", ("t1", g), [f"{g}-root"]) for g in ("new", "old")]


def test_recovery_logs_only_failure_stage_and_continues(monkeypatch, caplog):
    tenant = "private-tenant-canary"
    graph = "private-graph-canary"
    detail = "private-error-canary"
    db = SimpleNamespace(list_graphs=lambda: [graph])
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (SimpleNamespace(close=lambda: None), db))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", object)
    monkeypatch.setattr(backup_sweep, "enumerate_orgs", lambda _: [tenant, "next"])

    def graphs(_, org):
        if org == tenant:
            raise RuntimeError(detail)
        return [{"graph_name": graph, "graph_id": "custom"}]

    def select(_):
        raise RuntimeError(detail)

    db.select_graph = select
    monkeypatch.setattr(backup_sweep, "_sweep_graph_list", graphs)
    assert ha._dream_recovery_targets() == []
    assert "graph list failed" in caplog.text
    assert "dirty read failed" in caplog.text
    assert all(value not in caplog.text for value in (tenant, graph, detail))


def test_recovery_pins_enumerated_default_through_promotion(monkeypatch, caplog):
    from tortoise import supabase_control as sc

    class Control:
        current = "old"

        def query(self, table, **kwargs):
            if table == "organizations":
                return [{"id": "t1", "graph_name": f"org_t1_{self.current}"}]
            if ("kind", "eq", "custom") in kwargs["filters"]:
                raise RuntimeError("private-custom-canary")
            if self.current == "missing":
                raise RuntimeError("private-default-canary")
            return [{"id": self.current, "namespace": f"org_t1_{self.current}"}]

    cp = Control()
    probed = []

    def probe(name):
        probed.append(name)
        cp.current = "new"
        return SimpleNamespace(query=lambda *a, **kw: SimpleNamespace(result_set=[[1]]))

    db = SimpleNamespace(list_graphs=lambda: ["org_t1_old", "org_t1_missing"], select_graph=probe)
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (SimpleNamespace(close=lambda: None), db))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", lambda: cp)
    monkeypatch.setattr(backup_sweep, "enumerate_orgs", lambda _: ["t1"])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    drained = []

    class Worker:
        def __init__(self, graph_name):
            self.name = graph_name

        def _bind_record_tenant(self, org, graph):
            self.tenant = (org, graph)

        def _hydrate_dirty_roots(self):
            self._dirty_roots = {"root"}

        def _dream(self, **kwargs):
            drained.append((self.name, self.tenant))
            return {"converged": True}

        def close(self):
            pass

    monkeypatch.setattr(ha, "_make_sdk", Worker)
    monkeypatch.setattr(ha, "_precompute_why_blocks", lambda *args: None)
    assert asyncio.run(ha._dream_recovery_sweep_pass())["passes"] == 1
    assert drained == [("org_t1_old", ("t1", "old"))]
    cp.current = "missing"
    assert sc.default_graph_row_for(cp, "t1") is None
    assert ha._dream_recovery_targets() == []
    assert probed == ["org_t1_old"]
    assert "private-custom-canary" not in caplog.text
    assert "private-default-canary" not in caplog.text


def test_recovery_refuses_inconsistent_snapshot_before_probing(monkeypatch):
    from tortoise import supabase_control as sc

    rows = [
        {"graph_name": "unbound", "graph_id": "default"},
        {"graph_name": "multiple", "graph_id": "default", "alias_ids": ["a", "b"]},
        {"graph_name": "conflict", "graph_id": "x", "stable_id": "y"},
        {"graph_name": "first", "graph_id": "shared"},
        {"graph_name": "second", "graph_id": "shared"},
        {"graph_name": "duplicate", "graph_id": "one"},
        {"graph_name": "duplicate", "graph_id": "two"},
    ]
    probed = []
    db = SimpleNamespace(list_graphs=lambda: [r["graph_name"] for r in rows],
                         select_graph=probed.append)
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (SimpleNamespace(close=lambda: None), db))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", object)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(backup_sweep, "enumerate_orgs", lambda _: ["t1"])
    monkeypatch.setattr(backup_sweep, "_sweep_graph_list", lambda *_: rows)
    assert ha._dream_recovery_targets() == []
    assert probed == []


@pytest.mark.parametrize("old", ["old", "g_3333333333333333"])
def test_recovery_rejects_duplicate_namespace_and_logs_no_locator(monkeypatch, caplog, old):
    from tortoise import supabase_control as sc

    name = f"org_t1_{old}"
    malformed = "private-namespace_g_1111111111111111"
    gid = "g_2222222222222222"

    class Control:
        def query(self, table, **kwargs):
            if table == "organizations":
                return [{"id": "t1", "graph_name": name}]
            if ("kind", "eq", "custom") in kwargs["filters"]:
                return [{"org_id": "t1", "name": "duplicate", "id": "new", "namespace": name},
                        {"org_id": "t1", "name": "invalid", "id": gid, "namespace": malformed}]
            return [{"id": old, "namespace": name}]

    probed = []
    db = SimpleNamespace(list_graphs=lambda: [name, malformed], select_graph=probed.append)
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (SimpleNamespace(close=lambda: None), db))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", Control)
    monkeypatch.setattr(backup_sweep, "enumerate_orgs", lambda _: ["t1"])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    result = asyncio.run(ha._dream_recovery_sweep_pass())
    assert result["targets"] == result["passes"] == 0
    assert probed == []
    assert "namespace" in caplog.text
    assert all(value not in caplog.text for value in (malformed, gid, "t1", "embeds graph id"))
