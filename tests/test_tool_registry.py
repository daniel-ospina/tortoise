"""MCP v2 tool registry contract (#17543).

The public tool surface is the eight always-on Layer 1 core tools. Atomic
Layer 2 tools are deferred domain toolsets in ``tortoise.mcp_v2`` and are
reached through the risk-tier dispatchers; the old 29 live entries and 83
``#3883`` compatibility shims are a clean break.
"""
from __future__ import annotations

import asyncio

from tortoise import mcp_v2
from tortoise.tool_registry import (
    RETIRED_TOOL_REGISTRY,
    TOOL_REGISTRY,
    annotations_for_risk,
    get_tool_by_name,
    get_write_tool_names,
    tool_groups,
    tools_by_group,
)


def test_registry_is_exactly_the_eight_core_tools():
    assert len(TOOL_REGISTRY) == 8
    assert tuple(t.name for t in TOOL_REGISTRY) == mcp_v2.CORE_TOOLS
    assert RETIRED_TOOL_REGISTRY == []
    assert "tortoise_search" in {t.name for t in TOOL_REGISTRY}
    assert "tortoise_check_confidence" not in get_tool_by_name()


def test_core_risks_match_dispatch_and_annotations():
    risk_by_name = {t.name: t.risk for t in TOOL_REGISTRY}
    assert risk_by_name == mcp_v2._CORE_RISK
    for entry in TOOL_REGISTRY:
        ann = entry.annotations
        assert ann is not None
        assert ann.read_only_hint == (entry.risk == "read")
        assert bool(entry.writes) == (entry.risk in ("write", "destructive", "admin"))


def test_write_names_cover_core_and_deferred_writers():
    writes = get_write_tool_names()
    assert {"tortoise_ingest", "tortoise_write_tool", "tortoise_admin_tool"} <= writes
    assert "tortoise_search" not in writes
    deferred = mcp_v2.deferred_risk_map()
    for name, risk in deferred.items():
        assert (name in writes) == (risk in ("write", "destructive", "admin"))


def test_deferred_toolsets_are_complete_and_disjoint_from_core():
    names = [t.name for t in mcp_v2._DEFERRED]
    assert len(names) == len(set(names)) == 38
    assert ("author", "commit_subgraph", "write") in {
        (t.toolset, t.name, t.risk) for t in mcp_v2._DEFERRED
    }
    assert not set(names) & set(mcp_v2.CORE_TOOLS)
    by_set: dict[str, list[str]] = {}
    for t in mcp_v2._DEFERRED:
        by_set.setdefault(t.toolset, []).append(t.name)
    assert set(by_set) == set(mcp_v2.TOOLSETS)
    assert sorted(by_set) == ["attention", "author", "decide", "history", "reconcile", "workspace"]


def test_annotations_for_risk_and_adapter_register_core_surface():
    read_ann = annotations_for_risk("read", None)
    write_ann = annotations_for_risk("write", None)
    admin_ann = annotations_for_risk("admin", None)
    assert read_ann.read_only_hint is True
    assert write_ann.read_only_hint is False
    assert write_ann.destructive_hint is False
    assert admin_ann.destructive_hint is True

    from tortoise import mcp_server

    tools = asyncio.run(mcp_server.mcp._list_tools())
    assert {t.name for t in tools} == set(mcp_v2.CORE_TOOLS)
    for t in tools:
        blob = str(t.parameters)
        assert "anyOf" not in blob and "oneOf" not in blob and "$defs" not in blob


def test_curation_helpers_still_answer_for_core_group():
    groups = tool_groups()
    assert set(groups) <= {"memory", "graph"}
    covered = {name for names in groups.values() for name in names}
    assert covered == set(mcp_v2.CORE_TOOLS)
    for group in groups:
        assert {t.name for t in tools_by_group(group)} == set(groups[group])
