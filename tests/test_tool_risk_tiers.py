"""#4122 / #17543 — risk-derived hints, permissions, and fail-closed dispatch."""
from __future__ import annotations

import pytest

from tortoise import mcp_v2
from tortoise.tool_registry import (
    RISK_TIERS,
    TOOL_REGISTRY,
    WRITE_RISK_TIERS,
    annotations_for_risk,
)


def served() -> list:
    return [*TOOL_REGISTRY, *mcp_v2._DEFERRED]


def test_every_served_entry_declares_a_known_risk_tier():
    entries = served()
    assert entries
    unknown = {e.name: e.risk for e in entries if e.risk not in RISK_TIERS}
    assert unknown == {}


def test_the_tiers_partition_the_served_set():
    entries = served()
    assert any(e.risk == "read" for e in entries)
    assert any(e.risk == "write" for e in entries)
    assert any(e.risk == "admin" for e in entries)
    for e in entries:
        assert (e.risk in WRITE_RISK_TIERS) == (e.risk in ("write", "destructive", "admin"))


def test_hints_are_derived_from_the_tier_not_declared_separately():
    for risk in sorted(RISK_TIERS):
        ann = annotations_for_risk(risk, None)
        assert ann.read_only_hint == (risk == "read")
        assert ann.destructive_hint == (risk in ("destructive", "admin"))
    for entry in TOOL_REGISTRY:
        ann = entry.annotations
        assert ann is not None
        assert ann.read_only_hint == (entry.risk == "read")
        expected = annotations_for_risk(entry.risk, None)
        assert ann.destructive_hint == expected.destructive_hint


def test_core_write_set_is_derived_from_writing_tiers():
    writing = {t.name for t in TOOL_REGISTRY if t.risk in WRITE_RISK_TIERS}
    assert writing == {"tortoise_ingest", "tortoise_write_tool", "tortoise_admin_tool"}


@pytest.fixture
def stdio():
    from tortoise import mcp_server

    token = mcp_server._transport_mode.set("stdio")
    try:
        yield
    finally:
        mcp_server._transport_mode.reset(token)


@pytest.mark.parametrize(
    ("dispatcher", "expected_risks"),
    [
        ("tortoise_read_tool", {"read", "maintenance"}),
        ("tortoise_write_tool", {"write"}),
        ("tortoise_admin_tool", {"admin", "destructive"}),
    ],
)
def test_each_tier_dispatcher_accepts_only_its_risk_class(dispatcher, expected_risks, stdio):
    fn = getattr(mcp_v2, dispatcher)
    for spec in mcp_v2._DEFERRED:
        # An allowed call must reach validation. Never execute a write or let
        # an authentication error stand in for a successful tier check.
        out = fn(name=spec.name, arguments={"unexpected_argument": True})
        if spec.risk in expected_risks:
            assert out.get("code") == "invalid_arguments", (
                f"{dispatcher} refused its own tier target {spec.name} ({spec.risk})")
        else:
            assert isinstance(out, dict) and out.get("code") == "tier_mismatch", (
                f"{dispatcher} accepted {spec.name} with risk {spec.risk!r}")
            assert "tortoise_" in out.get("error", "")


def test_write_dispatch_never_reaches_admin_or_destructive_targets(stdio):
    for spec in mcp_v2._DEFERRED:
        if spec.risk not in ("admin", "destructive"):
            continue
        out = mcp_v2.tortoise_write_tool(name=spec.name, arguments={})
        assert out.get("code") == "tier_mismatch"


def test_dispatch_unknown_and_dispatcher_targets_fail_closed(stdio):
    out = mcp_v2.tortoise_read_tool(name="tortoise_no_such_tool", arguments={})
    assert out.get("code") == "unknown_tool"
    for name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        out = mcp_v2.tortoise_read_tool(name=name, arguments={})
        assert out.get("code") == "unknown_tool"
