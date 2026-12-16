"""#16527: reject server-managed `sourceObjectId` at every caller boundary.

`sourceObjectId` is a connector replay coordinate that wires
`(Source)-[:references]->(Object)` during the Event fold (and rides the journal,
so a forged edge survives `rebuild_all`). It must be unsettable by callers at
the SDK, MCP, and EventAPI boundaries — via plain keys, positional channels,
nested `event` maps, and `str`-subclass keys whose `__hash__`/`__eq__` disguise
them — while the internal GitHub indexer write path (`sdk._apply_and_journal`)
keeps working unchanged.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import httpx
import pytest

from tests._github_mock import MockGitHubTransport, gh_issue
from tortoise import github_map
from tortoise.api import EventAPI
from tortoise.exceptions import BundleValidationError
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.log import EventLog
from tortoise.mcp_server import _reject_server_managed_props
from tortoise.sdk import TortoiseSDK, _sanitize_props


class _SneakyKey(str):
    """`__hash__` differs from str's, so hash-membership guards miss it."""

    def __hash__(self):
        return 424242


class _EqKey(str):
    """`__eq__` always False, so equality guards miss it while JSON keeps text."""

    def __eq__(self, other):
        return False

    def __hash__(self):
        return str.__hash__(self)


def _indexer(transport: MockGitHubTransport) -> GitHubIndexer:
    return GitHubIndexer("fake-token", httpx_client=httpx.AsyncClient(transport=transport))


def _run_indexer(indexer: GitHubIndexer, sdk, repo: str = "acme/repo1") -> dict:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(indexer.index_repo(sdk, repo))
    finally:
        loop.close()


def _mcp_error(result) -> str:
    assert isinstance(result, dict), result
    assert result.get("error"), result
    return str(result["error"])


def test_source_object_id_is_rejected_at_caller_boundaries_and_internal_writer_works(
    tmp_path, monkeypatch,
):
    """Coarse behavioral pin: all caller doors refuse `sourceObjectId`; the
    internal indexer write path still wires `(Source)-[:references]->(Object)`.
    """
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)

    # ── SDK boundary: plain, str-subclass (hash + equality), nested event map ──
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({"sourceObjectId": "github-issue-acme/repo1-7"})
    for spoof in (_SneakyKey, _EqKey):
        with pytest.raises(ValueError, match="sourceObjectId"):
            _sanitize_props({spoof("sourceObjectId"): "github-issue-acme/repo1-7"})
    for nested_key in ("event", _SneakyKey("event"), _EqKey("event")):
        for coord in ("sourceObjectId", "targetObjectId"):
            for coord_key in (coord, _SneakyKey(coord), _EqKey(coord)):
                with pytest.raises(ValueError, match=coord):
                    _sanitize_props({nested_key: {
                        coord_key: "github-issue-acme/repo1-7"}})

    # ── MCP boundary: set membership + str-subclass spoofing + write doors ──
    assert _reject_server_managed_props(
        {"sourceObjectId": "github-issue-acme/repo1-7"})
    for spoof in (_SneakyKey, _EqKey):
        assert _reject_server_managed_props(
            {spoof("sourceObjectId"): "github-issue-acme/repo1-7"})
    for nested_key in ("event", _SneakyKey("event"), _EqKey("event")):
        for coord in ("sourceObjectId", "targetObjectId"):
            for coord_key in (coord, _SneakyKey(coord), _EqKey(coord)):
                assert _reject_server_managed_props(
                    {nested_key: {coord_key: "github-issue-acme/repo1-7"}})

    from tortoise import mcp_server as mcp
    for result in (
        mcp.tortoise_create_point(
            "statement", "probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={_SneakyKey("event"): {
                "sourceObjectId": "github-issue-x-1"}}),
        mcp.tortoise_create_object(
            "probe", "pm:issue", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_subject(
            "probe", "person", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_entity(
            "event", "probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_point(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_entity(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_knowledge(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_register_source(
            "https://example.test/source", "document",
            props={"sourceObjectId": "github-issue-x-1"}),
    ):
        assert "sourceObjectId" in _mcp_error(result), result

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "16527.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # SDK create_event (the consolidated entity door) refuses through intake,
        # including a nested `event` map reached via a spoofed key.
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.create_entity(
                "event", "forge-sdk-event", eventKind="github.issue.closed",
                subject="issue:repo#1", object="repo#1",
                sourceObjectId="github-issue-acme/repo1-1")
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.create_entity(
                "event", "forge-sdk-event-nested",
                eventKind="github.issue.closed",
                event={"sourceObjectId": "github-issue-acme/repo1-1"})
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.create_entity(
                "event", "forge-sdk-event-spoofed",
                eventKind="github.issue.closed",
                **{_SneakyKey("event"): {
                    "sourceObjectId": "github-issue-acme/repo1-1"}})
        # The one SDK props door that bypasses _sanitize_props (`_create_source`)
        # and the ingest bundle Phase-1 validator both refuse it too.
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.register_source(
                "https://example.test/source", "document",
                sourceObjectId="github-issue-acme/repo1-1")
        for spoof in (_SneakyKey, _EqKey):
            with pytest.raises(ValueError, match="sourceObjectId"):
                sdk.register_source(
                    "https://example.test/source", "document",
                    **{spoof("sourceObjectId"):
                       "github-issue-acme/repo1-1"})
        for coord in ("sourceObjectId", "targetObjectId"):
            with pytest.raises(ValueError, match=coord):
                sdk.register_source(
                    "https://example.test/source", "document",
                    event={coord: "github-issue-acme/repo1-1"})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"points": [{
                "content": "forged bundle point",
                "sourceObjectId": "github-issue-acme/repo1-1",
            }]})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e",
                          "sourceObjectId": "github-issue-acme/repo1-1"},
            }]})
        with pytest.raises(BundleValidationError, match="targetObjectId"):
            sdk._ingest({"points": [{"content": "ok"}], "entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e",
                          "targetObjectId": "github-issue-acme/repo1-1"},
            }]})

        # ── EventAPI boundary: add_event / add_object / emit_belief + nested ──
        api = EventAPI(
            EventLog(str(tmp_path / "api-events.jsonl")),
            initiated_by="user", projection=sdk._get_proj())
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.add_event(
                "ev-forge-source", "github.issue.closed",
                subject="issue:repo#1", object_name="repo#1",
                sourceObjectId="github-issue-acme/repo1-1")
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.add_object(
                "Forge Object", "pm:issue",
                sourceObjectId="github-issue-acme/repo1-1")
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.emit_belief(
                "EventRecorded", id="ev-forge-source-belief",
                eventKind="github.issue.closed", subject="issue:x#1",
                object="decoy#1",
                sourceObjectId="github-issue-acme/repo1-1")
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.emit_belief(
                "EventRecorded", event={
                    "id": "ev-forge-source-nested",
                    "eventKind": "github.issue.closed",
                    "subject": "issue:x#1", "object": "decoy#1",
                    "sourceObjectId": "github-issue-acme/repo1-1"})

        # ── Legitimate internal writer: indexer still wires Source -> Object ──
        proj = sdk._get_proj()
        refs_cypher = (
            "MATCH (s:Source)-[:references]->(o:Object {id:$id}) "
            "RETURN count(s)")
        stats = _run_indexer(
            _indexer(MockGitHubTransport(
                issues=[gh_issue(7, title="Fix login")])),
            sdk)
        assert stats["processed"] == 1
        oid = "github-issue-acme/repo1-7"
        assert proj.g.query(refs_cypher, params={"id": oid}).result_set[0][0] == 1, (
            "the internal GitHub indexer write path lost its Source -> Object "
            "reference after the caller-boundary refusal was added")

        # Direct `_apply_and_journal` with sourceObjectId works unchanged too.
        oid8 = "github-issue-acme/repo1-8"
        issue8 = gh_issue(8, title="Fix parser")
        sdk._apply_and_journal(
            proj, github_map.issue_to_object(issue8, "acme/repo1"), journal=True)
        sdk._apply_and_journal(
            proj, github_map.issue_to_event(issue8, "acme/repo1"), journal=True)
        assert proj.g.query(refs_cypher, params={"id": oid8}).result_set[0][0] == 1

        # The internal edge survives a journal replay (rebuild_all).
        proj.rebuild_all(str(events), confirm_destructive=True)
        for target in (oid, oid8):
            assert proj.g.query(
                refs_cypher, params={"id": target}).result_set[0][0] == 1, (
                f"the internal Source -> Object edge for {target} did not "
                "survive rebuild_all")
    finally:
        sdk.close()
