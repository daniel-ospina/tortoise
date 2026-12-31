"""First-ingest guidance on the served MCP read tools (#17702)."""
from __future__ import annotations

import json
import threading
import time
from copy import deepcopy
from unittest.mock import Mock

import pytest

from tortoise import hosted_api, mcp_auth, record_writer
from tortoise import mcp_server as ms
from tortoise.ep_visibility import VisibilityFrame, ep_visibility_scope

SEARCH = "tortoise_search"
OVERVIEW = "graph_overview"
READ = "tortoise_read_tool"
RECEIPT = "2026-01-02T00:00:00Z"


@pytest.fixture
def workspace(monkeypatch, sdk_factory):
    monkeypatch.delenv(record_writer.RECORD_DSN_ENV, raising=False)
    sdk = sdk_factory()
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(ms, "maybe_record_mcp_read", lambda *a, **kw: None)
    monkeypatch.setattr(ms, "_emit_mcp_tool_call_telemetry", lambda *a, **kw: None)
    state = {"session_recording": True}
    reader = Mock(return_value=(state, 0))
    monkeypatch.setattr(hosted_api, "_read_onboarding_state_and_version", reader)
    mode = ms._transport_mode.set("http")
    org = ms._current_org_id.set("synthetic-workspace")
    try:
        yield sdk, state, reader
    finally:
        ms._current_org_id.reset(org)
        ms._transport_mode.reset(mode)
        sdk.close()


@pytest.mark.asyncio
async def test_guidance_preserves_search_and_overview_envelopes(workspace, monkeypatch):
    sdk, state, reader = workspace
    # A background freshness sweep can publish a new module count between
    # replies. Compare the entire envelope with the same independent input.
    stamp = ms._code_freshness.stamp()
    monkeypatch.setattr(ms._code_freshness, "stamp", lambda: deepcopy(stamp))
    monkeypatch.setattr(hosted_api, "_graph_recording_override", lambda org: None)
    page = {"results": [], "total": 0, "hasMore": False, "scopeNote": "history"}
    monkeypatch.setattr(sdk, "search_knowledge", lambda *a, **kw: page)
    monkeypatch.setattr(ms, "_overview_section", lambda section, *a, **kw: (
        {"nodes": 0} if section == "choices" else []))
    for tool, args in [
        (SEARCH, {"query": "missing"}),
        (READ, {"name": OVERVIEW}),
        (READ, {"name": OVERVIEW, "arguments": {"section": "graphs"}}),
        (READ, {"name": OVERVIEW, "arguments": {"section": "choices"}}),
        (OVERVIEW, {"section": "graphs"}),
    ]:
        state["session_capture_receipt"] = RECEIPT
        before = await ms.mcp.call_tool(tool, args.copy())
        assert not before.is_error and "nextStep" not in before.structured_content
        state.clear()
        state.update(session_recording=True, install_probe_pi=RECEIPT)
        after = await ms.mcp.call_tool(tool, args.copy())
        assert not after.is_error
        step = after.structured_content["nextStep"]
        assert step == {"reason": "no_live_points", "action": "offer_ingest",
                        "tool": "tortoise_ingest", "input": "user_approved_doc_or_decision"}
        assert after.structured_content == {**before.structured_content, "nextStep": step}
        assert after.content == before.content
        assert before.meta["tortoise"]["server_code"] == stamp
        assert after.meta == before.meta
        if tool == SEARCH:
            assert after.structured_content["scopeNote"] == "history"
            assert after.structured_content["results"] == []
        if args == {"name": OVERVIEW}:
            assert "pointkinds" in after.structured_content
        if args.get("arguments", {}).get("section") == "choices":
            assert after.structured_content["workspace_url"]

    reader.reset_mock()
    refused = await ms.mcp.call_tool(READ, {"name": OVERVIEW, "arguments": {"section": "topics"}})
    assert refused.is_error and "nextStep" not in (refused.structured_content or {})
    missing = await ms.mcp.call_tool(SEARCH, {"query": "missing", "limit": 0})
    assert missing.structured_content["error"] and "nextStep" not in missing.structured_content
    # Stringified arguments bypass the outer graph selector.
    ambiguous = await ms.mcp.call_tool(READ, {
        "name": OVERVIEW, "arguments": json.dumps({"section": "graphs"}),
    })
    assert not ambiguous.is_error and "nextStep" not in ambiguous.structured_content
    other = await ms.mcp.call_tool("tortoise_discover_tools", {"query": "workspace"})
    assert not other.is_error and "nextStep" not in other.structured_content
    reader.assert_not_called()


@pytest.mark.asyncio
async def test_live_point_not_query_hits_controls_guidance(workspace, monkeypatch):
    sdk, _, reader = workspace
    monkeypatch.setattr(sdk, "search_knowledge", lambda *a, **kw: [])
    graph = sdk._get_proj().g
    graph.query("CREATE (:Point {status:'draft'}), (:Point {status:'retracted'}), "
                "(:Point {outdated:true}), (:Point {isClosed:true}), "
                "(:Point {is_operator:true}), (:Subject {name:'Example'})")
    assert "nextStep" in (await ms.mcp.call_tool(SEARCH, {"query": "missing"})).structured_content
    reader.reset_mock()
    graph.query("CREATE (:Point {content:'other'})")
    result = await ms.mcp.call_tool(SEARCH, {"query": "missing"})
    assert result.structured_content == {"results": []}
    reader.assert_not_called()


def test_stop_supersedes_both_receipt_and_install_probe(workspace, monkeypatch):
    _, state, _ = workspace
    monkeypatch.setattr(hosted_api, "_graph_recording_override", lambda org: None)
    state.update(session_capture_receipt_pi=RECEIPT, record_off_pi="2026-01-03T00:00:00+00:00")
    assert ms._offer_first_ingest()
    state.update(install_probe_pi="2026-01-04T00:00:00Z")
    assert not ms._offer_first_ingest()
    state.pop("install_probe_pi")
    state.update(session_capture_receipt_codex=RECEIPT)
    assert not ms._offer_first_ingest()
    state.update(session_recording=False)
    assert ms._offer_first_ingest()
    state.update(session_recording=True)
    monkeypatch.setattr(hosted_api, "_graph_recording_override", lambda org: False)
    assert ms._offer_first_ingest()


def test_only_registered_receipts_suppress_guidance(workspace, monkeypatch):
    _, state, _ = workspace
    monkeypatch.setattr(hosted_api, "_graph_recording_override", lambda org: None)
    state["session_capture_receipt_claude_desktop"] = RECEIPT
    assert ms._offer_first_ingest()
    state["session_capture_receipt_claude-desktop"] = RECEIPT
    assert not ms._offer_first_ingest()


def test_override_outage_cannot_turn_a_receipt_into_a_hint(workspace, monkeypatch):
    from tortoise import supabase_control

    _, state, _ = workspace
    state["session_capture_receipt"] = RECEIPT
    control = Mock()
    control.query.side_effect = TimeoutError
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: control)
    assert not ms._offer_first_ingest()
    control.query.assert_called_once()


@pytest.mark.asyncio
async def test_uncertain_or_restricted_read_stays_unchanged(workspace, monkeypatch):
    sdk, _, reader = workspace
    monkeypatch.setattr(sdk, "search_knowledge", lambda *a, **kw: [])

    async def check():
        result = await ms.mcp.call_tool(SEARCH, {"query": "missing"})
        assert result.structured_content == {"results": []}
        assert len(result.content) == 1 and not result.is_error

    with ep_visibility_scope(frozenset()):
        await check()
    with ep_visibility_scope(VisibilityFrame(
        all_spaces=True, allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": False},
    )):
        await check()
    for variable, value in [(ms._transport_mode, "stdio"), (ms._current_org_id, ms.SELFHOST_ORG_ID)]:
        token = variable.set(value)
        try:
            await check()
        finally:
            variable.reset(token)
    token = mcp_auth._current_scopes.set(["graphs:read"])
    try:
        await check()
    finally:
        mcp_auth._current_scopes.reset(token)
    with monkeypatch.context() as patch:
        patch.setattr(record_writer, "record_dsn", lambda: "configured")
        patch.setattr(sdk, "_pg_record_scope", lambda: None)
        projection = Mock(side_effect=AssertionError("unresolved scope"))
        patch.setattr(sdk, "_get_proj", projection)
        await check()
        projection.assert_not_called()
        patch.setattr(sdk, "_pg_record_scope", lambda: ("synthetic-workspace", "default"))
        failed_read = Mock(side_effect=TimeoutError)
        patch.setattr(sdk, "_scoped_pg_record", failed_read)
        await check()
        failed_read.assert_called_once()
        projection.assert_not_called()
    with monkeypatch.context() as patch:
        patch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        await check()
    reader.assert_not_called()
    reader.return_value = ({"session_recording": True}, None)
    await check()
    reader.side_effect = TimeoutError
    await check()
    assert reader.call_count == 2


@pytest.mark.asyncio
async def test_near_deadline_skips_probe_and_preserves_reply(workspace, monkeypatch):
    sdk, _, reader = workspace
    monkeypatch.setattr(sdk, "search_knowledge", lambda *a, **kw: [])
    deadline = ms._WAIT_BOUND_DEADLINE.set(time.monotonic() + 0.3)
    try:
        result = await ms._dispatch_with_ui_enrichment_inner(SEARCH, {"query": "missing"})
        assert result.structured_content == {"results": []}
        reader.assert_not_called()
    finally:
        ms._WAIT_BOUND_DEADLINE.reset(deadline)


@pytest.mark.asyncio
async def test_slow_capture_check_keeps_completed_overview_link(workspace, monkeypatch):
    _, _, reader = workspace
    monkeypatch.setattr(ms, "_overview_section", lambda *a, **kw: {"nodes": 0})
    release = threading.Event()

    def delayed_state(org):
        release.wait(5)
        return {"session_recording": True}, 0

    reader.side_effect = delayed_state
    try:
        result = await ms.mcp.call_tool(READ, {"name": OVERVIEW, "arguments": {"section": "choices"}})
        reader.assert_called_once()
        assert result.structured_content["workspace_url"]
        assert json.loads(result.content[0].text) == result.structured_content
        assert "nextStep" not in result.structured_content
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "empty"), [("live", False), ("retracted", True), ("draft", True)])
async def test_record_only_point_controls_offer(workspace, monkeypatch, status, empty):
    from contextlib import closing

    from tests.test_record_serve_live import (
        _ensure_record_schema,
        _new_tenant,
        _record_admin,
        _record_app_dsn,
        _seed,
        _write_and_read_record,
    )

    sdk, _, _ = workspace
    monkeypatch.setattr(sdk, "search_knowledge", lambda *a, **kw: [])
    tenant = _new_tenant()
    with closing(_record_admin()) as conn:
        conn.autocommit = True
        _ensure_record_schema(conn)
        conn.autocommit = False
        _seed(conn, tenant)
        conn.commit()
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _record_app_dsn())
    with record_writer.use_record_tenant(*tenant):
        before = await ms.mcp.call_tool(SEARCH, {"query": "missing"})
        assert "nextStep" in before.structured_content
        _write_and_read_record(tenant, "test-point", {
            "id": "test-point", "content": "A decision", "pointKind": "statement",
            "status": status,
        })
        after = await ms.mcp.call_tool(SEARCH, {"query": "missing"})
        assert not after.is_error and after.structured_content["results"] == []
        assert ("nextStep" in after.structured_content) is empty
