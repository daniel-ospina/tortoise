"""#14280 — bounded capture shutdown and same-session retry ordering.

Exercises the completion boundary (status writes tracked to settlement, one
cleanup decision after them, key held across transitions), server-generated
REST IDs, store-only cancellation, M2 retry exclusions and the shared shutdown
drain. All tests run offline against the disposable test lane database with a
disposable HOME.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import re
import threading
import time
import types

import pytest

import tortoise.hosted_api as ha
from tests.test_9599_blank_session_id import _session_ids as _all_session_ids
from tests.test_14232_ingest_ack_split import (
    _CONV,
    _await_phase_gone,
    _drain_tails,
    _force_ack,
    _key_held,
    _non_turn_points,
    _ParkedExtractor,
    _patch_graph_query,
    _proj,
    _seed_failed_v2_session,
    _session_row,
)
from tests.test_hosted_api import TEST_ORG_ID, _seed_capture_team_node
from tests.test_hosted_api import client as client


@pytest.fixture(autouse=True)
def _offline_extractor(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


def _session_ids() -> list[str]:
    return [str(x) for x in _all_session_ids(
        ha._make_sdk(namespace=TEST_ORG_ID))]


def _new_session_id(before: set[str]) -> str:
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        delta = [s for s in _session_ids() if s not in before]
        if delta:
            return delta[-1]
        time.sleep(0.02)
    raise AssertionError("the capture never merged a new Session")


def _assert_inflight_conflict(resp) -> None:
    assert resp.status_code == 409, (
        f"expected the typed in-flight 409, got {resp.status_code}: "
        f"{resp.text[:300]}")
    detail = resp.json()["detail"]
    assert detail["code"] == ha._CAPTURE_SESSION_IN_FLIGHT_CODE, detail
    assert detail["retry_after"] > 0, detail
    assert detail["retry_after"] == int(resp.headers["retry-after"]), (
        detail, resp.headers)


async def _await_cancelled(task, timeout: float = 3.0) -> None:
    """Await a cancelled request, failing if it does not return promptly."""
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except asyncio.CancelledError:
        return
    except TimeoutError:
        raise AssertionError(
            "the cancelled caller did not return promptly") from None


# ── R5: REST ID resolution and typed in-flight refusal ─────────────────────


def test_rest_resolves_the_receipt_id_for_supplied_and_generated_forms(
        client, monkeypatch):
    """Every first-request ID form is admitted, protected and replayable.

    Supplied, omitted, JSON null and empty string; the last three mint distinct
    IDs (two concurrent omissions also differ), and a retry using the returned
    ID is refused with the typed 409 + matching positive retry interval while
    the extraction is held, then replays after completion.
    """
    _force_ack(monkeypatch)
    forms = [
        ("supplied", {"session_id": "s-14280-supplied"}),
        ("omitted", {}),
        ("null", {"session_id": None}),
        ("empty", {"session_id": ""}),
    ]
    seen_ids: set[str] = set()
    for label, extra in forms:
        payload = {"conversation": _CONV, **extra}
        with _ParkedExtractor() as parked:
            first = client.post("/v1/sessions", json=payload)
            assert first.status_code == 200, (label, first.text[:300])
            body = first.json()
            returned = body["session_id"]
            if label == "supplied":
                assert returned == extra["session_id"], body
            else:
                assert returned.startswith("session_"), (label, body)
            assert returned not in seen_ids, (label, returned)
            seen_ids.add(returned)
            assert parked.started.wait(30.0), (label, "extractor never started")
            retry = client.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": returned})
            _assert_inflight_conflict(retry)
            parked.release.set()
        _drain_tails()
        row = _await_phase_gone(returned)
        assert row and row[0][1] is True and row[0][3] is None, (label, row)
        replay = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": returned})
        assert replay.status_code == 200, (label, replay.text[:300])
        assert replay.json()["extraction_mode"] == "replayed", (
            label, replay.json())
        detail = client.get(f"/v1/sessions/{returned}")
        assert detail.status_code == 200, (label, detail.text[:300])
        assert detail.json()["extraction"]["outcome_known"] is True, (
            label, detail.json())

    # Two independent requests without IDs mint distinct IDs.
    a = client.post("/v1/sessions", json={"conversation": _CONV})
    b = client.post("/v1/sessions", json={"conversation": _CONV})
    assert a.status_code == 200 and b.status_code == 200
    id_a, id_b = a.json()["session_id"], b.json()["session_id"]
    assert id_a != id_b and id_a not in seen_ids and id_b not in seen_ids
    _drain_tails()


def test_rest_padded_real_id_keeps_exact_id_and_is_refused_while_held(
        client, monkeypatch):
    """Padded real IDs are preserved verbatim (no trim/reject), #9599 untouched."""
    _force_ack(monkeypatch)
    before_inflight = ha._CAPTURE_IN_FLIGHT
    padded = "  s-14280-padded  "
    with _ParkedExtractor() as parked:
        first = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": padded})
        assert first.status_code == 200, first.text[:300]
        assert first.json()["session_id"] == padded, first.json()
        assert parked.started.wait(30.0)
        retry = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": padded})
        _assert_inflight_conflict(retry)
        ids = _session_ids()
        assert padded in ids, (
            f"the padded ID must be stored verbatim, not trimmed: {ids!r}")
        parked.release.set()
    _drain_tails()
    # Preserve existing post-release behavior: the index cannot retrieve a
    # padded key (#9599 open owner question); never trim or reject it.
    assert client.get(f"/v1/sessions/{padded}").status_code in (200, 404)
    after = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": padded})
    assert after.status_code == 200, after.text[:300]
    _drain_tails()
    for _ in range(600):
        if (not ha._CAPTURE_SESSIONS
                and before_inflight == ha._CAPTURE_IN_FLIGHT):
            break
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


# ── R2: ordered retry, delayed cleanup and live retry visibility ───────────


def test_ordered_retry_holds_key_through_cleanup_and_preserves_live_retry(
        client, monkeypatch):
    """A delayed failed-retry cleanup must refuse a retry (409), not release it.

    Uses the failed-v2-prior setup, fails one terminal write, parks ONLY that
    attempt's real phase clear and then the next extraction's model call.
    """
    _force_ack(monkeypatch)
    sid = "s-14280-ordered"
    # Seed a successful session, then force the retryable failed-v2 prior state.
    seed = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid})
    assert seed.status_code == 200, seed.text
    _drain_tails()
    _seed_failed_v2_session(sid)

    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    extraction_entered = threading.Event()
    extraction_release = threading.Event()
    controls = {"fail_terminal": True, "park_model": False,
                "park_cleanup": True}
    real_clear = ha._clear_capture_phase

    def _park_clear(proj, session_id):
        if session_id == sid and controls["park_cleanup"]:
            cleanup_entered.set()
            assert cleanup_release.wait(30.0), "test never released cleanup"
        return real_clear(proj, session_id)

    from tortoise.sdk import TortoiseSDK
    orig_extract = TortoiseSDK._extract_session_v2

    def _extract(sdk_self, *args, **kwargs):
        if controls["park_model"]:
            extraction_entered.set()
            assert extraction_release.wait(30.0), "test never released model"
        return orig_extract(sdk_self, *args, **kwargs)

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if (controls["fail_terminal"]
                and "s.capture_ok=$ok" in statement
                and params.get("sid") == sid):
            controls["fail_terminal"] = False
            raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha, "_clear_capture_phase", _park_clear)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _extract)
    _patch_graph_query(monkeypatch, _on_query)
    try:
        # Retry A: its terminal write fails; its cleanup parks.
        first = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid})
        assert first.status_code == 200, first.text[:300]
        assert cleanup_entered.wait(30.0), (
            "the failed retry's cleanup never reached the parked writer")
        assert _key_held(sid), "the key released before cleanup settled"
        second = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid})
        _assert_inflight_conflict(second)
        # An unrelated session can still progress while cleanup is held.
        other = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": "s-14280-ordered-other"})
        assert other.status_code == 200, other.text[:300]
        # Let the unrelated tail finish while cleanup stays parked.
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and _key_held(
                "s-14280-ordered-other"):
            time.sleep(0.02)
        assert not _key_held("s-14280-ordered-other")
        controls["park_cleanup"] = False
        cleanup_release.set()
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and _key_held(sid):
            time.sleep(0.02)
        assert not _key_held(sid), "key not released after cleanup settled"
        # Retry B now starts and parks in the model; its live phase is visible.
        controls["park_model"] = True
        retry = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid})
        assert retry.status_code == 200, retry.text[:300]
        assert extraction_entered.wait(30.0), "retry never reached the model"
        assert retry.json().get("extraction_mode") != "replayed", retry.json()
        detail = client.get(f"/v1/sessions/{sid}").json()["extraction"]
        assert detail.get("phase") in ("queued", "extracting"), detail
        assert detail.get("outcome_known") is False, detail
        extraction_release.set()
        controls["park_model"] = False
    finally:
        cleanup_release.set()
        extraction_release.set()
    _drain_tails()
    row = _await_phase_gone(sid)
    assert row and row[0][1] is True and row[0][3] is None, row


# ── R2/R3: cancellation across status writes ───────────────────────────────


@pytest.mark.parametrize("stage", ["queued", "extracting"])
@pytest.mark.parametrize("id_form", ["supplied", "omitted", "null", "empty"])
def test_cancelled_attempt_waits_for_held_phase_write_and_clears_it(
        client, monkeypatch, stage, id_form):
    """A cancelled request keeps the key until its real phase write settles.

    The parked writer actually writes after release; the cleanup marker must
    wait for it and then clear the phase, leaving a retryable failed attempt.
    """
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid = "s-14280-cancel-phase"
    before_ids = set(_session_ids())
    before_inflight = ha._CAPTURE_IN_FLIGHT
    parked = threading.Event()
    release = threading.Event()
    real_write = ha._write_capture_phase
    target_holder = {"sid": sid}

    def _parked_phase(proj, session_id, phase, at):
        if phase == stage and session_id == target_holder["sid"]:
            parked.set()
            assert release.wait(30.0), "test never released phase writer"
        return real_write(proj, session_id, phase, at)

    monkeypatch.setattr(ha, "_write_capture_phase", _parked_phase)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 5.0)
    payload = {"conversation": _CONV, "session_id": sid, "harness": "pi"}
    if id_form == "omitted":
        payload.pop("session_id")
    elif id_form == "null":
        payload["session_id"] = None
    elif id_form == "empty":
        payload["session_id"] = ""

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            # For generated IDs the parked phase is after the probe; once the
            # session row appears we learn its ID dynamically.
            if id_form != "supplied":
                # Park by phase alone for the first new session.
                def _park_any(proj, session_id, phase, at):
                    if phase == stage and session_id not in before_ids:
                        target_holder["sid"] = session_id
                        parked.set()
                        assert release.wait(30.0)
                    return real_write(proj, session_id, phase, at)
                monkeypatch.setattr(ha, "_write_capture_phase", _park_any)
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(600):
                if parked.is_set():
                    break
                await asyncio.sleep(0.01)
            assert parked.is_set(), (
                f"{stage}/{id_form}: phase writer never parked")
            found = target_holder["sid"]
            if id_form != "supplied":
                assert found.startswith("session_"), found
            task.cancel()
            await _await_cancelled(task)
            held = dict(ha._CAPTURE_SESSIONS)
            retry = await asyncio.wait_for(ac.post(
                "/v1/sessions", json={
                    "conversation": _CONV, "session_id": found,
                    "harness": "pi"}), timeout=10.0)
            release.set()
            for _ in range(600):
                if (before_inflight == ha._CAPTURE_IN_FLIGHT
                        and not ha._CAPTURE_SESSIONS):
                    break
                await asyncio.sleep(0.02)
            return held, retry, dict(ha._CAPTURE_SESSIONS), ha._CAPTURE_IN_FLIGHT

    try:
        held, retry, left, inflight = asyncio.run(_run())
    finally:
        release.set()
        _drain_tails()
    assert any(k.endswith(":" + target_holder["sid"]) for k in held), held
    _assert_inflight_conflict(retry)
    assert not left, left
    assert inflight == before_inflight, (before_inflight, inflight)
    row = _await_phase_gone(target_holder["sid"])
    assert row and row[0][1] is False and row[0][2] == "v2", row
    assert row[0][3] is None and row[0][4] is None, row
    # The abandoned attempt permits an eligible explicit retry on the same ID.
    retry_ok = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": target_holder["sid"],
        "harness": "pi"})
    assert retry_ok.status_code == 200, retry_ok.text[:300]
    assert retry_ok.json().get("extraction_mode") != "replayed", retry_ok.json()
    _drain_tails()
    row = _await_phase_gone(target_holder["sid"])
    assert row and row[0][1] is True and row[0][3] is None, row


@pytest.mark.parametrize("id_form", ["supplied", "omitted", "null", "empty"])
def test_cancelled_terminal_success_survives_for_every_id_form(
        client, monkeypatch, caplog, id_form):
    """A terminal SET already running wins over cancellation; journal once."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    supplied_sid = "s-14280-cancel-terminal"
    before_ids = set(_session_ids())
    before_inflight = ha._CAPTURE_IN_FLIGHT
    parked = threading.Event()
    release = threading.Event()
    target = {"sid": supplied_sid if id_form == "supplied" else None}
    pushed = []

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if "s.capture_ok=$ok" in statement:
            sid = params.get("sid")
            if (id_form == "supplied" and sid == supplied_sid) or (
                    id_form != "supplied" and target["sid"] is None
                    and sid not in before_ids):
                target["sid"] = sid
                parked.set()
                assert release.wait(30.0)
        return real_query(graph_self, statement, *args, **kwargs)

    from tortoise.sdk import TortoiseSDK
    orig_emit = TortoiseSDK._emit_event

    def _emit(sdk_self, event, *args, **kwargs):
        if event == "SessionRecorded" and kwargs.get("capture_diagnostics"):
            pushed.append(kwargs.get("capture_diagnostics"))
        return orig_emit(sdk_self, event, *args, **kwargs)

    _patch_graph_query(monkeypatch, _on_query)
    monkeypatch.setattr(TortoiseSDK, "_emit_event", _emit)
    monkeypatch.setattr(ha, "_capture_diagnostics_stored",
                        lambda collected: "diag-14280-terminal")
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 5.0)

    payload = {"conversation": _CONV, "harness": "pi"}
    if id_form == "supplied":
        payload["session_id"] = supplied_sid
    elif id_form == "null":
        payload["session_id"] = None
    elif id_form == "empty":
        payload["session_id"] = ""

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(600):
                if parked.is_set():
                    break
                await asyncio.sleep(0.01)
            assert parked.is_set(), "terminal write never parked"
            task.cancel()
            task.cancel()  # repeated cancellation must not lose the boundary
            await _await_cancelled(task)
            held = dict(ha._CAPTURE_SESSIONS)
            release.set()
            for _ in range(600):
                if (before_inflight == ha._CAPTURE_IN_FLIGHT
                        and not ha._CAPTURE_SESSIONS):
                    break
                await asyncio.sleep(0.02)
            return held, dict(ha._CAPTURE_SESSIONS), ha._CAPTURE_IN_FLIGHT

    try:
        with caplog.at_level("WARNING", logger="tortoise.hosted_api"):
            held, left, inflight = asyncio.run(_run())
    finally:
        release.set()
        _drain_tails()
    assert not any(
        "capture completion" in r.message
        for r in caplog.records
        if r.levelname in ("WARNING", "ERROR")), (
        "a terminal success that landed after cancellation must not emit a "
        f"false completion-problem log: {[r.message for r in caplog.records]}")
    sid = target["sid"]
    assert sid, "the parked terminal write never identified its session"
    if id_form != "supplied":
        assert sid.startswith("session_"), sid
    assert any(k.endswith(":" + sid) for k in held), held
    assert not left, left
    assert inflight == before_inflight, (before_inflight, inflight)
    row = _await_phase_gone(sid)
    assert row and row[0][1] is True and row[0][3] is None, row
    assert len(pushed) == 1, pushed
    replay = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid, "harness": "pi"})
    assert replay.status_code == 200, replay.text[:300]
    assert replay.json()["extraction_mode"] == "replayed", replay.json()


@pytest.mark.parametrize("id_form", ["supplied", "omitted", "null", "empty"])
def test_cancelled_terminal_failure_records_marker_and_permits_retry(
        client, monkeypatch, id_form):
    """A failed cancelled terminal write abandons; key stays held through cleanup."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    supplied_sid = "s-14280-cancel-terminal-fail"
    before_ids = set(_session_ids())
    before_inflight = ha._CAPTURE_IN_FLIGHT
    parked = threading.Event()
    marker_entered = threading.Event()
    release = threading.Event()
    marker_release = threading.Event()
    target = {"sid": supplied_sid if id_form == "supplied" else None}
    controls = {"fail_once": True}
    real_marker = ha._capture_abandoned_marker

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if controls["fail_once"] and "s.capture_ok=$ok" in statement:
            sid = params.get("sid")
            if (id_form == "supplied" and sid == supplied_sid) or (
                    id_form != "supplied" and target["sid"] is None
                    and sid not in before_ids):
                target["sid"] = sid
                controls["fail_once"] = False
                parked.set()
                assert release.wait(30.0)
                raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    def _parked_marker(proj, session_id, lane):
        if session_id == target["sid"]:
            marker_entered.set()
            assert marker_release.wait(30.0)
        return real_marker(proj, session_id, lane)

    _patch_graph_query(monkeypatch, _on_query)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", _parked_marker)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 5.0)

    payload = {"conversation": _CONV, "harness": "pi"}
    if id_form == "supplied":
        payload["session_id"] = supplied_sid
    elif id_form == "null":
        payload["session_id"] = None
    elif id_form == "empty":
        payload["session_id"] = ""

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(600):
                if parked.is_set():
                    break
                await asyncio.sleep(0.01)
            assert parked.is_set()
            task.cancel()
            await _await_cancelled(task)
            await asyncio.sleep(0.1)
            assert not marker_entered.is_set(), (
                "the cleanup ran before the failed terminal write settled")
            release.set()
            for _ in range(600):
                if marker_entered.is_set():
                    break
                await asyncio.sleep(0.02)
            assert marker_entered.is_set(), (
                "the cleanup did not wait for the failed terminal write before "
                "announcing the marker")
            found = target["sid"]
            held = dict(ha._CAPTURE_SESSIONS)
            retry = await asyncio.wait_for(ac.post(
                "/v1/sessions", json={"conversation": _CONV,
                                      "session_id": found, "harness": "pi"}),
                timeout=10.0)
            marker_release.set()
            for _ in range(600):
                if (before_inflight == ha._CAPTURE_IN_FLIGHT
                        and not ha._CAPTURE_SESSIONS):
                    break
                await asyncio.sleep(0.02)
            return held, retry, dict(ha._CAPTURE_SESSIONS), ha._CAPTURE_IN_FLIGHT

    try:
        held, retry, left, inflight = asyncio.run(_run())
    finally:
        release.set()
        marker_release.set()
        _drain_tails()
    sid = target["sid"]
    assert sid, "the parked terminal write never identified its session"
    if id_form != "supplied":
        assert sid.startswith("session_"), sid
    assert any(k.endswith(":" + sid) for k in held), (
        "the key released after the first (terminal) future completed while the "
        f"cleanup future was still parked: {held}")
    _assert_inflight_conflict(retry)
    assert not left, left
    assert inflight == before_inflight, (before_inflight, inflight)
    row = _await_phase_gone(sid)
    assert row and row[0][1] is False and row[0][2] == "v2", row
    assert row[0][3] is None and row[0][4] is None, row
    retry_ok = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid, "harness": "pi"})
    assert retry_ok.status_code == 200, retry_ok.text[:300]
    assert retry_ok.json()["extraction_mode"] != "replayed", retry_ok.json()
    _drain_tails()
    row = _await_phase_gone(sid)
    assert row and row[0][1] is True and row[0][3] is None, row


# ── R3/R5: store-only cancellation and recapture disarming ─────────────────


def test_fresh_store_only_cancellation_records_reason_and_is_retryable(
        client, monkeypatch, caplog):
    """Fresh keyless/disabled captures arm abandonment on cancellation."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app
    from tortoise.sdk import _CAPTURE_EXTRACTOR_LANE_DISABLED

    caplog.set_level("WARNING", logger="tortoise.hosted_api")
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    for key in (*ha._LLM_PROVIDER_KEYS, "TORTOISE_SESSION_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    entered = threading.Event()
    release = threading.Event()
    real_audit = ha._async_audit

    async def _parked_audit(*args, **kwargs):
        entered.set()
        for _ in range(3000):
            if release.is_set():
                break
            await asyncio.sleep(0.01)
        assert release.is_set(), "test never released audit"
        return await real_audit(*args, **kwargs)

    monkeypatch.setattr(ha, "_async_audit", _parked_audit)
    sid = "s-14280-store-none"
    before_inflight = ha._CAPTURE_IN_FLIGHT

    async def _cancel_one(session_id=None):
        entered.clear()
        release.clear()
        payload = {"conversation": _CONV, "harness": "pi"}
        if session_id is not None:
            payload["session_id"] = session_id
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
            for _ in range(600):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set(), "capture never reached audit park"
            task.cancel()
            await _await_cancelled(task)
            release.set()
            for _ in range(600):
                if (not ha._CAPTURE_SESSIONS
                        and before_inflight == ha._CAPTURE_IN_FLIGHT):
                    break
                await asyncio.sleep(0.02)
            assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
            assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
                before_inflight, ha._CAPTURE_IN_FLIGHT)

    try:
        asyncio.run(_cancel_one(sid))
    finally:
        release.set()
        _drain_tails()
    row = _await_phase_gone(sid)
    assert row and row[0][1] is False and row[0][2] == "none", row
    assert row[0][3] is None and row[0][4] is None, row
    # Enabling extraction on v2 permits an explicit retry on the same ID.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    retry = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid, "harness": "pi"})
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json().get("extraction_mode") == "llm:mock", retry.json()
    assert retry.json().get("extracted", 0) >= 1, retry.json()
    _drain_tails()

    # Keyless lane with a generated ID too.
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    for key in (*ha._LLM_PROVIDER_KEYS, "TORTOISE_SESSION_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    before = set(_session_ids())
    try:
        asyncio.run(_cancel_one(None))
    finally:
        release.set()
        _drain_tails()
    delta = [x for x in _session_ids() if x not in before]
    assert len(delta) == 1, delta
    generated = delta[0]
    assert generated.startswith("session_"), generated
    row = _await_phase_gone(generated)
    assert row and row[0][1] is False and row[0][2] == "none", row
    assert row[0][3] is None and row[0][4] is None, row
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    retry = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": generated, "harness": "pi"})
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json().get("extraction_mode") == "llm:mock", retry.json()
    assert retry.json().get("extracted", 0) >= 1, retry.json()
    _drain_tails()

    # Disabled lane, supplied ID plus a generated ID; after re-enabling
    # extraction each failed attempt is eligible for an explicit v2 retry.
    try:
        for label, specified in (("supplied", "s-14280-store-disabled"),
                                 ("generated", None)):
            ha._update_onboarding_state(TEST_ORG_ID, capture_extract=False)
            if specified is not None:
                target = specified
                asyncio.run(_cancel_one(target))
            else:
                before = set(_session_ids())
                asyncio.run(_cancel_one(None))
                _drain_tails()
                delta = [s for s in _session_ids() if s not in before]
                assert len(delta) == 1, delta
                target = delta[0]
            _drain_tails()
            row = _await_phase_gone(target)
            assert row and row[0][1] is False, (label, row)
            assert row[0][2] == _CAPTURE_EXTRACTOR_LANE_DISABLED, (label, row)
            assert row[0][3] is None and row[0][4] is None, (label, row)
            ha._update_onboarding_state(TEST_ORG_ID, capture_extract=True)
            retry = client.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": target,
                "harness": "pi"})
            assert retry.status_code == 200, (label, retry.text[:300])
            assert retry.json().get("extraction_mode") == "llm:mock", (
                label, retry.json())
            assert retry.json().get("extracted", 0) >= 1, (label, retry.json())
            _drain_tails()
    finally:
        ha._update_onboarding_state(TEST_ORG_ID, capture_extract=True)
    inline_cancel_logs = [
        r.message for r in caplog.records
        if r.name == "tortoise.hosted_api"
        and "CANCELLED before its terminal record" in r.message]
    assert inline_cancel_logs, [r.message for r in caplog.records]
    assert all("capture attempt CANCELLED" in msg for msg in inline_cancel_logs), (
        inline_cancel_logs)
    assert not any(
        "shutdown in the middle of an extraction" in msg
        or "holds an `accepted` receipt" in msg
        for msg in inline_cancel_logs), inline_cancel_logs


def test_store_only_recapture_cancellation_never_degrades_prior(
        client, monkeypatch):
    """Replay and store-only recapture stay disarmed; prior outcome survives."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    entered = threading.Event()
    release = threading.Event()
    real_audit = ha._async_audit
    controls = {"park": False}

    async def _parked_audit(*args, **kwargs):
        if not controls["park"]:
            return await real_audit(*args, **kwargs)
        entered.set()
        for _ in range(3000):
            if release.is_set():
                break
            await asyncio.sleep(0.01)
        assert release.is_set(), "test never released audit"
        return await real_audit(*args, **kwargs)

    monkeypatch.setattr(ha, "_async_audit", _parked_audit)
    before_inflight = ha._CAPTURE_IN_FLIGHT

    async def _cancel(payload):
        entered.clear()
        release.clear()
        controls["park"] = True
        try:
            async with _verdict_async_client(app, base_url="http://test") as ac:
                task = asyncio.create_task(ac.post(
                    "/v1/sessions", json=payload))
                for _ in range(600):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert entered.is_set(), "recapture never reached audit park"
                task.cancel()
                await _await_cancelled(task)
                release.set()
                for _ in range(600):
                    if (not ha._CAPTURE_SESSIONS
                            and before_inflight == ha._CAPTURE_IN_FLIGHT):
                        break
                    await asyncio.sleep(0.02)
                assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
                assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
                    before_inflight, ha._CAPTURE_IN_FLIGHT)
        finally:
            controls["park"] = False

    # Successful prior, then extraction disabled recapture (replay branch).
    success_id = "s-14280-store-replay"
    first = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": success_id, "harness": "pi"})
    assert first.status_code == 200 and first.json()["extraction_mode"] != "replayed"
    _drain_tails()
    ha._update_onboarding_state(TEST_ORG_ID, capture_extract=False)
    try:
        try:
            asyncio.run(_cancel({"conversation": _CONV,
                                 "session_id": success_id, "harness": "pi"}))
        finally:
            release.set()
            _drain_tails()
        row = _session_row(success_id)
        assert row and row[0][1] is True and row[0][3] is None, row
        assert not _key_held(success_id), (
            "the cancelled replay recapture leaked its session key")

        # Failed v2 prior, then extraction-disabled recapture reaches the
        # disabled branch and remains disarmed.
        failed_id = "s-14280-store-failed-v2"
        seed = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": failed_id, "harness": "pi"})
        assert seed.status_code == 200
        _drain_tails()
        _seed_failed_v2_session(failed_id)
        try:
            asyncio.run(_cancel({"conversation": _CONV,
                                 "session_id": failed_id, "harness": "pi"}))
        finally:
            release.set()
            _drain_tails()
        row = _await_phase_gone(failed_id)
        assert row and row[0][1] is False and row[0][2] == "v2", row
    finally:
        ha._update_onboarding_state(TEST_ORG_ID, capture_extract=True)
    # After turning extraction back on, the failed v2 prior is retryable.
    retry = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "s-14280-store-failed-v2",
        "harness": "pi"})
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json()["extraction_mode"] == "llm:mock", retry.json()
    assert retry.json().get("extracted", 0) >= 1, retry.json()
    _drain_tails()


# ── R5: M2 retry exclusions ────────────────────────────────────────────────


def test_failed_partial_m2_then_v2_replays_without_duplicate_claims(
        client, monkeypatch):
    """Failed partial M2 prior followed by v2 request replays the M2 record."""
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    calls = {"n": 0}

    class _PartialFailingSessionExtractor:
        version = "partial-m2@14280"

        def run(self, transcript, source_id, api):
            calls["n"] += 1
            api.add_point("decision: ship serve first", {"source": source_id})
            raise RuntimeError("provider rate limited mid-run")

    monkeypatch.setattr(
        "tortoise.sdk._build_session_llm_extractor",
        lambda: _PartialFailingSessionExtractor())
    sid = "s-14280-m2-then-v2"
    payload = {"conversation": [{"role": "user", "content": "we decided X"}],
               "session_id": sid}
    r1 = client.post("/v1/sessions", json=payload)
    assert r1.status_code == 200 and r1.json()["errors"], r1.text
    assert r1.json()["extracted"] >= 1, r1.json()
    _drain_tails()
    before_claims = _non_turn_points(sid)
    assert before_claims >= 1, before_claims
    row1 = _session_row(sid)
    assert row1 and row1[0][1] is False and row1[0][2] == "m2", row1

    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    v2_calls = {"n": 0}
    orig_v2 = TortoiseSDK._extract_session_v2

    def _counting_v2(sdk_self, *args, **kwargs):
        v2_calls["n"] += 1
        return orig_v2(sdk_self, *args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _counting_v2)
    r2 = client.post("/v1/sessions", json=payload)
    assert r2.status_code == 200, r2.text
    assert r2.json()["extraction_mode"] == "replayed", r2.json()
    _drain_tails()
    assert calls["n"] == 1 and v2_calls["n"] == 0, (calls, v2_calls)
    assert _non_turn_points(sid) == before_claims, (
        before_claims, _non_turn_points(sid))
    row2 = _session_row(sid)
    assert row2 and row2[0][1] is False and row2[0][2] == "m2", row2


# ── R2/R3: deferred continuation cancelled before it starts ────────────────


def test_deferred_continuation_cancelled_before_start_does_not_release_early(
        client, monkeypatch):
    """A continuation cancelled before first instruction still protects the key."""
    _force_ack(monkeypatch)
    sid = "s-14280-follow-prestart"
    real_schedule = ha._schedule_capture_completion
    cancelled_follow = threading.Event()

    def _schedule_and_cancel(task, report, slot, proj, session_id, state,
                             attempt=None):
        before = set(ha._CAPTURE_TAIL_TASKS)
        real_schedule(task, report, slot, proj, session_id, state,
                      attempt=attempt)
        new = [t for t in ha._CAPTURE_TAIL_TASKS if t not in before]
        assert new, "no continuation task was created"
        for t in new:
            t.cancel()
        cancelled_follow.set()

    monkeypatch.setattr(ha, "_schedule_capture_completion",
                        _schedule_and_cancel)
    # Positive grace lets the extraction task start (and park in the model)
    # while the continuation is still created only after the join expires; the
    # wrapper cancels that continuation before its first instruction.
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 1.0)
    with _ParkedExtractor() as parked:
        first = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid, "harness": "pi"})
        assert first.status_code == 200, first.text[:300]
        assert cancelled_follow.wait(10.0)
        assert parked.started.wait(30.0)
        retry = client.post("/v1/sessions", json={
            "conversation": _CONV, "session_id": sid, "harness": "pi"})
        _assert_inflight_conflict(retry)
        assert _key_held(sid), "the key released after pre-start cancellation"
        parked.release.set()
    _drain_tails()
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and _key_held(sid):
        time.sleep(0.02)
    assert not _key_held(sid)
    row = _await_phase_gone(sid)
    assert row and row[0][1] is False and row[0][3] is None, row
    retry_ok = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid, "harness": "pi"})
    assert retry_ok.status_code == 200
    assert retry_ok.json().get("extraction_mode") != "replayed"
    _drain_tails()


# ── R1/R4: bounded shutdown drain ──────────────────────────────────────────


def test_shutdown_drain_waits_for_short_capture_work_and_shares_telemetry(
        monkeypatch):
    """Short capture work and telemetry are each waited on; foreign loops are
    left to finish on their own loop without being awaited or cancelled."""
    import tortoise.hosted_api as ha_mod

    async def _capture_case():
        loop = asyncio.get_running_loop()
        done_flag = threading.Event()

        def _short():
            time.sleep(0.35)
            done_flag.set()

        cfut = loop.run_in_executor(None, _short)
        ha_mod._capture_register_work(loop, cfut)
        cfut.add_done_callback(
            lambda f: ha_mod._capture_unregister_work(loop, f))

        started = threading.Event()
        foreign = {"done": False, "cancelled": False, "result": None}

        async def _foreign_main():
            floop = asyncio.get_running_loop()
            fut = floop.create_future()
            ha_mod._capture_register_work(floop, fut)
            started.set()
            try:
                await asyncio.sleep(1.5)
                if fut.cancelled():
                    foreign["cancelled"] = True
                else:
                    fut.set_result("foreign-result")
                    foreign["result"] = fut.result()
                    foreign["done"] = True
            finally:
                ha_mod._capture_unregister_work(floop, fut)

        th = threading.Thread(target=lambda: asyncio.run(_foreign_main()))
        th.start()
        for _ in range(250):
            if started.is_set():
                break
            await asyncio.sleep(0.02)
        assert started.is_set()
        start = time.monotonic()
        await asyncio.wait_for(ha_mod._drain_shutdown_work(loop), timeout=3.0)
        elapsed = time.monotonic() - start
        assert done_flag.is_set()
        assert cfut.done()
        assert not ha_mod._capture_pending_for_loop(loop)
        assert elapsed >= 0.30, (
            f"the drain returned without waiting for the capture future: {elapsed}")
        assert elapsed < 0.90, (
            "the drain waited on the foreign loop's work instead of only this "
            f"loop's: {elapsed:.3f}s")
        assert foreign["done"] is False and th.is_alive(), (
            "the foreign loop's work finished before the drain returned; the "
            "drain may have waited on it")
        th.join(timeout=5.0)
        assert not th.is_alive(), "the foreign loop did not finish on its own"
        assert foreign["done"] is True, foreign
        assert foreign["result"] == "foreign-result", foreign
        assert foreign["cancelled"] is False, (
            "the drain cancelled or disturbed the foreign loop's task")
        return elapsed

    async def _telemetry_case():
        loop = asyncio.get_running_loop()
        tel_gate = threading.Event()
        finished = threading.Event()

        async def _telemetry():
            await asyncio.to_thread(tel_gate.wait, 5.0)
            finished.set()
            return "tel-finished"

        tel = asyncio.ensure_future(_telemetry())
        ha_mod._detach_telemetry(tel)
        timer = threading.Timer(0.30, tel_gate.set)
        timer.start()
        try:
            start = time.monotonic()
            await asyncio.wait_for(
                ha_mod._drain_shutdown_work(loop), timeout=3.0)
            elapsed = time.monotonic() - start
            assert finished.is_set()
            assert tel.done() and not tel.cancelled()
            assert not ha_mod._capture_pending_for_loop(loop)
            assert elapsed >= 0.25, (
                "the drain returned without waiting for the telemetry write: "
                f"{elapsed}")
            assert elapsed < 0.90, elapsed
            return elapsed
        finally:
            timer.cancel()
            tel_gate.set()

    capture_elapsed = asyncio.run(_capture_case())
    telemetry_elapsed = asyncio.run(_telemetry_case())
    assert 0.30 <= capture_elapsed < 0.90, capture_elapsed
    assert 0.25 <= telemetry_elapsed < 0.90, telemetry_elapsed


def test_shutdown_drain_expiry_warns_count_only_and_does_not_cancel_capture(
        monkeypatch, caplog):
    """A stuck writer returns at the shared deadline without cancellation."""
    import tortoise.hosted_api as ha_mod

    budget = 0.5
    monkeypatch.setattr(ha_mod, "_CAPTURE_SHUTDOWN_BUDGET_S", budget)

    async def _run():
        loop = asyncio.get_running_loop()
        release = threading.Event()
        entered = threading.Event()
        cancelled = threading.Event()
        marker_release = threading.Event()
        marker_entered = threading.Event()
        short_release = threading.Event()
        short_done = threading.Event()

        try:
            async def _stuck_task():
                try:
                    entered.set()
                    await asyncio.to_thread(release.wait, 30.0)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            task = asyncio.create_task(_stuck_task())
            ha_mod._capture_register_work(loop, task)
            task.add_done_callback(
                lambda t: ha_mod._capture_unregister_work(loop, t))

            def _blocked_marker():
                marker_entered.set()
                marker_release.wait(30.0)
                return "marker-finished"

            marker_fut = ha_mod._CAPTURE_MARKER_EXECUTOR.submit(_blocked_marker)
            ha_mod._capture_register_work(loop, marker_fut)
            marker_fut.add_done_callback(
                lambda f: ha_mod._capture_unregister_work(loop, f))

            def _short_marker():
                short_release.wait(30.0)
                short_done.set()
                return "short-finished"

            short_fut = ha_mod._CAPTURE_EXECUTOR.submit(_short_marker)
            ha_mod._capture_register_work(loop, short_fut)
            short_fut.add_done_callback(
                lambda f: ha_mod._capture_unregister_work(loop, f))

            async def _telemetry_stuck():
                await asyncio.to_thread(release.wait, 30.0)

            tel = asyncio.ensure_future(_telemetry_stuck())
            ha_mod._detach_telemetry(tel)
            for _ in range(250):
                if entered.is_set() and marker_entered.is_set():
                    break
                await asyncio.sleep(0.02)
            assert entered.is_set() and marker_entered.is_set()

            def _release_short():
                time.sleep(0.05)
                short_release.set()

            threading.Thread(target=_release_short, daemon=True).start()
            start = time.monotonic()
            with caplog.at_level("WARNING", logger="tortoise.api"):
                await asyncio.wait_for(ha_mod._drain_shutdown_work(loop),
                                       timeout=3.0)
            elapsed = time.monotonic() - start
            # One shared deadline: a sequential two-window implementation would
            # spend ~2*budget and fail this upper bound.
            assert budget * 0.9 <= elapsed < budget * 1.8, (
                budget, elapsed)
            assert not cancelled.is_set(), (
                "capture work was cancelled to enforce the shutdown deadline")
            assert not marker_fut.cancelled(), (
                "a pending marker future was cancelled by the shutdown wait")
            assert short_done.is_set(), (
                "the independently released short marker did not progress")
            await asyncio.sleep(0)
            assert tel.cancelled() or tel.done()
            release.set()
            marker_release.set()
            await asyncio.wait_for(task, timeout=3.0)
            assert marker_fut.result(timeout=5.0) == "marker-finished"
            assert short_fut.result(timeout=5.0) == "short-finished"
            return elapsed
        finally:
            release.set()
            marker_release.set()
            short_release.set()

    elapsed = asyncio.run(_run())
    warnings = [r.message for r in caplog.records
                if r.levelname == "WARNING"
                and "capture" in r.message.lower()]
    assert warnings, [r.message for r in caplog.records]
    joined = "\n".join(warnings)
    count_match = re.search(r"(\d+)\s+capture", joined, re.I)
    assert count_match and int(count_match.group(1)) >= 1, (
        f"the incomplete-drain warning must name a positive pending count: "
        f"{joined}")
    assert "incomplete" in joined.lower(), joined
    assert "s-14280" not in joined and "session_" not in joined, (
        f"the shutdown warning must be count-only, got: {joined}")
    assert elapsed < budget * 1.8, (budget, elapsed)


def test_cleanup_submit_failure_releases_key_without_false_success(
        client, monkeypatch, caplog):
    """A failed marker submit still returns key+capacity and invents no success."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    before = ha._CAPTURE_IN_FLIGHT
    sid = "s-14280-marker-submit-fail"
    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_MARKER_EXECUTOR:
            raise RuntimeError("marker pool shut down (simulated)")
        return real_submit(executor, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 5.0)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            with _ParkedExtractor() as parked:
                task = asyncio.create_task(ac.post("/v1/sessions", json={
                    "conversation": _CONV, "session_id": sid,
                    "harness": "pi"}))
                for _ in range(600):
                    if parked.started.is_set():
                        break
                    await asyncio.sleep(0.02)
                assert parked.started.is_set()
                task.cancel()
                await _await_cancelled(task)
                parked.release.set()
                for _ in range(600):
                    if (not ha._CAPTURE_SESSIONS
                            and before == ha._CAPTURE_IN_FLIGHT):
                        break
                    await asyncio.sleep(0.02)
                return dict(ha._CAPTURE_SESSIONS), ha._CAPTURE_IN_FLIGHT

    with caplog.at_level("ERROR"):
        left, inflight = asyncio.run(_run())
    assert not left, left
    assert inflight == before, (before, inflight)
    assert any(r.levelname == "ERROR" and r.message
               for r in caplog.records), [r.message for r in caplog.records]
    row = _session_row(sid)
    assert row and row[0][1] is not True, (
        "a failed cleanup submit must not be represented as a successful save: "
        f"{row}")


def test_marker_submit_failure_does_not_misreport_parked_terminal(
        client, monkeypatch, caplog):
    """The submit-failure branch must not log before pending writes settle."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    before_inflight = ha._CAPTURE_IN_FLIGHT
    sid = "s-14280-marker-submit-pending"
    parked = threading.Event()
    release = threading.Event()
    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if ("s.capture_ok=$ok" in statement
                and params.get("sid") == sid):
            parked.set()
            assert release.wait(30.0)
        return real_query(graph_self, statement, *args, **kwargs)

    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_MARKER_EXECUTOR:
            raise RuntimeError("marker pool shut down (simulated)")
        return real_submit(executor, fn, *args, **kwargs)

    _patch_graph_query(monkeypatch, _on_query)
    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 5.0)

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid, "harness": "pi"}))
            for _ in range(600):
                if parked.is_set():
                    break
                await asyncio.sleep(0.01)
            assert parked.is_set(), "terminal write never parked"
            task.cancel()
            await _await_cancelled(task)
            release.set()
            for _ in range(600):
                if (not ha._CAPTURE_SESSIONS
                        and before_inflight == ha._CAPTURE_IN_FLIGHT):
                    break
                await asyncio.sleep(0.02)
            return dict(ha._CAPTURE_SESSIONS), ha._CAPTURE_IN_FLIGHT

    try:
        with caplog.at_level("WARNING", logger="tortoise.hosted_api"):
            left, inflight = asyncio.run(_run())
    finally:
        release.set()
        _drain_tails()
    assert not left, left
    assert inflight == before_inflight, (before_inflight, inflight)
    messages = [r.message for r in caplog.records
                if r.name == "tortoise.hosted_api"]
    assert any("capture cleanup submit failed" in msg for msg in messages), (
        messages)
    assert not any(
        "CANCELLED before its terminal record" in msg
        or "capture completion failed" in msg
        or "capture attempt failed" in msg
        for msg in messages), messages
    row = _await_phase_gone(sid)
    assert row and row[0][1] is True and row[0][3] is None, row


@pytest.fixture
def lifespan_app(tmp_path, monkeypatch):
    """Real hosted lifespan rig with a disposable DB and auth override."""
    from tests._http_fixtures import patched_tortoise_sdk
    from tests.test_hosted_api import TEST_TEAM
    from tortoise.hosted_api import app, get_current_org

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with patched_tortoise_sdk(str(tmp_path / "lifespan.db")):
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        _seed_capture_team_node(ha, TEST_ORG_ID)
        ha._update_onboarding_state(TEST_ORG_ID, session_recording=True)
        try:
            yield app
        finally:
            app.dependency_overrides.clear()


def test_lifespan_shutdown_drains_queue_with_shared_deadline(
        lifespan_app, monkeypatch):
    """The hosted lifespan calls the async write-embedding queue drain on
    shutdown and passes it the SAME deadline as _drain_shutdown_work."""
    seen: dict[str, object] = {}

    async def _fake_drain_work(loop, *, deadline=None):
        seen["work_deadline"] = deadline

    async def _fake_drain_queue(deadline):
        seen["queue_deadline"] = deadline

    monkeypatch.setattr(ha, "_drain_shutdown_work", _fake_drain_work)
    monkeypatch.setattr(ha, "_drain_write_embed_queue", _fake_drain_queue)

    async def _run() -> None:
        async with ha._lifespan(lifespan_app):
            pass

    asyncio.run(_run())
    assert "queue_deadline" in seen, (
        "lifespan shutdown did not drain the async write-embedding queue")
    assert seen["queue_deadline"] == seen["work_deadline"], seen
    assert seen["queue_deadline"] is not None


def test_real_lifespan_repeats_and_keeps_capture_capacity(lifespan_app,
                                                          monkeypatch):
    """Two lifespans run cleanly, accept captures and leave capacity unchanged."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client

    monkeypatch.setattr(ha, "_CAPTURE_SHUTDOWN_BUDGET_S", 0.5)
    before_inflight = ha._CAPTURE_IN_FLIGHT
    before_max = ha._CAPTURE_EXECUTOR._max_workers

    async def _run():
        results = []
        for n, sid in enumerate(("s-14280-life-1", "s-14280-life-2")):
            async with ha._lifespan(lifespan_app), _verdict_async_client(
                    lifespan_app, base_url="http://test") as ac:
                r = await ac.post("/v1/sessions", json={
                    "conversation": _CONV, "session_id": sid,
                    "harness": "pi"})
                assert r.status_code == 200, r.text[:300]
                deadline = time.monotonic() + 30.0
                detail = None
                while time.monotonic() < deadline:
                    g = await ac.get(f"/v1/sessions/{sid}")
                    if g.status_code == 200:
                        detail = g.json()
                        ex = detail.get("extraction") or {}
                        if ex.get("outcome_known") is True and not ex.get("phase"):
                            break
                    await asyncio.sleep(0.05)
                results.append((n, detail))
        return results

    results = asyncio.run(_run())
    for n, detail in results:
        assert detail is not None, n
        assert detail["extraction"]["outcome_known"] is True, (n, detail)
        assert detail["extraction"]["status"] == "stored-and-processed", (n, detail)
    assert before_inflight == ha._CAPTURE_IN_FLIGHT
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert ha._CAPTURE_EXECUTOR._max_workers == before_max

# ── R2: every hold counts, not just the first completed future ─────────────


def test_generated_id_retry_during_the_report_half_is_refused(
        client, monkeypatch):
    """A server-assigned ID is protected during the reporting window too."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    _force_ack(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    real_audit = ha._async_audit

    async def _parked_audit(*args, **kwargs):
        entered.set()
        await asyncio.to_thread(release.wait, 30.0)
        return await real_audit(*args, **kwargs)

    monkeypatch.setattr(ha, "_async_audit", _parked_audit)
    sid_holder = {"sid": None}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            first = await ac.post("/v1/sessions", json={
                "conversation": _CONV, "harness": "pi"})
            assert first.status_code == 200, first.text[:300]
            sid = first.json()["session_id"]
            sid_holder["sid"] = sid
            for _ in range(600):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set(), "report half never parked"
            held = dict(ha._CAPTURE_SESSIONS)
            retry = await asyncio.wait_for(ac.post(
                "/v1/sessions", json={"conversation": _CONV,
                                      "session_id": sid, "harness": "pi"}),
                timeout=10.0)
            release.set()
            for _ in range(600):
                if not ha._CAPTURE_SESSIONS:
                    break
                await asyncio.sleep(0.02)
            return held, retry

    try:
        held, retry = asyncio.run(_run())
    finally:
        release.set()
        _drain_tails()
    sid = sid_holder["sid"]
    assert sid and sid.startswith("session_"), sid
    assert any(k.endswith(":" + sid) for k in held), held
    _assert_inflight_conflict(retry)
    row = _await_phase_gone(sid)
    assert row and row[0][1] is True and row[0][3] is None, row
    replay = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": sid, "harness": "pi"})
    assert replay.status_code == 200 and replay.json()["extraction_mode"] == "replayed"


@pytest.mark.parametrize("mode", ["request_cancel", "completion_transition"])
def test_lifespan_shutdown_waits_for_real_marker_write(lifespan_app, mode,
                                                       monkeypatch):
    """A real marker future pending at shutdown is waited on, not cancelled."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client

    monkeypatch.setattr(ha, "_CAPTURE_SHUTDOWN_BUDGET_S", 2.0)
    grace = {"v": 5.0 if mode == "request_cancel" else 0.0}
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: grace["v"])
    sid = f"s-14280-life-marker-{mode}"
    marker_entered = threading.Event()
    marker_release = threading.Event()
    real_marker = ha._capture_abandoned_marker

    def _parked_marker(proj, session_id, lane):
        if session_id == sid:
            marker_entered.set()
            assert marker_release.wait(30.0)
        return real_marker(proj, session_id, lane)

    monkeypatch.setattr(ha, "_capture_abandoned_marker", _parked_marker)
    before = ha._CAPTURE_IN_FLIGHT

    async def _run():
        elapsed = 0.0
        async with ha._lifespan(lifespan_app):
            with _ParkedExtractor() as parked:
                async with _verdict_async_client(
                        lifespan_app, base_url="http://test") as ac:
                    task = asyncio.create_task(ac.post("/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}))
                    for _ in range(600):
                        if parked.started.is_set():
                            break
                        await asyncio.sleep(0.02)
                    assert parked.started.is_set()
                    if mode == "request_cancel":
                        task.cancel()
                        await _await_cancelled(task)
                    else:
                        resp = await task
                        assert resp.status_code == 200, resp.text[:300]
                        active = [t for t in list(ha._CAPTURE_TAIL_TASKS)
                                  if not t.done()]
                        assert active, "no continuation task was running"
                        for tail_task in active:
                            tail_task.cancel()
                    for _ in range(400):
                        if marker_entered.is_set():
                            break
                        await asyncio.sleep(0.05)
                    assert marker_entered.is_set(), (
                        f"{mode}: abandoned marker never reached the writer")
                    parked.release.set()
            # Release the real marker shortly after shutdown starts waiting.
            timer = threading.Timer(0.15, marker_release.set)
            timer.start()
            t0 = time.monotonic()
            # Leaving the lifespan context is where shutdown drains.
        elapsed = time.monotonic() - t0
        return elapsed

    try:
        elapsed = asyncio.run(_run())
    finally:
        marker_release.set()
        _drain_tails()
    assert elapsed >= 0.10, (
        f"the lifespan did not wait for the pending marker: {elapsed:.3f}s")
    row = _await_phase_gone(sid)
    assert row and row[0][1] is False and row[0][2] == "v2", (mode, row)
    assert row[0][3] is None and row[0][4] is None, (mode, row)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert before == ha._CAPTURE_IN_FLIGHT
    assert not ha._CAPTURE_SESSIONS

async def _wait_event(ev, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ev.is_set():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("event never set")


def test_lifespan_shutdown_waits_for_raised_tail_clear(lifespan_app,
                                                       monkeypatch):
    """A raised tail's pending phase-clear is drained by lifespan shutdown."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setattr(ha, "_CAPTURE_SHUTDOWN_BUDGET_S", 2.0)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 0.0)
    sid = "s-14280-life-raised"
    entered = threading.Event()
    release = threading.Event()
    real_clear = ha._clear_capture_phase

    def _parked_clear(proj, session_id):
        if session_id == sid:
            entered.set()
            assert release.wait(30.0)
        return real_clear(proj, session_id)

    def _raise_extract(*args, **kwargs):
        raise RuntimeError("simulated raised tail")

    monkeypatch.setattr(ha, "_clear_capture_phase", _parked_clear)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _raise_extract)
    before = ha._CAPTURE_IN_FLIGHT

    async def _run():
        async with ha._lifespan(lifespan_app):
            async with _verdict_async_client(
                    lifespan_app, base_url="http://test") as ac:
                r = await ac.post("/v1/sessions", json={
                    "conversation": _CONV, "session_id": sid,
                    "harness": "pi"})
                assert r.status_code == 200, r.text[:300]
                await _wait_event(entered)
            timer = threading.Timer(0.15, release.set)
            timer.start()
            t0 = time.monotonic()
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(_run())
    finally:
        release.set()
        _drain_tails()
    assert elapsed >= 0.10, elapsed
    row = _await_phase_gone(sid)
    assert row and row[0][1] is None and row[0][3] is None, row
    assert row[0][4] is None, row
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS
    assert before == ha._CAPTURE_IN_FLIGHT


@pytest.mark.parametrize("mode", ["held_phase_write", "prestart_follow"])
def test_lifespan_shutdown_drains_held_phase_and_prestart_follow(
        lifespan_app, monkeypatch, mode):
    """Cancellation with an earlier write / pre-start follow drains at shutdown."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client

    monkeypatch.setattr(ha, "_CAPTURE_SHUTDOWN_BUDGET_S", 2.0)
    grace = {"v": 5.0 if mode == "held_phase_write" else 0.0}
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: grace["v"])
    sid = f"s-14280-life-{mode}"
    before = ha._CAPTURE_IN_FLIGHT
    phase_entered = threading.Event()
    phase_release = threading.Event()
    marker_entered = threading.Event()
    marker_release = threading.Event()
    prestart_cancelled = threading.Event()
    real_write = ha._write_capture_phase
    real_marker = ha._capture_abandoned_marker
    real_schedule = ha._schedule_capture_completion

    def _parked_phase(proj, session_id, phase, at):
        if session_id == sid and phase == "extracting":
            phase_entered.set()
            assert phase_release.wait(30.0)
        return real_write(proj, session_id, phase, at)

    def _parked_marker(proj, session_id, lane):
        if session_id == sid:
            marker_entered.set()
            assert marker_release.wait(30.0)
        return real_marker(proj, session_id, lane)

    def _schedule_and_cancel(task, report, slot, proj, session_id, state,
                             attempt=None):
        before_tasks = set(ha._CAPTURE_TAIL_TASKS)
        real_schedule(task, report, slot, proj, session_id, state,
                      attempt=attempt)
        for t in list(ha._CAPTURE_TAIL_TASKS):
            if t not in before_tasks:
                t.cancel()
        prestart_cancelled.set()

    monkeypatch.setattr(ha, "_write_capture_phase", _parked_phase)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", _parked_marker)
    if mode == "prestart_follow":
        monkeypatch.setattr(ha, "_schedule_capture_completion",
                            _schedule_and_cancel)

    async def _run():
        async with ha._lifespan(lifespan_app):
            if mode == "held_phase_write":
                async with _verdict_async_client(
                        lifespan_app, base_url="http://test") as ac:
                    task = asyncio.create_task(ac.post("/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}))
                    await _wait_event(phase_entered)
                    task.cancel()
                    await _await_cancelled(task)
                    held = dict(ha._CAPTURE_SESSIONS)
                    assert any(k.endswith(":" + sid) for k in held), held
                    retry = await asyncio.wait_for(ac.post(
                        "/v1/sessions", json={"conversation": _CONV,
                                              "session_id": sid,
                                              "harness": "pi"}),
                        timeout=10.0)
                    _assert_inflight_conflict(retry)
                timer = threading.Timer(0.15, phase_release.set)
                timer.start()
                timer2 = threading.Timer(0.45, marker_release.set)
                timer2.start()
            else:
                with _ParkedExtractor() as parked:
                    async with _verdict_async_client(
                            lifespan_app, base_url="http://test") as ac:
                        r = await ac.post("/v1/sessions", json={
                            "conversation": _CONV, "session_id": sid,
                            "harness": "pi"})
                        assert r.status_code == 200, r.text[:300]
                        await _wait_event(prestart_cancelled)
                        await _wait_event(marker_entered)
                        parked.release.set()
                    timer = threading.Timer(0.15, marker_release.set)
                    timer.start()
            t0 = time.monotonic()
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(_run())
    finally:
        phase_release.set()
        marker_release.set()
        _drain_tails()
    assert elapsed >= 0.10, (mode, elapsed)
    assert elapsed < 1.5, (
        f"{mode}: shutdown hit its budget instead of draining the cleanup: "
        f"{elapsed:.3f}s")
    assert marker_entered.is_set(), (
        f"{mode}: the pending cleanup marker was never reached")
    row = _await_phase_gone(sid)
    assert row and row[0][1] is False and row[0][2] == "v2", (mode, row)
    assert row[0][3] is None and row[0][4] is None, (mode, row)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, (mode, ha._CAPTURE_SESSIONS)
    assert before == ha._CAPTURE_IN_FLIGHT

def test_lifespan_shutdown_does_not_wait_on_foreign_loop(lifespan_app):
    """Repeated lifespans leave an independent live loop's task on its loop."""
    started = threading.Event()
    result: dict = {"done": False, "cancelled": False, "value": None}

    async def _foreign_main():
        floop = asyncio.get_running_loop()
        fut = floop.create_future()
        ha._capture_register_work(floop, fut)
        started.set()
        try:
            await asyncio.sleep(2.0)
            if fut.cancelled():
                result["cancelled"] = True
            else:
                fut.set_result("foreign-ok")
                result["value"] = fut.result()
                result["done"] = True
        finally:
            ha._capture_unregister_work(floop, fut)

    th = threading.Thread(target=lambda: asyncio.run(_foreign_main()))
    th.start()
    assert started.wait(5.0), "foreign loop never started"

    async def _run():
        horizon = 0.0
        for _ in range(2):
            t0 = time.monotonic()
            async with ha._lifespan(lifespan_app):
                pass
            horizon += time.monotonic() - t0
        return horizon

    try:
        elapsed = asyncio.run(_run())
        assert elapsed < 1.0, (
            f"two lifespans waited on the foreign loop's 2s task: {elapsed:.3f}s")
        assert th.is_alive() and result["done"] is False, (
            "the foreign task completed before the lifespans returned; the "
            "shutdown waited on a foreign loop")
    finally:
        th.join(timeout=5.0)
    assert not th.is_alive(), "the foreign loop did not finish on its own"
    assert result["done"] is True and result["value"] == "foreign-ok", result
    assert result["cancelled"] is False, result

def test_real_lifespan_expiry_warns_and_new_lifespan_serves(
        lifespan_app, monkeypatch, caplog):
    """A real lifespan returns at the shared deadline; a new lifespan serves."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client

    budget = 0.5
    monkeypatch.setattr(ha, "_CAPTURE_SHUTDOWN_BUDGET_S", budget)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 5.0)
    sid = "s-14280-life-expiry"
    marker_entered = threading.Event()
    marker_release = threading.Event()
    real_marker = ha._capture_abandoned_marker

    def _parked_marker(proj, session_id, lane):
        if session_id == sid:
            marker_entered.set()
            assert marker_release.wait(30.0)
        return real_marker(proj, session_id, lane)

    monkeypatch.setattr(ha, "_capture_abandoned_marker", _parked_marker)
    before = ha._CAPTURE_IN_FLIGHT

    async def _run():
        tel_release = threading.Event()
        tel_started = threading.Event()

        async def _telemetry():
            tel_started.set()
            await asyncio.to_thread(tel_release.wait, 30.0)

        async with ha._lifespan(lifespan_app):
            with _ParkedExtractor() as parked:
                async with _verdict_async_client(
                        lifespan_app, base_url="http://test") as ac:
                    task = asyncio.create_task(ac.post("/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}))
                    for _ in range(600):
                        if parked.started.is_set():
                            break
                        await asyncio.sleep(0.02)
                    assert parked.started.is_set()
                    task.cancel()
                    await _await_cancelled(task)
                    await _wait_event(marker_entered)
                    parked.release.set()
            tel = asyncio.ensure_future(_telemetry())
            ha._detach_telemetry(tel)
            await _wait_event(tel_started)
            t0 = time.monotonic()
            # Leave the lifespan while the marker and telemetry remain held.
        elapsed = time.monotonic() - t0
        assert budget * 0.8 <= elapsed < budget * 1.8, (budget, elapsed)
        # Release the held marker/telemetry; a new lifespan must serve work.
        marker_release.set()
        tel_release.set()
        for _ in range(600):
            if (not ha._CAPTURE_SESSIONS
                    and before == ha._CAPTURE_IN_FLIGHT):
                break
            await asyncio.sleep(0.02)
        assert not ha._CAPTURE_SESSIONS
        assert before == ha._CAPTURE_IN_FLIGHT
        new_sid = "s-14280-life-after-expiry"
        async with ha._lifespan(lifespan_app), _verdict_async_client(
                lifespan_app, base_url="http://test") as ac:
            r = await ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": new_sid,
                "harness": "pi"})
            assert r.status_code == 200, r.text[:300]
            deadline = time.monotonic() + 30.0
            detail = None
            while time.monotonic() < deadline:
                g = await ac.get(f"/v1/sessions/{new_sid}")
                if g.status_code == 200:
                    detail = g.json()
                    ex = detail.get("extraction") or {}
                    if (ex.get("outcome_known") is True
                            and not ex.get("phase")):
                        break
                await asyncio.sleep(0.05)
            assert detail is not None
            assert detail["extraction"]["status"] == "stored-and-processed"
        return elapsed

    try:
        # Capture warnings from the first lifespan exit too.
        with caplog.at_level("WARNING", logger="tortoise.hosted_api"):
            elapsed = asyncio.run(_run())
    finally:
        marker_release.set()
        _drain_tails()
    assert budget * 0.8 <= elapsed < budget * 1.8, (budget, elapsed)
    warnings = [r.message for r in caplog.records
                if r.levelname == "WARNING"
                and re.search(r"\b\d+\s+capture", r.message, re.I)]
    assert warnings, [r.message for r in caplog.records]
    joined = "\n".join(warnings)
    count_match = re.search(r"(\d+)\s+capture", joined, re.I)
    assert count_match and int(count_match.group(1)) >= 1, joined
    assert "incomplete" in joined.lower(), joined
    assert sid not in joined and "s-14280-life-after" not in joined, joined

def test_shutdown_drain_waits_for_cleanup_submitted_by_concurrent_cancel(
        monkeypatch):
    """Cancellation arriving during the drain still has its cleanup waited on."""
    import tortoise.hosted_api as ha_mod

    budget = 0.5
    monkeypatch.setattr(ha_mod, "_CAPTURE_SHUTDOWN_BUDGET_S", budget)

    async def _run():
        loop = asyncio.get_running_loop()
        marker_entered = threading.Event()
        marker_release = threading.Event()

        def _marker():
            marker_entered.set()
            marker_release.wait(30.0)
            return "cleanup-done"

        async def _work():
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                fut = ha_mod._CAPTURE_MARKER_EXECUTOR.submit(_marker)
                ha_mod._capture_register_work(loop, fut)
                fut.add_done_callback(
                    lambda f: ha_mod._capture_unregister_work(loop, f))
                raise

        task = asyncio.create_task(_work())
        ha_mod._capture_register_work(loop, task)
        task.add_done_callback(
            lambda t: ha_mod._capture_unregister_work(loop, t))
        timer = None
        try:
            drain = asyncio.create_task(
                ha_mod._drain_shutdown_work(loop))
            await asyncio.sleep(0.05)
            task.cancel()  # concurrent cancellation while the drain waits
            for _ in range(200):
                if marker_entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert marker_entered.is_set()
            timer = threading.Timer(0.15, marker_release.set)
            timer.start()
            await asyncio.wait_for(drain, timeout=3.0)
            assert not ha_mod._capture_pending_for_loop(loop)
            return True
        finally:
            if timer is not None:
                timer.cancel()
            marker_release.set()

    assert asyncio.run(_run()) is True


def test_unexpected_capture_error_attributes_resolved_id(monkeypatch):
    """The generic 500 arm reads the stored harness for the RESOLVED id.

    MUTATION THAT REDS THIS: pass `body.session_id` (None for an omitted id)
    into `_stored_session_harness` at the generic `except Exception` arm of
    `capture_session` -> the recorded session id is None instead of the minted
    id the request was actually admitted under.
    """
    import tortoise.hosted_errors as hosted_errors

    org = {
        "org_id": "org-14280-resolved-error",
        "key_id": None,
        "legacy_full_access": True,
        "tier": "free",
        "max_points": 100000,
        "max_sessions": None,
    }
    body = ha.SessionRequest(
        conversation=[{"role": "user", "content": "hi"}])
    seen: list = []

    async def _boom(*args, **kwargs):
        raise RuntimeError("unexpected capture failure")

    async def _stored(_org, session_id):
        seen.append(session_id)
        return "pi"

    monkeypatch.setattr(ha, "_capture_session_impl", _boom)
    monkeypatch.setattr(ha, "_stored_session_harness", _stored)
    monkeypatch.setattr(ha, "_record_capture_last_error",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(hosted_errors, "record_hosted_fault",
                        lambda **kwargs: "ref-14280")

    with pytest.raises(RuntimeError, match="unexpected capture failure"):
        asyncio.run(ha.capture_session(body, None, org))

    assert len(seen) == 1, seen
    assert isinstance(seen[0], str) and seen[0].startswith("session_"), seen


# ── #16274: unrelated saves must finish independently ──────────────────────


async def _wait_async_event(event, label: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if event.is_set():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{label} never observed")


def _patch_close_events(monkeypatch, sids: set[str]) -> dict[str, threading.Event]:
    """Record when each attempt reaches its close boundary (deterministic)."""
    events = {sid: threading.Event() for sid in sids}
    real = ha._CaptureAttempt._maybe_schedule_finalizer

    def _wrapped(self):
        real(self)
        ev = events.get(self.session_id)
        if ev is not None and self._closed:
            ev.set()

    monkeypatch.setattr(ha._CaptureAttempt, "_maybe_schedule_finalizer",
                        _wrapped)
    return events


@pytest.mark.parametrize("order", ["a_then_b", "b_then_a"])
@pytest.mark.parametrize("a_outcome", ["success", "failure"])
def test_unrelated_save_recovers_before_cancelled_peer_write_releases(
        client, monkeypatch, order, a_outcome):
    """#16274 R1: A's parked final write must not block B's marker/retry.

    Two admitted sessions reach real terminal writes. Their waiters are
    cancelled in both orders; B's terminal write fails while A's stays parked.
    B must write its own abandoned marker, release its key, retry once to a
    real success and replay BEFORE A's write is released. A's same-session
    retry stays a typed 409 until its own write settles.
    """
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid_a = f"s-16274-indep-a-{order}-{a_outcome}"
    sid_b = f"s-16274-indep-b-{order}-{a_outcome}"
    warm_id = f"s-16274-warm-{order}-{a_outcome}"
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 30.0)

    # Warm the disposable handler outside the barrier/timed part.
    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": warm_id, "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    warm_row = _await_phase_gone(warm_id)
    assert warm_row and warm_row[0][1] is True, warm_row

    before_inflight = ha._CAPTURE_IN_FLIGHT
    a_entered = threading.Event()
    b_entered = threading.Event()
    a_release = threading.Event()
    b_release = threading.Event()
    controls = {"fail_a": a_outcome == "failure", "fail_b": True}
    marker_done = {"a": threading.Event(), "b": threading.Event()}
    marker_calls = {"a": 0, "b": 0}
    real_marker = ha._capture_abandoned_marker

    def _count_marker(proj, session_id, lane):
        try:
            return real_marker(proj, session_id, lane)
        finally:
            if session_id == sid_a:
                marker_calls["a"] += 1
                marker_done["a"].set()
            elif session_id == sid_b:
                marker_calls["b"] += 1
                marker_done["b"].set()

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        sid = params.get("sid")
        if "s.capture_ok=$ok" in statement:
            if sid == sid_a:
                a_entered.set()
                assert a_release.wait(30.0), "test never released A write"
                if controls["fail_a"]:
                    controls["fail_a"] = False
                    raise RuntimeError("simulated A terminal failure")
            elif sid == sid_b:
                b_entered.set()
                assert b_release.wait(30.0), "test never released B write"
                if controls["fail_b"]:
                    controls["fail_b"] = False
                    raise RuntimeError("simulated B terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha, "_capture_abandoned_marker", _count_marker)
    _patch_graph_query(monkeypatch, _on_query)
    closed = _patch_close_events(monkeypatch, {sid_a, sid_b})
    timings: dict[str, float] = {}

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task_a = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_a,
                "harness": "pi"}))
            task_b = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}))
            await _wait_async_event(a_entered, "A terminal write parked")
            await _wait_async_event(b_entered, "B terminal write parked")
            if order == "a_then_b":
                task_a.cancel()
                await _await_cancelled(task_a)
                task_b.cancel()
                await _await_cancelled(task_b)
            else:
                task_b.cancel()
                await _await_cancelled(task_b)
                task_a.cancel()
                await _await_cancelled(task_a)
            await _wait_async_event(closed[sid_a], "A close boundary")
            await _wait_async_event(closed[sid_b], "B close boundary")

            t_b_release = time.monotonic()
            b_release.set()
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if marker_done["b"].is_set() and not _key_held(sid_b):
                    break
                await asyncio.sleep(0.02)
            timings["b_settle_to_marker"] = time.monotonic() - t_b_release
            assert marker_done["b"].is_set(), (
                f"{order}/{a_outcome}: B's marker did not run while A's write "
                "was still parked")
            assert not _key_held(sid_b), (
                f"{order}/{a_outcome}: B's key stayed held behind A: "
                f"{dict(ha._CAPTURE_SESSIONS)}")
            assert marker_calls["b"] == 1, marker_calls
            row_b = _session_row(sid_b)
            assert row_b and row_b[0][1] is False and row_b[0][2] == "v2", (
                order, a_outcome, row_b)
            assert row_b[0][3] is None and row_b[0][4] is None, row_b

            # A's write is still parked: its own retry must be refused.
            a_retry = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_a,
                "harness": "pi"}), timeout=10.0)
            _assert_inflight_conflict(a_retry)
            assert _key_held(sid_a), dict(ha._CAPTURE_SESSIONS)

            # B retries once to a real new success and then replays, all while
            # A's terminal write remains parked.
            b_retry = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}), timeout=30.0)
            assert b_retry.status_code == 200, b_retry.text[:300]
            assert b_retry.json().get("extraction_mode") != "replayed", (
                b_retry.json())
            assert b_retry.json().get("extracted", 0) >= 1, b_retry.json()
            b_replay = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}), timeout=30.0)
            assert b_replay.status_code == 200, b_replay.text[:300]
            assert b_replay.json().get("extraction_mode") == "replayed", (
                b_replay.json())
            row_b2 = _await_phase_gone(sid_b)
            assert row_b2 and row_b2[0][1] is True and row_b2[0][3] is None, (
                order, a_outcome, row_b2)

            # Now release A and record recovery from the actual release.
            t_a_release = time.monotonic()
            a_release.set()
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and _key_held(sid_a):
                await asyncio.sleep(0.02)
            timings["a_release_to_ready"] = time.monotonic() - t_a_release
            assert not _key_held(sid_a), dict(ha._CAPTURE_SESSIONS)

            if a_outcome == "success":
                assert marker_calls["a"] == 0, marker_calls
                row_a = _await_phase_gone(sid_a)
                assert row_a and row_a[0][1] is True, row_a
                assert row_a[0][2] == "v2", row_a
                assert row_a[0][3] is None and row_a[0][4] is None, row_a
                a_replay = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid_a,
                        "harness": "pi"}), timeout=30.0)
                assert a_replay.status_code == 200, a_replay.text[:300]
                assert a_replay.json().get("extraction_mode") == "replayed", (
                    a_replay.json())
                row_a2 = _await_phase_gone(sid_a)
                assert row_a2 and row_a2[0][1] is True, row_a2
            else:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not marker_done[
                        "a"].is_set():
                    await asyncio.sleep(0.02)
                assert marker_done["a"].is_set(), (order, a_outcome)
                assert marker_calls["a"] == 1, marker_calls
                row_a = _await_phase_gone(sid_a)
                assert row_a and row_a[0][1] is False, row_a
                assert row_a[0][2] == "v2", row_a
                assert row_a[0][3] is None and row_a[0][4] is None, row_a
                a_retry_ok = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid_a,
                        "harness": "pi"}), timeout=30.0)
                assert a_retry_ok.status_code == 200, a_retry_ok.text[:300]
                assert a_retry_ok.json().get("extraction_mode") != "replayed", (
                    a_retry_ok.json())
                assert a_retry_ok.json().get("extracted", 0) >= 1, (
                    a_retry_ok.json())
                a_replay = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid_a,
                        "harness": "pi"}), timeout=30.0)
                assert a_replay.status_code == 200, a_replay.text[:300]
                assert a_replay.json().get("extraction_mode") == "replayed", (
                    a_replay.json())
                row_a2 = _await_phase_gone(sid_a)
                assert row_a2 and row_a2[0][1] is True, row_a2
        return timings

    try:
        result = asyncio.run(_run())
    finally:
        a_release.set()
        b_release.set()
        _drain_tails()
    print(
        f"TIMING order={order} a_outcome={a_outcome} "
        f"b_settle_to_marker_ms={result['b_settle_to_marker'] * 1000:.1f} "
        f"a_release_to_ready_ms={result['a_release_to_ready'] * 1000:.1f}",
        flush=True)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


def test_live_peer_write_does_not_block_unrelated_save_recovery(
        client, monkeypatch):
    """#16274 R1 live control: A keeps running while B cancels/retries."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid_a = "s-16274-live-a"
    sid_b = "s-16274-live-b"
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 30.0)
    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "s-16274-live-warm",
        "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    before_inflight = ha._CAPTURE_IN_FLIGHT

    a_entered = threading.Event()
    b_entered = threading.Event()
    a_release = threading.Event()
    b_release = threading.Event()
    controls = {"fail_b": True}
    b_marker = threading.Event()
    real_marker = ha._capture_abandoned_marker

    def _count_marker(proj, session_id, lane):
        try:
            return real_marker(proj, session_id, lane)
        finally:
            if session_id == sid_b:
                b_marker.set()

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        sid = params.get("sid")
        if "s.capture_ok=$ok" in statement:
            if sid == sid_a:
                a_entered.set()
                assert a_release.wait(30.0), "test never released A write"
            elif sid == sid_b:
                b_entered.set()
                assert b_release.wait(30.0), "test never released B write"
                if controls["fail_b"]:
                    controls["fail_b"] = False
                    raise RuntimeError("simulated B terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha, "_capture_abandoned_marker", _count_marker)
    _patch_graph_query(monkeypatch, _on_query)
    closed = _patch_close_events(monkeypatch, {sid_b})

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task_a = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_a,
                "harness": "pi"}))
            task_b = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}))
            await _wait_async_event(a_entered, "live A write parked")
            await _wait_async_event(b_entered, "B write parked")
            task_b.cancel()
            await _await_cancelled(task_b)
            await _wait_async_event(closed[sid_b], "B close boundary")
            b_release.set()
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if b_marker.is_set() and not _key_held(sid_b):
                    break
                await asyncio.sleep(0.02)
            assert b_marker.is_set(), "B marker blocked behind live A"
            assert not _key_held(sid_b), dict(ha._CAPTURE_SESSIONS)
            b_retry = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}), timeout=30.0)
            assert b_retry.status_code == 200, b_retry.text[:300]
            assert b_retry.json().get("extraction_mode") != "replayed", (
                b_retry.json())
            b_replay = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_b,
                "harness": "pi"}), timeout=30.0)
            assert b_replay.status_code == 200, b_replay.text[:300]
            assert b_replay.json().get("extraction_mode") == "replayed", (
                b_replay.json())
            # A is still live and parked; release it to finish normally.
            a_release.set()
            resp_a = await asyncio.wait_for(task_a, timeout=30.0)
            assert resp_a.status_code == 200, resp_a.text[:300]
            row_a = _await_phase_gone(sid_a)
            assert row_a and row_a[0][1] is True, row_a
            a_replay = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid_a,
                "harness": "pi"}), timeout=30.0)
            assert a_replay.status_code == 200, a_replay.text[:300]
            assert a_replay.json().get("extraction_mode") == "replayed", (
                a_replay.json())

    try:
        asyncio.run(_run())
    finally:
        a_release.set()
        b_release.set()
        _drain_tails()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


def _mcp_capture_call(session_id: str, conversation=None,
                      harness: str = "pi") -> dict:
    """Call the real shared MCP capture tool from this (separate) thread."""
    from tortoise.mcp_auth import (
        _current_graph_id,
        _current_graph_namespace,
        _current_legacy_full_access,
        _current_org_id,
        _current_org_limits,
        _current_scopes,
    )
    from tortoise.mcp_server import tortoise_session_capture

    ctx_vars = [_current_org_id, _current_org_limits, _current_graph_id,
                _current_graph_namespace, _current_scopes,
                _current_legacy_full_access]
    values = [TEST_ORG_ID, {"max_points": 100000, "max_sessions": None},
              None, None, ["graphs:read", "graphs:write"], False]
    toks = [v.set(val) for v, val in zip(ctx_vars, values, strict=True)]
    try:
        return tortoise_session_capture(
            conversation=_CONV if conversation is None else conversation,
            harness=harness, session_id=session_id)
    finally:
        for var, tok in zip(ctx_vars, toks, strict=True):
            var.reset(tok)


def _mcp_capture_in_thread(session_id: str, timeout: float = 60.0) -> dict:
    out: dict = {}
    # A fresh thread starts with an empty context stack; copy the caller's
    # context so the suite's request-consent binding (and any opt-out) travels
    # with the call.
    ctx = contextvars.copy_context()
    def _target() -> None:
        try:
            out["result"] = ctx.run(_mcp_capture_call, session_id)
        except BaseException as exc:  # pragma: no cover - surfaced below
            out["exc"] = repr(exc)
    thread = threading.Thread(target=_target)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), "MCP capture did not return"
    assert "exc" not in out, out
    return out["result"]


def _assert_mcp_inflight_conflict(result: dict) -> None:
    assert result.get("status") == 409, result
    assert result.get("error_code") == ha._CAPTURE_SESSION_IN_FLIGHT_CODE, result
    assert result.get("retry_after") == (
        ha._CAPTURE_SESSION_IN_FLIGHT_RETRY_AFTER_S), result
    assert result.get("error"), result


@pytest.mark.parametrize("mode", ["inline", "deferred"])
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_same_session_retry_refused_at_status_cleanup_boundaries(
        client, monkeypatch, mode, outcome):
    """#16274 R2: pause after the last status hold and during the marker.

    The attempt closes with the terminal write still pending, so a transition
    hold must keep the session key across the last status settlement and the
    real cleanup future. Typed 409 and the durable row are checked at both
    boundaries, then the outcome's replay or retry/replay is verified.
    """
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid = f"s-16274-boundary-{mode}-{outcome}"
    warm_id = f"s-16274-boundary-warm-{mode}-{outcome}"
    if mode == "deferred":
        _force_ack(monkeypatch)
    else:
        monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 30.0)
    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": warm_id, "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    warm_row = _await_phase_gone(warm_id)
    assert warm_row and warm_row[0][1] is True, warm_row

    before_inflight = ha._CAPTURE_IN_FLIGHT
    term_entered = threading.Event()
    term_release = threading.Event()
    marker_entered = threading.Event()
    marker_release = threading.Event()
    marker_done = threading.Event()
    boundary_armed = threading.Event()
    boundary_entered = threading.Event()
    boundary_release = threading.Event()
    boundary_state = {"done": False}
    boundary_lock = threading.Lock()
    marker_calls: list[str] = []
    controls = {"fail": outcome == "failure"}
    real_marker = ha._capture_abandoned_marker
    real_cleanup_finished = ha._CaptureSlot._cleanup_finished

    def _parked_cleanup_finished(slot_self, _fut=None):
        real_cleanup_finished(slot_self, _fut)
        key = getattr(slot_self, "_session_key", None) or ""
        if key.endswith(":" + sid) and boundary_armed.is_set():
            with boundary_lock:
                take = not boundary_state["done"]
                if take:
                    boundary_state["done"] = True
            if take:
                boundary_entered.set()
                assert boundary_release.wait(30.0), (
                    "test never released the status->cleanup boundary")

    def _parked_marker(proj, session_id, lane):
        if session_id == sid:
            marker_entered.set()
            assert marker_release.wait(30.0), "test never released marker"
            result = real_marker(proj, session_id, lane)
            marker_calls.append(session_id)
            marker_done.set()
            return result
        return real_marker(proj, session_id, lane)

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if ("s.capture_ok=$ok" in statement
                and params.get("sid") == sid):
            term_entered.set()
            assert term_release.wait(30.0), "test never released terminal"
            if controls["fail"]:
                controls["fail"] = False
                raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha._CaptureSlot, "_cleanup_finished",
                        _parked_cleanup_finished)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", _parked_marker)
    _patch_graph_query(monkeypatch, _on_query)
    closed = _patch_close_events(monkeypatch, {sid})

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            if mode == "inline":
                task = asyncio.create_task(ac.post("/v1/sessions", json={
                    "conversation": _CONV, "session_id": sid,
                    "harness": "pi"}))
                await _wait_async_event(term_entered, "terminal parked")
                task.cancel()
                await _await_cancelled(task)
                await _wait_async_event(closed[sid], "attempt close")
            else:
                resp = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}), timeout=15.0)
                assert resp.status_code == 200, resp.text[:300]
                await _wait_async_event(term_entered, "terminal parked")
                active = [t for t in list(ha._CAPTURE_TAIL_TASKS)
                          if not t.done()]
                assert active, "no active deferred tail to cancel"
                for tail in active:
                    tail.cancel()
                await _wait_async_event(closed[sid], "attempt close")

            boundary_armed.set()
            term_release.set()
            await _wait_async_event(
                boundary_entered, "post-status pre-cleanup boundary")
            boundary_armed.clear()
            assert _key_held(sid), (
                f"{mode}/{outcome}: key released after last status hold fell "
                f"before cleanup: {dict(ha._CAPTURE_SESSIONS)}")
            retry = await asyncio.wait_for(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid,
                "harness": "pi"}), timeout=10.0)
            _assert_inflight_conflict(retry)
            row = _session_row(sid)
            if outcome == "failure":
                assert row and row[0][1] is not True, row
                assert row[0][3] is not None, row
            else:
                assert row and row[0][1] is True, row
                assert row[0][3] is None and row[0][4] is None, row

            boundary_release.set()
            if outcome == "failure":
                await _wait_async_event(marker_entered, "marker parked")
                assert _key_held(sid), dict(ha._CAPTURE_SESSIONS)
                mid_retry = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}), timeout=10.0)
                _assert_inflight_conflict(mid_retry)
                mid_row = _session_row(sid)
                assert mid_row and mid_row[0][1] is not True, mid_row
                assert mid_row[0][3] is not None, mid_row
                marker_release.set()
                await _wait_async_event(marker_done, "marker done")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and _key_held(sid):
                    await asyncio.sleep(0.02)
                assert not _key_held(sid), dict(ha._CAPTURE_SESSIONS)
                assert marker_calls == [sid], marker_calls
                done_row = _await_phase_gone(sid)
                assert done_row and done_row[0][1] is False, done_row
                assert done_row[0][2] == "v2", done_row
                assert done_row[0][3] is None and done_row[0][4] is None, (
                    done_row)
                retry_ok = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}), timeout=30.0)
                assert retry_ok.status_code == 200, retry_ok.text[:300]
                if mode == "inline":
                    assert retry_ok.json().get("extraction_mode") != (
                        "replayed"), retry_ok.json()
                    assert retry_ok.json().get("extracted", 0) >= 1, (
                        retry_ok.json())
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    row_now = _session_row(sid)
                    if (row_now and row_now[0][1] is True
                            and row_now[0][3] is None
                            and not _key_held(sid)):
                        break
                    await asyncio.sleep(0.02)
                assert row_now and row_now[0][1] is True, row_now
                assert _non_turn_points(sid) >= 1, _non_turn_points(sid)
                replay = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}), timeout=30.0)
                assert replay.status_code == 200, replay.text[:300]
                assert replay.json().get("extraction_mode") == "replayed", (
                    replay.json())
            else:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and _key_held(sid):
                    await asyncio.sleep(0.02)
                assert not _key_held(sid), dict(ha._CAPTURE_SESSIONS)
                assert not marker_entered.is_set(), marker_calls
                assert marker_calls == [], marker_calls
                done_row = _await_phase_gone(sid)
                assert done_row and done_row[0][1] is True, done_row
                assert done_row[0][3] is None and done_row[0][4] is None, (
                    done_row)
                replay = await asyncio.wait_for(ac.post(
                    "/v1/sessions", json={
                        "conversation": _CONV, "session_id": sid,
                        "harness": "pi"}), timeout=30.0)
                assert replay.status_code == 200, replay.text[:300]
                assert replay.json().get("extraction_mode") == "replayed", (
                    replay.json())
            final_row = _await_phase_gone(sid)
            assert final_row and final_row[0][1] is True, final_row

    try:
        asyncio.run(_run())
    finally:
        boundary_armed.clear()
        boundary_release.set()
        term_release.set()
        marker_release.set()
        _drain_tails()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_mcp_same_session_refused_at_boundary_and_replays_or_recovers(
        client, monkeypatch, outcome):
    """#16274 R2/R3: real MCP retry from another thread at the boundary.

    While the REST attempt's terminal status has settled and cleanup has not
    run, the shared MCP caller gets the same typed 409 semantics. After
    release, MCP completes the session: a successful save replays and a failed
    one recovers.
    """
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid = f"s-16274-mcp-boundary-{outcome}"
    warm_id = f"s-16274-mcp-boundary-warm-{outcome}"
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 30.0)
    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": warm_id, "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    warm_row = _await_phase_gone(warm_id)
    assert warm_row and warm_row[0][1] is True, warm_row

    before_inflight = ha._CAPTURE_IN_FLIGHT
    term_entered = threading.Event()
    term_release = threading.Event()
    marker_done = threading.Event()
    boundary_armed = threading.Event()
    boundary_entered = threading.Event()
    boundary_release = threading.Event()
    boundary_state = {"done": False}
    boundary_lock = threading.Lock()
    controls = {"fail": outcome == "failure"}
    real_marker = ha._capture_abandoned_marker
    real_cleanup_finished = ha._CaptureSlot._cleanup_finished

    def _parked_cleanup_finished(slot_self, _fut=None):
        real_cleanup_finished(slot_self, _fut)
        key = getattr(slot_self, "_session_key", None) or ""
        if key.endswith(":" + sid) and boundary_armed.is_set():
            with boundary_lock:
                take = not boundary_state["done"]
                if take:
                    boundary_state["done"] = True
            if take:
                boundary_entered.set()
                assert boundary_release.wait(30.0), (
                    "test never released the status->cleanup boundary")

    def _counting_marker(proj, session_id, lane):
        result = real_marker(proj, session_id, lane)
        if session_id == sid:
            marker_done.set()
        return result

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if ("s.capture_ok=$ok" in statement
                and params.get("sid") == sid):
            term_entered.set()
            assert term_release.wait(30.0), "test never released terminal"
            if controls["fail"]:
                controls["fail"] = False
                raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha._CaptureSlot, "_cleanup_finished",
                        _parked_cleanup_finished)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", _counting_marker)
    _patch_graph_query(monkeypatch, _on_query)
    closed = _patch_close_events(monkeypatch, {sid})

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid,
                "harness": "pi"}))
            await _wait_async_event(term_entered, "terminal parked")
            task.cancel()
            await _await_cancelled(task)
            await _wait_async_event(closed[sid], "attempt close")
            boundary_armed.set()
            term_release.set()
            await _wait_async_event(
                boundary_entered, "post-status pre-cleanup boundary")
            boundary_armed.clear()
            assert _key_held(sid), dict(ha._CAPTURE_SESSIONS)
            mcp_retry = await asyncio.to_thread(_mcp_capture_call, sid)
            _assert_mcp_inflight_conflict(mcp_retry)
            row = _session_row(sid)
            if outcome == "failure":
                assert row and row[0][1] is not True and row[0][3] is not None, (
                    row)
            else:
                assert row and row[0][1] is True and row[0][3] is None, row
            boundary_release.set()
            if outcome == "failure":
                await _wait_async_event(marker_done, "marker done")
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and _key_held(sid):
                await asyncio.sleep(0.02)
            assert not _key_held(sid), dict(ha._CAPTURE_SESSIONS)
            mcp_after = await asyncio.to_thread(_mcp_capture_call, sid)
            assert not mcp_after.get("error"), mcp_after
            if outcome == "failure":
                assert mcp_after.get("extraction_mode") != "replayed", mcp_after
                assert mcp_after.get("extracted", 0) >= 1, mcp_after
                recover_row = _await_phase_gone(sid)
                assert recover_row and recover_row[0][1] is True, recover_row
                mcp_replay = await asyncio.to_thread(_mcp_capture_call, sid)
                assert not mcp_replay.get("error"), mcp_replay
                assert mcp_replay.get("extraction_mode") == "replayed", (
                    mcp_replay)
            else:
                assert mcp_after.get("extraction_mode") == "replayed", (
                    mcp_after)
            final_row = _await_phase_gone(sid)
            assert final_row and final_row[0][1] is True, final_row

    try:
        asyncio.run(_run())
    finally:
        boundary_armed.clear()
        boundary_release.set()
        term_release.set()
        _drain_tails()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


def test_attempt_cleanup_waits_for_all_statuses_and_preserves_context(
        monkeypatch):
    """#16274 R3: settle either side of close, out of order, and keep context.

    Uses real concurrent futures and a disposable ContextVar. Status futures
    complete from a callback context distinct from the request context; the
    cleanup must run once, only after every pending status settled, under the
    original request context, and a duplicate close must not duplicate it.
    """
    import contextvars
    from concurrent.futures import Future

    ctx = contextvars.ContextVar("t16274_context", default="unset")
    controlled: list[Future] = []
    marker_submits: list[object] = []
    effects: list[tuple] = []
    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_EXECUTOR and controlled:
            return controlled.pop(0)
        if executor is ha._CAPTURE_MARKER_EXECUTOR:
            marker_submits.append(fn)
        return real_submit(executor, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    monkeypatch.setattr(
        ha, "_capture_abandoned_marker",
        lambda proj, sid, lane: effects.append(
            ("abandon", ctx.get(), sid, lane)))
    monkeypatch.setattr(
        ha, "_clear_capture_phase",
        lambda proj, sid: effects.append(("clear", ctx.get(), sid)))

    def _wait_done(attempt, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if attempt.done():
                return
            time.sleep(0.01)
        raise AssertionError(f"attempt {attempt.session_id} never completed")

    loop = asyncio.new_event_loop()
    token = ctx.set("original")
    try:
        # (A) status already finished BEFORE close; duplicate close.
        f0 = Future()
        f0.set_result(None)
        controlled.append(f0)
        a0 = ha._CaptureAttempt(
            None, None, object(), "s-ctx-before-close",
            {"attempted": True, "lane": "v2"})
        a0.mark_cancelled()
        a0.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a0.finish_inline()
        a0.finish_inline()
        _wait_done(a0)
        assert effects == [("abandon", "original", "s-ctx-before-close",
                            "v2")], effects
        effects.clear()

        # (B) two outstanding statuses settling out of order AFTER close,
        # one exception; callback context is a distinct synthetic context.
        synthetic = contextvars.copy_context()
        synthetic.run(ctx.set, "synthetic-worker")
        f1, f2 = Future(), Future()
        f3, f4 = Future(), Future()
        f5 = Future()
        controlled.extend([f1, f2, f3, f4, f5])
        marker_before = len(marker_submits)
        a1 = ha._CaptureAttempt(
            loop, None, object(), "s-ctx-two",
            {"attempted": True, "lane": "v2"})
        a1.mark_cancelled()
        a1.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a1.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a1.finish_inline()
        a1.finish_inline()
        assert not a1.done(), "attempt must stay visible across transition"
        assert a1 in ha._capture_pending_for_loop(loop)
        assert effects == [] and len(marker_submits) == marker_before
        synthetic.run(f2.set_exception, RuntimeError("status failed"))
        assert effects == [] and not a1.done(), (
            "cleanup ran before the other status future settled")
        assert len(marker_submits) == marker_before, (
            "cleanup was submitted before every status future settled")
        synthetic.run(f1.set_result, None)
        _wait_done(a1)
        assert effects == [("abandon", "original", "s-ctx-two", "v2")], effects
        assert a1 not in ha._capture_pending_for_loop(loop)
        effects.clear()

        # (C) a cancelled status future completed after close.
        a2 = ha._CaptureAttempt(
            None, None, object(), "s-ctx-cancel",
            {"attempted": True, "lane": "v2"})
        a2.mark_cancelled()
        a2.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a2.finish_inline()
        synthetic.run(f3.cancel)
        _wait_done(a2)
        assert effects == [("abandon", "original", "s-ctx-cancel", "v2")], (
            effects)
        effects.clear()

        # (D) exception status on a non-cancelled attempt -> phase clear.
        a3 = ha._CaptureAttempt(
            None, None, object(), "s-ctx-clear",
            {"attempted": True, "lane": "v2"})
        a3.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a3.finish_inline()
        synthetic.run(f4.set_exception, RuntimeError("status failed"))
        _wait_done(a3)
        assert effects == [("clear", "original", "s-ctx-clear")], effects
        effects.clear()

        # (E) a terminal success still goes through the marker executor and
        # must never produce a marker.
        submits_before = len(marker_submits)
        a4 = ha._CaptureAttempt(
            None, None, object(), "s-ctx-success",
            {"attempted": True, "lane": "v2"})
        a4.mark_cancelled()
        a4.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a4.finish_inline()
        a4.mark_finalized()
        synthetic.run(f5.set_result, None)
        _wait_done(a4)
        assert effects == [], effects
        assert len(marker_submits) == submits_before + 1
    finally:
        ctx.reset(token)
        loop.close()


def test_immediately_finished_finalizer_keeps_attempt_visible_through_transition(
        monkeypatch):
    """#16274 R4: an immediately-done finalizer must not unregister the attempt
    before slot completion and the transition-hold release have run."""
    from concurrent.futures import Future

    loop = asyncio.new_event_loop()
    before_inflight = ha._CAPTURE_IN_FLIGHT
    controlled: list[Future] = []
    marker_done = {"v": False}
    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_EXECUTOR and controlled:
            return controlled.pop(0)
        if executor is ha._CAPTURE_MARKER_EXECUTOR and marker_done["v"]:
            done = Future()
            done.set_result(None)
            return done
        return real_submit(executor, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    monkeypatch.setattr(ha, "_capture_abandoned_marker",
                        lambda proj, sid, lane: None)
    monkeypatch.setattr(ha, "_clear_capture_phase",
                        lambda proj, sid: None)

    def _wait_done(attempt, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if attempt.done():
                return
            time.sleep(0.01)
        raise AssertionError("attempt never completed")

    key_ready = f"t16274-immediate-ready-{time.monotonic_ns()}"
    key_def = f"t16274-immediate-deferred-{time.monotonic_ns()}"
    slot_ready = ha._reserve_capture_slot(key_ready)
    slot_def = ha._reserve_capture_slot(key_def)
    ready_holder: dict = {}
    ready_obs: list[tuple] = []
    def_holder: dict = {}
    def_obs: list[tuple] = []
    real_complete_tail = ha._CaptureSlot.complete_tail
    real_release_hold = ha._CaptureSlot.release_hold

    def _recording_complete_tail(slot_self, *args, **kwargs):
        if slot_self is slot_ready:
            attempt = ready_holder["a"]
            ready_obs.append((attempt.done(),
                              attempt in ha._capture_pending_for_loop(loop)))
        return real_complete_tail(slot_self, *args, **kwargs)

    def _recording_release_hold(slot_self, *args, **kwargs):
        if slot_self is slot_def:
            attempt = def_holder["a"]
            def_obs.append((attempt.done(),
                            attempt in ha._capture_pending_for_loop(loop),
                            key_def in ha._CAPTURE_SESSIONS))
        return real_release_hold(slot_self, *args, **kwargs)

    monkeypatch.setattr(ha._CaptureSlot, "complete_tail",
                        _recording_complete_tail)
    monkeypatch.setattr(ha._CaptureSlot, "release_hold",
                        _recording_release_hold)
    f = Future()
    controlled.append(f)
    try:
        # (A) ready-to-submit close, already-finished finalizer future.
        marker_done["v"] = True
        a_ready = ha._CaptureAttempt(
            loop, slot_ready, object(), "s-immediate-ready",
            {"attempted": True, "lane": "v2"})
        ready_holder["a"] = a_ready
        a_ready.mark_cancelled()
        a_ready.finish_inline()
        slot_ready.release()
        _wait_done(a_ready)
        assert ready_obs and ready_obs[0] == (False, True), ready_obs
        assert a_ready.done()
        assert a_ready not in ha._capture_pending_for_loop(loop)
        assert key_ready not in ha._CAPTURE_SESSIONS

        # (B) deferred close: transition hold keeps the key and attempt visible
        # until the immediately-finished finalizer callback is registered.
        a_def = ha._CaptureAttempt(
            loop, slot_def, object(), "s-immediate-deferred",
            {"attempted": True, "lane": "v2"})
        def_holder["a"] = a_def
        a_def.mark_cancelled()
        a_def.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        a_def.finish_inline()
        slot_def.release()
        assert not a_def.done()
        assert a_def in ha._capture_pending_for_loop(loop)
        assert key_def in ha._CAPTURE_SESSIONS
        f.set_result(None)
        _wait_done(a_def)
        assert def_obs, def_obs
        assert all(not done and pending for done, pending, _held in def_obs), (
            def_obs)
        assert def_obs[-1][2] is True, (
            "the key dropped before the transition hold was released")
        assert a_def.done()
        assert a_def not in ha._capture_pending_for_loop(loop)
        assert key_def not in ha._CAPTURE_SESSIONS
    finally:
        if not f.done():
            f.set_result(None)
        slot_ready.release()
        slot_def.release()
        loop.close()
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


def test_deferred_cleanup_after_private_loop_closed_and_submit_failure(
        monkeypatch, caplog):
    """#16274 R4: a closed private loop neither strands nor hides cleanup."""
    from concurrent.futures import Future

    controlled: list[Future] = []
    fail_marker = {"v": False}
    effects: list[tuple] = []
    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_EXECUTOR and controlled:
            return controlled.pop(0)
        if fail_marker["v"] and executor in (
            ha._CAPTURE_MARKER_EXECUTOR,
            ha._CAPTURE_WRITE_EXECUTOR,
        ):
            raise RuntimeError("both cleanup pools shut down (simulated)")
        return real_submit(executor, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    monkeypatch.setattr(
        ha, "_capture_abandoned_marker",
        lambda proj, sid, lane: effects.append(("abandon", sid, lane)))
    monkeypatch.setattr(
        ha, "_clear_capture_phase",
        lambda proj, sid: effects.append(("clear", sid)))

    def _wait_done(attempt, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if attempt.done():
                return
            time.sleep(0.01)
        raise AssertionError("attempt never completed")

    f1 = Future()
    controlled.append(f1)
    made: dict = {}

    async def _make_ok():
        attempt = ha._CaptureAttempt(
            asyncio.get_running_loop(), None, object(), "s-loop-closed",
            {"attempted": True, "lane": "v2"})
        made["ok"] = attempt
        attempt.mark_cancelled()
        attempt.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        attempt.finish_inline()

    asyncio.run(_make_ok())
    attempt = made["ok"]
    assert attempt.loop.is_closed()
    f1.set_exception(RuntimeError("status writer failed after loop close"))
    _wait_done(attempt)
    assert effects == [("abandon", "s-loop-closed", "v2")], effects

    fail_marker["v"] = True
    f2 = Future()
    controlled.append(f2)

    async def _make_fail():
        attempt = ha._CaptureAttempt(
            asyncio.get_running_loop(), None, object(), "s-loop-closed-fail",
            {"attempted": True, "lane": "v2"})
        made["fail"] = attempt
        attempt.mark_cancelled()
        attempt.submit_status(ha._CAPTURE_EXECUTOR, lambda: None)
        attempt.finish_inline()

    asyncio.run(_make_fail())
    attempt2 = made["fail"]
    assert attempt2.loop.is_closed()
    with caplog.at_level("ERROR", logger="tortoise.hosted_api"):
        f2.set_result(None)
        _wait_done(attempt2)
    assert any(r.levelname == "ERROR" and r.name == "tortoise.hosted_api"
               for r in caplog.records), [r.message for r in caplog.records]
    assert attempt2.done()
    assert all(sid != "s-loop-closed-fail" for _, sid, *_ in effects), effects


def test_mcp_inline_completion_and_cancelled_private_loop_recovery(
        client, monkeypatch):
    """#16274 R4: shared MCP inline completion and cancelled private-loop exit."""
    from tortoise.hosted_api import app  # noqa: F401 - fixture installs app

    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": "s-16274-mcp-inline-warm",
        "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    before_inflight = ha._CAPTURE_IN_FLIGHT

    # A completed MCP inline attempt (no request, private loop closed on return).
    sid_ok = "s-16274-mcp-inline-ok"
    ok_result = _mcp_capture_in_thread(sid_ok)
    assert not ok_result.get("error"), ok_result
    assert ok_result.get("session_id") == sid_ok, ok_result
    assert ok_result.get("extraction_mode") != "replayed", ok_result
    row = _await_phase_gone(sid_ok)
    assert row and row[0][1] is True and row[0][3] is None, row
    replay = _mcp_capture_in_thread(sid_ok)
    assert not replay.get("error"), replay
    assert replay.get("extraction_mode") == "replayed", replay

    # A cancelled inline attempt whose private loop closes before its parked
    # terminal status write settles: cleanup must still land and recover.
    from tests.test_hosted_api import TEST_TEAM
    from tortoise.hosted_api import HTTPException  # noqa: F401
    sid_cancel = "s-16274-mcp-inline-cancel"
    org = dict(TEST_TEAM)
    body = ha.SessionRequest(
        conversation=_CONV, harness="pi", session_id=sid_cancel)
    state: dict = {}
    term_entered = threading.Event()
    term_release = threading.Event()
    marker_done = threading.Event()
    controls = {"park": True, "fail": True}
    real_marker = ha._capture_abandoned_marker

    def _counting_marker(proj, session_id, lane):
        result = real_marker(proj, session_id, lane)
        if session_id == sid_cancel:
            marker_done.set()
        return result

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if (controls["park"] and "s.capture_ok=$ok" in statement
                and params.get("sid") == sid_cancel):
            term_entered.set()
            assert term_release.wait(30.0), "test never released terminal"
            if controls["fail"]:
                controls["fail"] = False
                raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha, "_capture_abandoned_marker", _counting_marker)
    _patch_graph_query(monkeypatch, _on_query)
    slot = ha._reserve_capture_slot(
        ha._capture_session_key(org, sid_cancel))

    async def _run_cancelled():
        try:
            task = asyncio.create_task(ha._capture_session_impl(
                body, None, org, slot=slot, state=state))
            await _wait_async_event(term_entered, "MCP terminal parked")
            task.cancel()
            await _await_cancelled(task)
            attempt = state.get("attempt")
            assert attempt is not None
            attempt.mark_cancelled()
            attempt.finish_inline()
        finally:
            slot.release()
        loop = asyncio.get_running_loop()
        return loop

    try:
        private_loop = asyncio.run(_run_cancelled())
        assert private_loop.is_closed()
        controls["park"] = False
        term_release.set()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and (
                not marker_done.is_set() or _key_held(sid_cancel)):
            time.sleep(0.02)
        assert marker_done.is_set(), "cleanup never ran after private loop close"
        assert not _key_held(sid_cancel), dict(ha._CAPTURE_SESSIONS)
        row_failed = _await_phase_gone(sid_cancel)
        assert row_failed and row_failed[0][1] is False, row_failed
        assert row_failed[0][3] is None and row_failed[0][4] is None, (
            row_failed)
        mcp_retry = _mcp_capture_in_thread(sid_cancel)
        assert not mcp_retry.get("error"), mcp_retry
        assert mcp_retry.get("extraction_mode") != "replayed", mcp_retry
        row_ok = _await_phase_gone(sid_cancel)
        assert row_ok and row_ok[0][1] is True, row_ok
    finally:
        term_release.set()
        slot.release()
        _drain_tails()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


def test_deferred_cleanup_submit_failure_after_failed_terminal(
        client, monkeypatch, caplog):
    """#16274 R4: marker rejection after a failed terminal is visible, no leak."""
    from tests.test_capture_loop_responsiveness import _verdict_async_client
    from tortoise.hosted_api import app

    sid = "s-16274-cleanup-reject-fail"
    warm_id = "s-16274-cleanup-reject-warm"
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _r: 30.0)
    warm = client.post("/v1/sessions", json={
        "conversation": _CONV, "session_id": warm_id, "harness": "pi"})
    assert warm.status_code == 200, warm.text[:300]
    _drain_tails()
    before_inflight = ha._CAPTURE_IN_FLIGHT

    term_entered = threading.Event()
    term_release = threading.Event()
    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_MARKER_EXECUTOR:
            raise RuntimeError("marker pool shut down (simulated)")
        return real_submit(executor, fn, *args, **kwargs)

    def _on_query(real_query, graph_self, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if ("s.capture_ok=$ok" in statement
                and params.get("sid") == sid):
            term_entered.set()
            assert term_release.wait(30.0), "test never released terminal"
            raise RuntimeError("simulated terminal failure")
        return real_query(graph_self, statement, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", _submit)
    _patch_graph_query(monkeypatch, _on_query)
    closed = _patch_close_events(monkeypatch, {sid})

    async def _run():
        async with _verdict_async_client(app, base_url="http://test") as ac:
            task = asyncio.create_task(ac.post("/v1/sessions", json={
                "conversation": _CONV, "session_id": sid,
                "harness": "pi"}))
            await _wait_async_event(term_entered, "terminal parked")
            task.cancel()
            await _await_cancelled(task)
            await _wait_async_event(closed[sid], "attempt close")
            with caplog.at_level("ERROR", logger="tortoise.hosted_api"):
                term_release.set()
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and _key_held(sid):
                    await asyncio.sleep(0.02)
            assert not _key_held(sid), dict(ha._CAPTURE_SESSIONS)

    try:
        asyncio.run(_run())
    finally:
        term_release.set()
        _drain_tails()
    assert any(r.levelname == "ERROR" and r.name == "tortoise.hosted_api"
               for r in caplog.records), [r.message for r in caplog.records]
    row = _await_phase_gone(sid)
    assert row and row[0][1] is not True, (
        "a failed cleanup submit must never look like a successful save: "
        f"{row}")
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and (
            ha._CAPTURE_SESSIONS or before_inflight != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert not ha._CAPTURE_SESSIONS, ha._CAPTURE_SESSIONS
    assert before_inflight == ha._CAPTURE_IN_FLIGHT, (
        before_inflight, ha._CAPTURE_IN_FLIGHT)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "dispatch_failure",
        "deferred_m2_dispatch_failure",
        "worker_failure",
        "shutdown_after_refusal",
        "queued_dispatch_failure",
        "cancel_session",
        "cancel_event",
        "cancel_source",
    ],
)
def test_slow_record_completion_and_repost(client, monkeypatch, case):
    """#17733: a lost response and a cancelled producer have different outcomes."""
    import httpx

    from tortoise import hosted_errors
    from tortoise.sdk import TortoiseSDK

    sid = f"s-17733-{case}"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    cancelled = case.startswith("cancel_")
    deferred_m2 = case == "deferred_m2_dispatch_failure"
    reject_dispatch = deferred_m2 or case in {"dispatch_failure", "queued_dispatch_failure"}
    if deferred_m2:
        initial = client.post("/v1/sessions", json=payload)
        assert initial.status_code == 200, initial.text[:300]
        _drain_tails()
        _proj().g.query(
            "MATCH (s:Session {id:$sid}) SET s.capture_ok=false, "
            "s.capture_extractor=$lane",
            params={"sid": sid, "lane": ha.SESSION_DEFERRED_LANE},
        )
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    entered, release, settled = (threading.Event() for _ in range(3))
    calls, faults, markers = [], [], []
    before = ha._CAPTURE_IN_FLIGHT
    target, name = {
        "queued_dispatch_failure": (ha, "_write_capture_phase"),
        "cancel_event": (TortoiseSDK, "_create_event"),
        "cancel_source": (TortoiseSDK, "_materialize_session_source"),
    }.get(case, (ha, "_write_session_and_turns"))
    write = getattr(target, name)
    extract_name = "_extract_session_llm" if deferred_m2 else "_extract_session_v2"
    original_extract = getattr(TortoiseSDK, extract_name)
    submit = ha._submit_off_loop
    marker = ha._capture_abandoned_marker
    wait = ha._mcp_auth.await_under_wait_bound
    handler = None

    def parked(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(30)
            return write(*args, **kwargs)
        finally:
            settled.set()

    def extract(*args, **kwargs):
        calls.append(True)
        if case == "worker_failure" and len(calls) == 1:
            raise ValueError("synthetic worker failure")
        return original_extract(*args, **kwargs)

    def reject(executor, fn, *args, **kwargs):
        target = getattr(fn, "_capture_dispatch_target", fn)
        if ((deferred_m2 and executor is ha._CAPTURE_EXECUTOR)
                or getattr(target, "__func__", None) is extract):
            raise RuntimeError("synthetic dispatch failure")
        return submit(executor, fn, *args, **kwargs)

    def observe_marker(*args, **kwargs):
        markers.append(settled.is_set())
        return marker(*args, **kwargs)

    async def expire_at_write(task, timeout, **kwargs):
        nonlocal handler
        handler = task
        await _wait_event(entered)
        return await wait(task, 0, **kwargs)

    monkeypatch.setattr(TortoiseSDK, extract_name, extract)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", observe_marker)
    monkeypatch.setattr(
        hosted_errors,
        "record_hosted_fault",
        lambda **kw: faults.append(kw["surface"]) or "ref-17733",
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            try:
                if cancelled:
                    task = asyncio.create_task(ac.post("/v1/sessions", json=payload))
                    await _wait_event(entered)
                    task.cancel()
                    await _await_cancelled(task)
                else:
                    with monkeypatch.context() as m:
                        m.setattr(ha._mcp_auth, "await_under_wait_bound", expire_at_write)
                        response = await ac.post("/v1/sessions", json=payload)
                    assert response.status_code == 504
                    assert response.json()["stage"] == "capture_write"
                    if case == "shutdown_after_refusal":
                        handler.cancel()
                        await _await_cancelled(handler)
                        assert handler.cancelled()
                assert _key_held(sid)
                _assert_inflight_conflict(await ac.post("/v1/sessions", json=payload))
                assert not markers
            finally:
                release.set()
                await _wait_event(settled)
            async with asyncio.timeout(30):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    with monkeypatch.context() as m:
        _force_ack(m)
        m.setattr(target, name, parked)
        if reject_dispatch:
            m.setattr(ha, "_submit_off_loop", reject)
        asyncio.run(run())

    retryable = cancelled or reject_dispatch or case == "shutdown_after_refusal"
    assert len(calls) == (0 if retryable else 1)
    (row,) = _session_row(sid)
    assert row[1] is (False if retryable else True if case == "success" else None)
    assert row[3:] == [None, None]
    if retryable:
        assert row[2] == (ha.SESSION_DEFERRED_LANE if deferred_m2 else "v2")
    assert markers == ([True] if retryable and not deferred_m2 else [])
    if retryable and not cancelled:
        assert faults == ["capture_dispatch"]
    else:
        assert faults == (["capture_extract_v2"] if case == "worker_failure" else [])
    assert before == ha._CAPTURE_IN_FLIGHT

    if deferred_m2:
        # The graph-only fixture has no Record service to acknowledge the
        # deferred worker's start. Keep that handshake separate from admission.
        def acknowledge_record(*args, **kwargs):
            return {**write(*args, **kwargs), "session_recorded": True}

        monkeypatch.setattr(ha, "_write_session_and_turns", acknowledge_record)
        monkeypatch.setattr(ha, "_start_deferred_capture", lambda *args: None)
    retry = client.post("/v1/sessions", json=payload)
    assert retry.status_code == 200, retry.text[:300]
    assert (retry.json()["extraction_mode"] == "replayed") is (not retryable)
    _drain_tails()
    assert len(calls) == 1
    assert _session_row(sid)[0][1] is (None if case == "worker_failure" else True)


@pytest.mark.parametrize("mechanism", ["shutdown", "watchdog"])
def test_queued_extraction_cancel_after_refusal_emits_fault(client, monkeypatch, mechanism):
    """#17733 review: a queued extraction cancelled before execution still reports.

    The extraction future is accepted (so the slot is worker-bound) but never
    starts: either the executor shuts down with the future queued or the worker
    watchdog cancels it. After the 504 transport refusal the attempt must still
    mark the capture retryable and emit exactly one hosted dispatch fault.
    """
    import concurrent.futures

    import httpx

    from tortoise import hosted_errors
    from tortoise.sdk import TortoiseSDK

    sid = f"s-17733-queued-{mechanism}"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    entered, release, settled = (threading.Event() for _ in range(3))
    queued = threading.Event()
    gate = threading.Event()
    faults, calls, markers = [], [], []
    deadline = {"s": 0.0}
    before = ha._CAPTURE_IN_FLIGHT
    saturated = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    occupying = saturated.submit(gate.wait, 30)

    target, name = ha, "_write_session_and_turns"
    write = getattr(target, name)
    submit = ha._submit_off_loop
    marker = ha._capture_abandoned_marker
    wait = ha._mcp_auth.await_under_wait_bound
    original_extract = TortoiseSDK._extract_session_v2

    def parked(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(30)
            return write(*args, **kwargs)
        finally:
            settled.set()

    def extract(*args, **kwargs):
        calls.append(True)
        return original_extract(*args, **kwargs)

    def observe_submit(executor, fn, *args, **kwargs):
        target = getattr(fn, "_capture_dispatch_target", fn)
        if getattr(target, "__func__", None) is extract:
            fut = submit(saturated, fn, *args, **kwargs)
            if mechanism == "watchdog":
                deadline["s"] = 0.2
            queued.set()
            return fut
        return submit(executor, fn, *args, **kwargs)

    def observe_marker(*args, **kwargs):
        markers.append(settled.is_set())
        return marker(*args, **kwargs)

    async def expire_at_write(task, timeout, **kwargs):
        await _wait_event(entered)
        return await wait(task, 0, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", extract)
    monkeypatch.setattr(target, name, parked)
    monkeypatch.setattr(ha, "_capture_worker_deadline_s", lambda: deadline["s"])
    monkeypatch.setattr(ha, "_capture_abandoned_marker", observe_marker)
    monkeypatch.setattr(ha, "_submit_off_loop", observe_submit)
    monkeypatch.setattr(
        hosted_errors,
        "record_hosted_fault",
        lambda **kw: faults.append(kw["surface"]) or "ref-17733",
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            try:
                with monkeypatch.context() as m:
                    m.setattr(ha._mcp_auth, "await_under_wait_bound", expire_at_write)
                    response = await ac.post("/v1/sessions", json=payload)
                assert response.status_code == 504
                assert response.json()["stage"] == "capture_write"
                release.set()
                await _wait_event(settled)
                await _wait_event(queued)
                assert _key_held(sid)
                if mechanism == "shutdown":
                    saturated.shutdown(wait=False, cancel_futures=True)
                async with asyncio.timeout(30):
                    while _key_held(sid):
                        await asyncio.sleep(0.02)
            finally:
                release.set()
                await _wait_event(settled)
                gate.set()

    try:
        with monkeypatch.context() as m:
            _force_ack(m)
            asyncio.run(run())
    finally:
        gate.set()
        saturated.shutdown(wait=True, cancel_futures=True)
        with contextlib.suppress(Exception):
            occupying.result(timeout=5)

    monkeypatch.setattr(ha, "_submit_off_loop", submit)
    # The watchdog deadline is for the canceled first attempt only; leaving it
    # at 200 ms would time out the successful retry's extraction.
    deadline["s"] = 0.0
    _drain_tails()
    (row,) = _session_row(sid)
    assert row[1] is False, row
    assert row[2] == "v2", row
    assert row[3:] == [None, None]
    assert len(calls) == 0
    assert faults == ["capture_dispatch"]
    assert markers == [True]
    until = time.monotonic() + 20.0
    while time.monotonic() < until and (_key_held(sid) or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert before == ha._CAPTURE_IN_FLIGHT
    assert not _key_held(sid)

    retry = client.post("/v1/sessions", json=payload)
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json()["extraction_mode"] != "replayed"
    _drain_tails()
    assert len(calls) == 1
    assert _session_row(sid)[0][1] is True


def test_failed_extraction_submission_cannot_execute_queued_work(client, monkeypatch):
    """#17733 review P1: submit can raise AFTER CPython queued the work item.

    A real two-worker capture pool with its first worker occupied cannot start
    the second thread during extraction submission, and `submit()` raises after
    queueing the callable. The queued item must be disarmed so it cannot run
    untracked beside a retry: zero initial extractor calls, one dispatch fault,
    retryable record, and the retry is the only extractor call.
    """
    import concurrent.futures

    import httpx

    from tortoise import hosted_errors
    from tortoise.sdk import TortoiseSDK

    sid = "s-17733-submit-queued"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    seed = client.post("/v1/sessions", json=payload)
    assert seed.status_code == 200, seed.text[:300]
    _drain_tails()
    _await_phase_gone(sid)
    _seed_failed_v2_session(sid)

    entered, release, settled = (threading.Event() for _ in range(3))
    gate = threading.Event()
    wrapper_started = threading.Event()
    real_guard = ha._CaptureDispatchGuard
    outcomes: list[tuple[int, str, object]] = []
    picked_guard: dict = {}
    guard_ids: list[int] = []

    class ObservedGuard(real_guard):
        def __init__(self, slot):
            self.order_id = len(guard_ids)
            guard_ids.append(self.order_id)
            super().__init__(slot)

        def __call__(self, fn, args, kwargs):
            wrapper_started.set()
            picked_guard.setdefault("id", self.order_id)
            try:
                value = super().__call__(fn, args, kwargs)
            except BaseException as exc:  # recorded, then propagated
                outcomes.append((self.order_id, "raised", type(exc).__name__))
                raise
            outcomes.append((self.order_id, "returned", value))
            return value

    calls, faults, markers = [], [], []
    before = ha._CAPTURE_IN_FLIGHT
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    occupying = pool.submit(gate.wait, 30)
    adjust = pool._adjust_thread_count
    fail_next = {"v": True}

    def flaky_adjust():
        if fail_next["v"]:
            fail_next["v"] = False
            raise RuntimeError("can't start new thread (simulated)")
        return adjust()

    pool._adjust_thread_count = flaky_adjust

    target, name = ha, "_write_session_and_turns"
    write = getattr(target, name)
    original_extract = TortoiseSDK._extract_session_v2
    wait = ha._mcp_auth.await_under_wait_bound
    marker = ha._capture_abandoned_marker

    def parked(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(30)
            return write(*args, **kwargs)
        finally:
            settled.set()

    def extract(*args, **kwargs):
        calls.append(True)
        return original_extract(*args, **kwargs)

    def observe_marker(*args, **kwargs):
        markers.append(settled.is_set())
        return marker(*args, **kwargs)

    async def expire_at_write(task, timeout, **kwargs):
        await _wait_event(entered)
        return await wait(task, 0, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", extract)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", observe_marker)
    monkeypatch.setattr(ha, "_CaptureDispatchGuard", ObservedGuard)
    monkeypatch.setattr(
        hosted_errors,
        "record_hosted_fault",
        lambda **kw: faults.append(kw["surface"]) or "ref-17733",
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            try:
                with monkeypatch.context() as m:
                    m.setattr(ha._mcp_auth, "await_under_wait_bound", expire_at_write)
                    response = await ac.post("/v1/sessions", json=payload)
                assert response.status_code == 504
                assert response.json()["stage"] == "capture_write"
                assert _key_held(sid)
                _assert_inflight_conflict(await ac.post("/v1/sessions", json=payload))
                assert not markers
            finally:
                release.set()
                await _wait_event(settled)
            async with asyncio.timeout(30):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    try:
        with monkeypatch.context() as m:
            _force_ack(m)
            m.setattr(target, name, parked)
            m.setattr(ha, "_CAPTURE_EXECUTOR", pool)
            asyncio.run(run())
    finally:
        release.set()
        gate.set()
        # Drain the queued wrapper instead of cancelling it: the guard must
        # refuse it when the occupied worker picks it up.
        pool.shutdown(wait=True, cancel_futures=False)
        with contextlib.suppress(Exception):
            occupying.result(timeout=5)

    assert fail_next["v"] is False, "extraction submit never reached the pool"
    assert wrapper_started.is_set(), "the queued wrapper was never picked up"
    assert [o for o in outcomes if o[0] == picked_guard["id"]] == [
        (picked_guard["id"], "returned", None),
    ], f"a refused wrapper must return None without raising: {outcomes}"
    assert len(calls) == 0, "a failed submission ran queued extraction work untracked"
    (row,) = _session_row(sid)
    assert row[1] is False, row
    assert row[2] == "v2", row
    assert row[3:] == [None, None]
    assert markers == [True]
    assert faults == ["capture_dispatch"]
    until = time.monotonic() + 20.0
    while time.monotonic() < until and (_key_held(sid) or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert before == ha._CAPTURE_IN_FLIGHT
    assert not _key_held(sid)

    retry = client.post("/v1/sessions", json=payload)
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json()["extraction_mode"] != "replayed"
    _drain_tails()
    assert len(calls) == 1
    assert _session_row(sid)[0][1] is True


def test_worker_first_submission_failure_cannot_run_extraction(client, monkeypatch):
    """#17733 review P1: a worker picked up the wrapper before submit raised.

    The gate holds the callable until submission returns, so the failed submit
    refuses it even though a pool thread already owns the work item. It must
    not run extraction, double-extract on retry, or pin capacity. Seeded with an
    existing failed v2 session so a duplicate would be visible on the retry.
    """
    import concurrent.futures

    import httpx

    from tortoise import hosted_errors
    from tortoise.sdk import TortoiseSDK

    sid = "s-17733-submit-worker-first"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    seed = client.post("/v1/sessions", json=payload)
    assert seed.status_code == 200, seed.text[:300]
    _drain_tails()
    _await_phase_gone(sid)
    _seed_failed_v2_session(sid)

    entered, release, settled = (threading.Event() for _ in range(3))
    worker_entered = threading.Event()
    calls, faults, markers = [], [], []
    before = ha._CAPTURE_IN_FLIGHT
    order: list[tuple[str, int]] = []
    order_lock = threading.Lock()
    outcomes: list[tuple[int, str, object]] = []
    failed: dict = {}
    guard_ids: list[int] = []

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    target, name = ha, "_write_session_and_turns"
    write = getattr(target, name)
    original_extract = TortoiseSDK._extract_session_v2
    wait = ha._mcp_auth.await_under_wait_bound
    marker = ha._capture_abandoned_marker
    submit = ha._submit_off_loop
    real_guard = ha._CaptureDispatchGuard

    class ObservedGuard(real_guard):
        def __init__(self, slot):
            self.order_id = len(guard_ids)
            guard_ids.append(self.order_id)
            super().__init__(slot)

        def __call__(self, fn, args, kwargs):
            with order_lock:
                order.append(("pickup", self.order_id))
            worker_entered.set()
            try:
                value = super().__call__(fn, args, kwargs)
            except BaseException as exc:  # recorded, then propagated
                outcomes.append((self.order_id, "raised", type(exc).__name__))
                raise
            outcomes.append((self.order_id, "returned", value))
            return value

    def parked(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(30)
            return write(*args, **kwargs)
        finally:
            settled.set()

    def extract(*args, **kwargs):
        calls.append(True)
        return original_extract(*args, **kwargs)

    def fail_after_pickup(executor, fn, *args, **kwargs):
        target_fn = getattr(fn, "_capture_dispatch_target", fn)
        if getattr(target_fn, "__func__", None) is extract:
            # The real pool picks the wrapper up BEFORE submit raises. The
            # ordering is recorded from THIS thread, so it does not depend on
            # the exception injected into submit() (#17748 review P2).
            guard_id = len(guard_ids) - 1
            failed["guard"] = guard_id
            pool.submit(fn)
            failed["pickup_before_failure"] = worker_entered.wait(30)
            with order_lock:
                order.append(("submit_failure", guard_id))
            raise RuntimeError("synthetic worker-first submit failure")
        return submit(executor, fn, *args, **kwargs)

    def observe_marker(*args, **kwargs):
        markers.append(settled.is_set())
        return marker(*args, **kwargs)

    async def expire_at_write(task, timeout, **kwargs):
        await _wait_event(entered)
        return await wait(task, 0, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", extract)
    monkeypatch.setattr(target, name, parked)
    monkeypatch.setattr(ha, "_CaptureDispatchGuard", ObservedGuard)
    monkeypatch.setattr(ha, "_submit_off_loop", fail_after_pickup)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", observe_marker)
    monkeypatch.setattr(
        hosted_errors,
        "record_hosted_fault",
        lambda **kw: faults.append(kw["surface"]) or "ref-17733",
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            try:
                with monkeypatch.context() as m:
                    m.setattr(ha._mcp_auth, "await_under_wait_bound", expire_at_write)
                    response = await ac.post("/v1/sessions", json=payload)
                assert response.status_code == 504
                assert response.json()["stage"] == "capture_write"
                assert _key_held(sid)
                _assert_inflight_conflict(await ac.post("/v1/sessions", json=payload))
                assert not markers
            finally:
                release.set()
                await _wait_event(settled)
            async with asyncio.timeout(30):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    try:
        with monkeypatch.context() as m:
            _force_ack(m)
            asyncio.run(run())
    finally:
        release.set()
        pool.shutdown(wait=True, cancel_futures=False)

    assert worker_entered.is_set(), "worker-first ordering was never exercised"
    assert failed.get("guard") is not None, "extraction submit never reached the pool"
    failed_id = failed["guard"]
    assert failed["pickup_before_failure"] is True, (
        "the worker had not picked the wrapper up before submit failed"
    )
    assert [e for e, g in order if g == failed_id] == [
        "pickup",
        "submit_failure",
    ], f"pickup did not precede the synthetic submit failure: {order}"
    assert [o for o in outcomes if o[0] == failed_id] == [
        (failed_id, "returned", None),
    ], f"a refused wrapper must return None without raising: {outcomes}"
    assert len(calls) == 0, "a worker that won before submit failure ran extraction"
    (row,) = _session_row(sid)
    assert row[1] is False, row
    assert row[2] == "v2", row
    assert row[3:] == [None, None]
    assert markers == [True]
    assert faults == ["capture_dispatch"]
    until = time.monotonic() + 20.0
    while time.monotonic() < until and (_key_held(sid) or before != ha._CAPTURE_IN_FLIGHT):
        time.sleep(0.02)
    assert before == ha._CAPTURE_IN_FLIGHT
    assert not _key_held(sid)

    monkeypatch.setattr(ha, "_submit_off_loop", submit)
    retry = client.post("/v1/sessions", json=payload)
    assert retry.status_code == 200, retry.text[:300]
    assert retry.json()["extraction_mode"] != "replayed"
    _drain_tails()
    assert len(calls) == 1
    assert _session_row(sid)[0][1] is True


# ── #17748 review: interruption safety of the submission handoff + record ───


@pytest.mark.parametrize(
    "hazard, armed",
    [
        ("interrupted_submit", False),
        ("release_entry", True),
        ("release_gate_open", True),
        ("release_after_return", True),
    ],
)
def test_interrupted_submission_handoff_releases_the_worker(monkeypatch, hazard, armed):
    """#17748 review P1: a signal-handler interruption in the submission
    handoff must not strand the queued worker.

    CPython runs signal handlers BETWEEN bytecode instructions, so a
    `BaseException` can land after `submit()` returned but before the gate
    opened, or inside the gate release itself. The already-picked-up worker
    must still be released — refused unless submission was confirmed, armed
    once it was — and the capture pool must take subsequent work.

    The interruption is injected at BEHAVIOR boundaries — the submit wrapper,
    the guard's `release` entry/exit and the gate it opens — never by matching
    source text or a line number. It still names the guard's own seam (its
    `release` method, and for one case its private gate event): these cases
    probe that state machine directly.
    """
    import concurrent.futures

    class Interrupt(BaseException):
        pass

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    occupier_gate = threading.Event()
    occupier = pool.submit(occupier_gate.wait, 30)
    calls: list[int] = []
    fired = {"v": False}
    guards: list = []
    original_submit = ha._submit_off_loop
    real_guard = ha._CaptureDispatchGuard

    def run_extraction():
        calls.append(1)

    class GuardProbe(real_guard):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            guards.append(self)
            if hazard == "release_entry":
                real_release = self.release

                def release(*a, **kw):
                    if not fired["v"]:
                        fired["v"] = True
                        raise Interrupt("synthetic signal interruption")
                    return real_release(*a, **kw)

                self.release = release
            elif hazard == "release_after_return":
                real_release = self.release

                def release(*a, **kw):
                    out = real_release(*a, **kw)
                    if not fired["v"]:
                        fired["v"] = True
                        raise Interrupt("synthetic signal interruption")
                    return out

                self.release = release
            elif hazard == "release_gate_open":
                real_set = self._gate.set

                def set_gate(*a, **kw):
                    if not fired["v"]:
                        fired["v"] = True
                        raise Interrupt("synthetic signal interruption")
                    return real_set(*a, **kw)

                self._gate.set = set_gate

    def submit(executor, fn, *args, **kwargs):
        # Release the occupied worker so the queued wrapper is picked up
        # BEFORE submit() returns — the ordering the gate exists for.
        occupier_gate.set()
        fut = original_submit(pool, fn, *args, **kwargs)
        if hazard == "interrupted_submit" and not fired["v"]:
            fired["v"] = True
            raise Interrupt("synthetic signal interruption")
        return fut

    monkeypatch.setattr(ha, "_submit_off_loop", submit)
    monkeypatch.setattr(ha, "_CaptureDispatchGuard", GuardProbe)

    try:
        with pytest.raises(Interrupt):
            asyncio.run(ha._run_capture_bounded(None, run_extraction))
        assert fired["v"], f"the interruption never fired for {hazard!r}"
        # A single-worker pool reaches the sentinel only after the capture
        # wrapper returned, so this settles the release before `calls` is read.
        sentinel = pool.submit(lambda: "sentinel")
        assert sentinel.result(timeout=10) == "sentinel", (
            "the capture pool worker stayed parked on the dispatch gate"
        )
        assert calls == ([1] if armed else []), calls
    finally:
        occupier_gate.set()
        # An unreleased gate parks the single pool worker forever, so a red
        # run would otherwise block here for the whole pytest timeout instead
        # of reporting the sentinel assertion. Open every gate, then shut down.
        for guard in guards:
            with contextlib.suppress(Exception):
                guard.release(armed=False)
            with contextlib.suppress(Exception):
                # Pre-fix guards expose `arm()`/`refuse()` instead of
                # `release()`; unblock the parked worker either way.
                threading.Event.set(guard._gate)
        pool.shutdown(wait=True, cancel_futures=True)
        with contextlib.suppress(Exception):
            occupier.result(timeout=5)


def test_interrupted_handoff_keeps_an_armed_worker_out_of_never_ran(monkeypatch):
    """#17748 review P2: an interruption AFTER the gate was armed must not let
    the completion boundary read `never_ran` on a worker that still extracts.

    `never_ran` is the retry proof the completion boundary uses; an armed
    worker parked behind a full pool has not called `mark_worker_bound()` yet,
    so an interruption in this window used to leave the slot unbound and a
    transport-refused session retryable — the repost then extracted twice.
    """
    import concurrent.futures

    class Interrupt(BaseException):
        pass

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    occupier_gate = threading.Event()
    occupier = pool.submit(occupier_gate.wait, 30)
    calls: list[int] = []
    fired = {"v": False}
    guards: list = []
    original_submit = ha._submit_off_loop
    real_guard = ha._CaptureDispatchGuard

    def run_extraction():
        calls.append(1)

    class GuardProbe(real_guard):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            guards.append(self)
            real_release = self.release

            def release(*a, **kw):
                out = real_release(*a, **kw)
                if not fired["v"]:
                    fired["v"] = True
                    raise Interrupt("synthetic signal interruption")
                return out

            self.release = release

    def submit(executor, fn, *args, **kwargs):
        return original_submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_submit_off_loop", submit)
    monkeypatch.setattr(ha, "_CaptureDispatchGuard", GuardProbe)

    slot = ha._CaptureSlot()
    with ha._CAPTURE_IN_FLIGHT_LOCK:
        ha._CAPTURE_IN_FLIGHT += 1
    baseline = ha._CAPTURE_IN_FLIGHT - 1

    try:
        with pytest.raises(Interrupt):
            asyncio.run(ha._run_capture_bounded(slot, run_extraction))
        assert fired["v"], "the interruption never fired"
        assert slot.worker_bound() is True, (
            "an armed worker left the slot unbound: the completion boundary "
            "reads `never_ran` and marks the session retryable"
        )
        assert calls == [], "the worker ran before the occupier released the pool"
    finally:
        occupier_gate.set()
        for guard in guards:
            with contextlib.suppress(Exception):
                guard.release(armed=False)
            with contextlib.suppress(Exception):
                threading.Event.set(guard._gate)
        # Let the parked worker run: cancel_futures would drop the queued
        # wrapper while the occupier is still finishing.
        pool.shutdown(wait=True, cancel_futures=False)
        with contextlib.suppress(Exception):
            occupier.result(timeout=5)

    assert calls == [1], "the armed worker must still extract exactly once"
    until = time.monotonic() + 10.0
    while time.monotonic() < until and baseline != ha._CAPTURE_IN_FLIGHT:
        time.sleep(0.02)
    assert baseline == ha._CAPTURE_IN_FLIGHT, "capacity was not returned"


def _interrupted_handoff_probe(monkeypatch):
    """A single-worker pool whose worker the handoff is interrupted after.

    Returns the pieces every interrupted-handoff regression needs: the pool
    with its occupier parked on `occupier_gate`, the guard instances the
    production code built, and the `fired` flag the interruption latched.
    """
    import concurrent.futures

    class Interrupt(BaseException):
        pass

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    occupier_gate = threading.Event()
    occupier = pool.submit(occupier_gate.wait, 30)
    fired = {"v": False}
    guards: list = []
    original_submit = ha._submit_off_loop
    real_guard = ha._CaptureDispatchGuard

    class GuardProbe(real_guard):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            guards.append(self)
            real_release = self.release

            def release(*a, **kw):
                out = real_release(*a, **kw)
                if not fired["v"]:
                    fired["v"] = True
                    raise Interrupt("synthetic signal interruption")
                return out

            self.release = release

    monkeypatch.setattr(
        ha, "_submit_off_loop", lambda executor, fn, *a, **kw: original_submit(pool, fn, *a, **kw)
    )
    monkeypatch.setattr(ha, "_CaptureDispatchGuard", GuardProbe)

    def cleanup(*, cancel_futures=False):
        occupier_gate.set()
        for guard in guards:
            with contextlib.suppress(Exception):
                guard.release(armed=False)
            with contextlib.suppress(Exception):
                threading.Event.set(guard._gate)
        pool.shutdown(wait=True, cancel_futures=cancel_futures)
        with contextlib.suppress(Exception):
            occupier.result(timeout=5)

    return Interrupt, pool, fired, cleanup, occupier_gate


def test_interrupted_handoff_arms_the_worker_deadline(monkeypatch):
    """#17748 review P2: the interrupted handoff must still arm the
    worker-deadline watchdog — a hung extraction otherwise pins a capture slot
    for the life of the process (#16804/#16893)."""
    Interrupt, _pool, fired, cleanup, _gate = _interrupted_handoff_probe(monkeypatch)
    blocker = threading.Event()
    monkeypatch.setattr(ha, "_capture_worker_deadline_s", lambda: 0.2)

    slot = ha._CaptureSlot()
    with ha._CAPTURE_IN_FLIGHT_LOCK:
        ha._CAPTURE_IN_FLIGHT += 1
    baseline = ha._CAPTURE_IN_FLIGHT - 1

    def hang():
        blocker.wait(30)

    async def main():
        with pytest.raises(Interrupt):
            await ha._run_capture_bounded(slot, hang)
        assert fired["v"], "the interruption never fired"
        assert slot.worker_bound() is True, "an armed worker left the slot unbound"
        # let the deadline elapse on the OWNING loop (the interruption closed
        # the coroutine, not the loop, so the watchdog handle is still live)
        until = time.monotonic() + 5.0
        while time.monotonic() < until and baseline != ha._CAPTURE_IN_FLIGHT:
            await asyncio.sleep(0.02)
        # Asserted BEFORE teardown: releasing the parked worker would return
        # the capacity by itself and hide an unarmed watchdog.
        assert baseline == ha._CAPTURE_IN_FLIGHT, (
            "a hung extraction after an interrupted handoff pinned the slot"
        )

    try:
        asyncio.run(main())
    finally:
        blocker.set()
        cleanup()


def test_interrupted_handoff_keeps_the_armed_future_in_the_boundary(monkeypatch):
    """#17748 review P2: an interruption that escapes the handoff must still
    bind the armed future to the attempt — a queued future cancelled before its
    worker starts otherwise settles the attempt as `clear` instead of
    cancelled, leaving `capture_ok` NULL for a session nothing extracted."""
    Interrupt, pool, fired, cleanup, _gate = _interrupted_handoff_probe(monkeypatch)

    slot = ha._CaptureSlot()
    with ha._CAPTURE_IN_FLIGHT_LOCK:
        ha._CAPTURE_IN_FLIGHT += 1
    baseline = ha._CAPTURE_IN_FLIGHT - 1

    async def main():
        loop = asyncio.get_running_loop()
        attempt = ha._CaptureAttempt(
            loop,
            slot,
            None,
            "s-17748-interrupted-attempt",
            {},
            transport_state=types.SimpleNamespace(**{ha._WAIT_BOUND_REFUSED_STATE: True}),
        )
        with pytest.raises(Interrupt):
            await ha._run_capture_bounded(slot, lambda: None, attempt=attempt)
        assert fired["v"], "the interruption never fired"
        assert attempt._cancelled_before_execution is False
        # the wrapper is still queued behind the occupier: cancel it pre-start
        pool.shutdown(wait=False, cancel_futures=True)
        until = time.monotonic() + 5.0
        while time.monotonic() < until and not attempt._cancelled_before_execution:
            await asyncio.sleep(0.02)
        return attempt

    try:
        attempt = asyncio.run(main())
    finally:
        cleanup()

    assert attempt._cancelled_before_execution is True, (
        "a future cancelled before its worker started was not recorded"
    )
    assert attempt.cancelled is False, "watcher teardown must not mark the attempt itself cancelled"

    until = time.monotonic() + 5.0
    while time.monotonic() < until and baseline != ha._CAPTURE_IN_FLIGHT:
        time.sleep(0.02)
    assert baseline == ha._CAPTURE_IN_FLIGHT, "capacity was not returned"


@pytest.mark.parametrize("before_first_step", [False, True])
def test_interrupted_handoff_does_not_read_a_running_worker_as_cancelled(
    monkeypatch, before_first_step
):
    """#17748 review P2: cancelling the watcher must never mark a RUNNING
    extraction as cancelled-before-execution.

    Loop teardown cancels the watcher task while the armed worker is still in
    its pool thread. `Future.cancel()` is False once a worker owns the call,
    so that cancellation proves nothing about extraction — reading it as
    `never_ran` writes the retryable abandoned marker (and a dispatch fault)
    over a session whose worker is extracting right now. The normal arm below
    the handoff uses the same proof.
    """
    submit = ha._submit_off_loop
    Interrupt, pool, fired, cleanup, occupier_gate = _interrupted_handoff_probe(monkeypatch)
    finalizer_ran = threading.Event()
    finalizer_actions = []

    def observe_finalizer(action):
        finalizer_actions.append(action)
        finalizer_ran.set()

    monkeypatch.setattr(ha, "_clear_capture_phase", lambda *_: observe_finalizer("clear"))
    monkeypatch.setattr(ha, "_capture_abandoned_marker", lambda *_: observe_finalizer("abandon"))
    monkeypatch.setattr(
        ha,
        "_submit_off_loop",
        lambda executor, fn, *args, **kwargs: submit(
            pool if executor is ha._CAPTURE_EXECUTOR else executor, fn, *args, **kwargs
        ),
    )
    running, release_worker = threading.Event(), threading.Event()

    def extract():
        running.set()
        release_worker.wait(30)

    slot = ha._CaptureSlot()
    with ha._CAPTURE_IN_FLIGHT_LOCK:
        ha._CAPTURE_IN_FLIGHT += 1
    baseline = ha._CAPTURE_IN_FLIGHT - 1

    async def main():
        loop = asyncio.get_running_loop()
        attempt = ha._CaptureAttempt(
            loop,
            slot,
            None,
            "s-17748-running-attempt",
            {"attempted": True},
            transport_state=types.SimpleNamespace(**{ha._WAIT_BOUND_REFUSED_STATE: True}),
        )
        with pytest.raises(Interrupt):
            await ha._run_capture_bounded(slot, extract, attempt=attempt)
        assert fired["v"], "the interruption never fired"
        attempt.finish_inline()
        # let the armed worker actually START, then cancel the watcher the way
        # loop teardown does
        occupier_gate.set()
        if before_first_step:
            # Block only the loop so the worker starts without stepping the watcher.
            assert running.wait(5), "the armed worker never started"
        else:
            await asyncio.sleep(0)
            await _wait_event(running)
        (watcher,) = [t for t in attempt.producer_tasks]
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        await _wait_event(finalizer_ran)
        assert finalizer_actions == ["clear"]
        return attempt

    try:
        attempt = asyncio.run(main())
    finally:
        release_worker.set()
        cleanup()

    assert attempt._cancelled_before_execution is False, (
        "a running extraction was recorded as cancelled before execution"
    )
    assert attempt.cancelled is False, "cancelling the watcher marked the attempt cancelled"

    until = time.monotonic() + 5.0
    while time.monotonic() < until and baseline != ha._CAPTURE_IN_FLIGHT:
        time.sleep(0.02)
    assert baseline == ha._CAPTURE_IN_FLIGHT, "capacity was not returned"


@pytest.mark.parametrize("leg", ["session", "event", "source"])
def test_interrupted_record_write_closes_the_attempt(client, monkeypatch, leg):
    """#17748 review P2: a `BaseException` escaping a record leg closes the
    attempt that leg registered.

    The attempt is registered BEFORE the record writes. Cancellation and
    ordinary exceptions are handled; an interruption that is neither (a
    signal-handler `KeyboardInterrupt`) used to escape every handler and leave
    the attempt `producer_open` on the live loop with its session key held.
    """
    import httpx

    from tortoise.sdk import TortoiseSDK

    class Interrupt(BaseException):
        pass

    sid = f"s-17748-interrupt-{leg}"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    entered, release = threading.Event(), threading.Event()
    attempts: list = []
    before = ha._CAPTURE_IN_FLIGHT
    real_attempt = ha._CaptureAttempt

    class ObservedAttempt(real_attempt):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            attempts.append(self)

    target, name = {
        "session": (ha, "_write_session_and_turns"),
        "event": (TortoiseSDK, "_create_event"),
        "source": (TortoiseSDK, "_materialize_session_source"),
    }[leg]
    wait = ha._mcp_auth.await_under_wait_bound

    def parked(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        raise Interrupt(f"synthetic interruption in the {leg} write")

    async def expire_at_write(task, timeout, **kwargs):
        await _wait_event(entered)
        return await wait(task, 0, **kwargs)

    monkeypatch.setattr(target, name, parked)
    monkeypatch.setattr(ha, "_CaptureAttempt", ObservedAttempt)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            with monkeypatch.context() as m:
                m.setattr(ha._mcp_auth, "await_under_wait_bound", expire_at_write)
                response = await ac.post("/v1/sessions", json=payload)
            assert response.status_code == 504
            assert response.json()["stage"] == "capture_write"
            release.set()
            async with asyncio.timeout(30):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    with monkeypatch.context() as m:
        _force_ack(m)
        asyncio.run(run())

    _drain_tails()
    assert attempts, "the record phase never registered an attempt"
    attempt = attempts[-1]
    assert isinstance(attempt.exception, Interrupt), (
        f"the {leg} write was not interrupted: {attempt.exception!r}"
    )
    assert attempt.producer_open is False, f"an interrupted {leg} write left the producer open"
    assert attempt.done() is True, "the interrupted attempt never settled"
    until = time.monotonic() + 20.0
    while time.monotonic() < until and before != ha._CAPTURE_IN_FLIGHT:
        time.sleep(0.02)
    assert before == ha._CAPTURE_IN_FLIGHT
    assert not _key_held(sid)


@pytest.mark.parametrize("prior_success", [False, True])
def test_refused_record_submission_cannot_write_after_abandonment(
        client, monkeypatch, prior_success):
    import concurrent.futures

    import httpx

    sid = f"s-17748-record-submit-refused-{prior_success}"
    conversation = _CONV * 4
    if prior_success:
        initial = client.post(
            "/v1/sessions", json={"session_id": sid, "conversation": conversation})
        assert initial.status_code == 200, initial.text[:300]
        _drain_tails()
        assert _session_row(sid)[0][1] is True
        conversation = [*conversation, {
            "role": "user", "content": "Each crate now holds 28 jars.",
        }]
    occupied = threading.Event()
    after_response = asyncio.Event()
    rejected = threading.Event()
    marker_ran = threading.Event()
    check_limits = ha._check_capture_limits_off_loop
    before_submit = threading.Event()
    marker = ha._capture_abandoned_marker
    wait = ha._mcp_auth.await_under_wait_bound

    def observe_marker(*args, **kwargs):
        try:
            return marker(*args, **kwargs)
        finally:
            marker_ran.set()

    def refuse_thread_start():
        rejected.set()
        raise RuntimeError("synthetic thread start failure after enqueue")

    async def pause_before_submit(*args, **kwargs):
        before_submit.set()
        await after_response.wait()
        return await check_limits(*args, **kwargs)

    async def expire(task, timeout, **kwargs):
        await _wait_event(before_submit)
        return await wait(task, 0, **kwargs)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            response = await ac.post(
                "/v1/sessions", json={"session_id": sid, "conversation": conversation}
            )
            assert response.status_code == 504
            assert _key_held(sid)
            after_response.set()
            async with asyncio.timeout(10):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(occupied.wait, 30)
        try:
            with monkeypatch.context() as m:
                _force_ack(m)
                m.setattr(pool, "_adjust_thread_count", refuse_thread_start)
                m.setattr(ha, "_CAPTURE_WRITE_EXECUTOR", pool)
                m.setattr(ha, "_capture_abandoned_marker", observe_marker)
                m.setattr(ha._mcp_auth, "await_under_wait_bound", expire)
                m.setattr(ha, "_check_capture_limits_off_loop", pause_before_submit)
                asyncio.run(run())
        finally:
            occupied.set()
    assert rejected.is_set()
    assert marker_ran.is_set() is (not prior_success)
    if prior_success:
        assert _session_row(sid)[0][1:] == [True, "v2", None, None]
        retry = client.post(
            "/v1/sessions", json={"session_id": sid, "conversation": conversation})
        assert retry.status_code == 200, retry.text[:300]
        assert retry.json()["extraction_mode"] != "replayed"
        _drain_tails()
    else:
        assert not _session_row(sid)


@pytest.mark.parametrize("case", ["seeded", "fresh", "all_pools", "cancelled", "timeout"])
def test_rejected_abandonment_cannot_overwrite_successful_retry(client, monkeypatch, case):
    import concurrent.futures

    import httpx

    from tortoise import hosted_errors
    from tortoise.sdk import TortoiseSDK

    sid = f"s-17748-rejected-abandonment-{case}"
    payload = {"session_id": sid, "conversation": _CONV * 4}
    if case == "seeded":
        assert client.post("/v1/sessions", json=payload).status_code == 200
        _drain_tails()
        _await_phase_gone(sid)
        _seed_failed_v2_session(sid)

    extraction_calls = []
    extract = TortoiseSDK._extract_session_v2

    def count_extraction(*args, **kwargs):
        extraction_calls.append(True)
        return extract(*args, **kwargs)

    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", count_extraction)

    entered, release_write, release_pools = (threading.Event() for _ in range(3))
    rejected = []
    faults = []
    queued = threading.Event()
    timeouts = []

    def fail_marker_once(real_query, graph, statement, *args, **kwargs):
        params = kwargs.get("params") or {}
        if params.get("sid") == sid and "s.capture_ok=false" in statement and not timeouts:
            timeouts.append(sid)
            raise TimeoutError("transient abandonment write timeout")
        return real_query(graph, statement, *args, **kwargs)

    def observe_fault(**kwargs):
        faults.append((kwargs["surface"], _key_held(sid)))
        return "ref"

    monkeypatch.setattr(hosted_errors, "record_hosted_fault", observe_fault)
    write = ha._write_session_and_turns
    wait = ha._mcp_auth.await_under_wait_bound

    def parked(*args, **kwargs):
        entered.set()
        assert release_write.wait(30)
        return write(*args, **kwargs)

    def reject_start(pool_name):
        rejected.append(pool_name)
        raise RuntimeError("synthetic thread start failure after enqueue")

    async def wait_after_write_starts(task, timeout, **kwargs):
        await _wait_event(entered)
        assert timeout == 10
        return await wait(task, timeout, **kwargs)

    async def refuse():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ha.app), base_url="http://test"
        ) as ac:
            started = time.monotonic()
            response = await ac.post("/v1/sessions", json=payload)
            assert response.status_code == 504
            assert time.monotonic() - started >= 9.99
            assert response.json()["stage"] == "capture_write"
            assert entered.is_set() and _key_held(sid)
            release_write.set()
            if case == "cancelled":
                await _wait_event(queued)
                assert _key_held(sid)
                recovery_pool.shutdown(wait=False, cancel_futures=True)
            async with asyncio.timeout(20):
                while _key_held(sid):
                    await asyncio.sleep(0.02)

    with (
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as extraction_pool,
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as marker_pool,
        concurrent.futures.ThreadPoolExecutor(
            max_workers=1 if case == "cancelled" else 2
        ) as recovery_pool,
    ):
        extraction_pool.submit(release_pools.wait, 60)
        marker_pool.submit(release_pools.wait, 60)
        recovery_pool.submit(release_pools.wait, 60)
        try:
            with monkeypatch.context() as m:
                _force_ack(m)
                m.setattr(ha, "_write_session_and_turns", parked)
                m.setattr(ha._mcp_auth, "await_under_wait_bound", wait_after_write_starts)
                m.setattr(ha, "_CAPTURE_EXECUTOR", extraction_pool)
                m.setattr(ha, "_CAPTURE_MARKER_EXECUTOR", marker_pool)
                m.setattr(extraction_pool, "_adjust_thread_count", lambda: reject_start("extract"))

                def reject_marker():
                    # Switch pools only after the original record has landed.
                    if case in ("all_pools", "cancelled"):
                        m.setattr(ha, "_CAPTURE_WRITE_EXECUTOR", recovery_pool)
                    reject_start("marker")

                m.setattr(marker_pool, "_adjust_thread_count", reject_marker)
                if case == "all_pools":
                    m.setattr(recovery_pool, "_adjust_thread_count", lambda: reject_start("write"))
                elif case == "cancelled":
                    submit = recovery_pool.submit

                    def observe_submit(*args, **kwargs):
                        future = submit(*args, **kwargs)
                        queued.set()
                        return future

                    m.setattr(recovery_pool, "submit", observe_submit)
                elif case == "timeout":
                    _patch_graph_query(m, fail_marker_once)
                asyncio.run(refuse())

            assert rejected == ["extract", "marker"] + (["write"] if case == "all_pools" else [])
            assert timeouts == ([sid] if case == "timeout" else [])
            assert faults == [("capture_dispatch", True)]
            if case in ("all_pools", "cancelled", "timeout"):
                assert _session_row(sid)[0][1] is None
                with ha._CAPTURE_IN_FLIGHT_LOCK:
                    assert any(k.endswith(":" + sid) for k in ha._CAPTURE_UNPERSISTED_ABANDONS)
            else:
                assert _session_row(sid)[0][1] is False
            assert not extraction_calls
            retry = client.post("/v1/sessions", json=payload)
            assert retry.status_code == 200, retry.text[:300]
            assert retry.json()["extraction_mode"] != "replayed"
            _drain_tails()
            _await_phase_gone(sid)
            assert _session_row(sid)[0][1] is True
        finally:
            release_write.set()
            release_pools.set()

    assert _session_row(sid)[0][1] is True
    replay = client.post("/v1/sessions", json=payload)
    assert replay.status_code == 200
    assert replay.json()["extraction_mode"] == "replayed"
    _drain_tails()
    assert len(extraction_calls) == 1
    assert _session_row(sid)[0][1] is True
    assert faults == [("capture_dispatch", True)]


def test_cancelled_write_during_shutdown_retains_retry_until_last_lifespan(monkeypatch):
    import concurrent.futures
    from collections import OrderedDict

    key = "shutdown-recovery"
    hints = OrderedDict()
    monkeypatch.setattr(ha, "_CAPTURE_UNPERSISTED_ABANDONS", hints)
    monkeypatch.setattr(ha, "_CAPTURE_LIFESPANS", 0)
    release = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(release.wait, 15)
        monkeypatch.setattr(ha, "_CAPTURE_WRITE_EXECUTOR", pool)
        submit = ha._submit_off_loop
        reentered = []

        def reject_marker(executor, fn, *args, **kwargs):
            if executor is ha._CAPTURE_MARKER_EXECUTOR:
                raise RuntimeError("marker pool unavailable")
            if executor is pool and pool._shutdown:
                reentered.append(True)
                raise RuntimeError("would deadlock re-entering the shutdown lock")
            return submit(executor, fn, *args, **kwargs)

        monkeypatch.setattr(ha, "_submit_off_loop", reject_marker)

        async def run():
            async with ha._capture_recovery_lifespan():
                async with ha._capture_recovery_lifespan():
                    slot = ha._reserve_capture_slot(key)
                    attempt = ha._CaptureAttempt(
                        asyncio.get_running_loop(),
                        slot,
                        None,
                        key,
                        {"attempted": True, "lane": "v2"},
                    )
                    try:
                        attempt.submit_status(pool, lambda: None)
                        attempt.mark_cancelled()
                        attempt.finish_inline()
                        pool.shutdown(wait=False, cancel_futures=True)
                        assert attempt.done()
                    finally:
                        slot.release()
                assert hints.get(key) == "v2"
            assert not hints

        try:
            asyncio.run(run())
        finally:
            release.set()
        assert not reentered
