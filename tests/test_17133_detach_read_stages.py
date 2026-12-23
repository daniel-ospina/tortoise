"""#17133 — background work must not inherit a request's ReadStages timeline.

WaitBoundMiddleware binds a per-request ``ReadStages(t0)`` for data traffic.
Background tasks spawned from a request handler inherit that context, so an
aged request clamps every later query embed to the 0.05 s floor. A foreground
aged request must still clamp; the background spawn sites must not.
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


def _snapshot() -> dict:
    return {
        "stages": rs.current_stages(),
        "budget": embed_seam.resolve_query_embed_budget_s(),
    }


def test_foreground_aged_timeline_still_clamps_the_query_embed_budget():
    with rs.request_stages(_aged_timeline()):
        assert rs.current_stages() is not None
        assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(
            embed_seam.QUERY_EMBED_BUDGET_FLOOR_S
        )


def test_background_spawn_sites_run_unbound_and_resolve_full_budget(monkeypatch):
    """Each spawn site reachable from a request handler detaches the timeline."""
    seen: dict[str, dict] = {}

    class _RecordingQueue:
        def empty(self) -> bool:
            seen["dream"] = _snapshot()
            return True

    class _Slot:
        def complete_tail(self) -> None:
            pass

        def worker_bound(self) -> bool:
            return True

    async def _report(_result) -> None:
        seen["capture_completion"] = _snapshot()

    async def _extraction() -> str:
        return "ok"

    async def _creds(_org_id):
        seen["docs_index"] = _snapshot()
        return None, None  # unconnected -> the job records failure and returns

    monkeypatch.setitem(ha._DREAM_QUEUES, "org-17133", _RecordingQueue())
    monkeypatch.setattr(ha, "_DREAM_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(ha, "_github_credentials_off_loop", _creds)

    async def scenario() -> None:
        aged = _aged_timeline()
        with rs.request_stages(aged):
            dream = asyncio.create_task(ha._dream_worker("org-17133", "org-17133"))
            ha._schedule_capture_completion(
                asyncio.ensure_future(_extraction()), _report, _Slot(),
                None, "s-17133", None,
            )
            docs = asyncio.create_task(
                ha._run_docs_indexing("job-17133", "org-17133", "org-17133", None)
            )
            await asyncio.gather(dream, docs)
            await asyncio.gather(*list(ha._CAPTURE_TAIL_TASKS), return_exceptions=True)
            # The request's own binding is untouched by its background work.
            assert rs.current_stages() is aged

    asyncio.run(scenario())

    assert set(seen) == {"dream", "capture_completion", "docs_index"}
    for site, observed in seen.items():
        assert observed["stages"] is None, f"{site} inherited a request timeline"
        assert observed["budget"] == embed_seam.QUERY_EMBED_BUDGET_S, site
