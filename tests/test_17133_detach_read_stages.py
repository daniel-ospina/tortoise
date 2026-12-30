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
    """The spawn sites reachable from a request handler detach the timeline.

    Each site is driven to its first observable point (a recording awaitable or
    a stubbed dependency) and the snapshot taken there is the spawned task's
    own context. The deferred ``_extract_capture`` closure inside
    ``_capture_session_impl`` is not drivable at unit grain; its sibling
    follow-task path (``_schedule_capture_completion``) is covered below on
    both branches.
    """
    seen: dict[str, dict] = {}

    class _RecordingQueue:
        def empty(self) -> bool:
            seen["dream"] = _snapshot()
            return True

    class _Slot:
        # The intake drain settles slot ownership in a `finally` (#16215), so
        # the drain's slot double answers the same release call.
        def release(self) -> None:
            pass

        def complete_tail(self) -> None:
            pass

        def worker_bound(self) -> bool:
            return True

    class _Attempt:
        def bind_task(self, _task, role=None) -> None:
            pass

        def mark_handed_off(self) -> None:
            pass

    async def _report_unarmed(_result) -> None:
        seen["capture_completion_unarmed"] = _snapshot()

    async def _report_attempt(_result) -> None:
        seen["capture_completion_attempt"] = _snapshot()

    async def _extraction() -> str:
        return "ok"

    async def _creds(org_id):
        seen[f"index:{org_id}"] = _snapshot()
        return None, None  # unconnected -> the job records failure and returns

    class _Backoff:
        def remaining(self) -> float:
            seen["intake_drain"] = _snapshot()
            return 1.0  # active overload backoff -> the drain returns early

    class _Item:
        item_id = "item-17133"
        attempts = 1

        def body(self):
            seen["intake_item"] = _snapshot()
            raise RuntimeError("recorded")

    async def _settle(_org, _item, _exc) -> str:
        return "park"

    monkeypatch.setitem(ha._DREAM_QUEUES, "org-17133", _RecordingQueue())
    monkeypatch.setattr(ha, "_DREAM_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(ha, "_github_credentials_off_loop", _creds)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_FALKOR_OVERLOAD_BACKOFF", _Backoff())
    monkeypatch.setattr(ha, "SessionRequest", lambda **_kw: (_ for _ in ()).throw(
        RuntimeError("boom")))
    monkeypatch.setattr(ha, "_capture_intake_start_org_cooldown",
                        lambda _key, _exc: None)
    monkeypatch.setattr(ha, "_capture_intake_settle_sync", _settle)

    async def scenario() -> None:
        aged = _aged_timeline()
        with rs.request_stages(aged):
            dream = asyncio.create_task(
                ha._dream_worker("org-17133", "org-17133"))
            ha._schedule_capture_completion(
                asyncio.ensure_future(_extraction()), _report_unarmed, _Slot(),
                None, "s-17133", None,
            )
            ha._schedule_capture_completion(
                asyncio.ensure_future(_extraction()), _report_attempt, _Slot(),
                None, "s-17133", {}, attempt=_Attempt(),
            )
            docs = asyncio.create_task(
                ha._run_docs_indexing("job-17133", "org-17133", "org-17133", None)
            )
            index = asyncio.create_task(
                ha._run_indexing("job-17133-idx", "org-17133-idx",
                                 "org-17133-idx", None)
            )
            drain = asyncio.create_task(
                ha._capture_intake_drain({}, None, "key-17133"))
            item = asyncio.create_task(
                ha._capture_intake_process_item({}, "key-17133", _Item(), _Slot())
            )
            await asyncio.gather(dream, docs, index, drain, item)
            await asyncio.gather(*list(ha._CAPTURE_TAIL_TASKS),
                                 return_exceptions=True)
            # The request's own binding is untouched by its background work.
            assert rs.current_stages() is aged

    asyncio.run(scenario())

    assert set(seen) == {
        "dream", "capture_completion_unarmed", "capture_completion_attempt",
        "index:org-17133", "index:org-17133-idx", "intake_drain",
        "intake_item",
    }
    for site, observed in seen.items():
        assert observed["stages"] is None, f"{site} inherited a request timeline"
        assert observed["budget"] == embed_seam.QUERY_EMBED_BUDGET_S, site
