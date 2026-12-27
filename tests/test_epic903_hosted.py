"""Epic 903-C8 (#1246) — hosted dream wiring: mode selection, #329 budget
accounting, 429+Retry-After, selfhost forwarding (DE2E-11).

The hosted handlers accept `team` as an explicit parameter (the Depends
dependency is satisfied by FastAPI at request time) — the tests drive the
handler functions directly with an explicit team dict, pinning the budget +
mode logic without a live server.
"""
from __future__ import annotations

import asyncio
import random
import time as _t

import pytest

from tests.epic903_fixtures import FIXED_SEED, f1_corpus


class TestBudgetAccounting:
    def test_full_override_consumes_bucket(self):
        """mode='full' via the override counts against the #329 bucket;
        exhaustion raises 429 with Retry-After."""
        import tortoise.hosted_api as ha
        from tortoise.quota import MAX_DREAM_FULL_PER_HOUR

        tid = "team-budget-test"
        # Recent timestamps (within the 1h window) — epoch values would be
        # pruned by the handler's freshness sweep.
        ha._DREAM_FULL_BUCKETS[tid] = [_t.time() - 1.0] * MAX_DREAM_FULL_PER_HOUR
        try:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as he:
                asyncio.run(ha.dream(full=True, org={"org_id": tid}))
            assert he.value.status_code == 429
            assert "Retry-After" in (he.value.headers or {}), (
                "the 429 must carry Retry-After (seconds until window reset)")
        finally:
            ha._DREAM_FULL_BUCKETS.pop(tid, None)

    def test_window_passes_do_not_consume_bucket(self):
        """mode='stale-first' passes are bounded by their per-pass operator
        budget — they do NOT consume the #329 full bucket."""
        import tortoise.hosted_api as ha
        tid = "team-window-test"
        ha._DREAM_FULL_BUCKETS.pop(tid, None)
        try:
            asyncio.run(ha.dream(mode="stale-first", budget=2,
                                  org={"org_id": tid}))
            assert tid not in ha._DREAM_FULL_BUCKETS, (
                "window passes must not consume the #329 bucket")
        finally:
            ha._DREAM_FULL_BUCKETS.pop(tid, None)

    def test_full_mode_via_override_consumes_bucket(self):
        """mode='full' (the I1 override) consumes the bucket EVEN when
        full=False — the budget rule counts full passes incl. override."""
        import tortoise.hosted_api as ha
        from tortoise.quota import MAX_DREAM_FULL_PER_HOUR
        tid = "team-override-test"
        # Bucket at capacity → the override-full request (full=False but
        # mode='full') must hit the 429, proving the override is counted.
        ha._DREAM_FULL_BUCKETS[tid] = (
            [_t.time() - 1.0] * MAX_DREAM_FULL_PER_HOUR)
        try:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as he:
                asyncio.run(ha.dream(mode="full", org={"org_id": tid}))
            assert he.value.status_code == 429
        finally:
            ha._DREAM_FULL_BUCKETS.pop(tid, None)


class TestFullDreamStoreBounded:
    """#5492: `_DREAM_FULL_BUCKETS` is a bounded, self-reclaiming store — a new
    org reclaims an inactive head instead of leaking a slot, and is refused
    (429) while 10 000 others are inside the hourly window."""

    def test_inactive_head_is_reclaimed_for_a_new_org(self):
        import tortoise.hosted_api as ha
        cap = ha._DREAM_FULL_STORE_CAP
        now = _t.time()

        async def _stop(_org):
            raise RuntimeError("admitted")

        orig = ha._data_sdk_offloaded
        try:
            ha._DREAM_FULL_BUCKETS.clear()
            ha._DREAM_FULL_BUCKETS["stale-org"] = [now - 7200.0]
            for i in range(cap - 1):
                ha._DREAM_FULL_BUCKETS[f"active-{i}"] = [now - 1.0]
            ha._data_sdk_offloaded = _stop
            with pytest.raises(RuntimeError):
                asyncio.run(ha.dream(full=True, org={"org_id": "new-org"}))
            assert "stale-org" not in ha._DREAM_FULL_BUCKETS
            assert "new-org" in ha._DREAM_FULL_BUCKETS
        finally:
            ha._data_sdk_offloaded = orig
            ha._DREAM_FULL_BUCKETS.clear()

    def test_new_org_refused_when_store_is_full_of_active_orgs(self):
        from fastapi import HTTPException

        import tortoise.hosted_api as ha
        cap = ha._DREAM_FULL_STORE_CAP
        now = _t.time()
        try:
            ha._DREAM_FULL_BUCKETS.clear()
            for i in range(cap):
                ha._DREAM_FULL_BUCKETS[f"active-{i}"] = [now - 1.0]
            with pytest.raises(HTTPException) as he:
                asyncio.run(ha.dream(full=True, org={"org_id": "new-org"}))
            assert he.value.status_code == 429
            assert "Retry-After" in (he.value.headers or {})
            assert "new-org" not in ha._DREAM_FULL_BUCKETS
        finally:
            ha._DREAM_FULL_BUCKETS.clear()


class TestModeWiring:
    def test_worker_routes_write_burst_to_local(self):
        """The _dream_worker drains write bursts in LOCAL mode (W1) — never
        silently full (I1 precedence)."""
        f = f1_corpus()
        try:
            f.sdk._mark_dirty([f.claims["p1"]])
            random.seed(FIXED_SEED)
            r = f.sdk._dream(dirty_only=True, mode="local")
            assert r["mode"] == "local"
        finally:
            f.sdk.close()

    def test_selfhost_forwards_mode_and_budget(self):
        """selfhost /dream forwards mode/budget transparently (no #329)."""
        import inspect  # noqa: I001
        from tortoise.selfhost_api import dream as selfhost_dream
        sig = inspect.signature(selfhost_dream)
        assert "mode" in sig.parameters, (
            "selfhost /dream must forward mode")
        assert "budget" in sig.parameters, (
            "selfhost /dream must forward budget")
