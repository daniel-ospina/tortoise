"""#17082 — interactive query embed budget must not starve healthy external encodes."""
from __future__ import annotations

import time

import pytest

from tortoise import embed_seam, read_stages
from tortoise.search_engine import VECTOR_LEG_BUDGET_MS


class _SlowBacking:
    name = "slow-external"

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s

    def encode(self, texts, *, timeout_s=None):
        time.sleep(self.delay_s)
        return [[0.25] * 4 for _ in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


def _timeline_at_age(age_s: float) -> read_stages.ReadStages:
    return read_stages.begin(started_at=time.monotonic() - age_s)


def test_budget_subtracts_elapsed_and_supports_tail_reserve():
    # Unbound callers keep the plain 2.5s interactive budget.
    assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(2.5)

    with read_stages.request_stages(_timeline_at_age(1.0)):
        assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(2.5)
    with read_stages.request_stages(_timeline_at_age(7.0)):
        assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(2.0, abs=1e-3)

    # A late expansion after ~8s: the tail reserve leaves real encode headroom.
    with read_stages.request_stages(_timeline_at_age(8.0)):
        assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(1.0, abs=1e-3)
        tail = embed_seam.resolve_query_embed_budget_s(
            reserve_s=embed_seam.QUERY_EMBED_TAIL_RESERVE_S
        )
        assert tail == pytest.approx(1.25, abs=1e-3)
        assert tail > 0.25, "tail reserve must leave realistic external encode headroom"

    # Even later, the default cap floors at 0.05s while the tail reserve still
    # fits a healthy external encode plus the post-encode vector leg inside 10s.
    with read_stages.request_stages(_timeline_at_age(9.0)):
        assert embed_seam.resolve_query_embed_budget_s() == pytest.approx(
            embed_seam.QUERY_EMBED_BUDGET_FLOOR_S
        )
        tail = embed_seam.resolve_query_embed_budget_s(
            reserve_s=embed_seam.QUERY_EMBED_TAIL_RESERVE_S
        )
        assert tail == pytest.approx(0.25, abs=1e-3)
        assert 9.0 + tail + VECTOR_LEG_BUDGET_MS / 1000.0 <= 10.0

    # Even a late call stays inside the 10s transport bound and floors at 0.05.
    with read_stages.request_stages(_timeline_at_age(20.0)):
        assert embed_seam.resolve_query_embed_budget_s(
            reserve_s=embed_seam.QUERY_EMBED_TAIL_RESERVE_S
        ) == pytest.approx(embed_seam.QUERY_EMBED_BUDGET_FLOOR_S)


def test_late_expansion_tail_reserve_allows_healthy_external_encode_where_default_declines():
    embed_seam.install_backing(_SlowBacking(0.5))
    try:
        with (
            read_stages.request_stages(_timeline_at_age(8.6)),
            embed_seam.query_encode_budget(
                embed_seam.resolve_query_embed_budget_s()
            ),
            pytest.raises(embed_seam.QueryEmbedBudgetExceeded),
        ):
            embed_seam.encode_query("late query")

        with read_stages.request_stages(_timeline_at_age(8.6)):
            budget = embed_seam.resolve_query_embed_budget_s(
                reserve_s=embed_seam.QUERY_EMBED_TAIL_RESERVE_S
            )
            assert budget > 0.5
            with embed_seam.query_encode_budget(budget):
                vec = embed_seam.encode_query("late query")
        assert vec is not None and len(vec) == 4
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_genuinely_slow_backing_still_declines_explicitly_with_disclosure():
    embed_seam.install_backing(_SlowBacking(0.6))
    try:
        timeline = _timeline_at_age(9.5)
        with read_stages.request_stages(timeline):
            budget = embed_seam.resolve_query_embed_budget_s(
                reserve_s=embed_seam.QUERY_EMBED_TAIL_RESERVE_S
            )
            assert embed_seam.QUERY_EMBED_BUDGET_FLOOR_S <= budget <= 0.35
            with (
                embed_seam.query_encode_budget(budget),
                pytest.raises(embed_seam.QueryEmbedBudgetExceeded) as excinfo,
            ):
                embed_seam.encode_query("stalled query")
            assert "budget" in str(excinfo.value).lower()
            assert "dense leg declined" in str(excinfo.value).lower()
    finally:
        embed_seam.install_backing(None)
        embed_seam.reset_seam()


def test_sdk_dense_expansion_wiring_uses_tail_reserve(monkeypatch, sdk_factory):
    captured: list[float | None] = []
    encoded: list[str] = []

    def _resolve_budget(*, reserve_s=None):
        captured.append(reserve_s)
        return 0.2

    def _encode_query(text, *, max_wait_s=None):
        encoded.append(text)
        return [0.1, 0.2, 0.3, 0.4]

    monkeypatch.setattr(
        embed_seam, "resolve_backing", lambda: embed_seam.BACKING_EXTERNAL
    )
    monkeypatch.setattr(
        embed_seam, "resolve_query_embed_budget_s", _resolve_budget
    )
    monkeypatch.setattr(embed_seam, "encode_query", _encode_query)
    monkeypatch.setattr(
        "tortoise.search_engine.run_vector_query",
        lambda *a, **k: [],
    )

    sdk = sdk_factory()
    try:
        sdk._entity_key_dense_pass(
            "alpha beta",
            [("p1", 0.9)],
            aliases=["gamma delta"],
            str_limit=5,
            excluded_statuses=None,
            leg_trace=None,
        )
    finally:
        sdk.close()
    assert encoded, "expansion must encode the composed query"
    assert captured, "expansion must resolve its read-stage budget"
    assert captured[0] == embed_seam.QUERY_EMBED_TAIL_RESERVE_S
