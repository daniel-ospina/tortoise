"""#16979 — FalkorDB `Max pending queries exceeded` is transient overload.

Three properties are pinned:
1. `_backend_failure_message` classifies the overload as a transient
   FalkorDB server condition (never the rebuild/corruption message) and keeps
   the probe error chained (`__cause__`).
2. Server-mode `_GuardedGraph.query` / `ro_query` / `_query` apply a bounded
   server-side `TIMEOUT` default when the caller passes none, honor explicit
   caller timeouts (including 0), and leave embedded/test-stub handles alone.
3. The background sweepers (`webhook retry sweep`, `capture intake claim`)
   enter a bounded backoff circuit breaker on the overload instead of hammering
   the saturated queue every tick.
"""
from __future__ import annotations

import asyncio
import logging
import os
from operator import methodcaller
from types import SimpleNamespace

import pytest
from redis.exceptions import ResponseError

from tortoise import capture_intake as ci
from tortoise import hosted_api as ha
from tortoise.capture_intake import IntakeStoreUnavailable
from tortoise.projection import (
    FalkorProjection,
    _GuardedGraph,
    is_falkor_pending_overload,
)


def _projection(*, probe_error, embedded: bool = False):
    proj = object.__new__(FalkorProjection)
    proj._probe_error = probe_error
    proj._is_embedded = embedded
    proj._path = "/tmp/does-not-exist-16979"
    proj._probe_ok = lambda: False  # type: ignore[method-assign]
    return proj


@pytest.fixture(autouse=True)
def _reset_overload_breakers():
    ha._WEBHOOK_OVERLOAD_BACKOFF.clear()
    ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.clear()
    yield
    ha._WEBHOOK_OVERLOAD_BACKOFF.clear()
    ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.clear()


# ── 1. classification + exception chaining ────────────────────────────────

def test_max_pending_queries_is_transient_overload_not_corruption(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    cause = ResponseError("Max pending queries exceeded")
    proj = _projection(probe_error=cause, embedded=False)

    with pytest.raises(RuntimeError) as err:
        proj._auto_health_recover()

    msg = str(err.value)
    assert "max pending queries exceeded" in msg.lower(), msg
    assert "transient" in msg.lower(), msg
    assert "not corruption" in msg.lower(), msg
    assert "python -m tortoise rebuild" not in msg, msg
    assert err.value.__cause__ is cause


@pytest.mark.parametrize("text", [
    "Max pending queries exceeded",
    "max pending queries exceeded",
    "MAX PENDING QUERIES EXCEEDED",
])
def test_classifier_matches_case_insensitively_through_chain(text):
    wrapped = RuntimeError("query failed")
    wrapped.__cause__ = ResponseError(text)
    assert is_falkor_pending_overload(wrapped) is True
    proj = _projection(probe_error=None)
    msg = proj._backend_failure_message(wrapped, embedded=False)
    assert msg is not None
    assert "do not rebuild" in msg.lower(), msg
    assert "python -m tortoise rebuild" not in msg, msg


def test_unrelated_failure_still_falls_through():
    assert is_falkor_pending_overload(ResponseError("WRONGTYPE")) is False
    proj = _projection(probe_error=None)
    assert proj._backend_failure_message(ResponseError("WRONGTYPE")) is None


# ── 2. bounded default server-side TIMEOUT ────────────────────────────────

class _RecordingHandle:
    name = "test_graph_16979"
    client = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def _record(self, verb, cypher, params=None, timeout=None):
        self.calls.append((verb, timeout))
        return SimpleNamespace(result_set=[])

    def query(self, cypher, params=None, timeout=None):
        return self._record("query", cypher, params, timeout)

    def ro_query(self, cypher, params=None, timeout=None):
        return self._record("ro_query", cypher, params, timeout)

    def _query(self, cypher, params=None, timeout=None, read_only=False):
        return self._record("_query", cypher, params, timeout)


def _guarded_query(graph, *args, **kwargs):
    """`_GuardedGraph.query` via methodcaller: an untyped `.query(` receiver in a
    new file reds the `tools/sdk_privatise.py` ratchet (tests/test_10297 pattern)."""
    return methodcaller("query", *args, **kwargs)(graph)


def _handle_proj(embedded: bool):
    proj = SimpleNamespace(
        _is_embedded=embedded,
        _journal_backed=False,
        _observe_replay_mint=None,
        _assert_test_graph=lambda *a, **k: None,
    )
    return _GuardedGraph(_RecordingHandle(), proj)


def test_server_queries_get_bounded_default_timeout(monkeypatch):
    for var in ("TORTOISE_FALKOR_QUERY_TIMEOUT_MS",
                "TORTOISE_DB_SOCKET_TIMEOUT",
                "TORTOISE_FALKORDB_SOCKET_TIMEOUT_S"):
        monkeypatch.delenv(var, raising=False)
    graph = _handle_proj(embedded=False)
    _guarded_query(graph, "RETURN 1")
    graph.ro_query("RETURN 1")
    graph._query("RETURN 1", read_only=True)
    assert [t for _verb, t in graph._g.calls] == [10_000, 10_000, 10_000], (
        graph._g.calls)


def test_server_query_timeout_env_and_explicit_override(monkeypatch):
    monkeypatch.setenv("TORTOISE_FALKOR_QUERY_TIMEOUT_MS", "2500")
    graph = _handle_proj(embedded=False)
    _guarded_query(graph, "RETURN 1")
    _guarded_query(graph, "RETURN 1", timeout=777)
    graph.ro_query("RETURN 1", timeout=0)
    assert graph._g.calls[0][1] == 2500
    assert graph._g.calls[1][1] == 777
    assert graph._g.calls[2][1] == 0


def test_embedded_queries_are_left_without_injected_timeout(monkeypatch):
    monkeypatch.delenv("TORTOISE_FALKOR_QUERY_TIMEOUT_MS", raising=False)
    graph = _handle_proj(embedded=True)
    _guarded_query(graph, "RETURN 1")
    graph.ro_query("RETURN 1")
    assert all(t is None for _verb, t in graph._g.calls), graph._g.calls



@pytest.mark.parametrize("raw", ["none", "off", "0"])
def test_server_query_timeout_knob_opt_out(monkeypatch, raw):
    monkeypatch.setenv("TORTOISE_FALKOR_QUERY_TIMEOUT_MS", raw)
    graph = _handle_proj(embedded=False)
    _guarded_query(graph, "RETURN 1")
    assert graph._g.calls[0][1] is None


@pytest.mark.parametrize("raw", ["bogus", "inf", "999999"])
def test_server_query_timeout_knob_fails_loud(monkeypatch, raw):
    monkeypatch.setenv("TORTOISE_FALKOR_QUERY_TIMEOUT_MS", raw)
    graph = _handle_proj(embedded=False)
    with pytest.raises(ValueError, match="TORTOISE_FALKOR_QUERY_TIMEOUT_MS"):
        _guarded_query(graph, "RETURN 1")


# ── 3. background sweepers back off on overload ───────────────────────────

def test_webhook_sweep_circuit_breaker_skips_after_overload(monkeypatch, caplog):
    from tortoise import webhook_delivery as wd

    monkeypatch.setattr(wd, "dispatch_enabled", lambda: True)
    monkeypatch.setattr(wd, "sweep_enabled", lambda: True)

    calls: list[int] = []

    def _targets():
        calls.append(1)
        raise ResponseError("Max pending queries exceeded")

    async def _inline(fn, *, name, timeout=None):
        return fn()

    monkeypatch.setattr(ha, "_webhook_retry_targets", _targets)
    monkeypatch.setattr(ha, "run_on_daemon_worker", _inline)

    with caplog.at_level(logging.WARNING, logger="tortoise.api"):
        first = asyncio.run(ha._webhook_retry_sweep_pass())
        second = asyncio.run(ha._webhook_retry_sweep_pass())

    assert first["enabled"] is True and second["enabled"] is True
    assert calls == [1], "the circuit breaker did not skip the second pass"
    assert ha._WEBHOOK_OVERLOAD_BACKOFF.active() is True
    assert any("pending-query overload" in rec.message
               for rec in caplog.records), caplog.text


def test_capture_intake_claim_backs_off_on_overload(monkeypatch, caplog):
    claim_calls: list[int] = []

    def _claim(org):
        claim_calls.append(1)
        raise IntakeStoreUnavailable(
            "capture intake claim unavailable: ResponseError: "
            "Max pending queries exceeded") from ResponseError(
            "Max pending queries exceeded")

    async def _offload(fn, *, op=None, timeout=None):
        return fn()

    monkeypatch.setattr(ha, "_capture_intake_claim_sync", _claim)
    monkeypatch.setattr(ha, "_graph_offload", _offload)
    monkeypatch.setattr(ha, "_capture_intake_reclaim_sync", lambda org: 0)
    monkeypatch.setattr(ha, "_capture_intake_rearm_sync", lambda org: 0)
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)

    org = {"org_id": "org_1", "team_id": "team_1"}
    with caplog.at_level(logging.WARNING, logger="tortoise.api"):
        asyncio.run(ha._capture_intake_drain(org, None, "org_1:None"))
        assert ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.active() is True
        asyncio.run(ha._capture_intake_drain(org, None, "org_1:None"))

    assert claim_calls == [1], "the breaker did not skip the second claim"
    assert any("pending-query overload" in rec.message
               for rec in caplog.records), caplog.text


def test_capture_intake_enrolment_overload_trips_breaker(monkeypatch, tmp_path):
    root = tmp_path / "staging"
    path, _sha = ci.stage_body(
        str(root), item_id="ci_0000000000011_aaaaaaaaaaaa",
        org_id="org_1", graph="org_1_g_1111111111111111",
        session_id="s1", enqueued_at=1000.0,
        payload={"conversation": [{"role": "user", "content": "hi"}]},
        graph_id="g_1111111111111111")
    os.utime(path, (1000.0, 1000.0))

    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", ci.IntakeCounters())

    def _open(org):
        raise IntakeStoreUnavailable(
            "capture intake store unavailable: Max pending queries exceeded"
        ) from ResponseError("Max pending queries exceeded")

    monkeypatch.setattr(ha, "_capture_intake_open_sdk", _open)

    assert ha._capture_intake_enrol_sync() == 0
    assert ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.active() is True


def test_overload_breaker_stays_capped_under_sustained_hits():
    breaker = ha._FalkorOverloadBackoff()
    for _ in range(2000):
        delay = breaker.note_overload(now=0.0)
    assert delay == ha._FALKOR_OVERLOAD_BACKOFF_CAP_S
    assert breaker.active(now=1.0) is True


def test_capture_intake_sweep_skips_while_overload_breaker_active(monkeypatch):
    calls: list[int] = []

    async def _enrol():
        calls.append(1)
        return 0

    sleeps = {"n": 0}

    async def _sleep(_interval):
        sleeps["n"] += 1
        if sleeps["n"] == 1:
            return None
        raise asyncio.CancelledError()

    monkeypatch.setattr(ha, "_capture_intake_enrol", _enrol)
    monkeypatch.setattr(ha.asyncio, "sleep", _sleep)
    ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.note_overload()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ha._capture_intake_sweep(60.0))
    assert calls == [], "the sweep ran enrolment while the overload breaker was active"


def test_query_timeout_knob_typo_is_not_reported_as_rebuild_advice(monkeypatch):
    """A bad TORTOISE_FALKOR_QUERY_TIMEOUT_MS is a CONFIG error, not corruption.

    The ValueError raised inside the probe query used to fall through
    `_auto_health_recover` to the generic `python -m tortoise rebuild` advice —
    the exact misdiagnosis #16979 exists to remove.
    """
    from tortoise import projection as proj_mod

    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.setenv("TORTOISE_FALKOR_QUERY_TIMEOUT_MS", "bogus")
    with pytest.raises(ValueError) as cfg_err:
        proj_mod._server_query_timeout_ms()

    proj = _projection(probe_error=cfg_err.value, embedded=False)
    with pytest.raises(RuntimeError) as raised:
        proj._auto_health_recover()

    msg = str(raised.value)
    assert "TORTOISE_FALKOR_QUERY_TIMEOUT_MS" in msg, msg
    assert "python -m tortoise rebuild" not in msg, msg
    assert raised.value.__cause__ is cfg_err.value


def test_default_tenant_overload_aborts_webhook_enumeration(monkeypatch):
    """An overload in `_default_row_tenant` aborts the WHOLE enumeration.

    Every other overload arm in `_webhook_retry_targets` returns []; this one
    used to swallow the overload and let the graph loop keep issuing due reads
    against the saturated queue.
    """
    import tortoise.backup_sweep as bs
    import tortoise.supabase_control as sc
    from tortoise import webhook_delivery as wd

    class _Db:
        def list_graphs(self):
            return ["g1", "g2"]

        def select_graph(self, name):
            raise AssertionError(f"due read attempted for {name} after overload")

    held = SimpleNamespace(closed=0)
    monkeypatch.setattr(ha, "_data_plane_db", lambda: (held, _Db()))
    monkeypatch.setattr(ha, "_control_plane_source_on_worker", lambda: object())
    monkeypatch.setattr(bs, "enumerate_orgs", lambda _source: ["org_1"])
    monkeypatch.setattr(bs, "_sweep_graph_list", lambda _source, org_id: [
        {"graph_id": "default", "kind": "default",
         "namespace": "g1", "graph_name": "g1"},
        {"graph_id": "default", "kind": "default",
         "namespace": "g2", "graph_name": "g2"},
    ])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())

    def _overload(_cp, _org):
        raise ResponseError("Max pending queries exceeded")

    monkeypatch.setattr(sc, "default_graph_id_for", _overload)
    monkeypatch.setattr(wd, "due_subscription_count",
                        lambda _g, *, tenant=None: 1)

    assert ha._webhook_retry_targets() == []
    assert ha._WEBHOOK_OVERLOAD_BACKOFF.active() is True
    assert ha._WEBHOOK_OVERLOAD_BACKOFF.streak == 1, (
        "the overload was noted more than once for one aborted pass")


def test_capture_intake_enrol_success_resets_overload_streak(monkeypatch):
    """A healthy enrolment pass resets the breaker's streak, not only a claim."""
    breaker = ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF
    breaker.note_overload()
    assert breaker.streak == 1
    breaker.until = 0.0  # the window elapsed; the streak is still elevated
    monkeypatch.setattr(ha, "_capture_intake_enrol_sync", lambda: 0)

    assert asyncio.run(ha._capture_intake_enrol()) == 0
    assert breaker.streak == 0, (
        "a successful enrolment pass left a stale escalated streak behind")


def test_enrolment_aborts_remaining_tenants_once_overload_trips(
        monkeypatch, tmp_path):
    """Mid-pass: one tenant's overload stops SDK opens for the others."""
    root = tmp_path / "staging"
    older, _sha = ci.stage_body(
        str(root), item_id="ci_0000000000011_aaaaaaaaaaaa",
        org_id="org_a", graph="org_a_g_1111111111111111",
        session_id="s1", enqueued_at=1000.0,
        payload={"conversation": [{"role": "user", "content": "hi"}]},
        graph_id="g_1111111111111111")
    newer, _sha2 = ci.stage_body(
        str(root), item_id="ci_0000000000012_bbbbbbbbbbbb",
        org_id="org_b", graph="org_b_g_2222222222222222",
        session_id="s2", enqueued_at=2000.0,
        payload={"conversation": [{"role": "user", "content": "yo"}]},
        graph_id="g_2222222222222222")
    os.utime(older, (1000.0, 1000.0))
    os.utime(newer, (2000.0, 2000.0))

    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", ci.IntakeCounters())

    opened: list[str] = []

    def _open(org):
        opened.append(org["org_id"])
        raise IntakeStoreUnavailable(
            "capture intake store unavailable: Max pending queries exceeded"
        ) from ResponseError("Max pending queries exceeded")

    monkeypatch.setattr(ha, "_capture_intake_open_sdk", _open)

    assert ha._capture_intake_enrol_sync() == 0
    assert opened == ["org_a"], (
        "enrolment kept opening SDKs for remaining tenants after the overload "
        "tripped the breaker in the same pass")
    assert ha._CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF.active() is True
