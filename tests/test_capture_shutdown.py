"""#14280 — bounded capture shutdown and same-session retry ordering.

Exercises the completion boundary (status writes tracked to settlement, one
cleanup decision after them, key held across transitions), server-generated
REST IDs, store-only cancellation, M2 retry exclusions and the shared shutdown
drain. All tests run offline against the disposable test lane database with a
disposable HOME.
"""
from __future__ import annotations

import asyncio
import re
import threading
import time

import pytest

import tortoise.hosted_api as ha
from tests.test_14232_ingest_ack_split import (
    _CONV,
    _await_phase_gone,
    _drain_tails,
    _force_ack,
    _key_held,
    _non_turn_points,
    _ParkedExtractor,
    _proj,
    _session_row,
)
from tests.test_hosted_api import TEST_ORG_ID
from tests.test_hosted_api import client as client


@pytest.fixture(autouse=True)
def _offline_extractor(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")


def _session_ids() -> list[str]:
    rows = _proj().g.ro_query("MATCH (s:Session) RETURN s.id").result_set
    return [r[0] for r in rows]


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
    _proj().g._query(
        "MATCH (s:Session {id:$sid}) SET s.capture_ok=false, "
        "s.capture_extractor='v2'", params={"sid": sid}, read_only=False)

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

    real_terminal = ha._run_capture_terminal_write

    def _terminal(proj, session_id, ok, extractor, diag, sdk, diag_text,
                  attempt):
        if controls["fail_terminal"] and session_id == sid:
            controls["fail_terminal"] = False
            raise RuntimeError("simulated terminal failure")
        return real_terminal(
            proj, session_id, ok, extractor, diag, sdk, diag_text, attempt)

    monkeypatch.setattr(ha, "_clear_capture_phase", _park_clear)
    monkeypatch.setattr(TortoiseSDK, "_extract_session_v2", _extract)
    monkeypatch.setattr(ha, "_run_capture_terminal_write", _terminal)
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
    real_terminal = ha._run_capture_terminal_write
    pushed = []

    def _terminal(proj, session_id, ok, extractor, diag, sdk, diag_text,
                  attempt):
        sid = session_id
        if (id_form == "supplied" and sid == supplied_sid) or (
                id_form != "supplied" and target["sid"] is None
                and sid not in before_ids):
            target["sid"] = sid
            parked.set()
            assert release.wait(30.0)
        return real_terminal(
            proj, session_id, ok, extractor, diag, sdk, diag_text, attempt)

    from tortoise.sdk import TortoiseSDK
    orig_emit = TortoiseSDK._emit_event

    def _emit(sdk_self, event, *args, **kwargs):
        if event == "SessionRecorded" and kwargs.get("capture_diagnostics"):
            pushed.append(kwargs.get("capture_diagnostics"))
        return orig_emit(sdk_self, event, *args, **kwargs)

    monkeypatch.setattr(ha, "_run_capture_terminal_write", _terminal)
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
    real_terminal = ha._run_capture_terminal_write
    controls = {"fail_once": True}
    real_marker = ha._capture_abandoned_marker

    def _terminal(proj, session_id, ok, extractor, diag, sdk, diag_text,
                  attempt):
        sid = session_id
        if controls["fail_once"] and (
                (id_form == "supplied" and sid == supplied_sid) or (
                    id_form != "supplied" and target["sid"] is None
                    and sid not in before_ids)):
            target["sid"] = sid
            controls["fail_once"] = False
            parked.set()
            assert release.wait(30.0)
            raise RuntimeError("simulated terminal failure")
        return real_terminal(
            proj, session_id, ok, extractor, diag, sdk, diag_text, attempt)

    def _parked_marker(proj, session_id, lane):
        if session_id == target["sid"]:
            marker_entered.set()
            assert marker_release.wait(30.0)
        return real_marker(proj, session_id, lane)

    monkeypatch.setattr(ha, "_run_capture_terminal_write", _terminal)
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
        _proj().g._query(
            "MATCH (s:Session {id:$sid}) SET s.capture_ok=false, "
            "s.capture_extractor='v2'", params={"sid": failed_id},
            read_only=False)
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
    real_terminal = ha._run_capture_terminal_write

    def _terminal(proj, session_id, ok, extractor, diag, sdk, diag_text,
                  attempt):
        if session_id == sid:
            parked.set()
            assert release.wait(30.0)
        return real_terminal(
            proj, session_id, ok, extractor, diag, sdk, diag_text, attempt)

    real_submit = ha._submit_off_loop

    def _submit(executor, fn, /, *args, **kwargs):
        if executor is ha._CAPTURE_MARKER_EXECUTOR:
            raise RuntimeError("marker pool shut down (simulated)")
        return real_submit(executor, fn, *args, **kwargs)

    monkeypatch.setattr(ha, "_run_capture_terminal_write", _terminal)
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
        ha._make_sdk(namespace="registry")._get_registry()._query(
            "CREATE (t:Team {id:$id, onboarding_state:$st})",
            params={"id": TEST_ORG_ID, "st": "{}"}, read_only=False)
        ha._update_onboarding_state(TEST_ORG_ID, session_recording=True)
        try:
            yield app
        finally:
            app.dependency_overrides.clear()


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
