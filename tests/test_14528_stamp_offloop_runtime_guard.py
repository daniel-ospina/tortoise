"""#14528 — the stamp chain must refuse to run on the asyncio event-loop thread.

The static pin (`tests/test_13722_stamp_chain_off_loop.py`) cannot see a
callable assembled at run time, so a string-built `_stamp_chain` could run the
blocking provenance chain inline on the loop with the AST pin still green. The
shared door in `tortoise/sdk.py` therefore checks the executing thread at call
time (`asyncio.get_running_loop()`); these tests drive the string spellings
measured in #14528 against the REAL door, and prove off-loop work is unchanged.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tortoise.sdk import _capture_stamp_targets, _stamp_capture_provenance

#: The four runtime-composed `_stamp_chain` spellings measured in #14528.
_STRING_SPELLINGS = [
    ("percent", 'eval("%s%s" % ("_stamp", "_chain"))()'),
    ("join", 'eval("".join(["_stamp", "_chain"]))()'),
    ("format", 'eval("_stamp{}".format("_chain"))()'),
    ("chr", 'eval("_stamp" + chr(95) + "chain")()'),
]


async def _capture_path(spelling: str) -> None:
    """A capture-path stand-in whose local `_stamp_chain` is called indirectly.

    Mirrors hosted_api's nested `_stamp_chain` shape: the local function calls
    the real provenance door, and the call itself is assembled from a string so
    the static AST walk cannot see it. On the event-loop thread the door must
    refuse before any journal or graph write.
    """

    def _stamp_chain() -> None:
        _stamp_capture_provenance(
            None, None, ["p-1"], event_id="evt-1", session_id="sess-1",
            harness="tortoise-sdk", ingested_at="2026-12-22T00:00:00Z",
            statement="MATCH (n:Point) WHERE n.id IN $ids SET n.eventId=$eid",
            what="test runtime on-loop stamp")

    eval(spelling)


@pytest.mark.parametrize(
    ("label", "spelling"), _STRING_SPELLINGS,
    ids=[label for label, _ in _STRING_SPELLINGS],
)
def test_string_assembled_stamp_chain_is_refused_on_the_event_loop(
        label: str, spelling: str) -> None:
    with pytest.raises(
        RuntimeError, match=r"_stamp_capture_provenance.*event-loop thread"):
        asyncio.run(_capture_path(spelling))


def test_stamp_target_pre_read_is_refused_on_the_event_loop() -> None:
    async def _read_targets_on_loop() -> list[str]:
        return _capture_stamp_targets(
            None, None, "MATCH (n:Point) RETURN DISTINCT n.id",
            {"ids": ["p-1"]}, "test runtime on-loop target read")

    with pytest.raises(
        RuntimeError, match=r"_capture_stamp_targets.*event-loop thread"):
        asyncio.run(_read_targets_on_loop())


def _fake_stamp_deps():
    events: list[tuple[str, dict]] = []
    queries: list[tuple[str, dict]] = []

    class _SDK:
        def _emit_event(self, type_: str, **fields) -> bool:
            events.append((type_, fields))
            return True

        def _graph_write_with_retry(self, fn, what: str | None = None):
            return fn()

    class _Graph:
        def query(self, statement: str, params: dict | None = None):
            queries.append((statement, params or {}))
            return SimpleNamespace(result_set=[])

    return _SDK(), SimpleNamespace(g=_Graph()), events, queries


def _call_door(sdk, proj, ids: list[str]) -> bool:
    return _stamp_capture_provenance(
        sdk, proj, ids, event_id="evt-1", session_id="sess-1",
        harness="tortoise-sdk", ingested_at="2026-12-22T00:00:00Z",
        statement="MATCH (n:Point) WHERE n.id IN $ids SET n.eventId=$eid",
        what="test off-loop stamp")


def test_off_loop_stamp_execution_passes_cleanly() -> None:
    """The real journal-then-write path runs unchanged off the loop."""
    sdk, proj, events, queries = _fake_stamp_deps()
    assert _call_door(sdk, proj, ["p-1", "p-2"]) is True
    assert [(typ, fields["id"]) for typ, fields in events] == [
        ("PointRevised", "p-1"), ("PointRevised", "p-2")]
    assert len(queries) == 1
    assert queries[0][1]["ids"] == ["p-1", "p-2"]

    # Empty ids still pass off-loop (the guard is before the early return).
    assert _call_door(sdk, proj, []) is True

    # A worker thread spawned from a running loop has no running loop of its own.
    async def _offload() -> bool:
        sdk2, proj2, events2, queries2 = _fake_stamp_deps()
        ok = await asyncio.to_thread(_call_door, sdk2, proj2, ["p-3"])
        assert ok is True
        assert [(typ, fields["id"]) for typ, fields in events2] == [
            ("PointRevised", "p-3")]
        assert len(queries2) == 1
        return ok

    assert asyncio.run(_offload()) is True
