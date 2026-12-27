"""Tests for tortoise list-kinds and list-sources — context discovery replaced in Phase 2.

Runnable with: python3 -m pytest tests/test_list_contexts.py -v
Requires TORTOISE_DB_URI pointing at a FalkorDB (set by tests/conftest.py — isolated test graph #99).

Phase 2 (#49): list_domains() is deleted. Replaced by list_pointkinds() and list_sources().
"""
from __future__ import annotations

import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tests import _live_utils
from tortoise.sdk import TortoiseSDK


def _docker_falkor_reachable(port: int | None = None) -> bool:
    """True when a live FalkorDB (Docker) answers on the PROVISIONED port.

    These tests target the LIVE FalkorDB (per the module docstring) — on the
    P3 docker lane (fast half) the provisioned passworded service is up so
    they RUN; the skip is VISIBLE (never a vacuous return, epic #1647
    Task 9) and the reason is intentionally NOT guard-exempt — a downed
    provisioned service flips the guard red (fail-closed, D-4).

    #6673: the service is published on an EPHEMERAL host port (docker
    `-p 127.0.0.1:0:6379`), read from tests/_live_utils.py — not the 6379 literal.
    """
    return _live_utils.tcp_reachable(port or _live_utils.docker_port())


@pytest.fixture
def sdk():
    """SDK against the live FalkorDB with a unique namespace per test run."""
    if not _docker_falkor_reachable():
        pytest.skip(f"live FalkorDB (docker://localhost:{_live_utils.docker_port()}) not reachable — provisioned service down (epic #1647)")
    ns = f"test_lc_{uuid.uuid4().hex[:8]}"
    sdk = TortoiseSDK(namespace=ns)
    yield sdk
    sdk.close()


class TestListPointkinds:
    """tortoise list-pointkinds — pointKind enumeration sorted by count DESC."""

    def test_kinds_shape(self, sdk):
        """list_pointkinds returns a list of {kind, count, pack} dicts."""
        sdk._create_point("statement", "test")
        result = sdk.graph_overview("pointkinds")
        assert isinstance(result, list)
        for entry in result:
            assert set(entry.keys()) == {"kind", "count", "pack"}

    def test_single_kind(self, sdk):
        """One kind, one point → returns [{kind, count, pack}]."""
        sdk._create_point("observation", "test")
        result = sdk.graph_overview("pointkinds")
        entry = next((r for r in result if r["kind"] == "observation"), None)
        assert entry is not None
        assert entry["count"] == 1

    def test_multiple_kinds_sorted_desc(self, sdk):
        """Multiple kinds → sorted by count descending."""
        # Create multiple points of different kinds
        for _ in range(3):
            sdk._create_point("statement", "a point")
        for _ in range(5):
            sdk._create_point("observation", "b point")
        # observation(5) > statement(3)
        result = sdk.graph_overview("pointkinds")
        counts = [r["count"] for r in result]
        assert counts == sorted(counts, reverse=True)
        # observation must come before statement
        obs_idx = next(i for i, r in enumerate(result) if r["kind"] == "observation")
        stmt_idx = next(i for i, r in enumerate(result) if r["kind"] == "statement")
        assert obs_idx < stmt_idx, "observation (5) should sort before statement (3)"

    def test_output_fields_match_expected(self, sdk):
        """Each result has exactly 'kind', 'count', 'pack' fields."""
        for i in range(3):
            sdk._create_point("statement", f"point {i}")
        result = sdk.graph_overview("pointkinds")
        entry = next(r for r in result if r["kind"] == "statement")
        assert set(entry.keys()) == {"kind", "count", "pack"}
        assert isinstance(entry["kind"], str)
        assert isinstance(entry["count"], int)
        assert entry["count"] == 3


class TestListSources:
    """tortoise list-sources — Source enumeration with point counts."""

    def test_sources_shape(self, sdk):
        """list_sources returns a list of {url, sourceKind, points} dicts."""
        result = sdk._list_knowledge("source")
        assert isinstance(result, list)
        for entry in result:
            assert set(entry.keys()) == {"url", "sourceKind", "points"}
