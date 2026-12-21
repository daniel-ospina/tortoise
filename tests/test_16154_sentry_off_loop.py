"""#16154 — hosted Sentry message capture must not block the asyncio loop.

Production `/health` on v1329 caught ``loop_age_s=5.353`` with ``MainThread`` in
``record_hosted_fault -> sentry.capture_message -> _get_installed_modules``.
The log/ref stay synchronous; only the Sentry emission moves to the bounded
single-worker daemon so a slow or broken SDK cannot stall request handling or
grow unbounded threads.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time

import pytest

import tortoise.sentry as tsentry
from tortoise.hosted_errors import (
    record_hosted_fault,
    sanitize_hosted_capture_errors,
)


@pytest.fixture(autouse=True)
def _drain_capture_queue():
    yield
    assert tsentry.flush_capture_messages(10.0), "sentry capture worker did not drain"


def test_hosted_fault_returns_immediately_and_emits_off_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()
    started = threading.Event()
    delivered: list[tuple[str, str, dict]] = []
    worker_names: list[str] = []
    worker_context: list[str] = []
    marker = contextvars.ContextVar("marker_16154", default="missing")

    def _slow_capture(msg: str, level: str = "warning", tags: dict | None = None):
        worker_names.append(threading.current_thread().name)
        worker_context.append(marker.get())
        started.set()
        release.wait(2.0)
        delivered.append((msg, level, dict(tags or {})))

    monkeypatch.setattr(tsentry, "_enabled", True)
    monkeypatch.setattr(tsentry, "capture_message", _slow_capture)
    log = logging.getLogger("tortoise.tests.16154")
    caplog.set_level(logging.ERROR, logger=log.name)

    async def _on_loop():
        marker.set("loop-context")
        t0 = time.perf_counter()
        direct_ref = record_hosted_fault(
            surface="capture_extraction",
            raw="provider failed: /var/lib/tortoise/x",
            org_id="org-1",
            session_id="sess-1",
            logger=log,
        )
        direct_elapsed = time.perf_counter() - t0

        t1 = time.perf_counter()
        safe, diagnostics, sanitize_ref = sanitize_hosted_capture_errors(
            ["upstream said: Payment Required"],
            org_id="org-1",
            session_id="sess-1",
        )
        sanitize_elapsed = time.perf_counter() - t1
        return (
            direct_ref,
            direct_elapsed,
            sanitize_ref,
            safe,
            diagnostics,
            sanitize_elapsed,
        )

    try:
        (
            direct_ref,
            direct_elapsed,
            sanitize_ref,
            safe,
            diagnostics,
            sanitize_elapsed,
        ) = asyncio.run(_on_loop())
        assert started.wait(2.0), "capture worker never started"
        assert direct_elapsed < 0.1, (
            f"record_hosted_fault blocked the event loop for {direct_elapsed:.3f}s"
        )
        assert sanitize_elapsed < 0.1, (
            f"sanitize_hosted_capture_errors blocked the loop for {sanitize_elapsed:.3f}s"
        )
        assert direct_ref.startswith("err_")
        assert sanitize_ref and sanitize_ref != direct_ref
        assert diagnostics == []
        assert sanitize_ref in safe[0]
        assert any(
            direct_ref in rec.getMessage() for rec in caplog.records
        ), "the log line with the ref must land synchronously"
    finally:
        release.set()
        assert tsentry.flush_capture_messages(10.0)

    assert len(delivered) == 2
    assert all(name == "tortoise-sentry-capture" for name in worker_names)
    assert worker_context == ["loop-context", "loop-context"]
    assert threading.current_thread().name != "tortoise-sentry-capture"
    by_ref = {tags["error_ref"]: (msg, level, tags) for msg, level, tags in delivered}
    assert direct_ref in by_ref and sanitize_ref in by_ref
    assert "provider failed" in by_ref[direct_ref][0]
    assert by_ref[direct_ref][1] == "error"
    assert by_ref[direct_ref][2]["surface"] == "capture_extraction"
    assert by_ref[sanitize_ref][1] == "warning"
    assert by_ref[sanitize_ref][2]["surface"] == "capture_extraction"


def test_off_loop_capture_is_bounded_and_swallows_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tsentry, "_enabled", True)
    raises = {"count": 0}

    def _raising_capture(msg: str, level: str = "warning", tags: dict | None = None):
        raises["count"] += 1
        raise RuntimeError("sentry exploded")

    monkeypatch.setattr(tsentry, "capture_message", _raising_capture)

    async def _one_fault() -> str:
        return record_hosted_fault(surface="off_loop_failure", raw="boom")

    ref = asyncio.run(_one_fault())
    assert ref.startswith("err_")
    assert tsentry.flush_capture_messages(10.0)
    assert raises["count"] == 1

    release = threading.Event()
    started = threading.Event()
    delivered = {"count": 0}

    def _stalled_capture(msg: str, level: str = "warning", tags: dict | None = None):
        started.set()
        release.wait(5.0)
        delivered["count"] += 1

    monkeypatch.setattr(tsentry, "capture_message", _stalled_capture)
    baseline_workers = sum(
        1 for t in threading.enumerate() if t.name == "tortoise-sentry-capture"
    )
    total = 200

    async def _flood() -> tuple[list[str], float]:
        t0 = time.perf_counter()
        refs = [
            record_hosted_fault(
                surface="overflow_test", raw=f"fault {i}", level="warning"
            )
            for i in range(total)
        ]
        return refs, time.perf_counter() - t0

    try:
        refs, elapsed = asyncio.run(_flood())
        assert started.wait(2.0), "stalled capture worker never started"
        assert elapsed < 5.0, f"flooding the queue blocked the loop for {elapsed:.3f}s"
        workers = sum(
            1 for t in threading.enumerate() if t.name == "tortoise-sentry-capture"
        )
        assert workers <= max(baseline_workers, 1)
        assert len(refs) == total and all(r.startswith("err_") for r in refs)
    finally:
        release.set()
        assert tsentry.flush_capture_messages(10.0)
    assert 0 < delivered["count"] < total, (
        "a stalled SDK must drop overflow rather than retain everything:"
        f" delivered {delivered['count']} of {total}"
    )


def test_sync_caller_still_delivers_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict]] = []

    def _capture(msg: str, level: str = "warning", tags: dict | None = None):
        calls.append((msg, level, dict(tags or {})))

    monkeypatch.setattr(tsentry, "capture_message", _capture)
    ref = record_hosted_fault(surface="sync_test", raw="boom", level="warning")
    assert len(calls) == 1, "sync callers must keep immediate capture delivery"
    assert ref in calls[0][0]
    assert calls[0][2]["error_ref"] == ref
