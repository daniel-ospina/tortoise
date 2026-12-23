"""#17133 — background work must not inherit a request's ReadStages timeline.

WaitBoundMiddleware binds a per-request ``ReadStages(t0)`` for data traffic.
Background tasks spawned from a request handler inherit that context, so an
aged request clamps every later query embed to the 0.05 s floor. These tests
pin both halves: detached background work resolves the full interactive
budget, while foreground request work still clamps on the aged timeline.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from tortoise import embed_seam
from tortoise import hosted_api as ha
from tortoise import read_stages as rs


def _aged_timeline(age_s: float = 15.0) -> rs.ReadStages:
    return rs.begin(time.monotonic() - age_s)


def test_detached_background_task_resolves_full_query_embed_budget():
    aged = _aged_timeline()

    async def detached_via_context_manager(observed: dict) -> None:
        observed["cm_stages"] = rs.current_stages()
        observed["cm_budget"] = embed_seam.resolve_query_embed_budget_s()

    async def detached_via_helper(observed: dict) -> None:
        rs.detach_request_stages()
        observed["fn_stages"] = rs.current_stages()
        observed["fn_budget"] = embed_seam.resolve_query_embed_budget_s()

    async def scenario() -> dict:
        observed: dict = {}
        with rs.request_stages(aged):
            # Foreground: an aged timeline clamps the query embed to the floor.
            assert rs.current_stages() is aged
            assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(
                embed_seam.QUERY_EMBED_BUDGET_FLOOR_S
            )

            with rs.request_stages(None):
                assert rs.current_stages() is None
                cm_task = asyncio.create_task(
                    detached_via_context_manager(observed)
                )
            fn_task = asyncio.create_task(detached_via_helper(observed))
            await asyncio.gather(cm_task, fn_task)

            # Neither child disturbed the request's own binding.
            assert rs.current_stages() is aged
        return observed

    observed = asyncio.run(scenario())
    assert observed["cm_stages"] is None
    assert observed["fn_stages"] is None
    assert observed["cm_budget"] == embed_seam.QUERY_EMBED_BUDGET_S
    assert observed["fn_budget"] == embed_seam.QUERY_EMBED_BUDGET_S


def test_dream_worker_clears_inherited_request_stages(monkeypatch):
    seen: dict = {}

    class _RecordingQueue:
        def empty(self) -> bool:
            seen["stages"] = rs.current_stages()
            seen["budget"] = embed_seam.resolve_query_embed_budget_s()
            return True

    monkeypatch.setitem(ha._DREAM_QUEUES, "org-17133", _RecordingQueue())
    monkeypatch.setattr(ha, "_DREAM_DEBOUNCE_S", 0.0)

    async def scenario() -> None:
        with rs.request_stages(_aged_timeline()):
            assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(
                embed_seam.QUERY_EMBED_BUDGET_FLOOR_S
            )
            await asyncio.create_task(
                ha._dream_worker("org-17133", "org-17133")
            )

    asyncio.run(scenario())
    assert seen["stages"] is None
    assert seen["budget"] == embed_seam.QUERY_EMBED_BUDGET_S
