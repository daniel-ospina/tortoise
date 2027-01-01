"""#17817 Slice 3 — the capture ACK prep overlaps SessionRecorded + MERGE.

`_write_session_and_turns` runs on `_CAPTURE_WRITE_EXECUTOR` (the `session_run`
stage). Its turn-text prep (scrub -> embed) is independent of the required
`SessionRecorded` append and `:Session` graph MERGE, so it runs on a per-call
thread concurrently with them; the durable write ORDER and failure semantics are
unchanged. These tests pin the overlap, the order, the failure path, and the
per-call isolation (one parked embed cannot park another capture's prep).
"""
from __future__ import annotations

import threading

import pytest

from tortoise import sdk as sdk_mod
from tortoise.sdk import TortoiseSDK

_CONV = [
    {"role": "user", "content": "first turn"},
    {"role": "assistant", "content": "second turn"},
]


def test_embed_overlaps_session_recorded_and_merge_with_unchanged_order(
        tmp_path, monkeypatch) -> None:
    sdk = TortoiseSDK(db_path=str(tmp_path / "overlap.db"))
    proj = sdk._get_proj()
    order: list[str] = []
    embed_started = threading.Event()
    merge_done = threading.Event()

    orig_emit = sdk._emit_event

    def _emit(type_, *a, **k):
        if type_ == "SessionRecorded":
            # The prep runs on its own thread while this required append is in
            # flight: wait for the embed to start before completing the emit.
            assert embed_started.wait(5.0), (
                "the turn prep did not start while SessionRecorded was running")
            order.append("session_recorded")
        return orig_emit(type_, *a, **k)

    monkeypatch.setattr(sdk, "_emit_event", _emit)

    graph_cls = type(proj.g)
    orig_query = graph_cls.query

    def _query(self, cypher, params=None, *a, **k):
        flat = " ".join(str(cypher).split())
        if "MERGE (s:Session" in flat:
            order.append("merge")
            merge_done.set()
        return orig_query(self, cypher, params, *a, **k)

    monkeypatch.setattr(graph_cls, "query", _query)

    def _embed(texts):
        order.append("embed_start")
        embed_started.set()
        assert merge_done.wait(5.0), (
            "the embed did not overlap the required :Session MERGE")
        order.append("embed_return")
        return [[0.0] * 8 for _ in texts]

    orig_turns = sdk_mod._write_capture_turns

    def _spy(*args, **kwargs):
        order.append("turns_write")
        return orig_turns(*args, **kwargs)

    monkeypatch.setattr(sdk_mod, "_write_capture_turns", _spy)

    out = sdk_mod._write_session_and_turns(
        proj, sdk, "s-overlap", _CONV, now="2026-01-01T00:00:00+00:00",
        embed_fn=_embed)

    assert out["turn_count"] == 2
    assert order.count("session_recorded") == 1
    assert order.index("embed_start") < order.index("session_recorded")
    assert order.index("session_recorded") < order.index("merge")
    assert order.index("embed_start") < order.index("merge")
    assert order.index("embed_return") < order.index("turns_write"), (
        "the turns write started before the overlapped embed joined")
    rows = proj.g.query(
        "MATCH (t:Point {id:$tid}) RETURN t.id",
        params={"tid": "s-overlap_t0"}).result_set
    assert rows


def test_embed_failure_still_propagates_after_the_session_merge(
        tmp_path) -> None:
    sdk = TortoiseSDK(db_path=str(tmp_path / "embed-boom.db"))
    proj = sdk._get_proj()

    def _boom(_texts):
        raise RuntimeError("embed exploded")

    with pytest.raises(RuntimeError, match="embed exploded"):
        sdk_mod._write_session_and_turns(
            proj, sdk, "s-embed-boom", _CONV,
            now="2026-01-01T00:00:00+00:00", embed_fn=_boom)

    rows = proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.turn_count",
        params={"sid": "s-embed-boom"}).result_set
    assert rows and rows[0][0] == 2, (
        "the Session MERGE did not run before the embed failure surfaced")


def test_prep_thread_does_not_inherit_the_live_write_lane(
        tmp_path, monkeypatch) -> None:
    from tortoise import projection

    sdk = TortoiseSDK(db_path=str(tmp_path / "lane.db"))
    proj = sdk._get_proj()
    seen: dict = {}

    def _embed(texts):
        seen["auth_in_prep"] = projection._CACHE_WRITE_AUTHORIZED.get()
        return [[0.0] * 8 for _ in texts]

    out = sdk_mod._write_session_and_turns(
        proj, sdk, "s-lane", _CONV, now="2026-01-01T00:00:00+00:00",
        embed_fn=_embed)
    assert out["turn_count"] == 2
    assert seen["auth_in_prep"] is None, (
        "the prep thread inherited the door's live-write authorization")


@pytest.mark.parametrize("stage", ["append", "merge"])
def test_primary_failure_returns_while_embedding_is_parked(
        tmp_path, monkeypatch, caplog, stage) -> None:
    sdk = TortoiseSDK(db_path=str(tmp_path / "primary-fail.db"))
    proj = sdk._get_proj()
    entered = threading.Event()
    release = threading.Event()
    primary_failed = threading.Event()
    errors: list[BaseException] = []
    prep_threads: list[threading.Thread] = []

    def _embed(texts):
        prep_threads.append(threading.current_thread())
        entered.set()
        assert release.wait(10.0)
        raise ValueError("secondary embed failure")

    primary_error = RuntimeError(f"{stage} failed")

    def _fail(*args, **kwargs):
        assert entered.wait(5.0)
        primary_failed.set()
        raise primary_error

    if stage == "append":
        original_emit = sdk._emit_event

        def _emit(event_type, *args, **kwargs):
            if event_type == "SessionRecorded":
                _fail()
            return original_emit(event_type, *args, **kwargs)

        monkeypatch.setattr(sdk, "_emit_event", _emit)
    else:
        monkeypatch.setattr(sdk, "_graph_write_with_retry", _fail)

    def _capture():
        try:
            sdk_mod._write_session_and_turns(
                proj, sdk, "s-primary-fail", _CONV,
                now="2026-01-01T00:00:00+00:00", embed_fn=_embed)
        except BaseException as exc:
            errors.append(exc)

    caller = threading.Thread(target=_capture, daemon=True)
    caller.start()
    try:
        assert primary_failed.wait(5.0)
        caller.join(1.0)
        assert not caller.is_alive(), "primary error waited for parked embedding"
        assert errors == [primary_error]
    finally:
        release.set()
        caller.join(5.0)
        for prep_thread in prep_threads:
            prep_thread.join(5.0)
    assert "secondary embed failure" in caplog.text


def test_a_parked_embed_cannot_park_another_captures_prep(
        tmp_path) -> None:
    sdk1 = TortoiseSDK(db_path=str(tmp_path / "one.db"))
    sdk2 = TortoiseSDK(db_path=str(tmp_path / "two.db"))
    proj1, proj2 = sdk1._get_proj(), sdk2._get_proj()
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def _blocking_embed(texts):
        entered.set()
        assert release.wait(10.0)
        return [[0.0] * 8 for _ in texts]

    def _first() -> None:
        try:
            sdk_mod._write_session_and_turns(
                proj1, sdk1, "s-parked-1", _CONV,
                now="2026-01-01T00:00:00+00:00", embed_fn=_blocking_embed)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=_first, daemon=True)
    thread.start()
    assert entered.wait(5.0), "the first capture's embed never started"
    # The second capture's prep must proceed on its own thread while the first
    # capture's embed is parked.
    out = sdk_mod._write_session_and_turns(
        proj2, sdk2, "s-parked-2", _CONV,
        now="2026-01-01T00:00:00+00:00",
        embed_fn=lambda texts: [[0.0] * 8 for _ in texts])
    assert out["turn_count"] == 2
    release.set()
    thread.join(10.0)
    assert not thread.is_alive()
    assert not errors
