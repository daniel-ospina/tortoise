"""Service-role-only scope storage and host-controlled write boundaries."""
from __future__ import annotations

import base64
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from tests.test_14919_rest_ingest import CUSTOM_ID, TEAM, _bundle, _credential, sb  # noqa: F401
from tests.test_commit_endpoint import TEST_TEAM, _commit_record, _finalize, _point, _raw_payload
from tests.test_commit_endpoint import client as commit_client  # noqa: F401
from tortoise import ep_visibility as ep
from tortoise import hosted_api as http

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase/migrations/20261223000000_org_permission_tables.sql"
QUARANTINE = {"action": "quarantine", "quarantine_id": "q1", "reason": "Review required"}


def test_migration_access_and_upsert():
    assert MIGRATION.name > "20261219010000_record_skos_legacy_kind_map_16871.sql"
    subprocess.run(["bash", ".github/scripts/check-migration-append-only", "prefix"],
                   cwd=ROOT, check=True)
    sql = " ".join(MIGRATION.read_text().lower().split())
    for table in (
        "org_permission_settings", "org_permission_spaces", "org_permission_grants",
        "org_permission_key_bindings", "org_item_scopes", "org_permission_audit",
        "org_permission_quarantine",
    ):
        assert f"create table if not exists public.{table} (" in sql
        assert f"alter table public.{table} enable row level security" in sql
        assert f"revoke all on public.{table} from public, anon, authenticated" in sql
        assert f"grant all on public.{table} to service_role" in sql
    assert "check (not (is_public_queryable and preset = 'restricted_exec_hr_finance'))" in sql
    assert "add constraint api_keys_id_org_id_key unique (id, org_id)" in sql
    assert "foreign key (key_id, org_id) references public.api_keys(id, org_id) on delete cascade" in sql
    assert "create or replace function public.upsert_org_item_scopes(" in sql
    assert "security definer set search_path = public" in sql
    signature = "public.upsert_org_item_scopes(text, text, jsonb, text, boolean)"
    assert f"revoke all on function {signature} from public, anon, authenticated" in sql
    assert f"grant execute on function {signature} to service_role" in sql
    assert "on conflict (org_id, graph_namespace, item_id) do nothing" in sql
    assert "on conflict (org_id, graph_namespace, item_id) do update" in sql
    assert "get diagnostics affected = row_count" in sql


@pytest.fixture(autouse=True)
def reset_hooks():
    previous = ep.get_ep_write_hook()
    resolver = ep.set_ep_visibility_resolver(None)
    ep.set_ep_write_hook(None)
    try:
        yield
    finally:
        ep.set_ep_write_hook(previous)
        ep.set_ep_visibility_resolver(resolver)


def test_unwired_noop_and_pre_write_only_refusals():
    assert ep.get_ep_write_hook() is None
    assert ep.notify_ep_write("pre_write", content="ordinary") is None
    ep.set_ep_write_hook(lambda event: QUARANTINE)
    with pytest.raises(ep.EPWriteQuarantinedError) as caught:
        ep.notify_ep_write("pre_write", target_scope_id="space")
    assert caught.value.quarantine_id == "q1"
    assert caught.value.reason == "Review required"
    assert caught.value.target_scope_id == "space"
    assert ep.notify_ep_write("item_written", item_id="p") == QUARANTINE
    ep.set_ep_write_hook(lambda event: {"action": "deny", "reason": "Unavailable"})
    with pytest.raises(ep.EPWriteDeniedError, match="Unavailable"):
        ep.notify_ep_write("pre_write")


@pytest.mark.asyncio
async def test_write_only_http_binding_reaches_worker_and_resets():
    events = []
    ep.set_ep_write_hook(events.append)
    org = {"org_id": "o", "actor_user_id": "u", "key_id": "k", "graph_id": "g",
           "graph_namespace": "ns", "scopes": ["graphs:write"]}
    request = Request({"type": "http", "path": "/v1/points", "method": "POST",
                       "headers": [(b"x-tortoise-scope", b"space"), (b"authorization", b"secret")]})
    with ThreadPoolExecutor(max_workers=1) as worker:
        with ep._request_ep_visibility_frame(None):
            await http._bind_http_ep_visibility_async(org, request)
            http._bind_http_ep_visibility(org)
            worker.submit(copy_context().run, ep.notify_ep_write, "item_written",
                          item_id="p", content="body").result()
        worker.submit(ep.notify_ep_write, "pre_write").result()
    ep.notify_ep_write("pre_write")
    first, worker_after, request_after = events
    assert first == {"event": "item_written", "item_id": "p", "content": "body",
                     "org_id": "o", "user_id": "u", "key_id": "k", "graph_id": "g",
                     "graph_namespace": "ns", "scopes": ("graphs:write",), "surface": "http",
                     "target_scope_id": "space", "headers": {"x-tortoise-scope": "space"},
                     "extra": None}
    for event in (worker_after, request_after):
        assert not event.get("org_id") and not event.get("target_scope_id")
        assert event["headers"] == {}


def test_http_quarantine_and_denial_precede_persistence(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    write = Mock(side_effect=AssertionError("must not persist a refused point"))
    monkeypatch.setattr(http.TortoiseSDK, "_create_point", write)
    ep.set_ep_write_hook(lambda event: QUARANTINE)
    response = client.post("/v1/points", json={"content": "hold"})
    assert response.status_code == 202, response.text
    assert response.json() == {"status": "quarantined", "quarantine_id": "q1",
                               "reason": "Review required"}
    ep.set_ep_write_hook(lambda event: {"action": "deny"})
    assert client.post("/v1/points", json={"content": "no"}).status_code == 403
    write.assert_not_called()


@pytest.fixture
def loaded_packs():
    # conftest resets the registry for each test. Load the real vocabulary
    # outside the HTTP deadline so a cold write cannot outlive its hook.
    from tortoise.domain_loader import known_kinds

    known_kinds("pointKind")


@pytest.mark.usefixtures("loaded_packs")
def test_graph_ingest_checks_whole_batch_and_reports_resolved_ids(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    events = []

    def check(event):
        events.append(event)
        if event["content"] == "hold":
            return QUARANTINE
        return {"action": "allow", "scope_id": "resolved"}

    ep.set_ep_write_hook(check)
    route = f"/v1/graphs/{CUSTOM_ID}/ingest"
    # Exercise real point persistence without requiring a model download.
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    batch = _bundle("first")
    batch["points"].extend(_bundle("hold")["points"])
    response = client.post(route, json={"bundle": batch})
    assert response.status_code == 202, response.text
    assert [e["event"] for e in events] == ["pre_write", "pre_write"]
    response = client.post(route, json={"bundle": _bundle("first")},
                           headers={"X-Tortoise-Scope": "requested"})
    assert response.status_code == 200, response.text
    assert response.json()["created"]["points"] == 1
    assert events[-2]["target_scope_id"] == "requested"
    assert events[-1]["event"] == "item_written"
    assert events[-1]["item_id"] == response.json()["ids"]["points"][0]
    assert events[-1]["target_scope_id"] == "resolved"
    assert events[-1]["org_id"] == TEAM
    assert events[-1]["graph_id"] == CUSTOM_ID

    events.clear()
    replay = client.post(route, json={"bundle": _bundle("first")},
                         headers={"X-Tortoise-Scope": "different"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["deduped"]["points"] == 1
    assert [e["event"] for e in events] == ["pre_write"]


@pytest.mark.parametrize(("tool", "kwargs", "receipt", "expected"), [
    ("tortoise_write_question", {"options": ["a"], "evidence": [{"id": "old"}, "claim"]},
     {"decision_id": "d", "option_ids": ["a1"], "evidence_ids": ["old", "p"]}, ["p", "a1", "d"]),
    ("tortoise_write_question", {"options": ["a"], "option_entities": ["old"], "evidence": []},
     {"decision_id": "d", "option_ids": ["old"]}, ["d"]),
    ("tortoise_record_decision", {"approver_id": "u", "artifact_id": "a", "point_ids": ["old"]},
     {"event_id": "new"}, ["new"]),
])
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat tool handler retired")
def test_mcp_checks_before_call_and_reports_written_ids(monkeypatch, tool, kwargs, receipt, expected):
    from tortoise import mcp_server as mcp

    write = Mock(return_value=receipt)
    class SDK:
        def _write_question(self, *args, **kwargs):
            if "p" in receipt.get("evidence_ids", []):
                ep._QUESTION_EVIDENCE_WRITER.get()("p")
            if kwargs.get("option_entities") is None:
                for oid in receipt.get("option_ids") or []:
                    ep._QUESTION_EVIDENCE_WRITER.get()(oid)
            return write(*args, **kwargs)

        def _record_decision(self, *args, **kwargs):
            return write(*args, **kwargs)

    monkeypatch.setattr(mcp, "_get_org_sdk", SDK)
    monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
    monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
    observe = Mock()
    monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", observe)
    invoke = getattr(mcp, tool)
    ep.set_ep_write_hook(lambda event: QUARANTINE)
    assert invoke(**kwargs)["status"] == "quarantined"
    ep.set_ep_write_hook(lambda event: {"action": "deny", "reason": "internal secret details"})
    denied = invoke(**kwargs)
    assert denied["status"] == 403
    assert denied["error"] == "Write denied by policy."
    assert "internal secret details" not in str(denied)
    write.assert_not_called()
    observe.assert_not_called()
    events = []
    ep.set_ep_write_hook(events.append)
    ctx = {"surface": "mcp_http", "key_id": "k", "headers": {"x-tortoise-scope": "s"}}
    with (
        ep._request_ep_visibility_frame(ctx),
        ep.bind_request_ep_visibility({"surface": "mcp", "org_id": "o"}),
    ):
        invoke(**kwargs)
    write.assert_called_once()
    assert events[0]["event"] == "pre_write"
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == expected
    assert all(e["key_id"] == "k" and e["target_scope_id"] == "s" for e in events)


def test_session_quarantine_precedes_turn_storage(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    monkeypatch.setattr(http, "_llm_provider_available", lambda: False)
    write = Mock(side_effect=AssertionError("refused turns must not be stored"))
    monkeypatch.setattr(http, "_write_session_and_turns", write)
    ep.set_ep_write_hook(lambda event: QUARANTINE if "hold" in event["content"] else None)
    response = client.post("/v1/sessions", json={
        "conversation": [{"role": "user", "content": "ok"}, {"role": "user", "content": "hold"}],
    })
    assert response.status_code == 202, response.text
    assert response.json()["quarantine_id"] == "q1"
    write.assert_not_called()


@pytest.mark.parametrize("mode", ["session", "document"])
def test_extracted_claim_denial_is_not_swallowed(tmp_path, monkeypatch, mode):
    from tests.test_capture_session import CONV, _extract_with_payload

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    claim = {"id": "pt_proposed", "content": "proposed claim", "pointKind": "statement"}
    first = {**claim, "id": "pt_first", "content": "safe"}
    payload = {"entities": [], "events": [], "points": [first, claim], "operators": []}
    monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(payload, []))
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "capture.db"))
    try:
        write = Mock(side_effect=AssertionError("refused claim must not be stored"))
        monkeypatch.setattr(sdk, "_create_point", write)
        ep.set_ep_write_hook(lambda event: None if event["content"] == "safe" else
                             {"action": "deny", "reason": event["content"]})
        with pytest.raises(ep.EPWriteDeniedError, match="proposed claim"):
            sdk._extract_session_v2(CONV, "session_test", "2026-12-22T00:00:00Z",
                                    extract_mode=mode)
        write.assert_not_called()
    finally:
        sdk.close()


@pytest.mark.usefixtures("loaded_packs")
def test_notification_failure_preserves_keyed_write(sb, monkeypatch, tmp_path, caplog):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "ledger"))
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    events = []

    def hook(event):
        events.append(event)
        if event["event"] == "item_written":
            raise RuntimeError("private callback detail")

    ep.set_ep_write_hook(hook)
    body = {"content": "once only", "idempotency_key": "once", "dedup": False}
    first = client.post("/v1/points", json=body)
    replay = client.post("/v1/points", json=body)
    assert first.status_code == replay.status_code == 200, first.text
    assert first.json()["id"] == replay.json()["id"] == events[-1]["item_id"]
    assert [event["event"] for event in events] == ["pre_write", "item_written"]
    assert "item_written notification failed" in caplog.text
    assert "private callback detail" not in caplog.text


def test_stdio_transcript_reports_extracted_points(monkeypatch):
    from tortoise import mcp_server as mcp
    from tortoise.mining import ConversationMiner, mine_conversation

    api = Mock(projection=None, current_run=None)
    api.log.read_all.side_effect = lambda: [
        {"type": "PointAdded", "point": {"id": pid, "provenance": {
            "run_id": run, "source_id": "src"}}}
        for pid, run in (("new", api.current_run), ("old", "previous"), ("legacy", None))
    ]
    extractor = Mock()
    monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: extractor)
    monkeypatch.setattr(ConversationMiner, "_derive_events", lambda *args, **kw: [])
    events = []

    def hook(event):
        events.append(event)
        return {"action": "allow", "scope_id": "space"}

    ep.set_ep_write_hook(hook)
    receipt = mcp._governed_mcp_write(
        mine_conversation, "mine_conversation", ("transcript", "src", api),
        {"extract_entities": False, "content_dedup": False},
    )
    assert receipt["points"] == 1
    assert [e["event"] for e in events] == ["pre_write", "item_written"]
    assert events[1]["item_id"] == "new"
    assert events[1]["target_scope_id"] == "space"


def test_question_skips_folded_evidence_and_restores_callback():
    from tortoise import mcp_server as mcp
    from tortoise.sdk import TortoiseSDK

    sdk = Mock()
    sdk._create_event.return_value = {"eventId": "decision"}
    sdk.create_entity.return_value = {"node": {"id": "option"}, "identity": {"outcome": "minted"}}
    sdk._flat_entity_result.side_effect = lambda r: dict(r["node"])
    sdk._create_point.side_effect = [{"id": "old", "folded_into": "old"}, {"id": "new"}]
    events = []
    ep.set_ep_write_hook(events.append)

    def question(*args):
        return TortoiseSDK._file_decision_body_inner(sdk, *args)

    receipt = mcp._governed_mcp_write(
        question, "write_question", (["a"], ["duplicate", "new"]), {},
    )
    assert receipt["evidence_ids"] == ["old", "new"]
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == [
        "option", "decision", "new",
    ]
    assert ep._QUESTION_EVIDENCE_WRITER.get() is None


def test_question_edge_failure_still_reports_committed_option_and_decision():
    from tortoise import mcp_server as mcp
    from tortoise.sdk import TortoiseSDK

    sdk = Mock()
    sdk.create_entity.return_value = {"node": {"id": "opt_committed"}, "identity": {"outcome": "minted"}}
    sdk._flat_entity_result.side_effect = lambda r: dict(r["node"])
    sdk._create_event.return_value = {"eventId": "dec_committed"}
    sdk._write_menu_edge.side_effect = lambda *a, **kw: TortoiseSDK._write_menu_edge(sdk, *a, **kw)
    sdk._create_edge.side_effect = RuntimeError("edge boom")
    events = []
    ep.set_ep_write_hook(events.append)

    def question(*args):
        return TortoiseSDK._file_decision_body_inner(sdk, *args)

    with pytest.raises(RuntimeError, match="edge boom"):
        mcp._governed_mcp_write(question, "write_question", (["a"], []), {})
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == [
        "opt_committed", "dec_committed",
    ]
    assert ep._QUESTION_EVIDENCE_WRITER.get() is None


def test_unwired_capture_uses_event_api_without_subclassing(monkeypatch):
    from tests.test_capture_session import CONV
    from tortoise.api import EventAPI

    extractor = Mock(version="test", _call_counters=(), _cost_stats={})
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor", lambda: extractor)
    subclass = Mock(side_effect=AssertionError("unwired capture must not subclass EventAPI"))
    monkeypatch.setattr(EventAPI, "__init_subclass__", subclass)
    http.TortoiseSDK._extract_session_llm(Mock(), CONV, "session", "2026-12-22T00:00:00Z")
    subclass.assert_not_called()
    assert type(extractor.run.call_args.args[2]) is EventAPI


def test_checkpoint_does_not_report_a_writer_fold():
    sdk = Mock()
    sdk._content_exists.return_value = False
    sdk._create_point.return_value = {"id": "existing", "folded_into": "existing"}
    events = []
    ep.set_ep_write_hook(events.append)
    http.TortoiseSDK._checkpoint_scoped(sdk, [{"content": "same claim"}], threshold=1.0)
    sdk._create_point.assert_called_once()
    assert [e["event"] for e in events] == ["pre_write"]


def test_quarantine_prefers_host_target_and_only_forwards_scope():
    events = []

    def hook(event):
        events.append(event)
        return {**QUARANTINE, "target_scope_id": "default", "scope_id": "legacy"}

    ep.set_ep_write_hook(hook)
    with (
        ep._ep_write_scope({"headers": {"Authorization": "secret", "Cookie": "secret"}}),
        pytest.raises(ep.EPWriteQuarantinedError) as caught,
    ):
        ep.check_ep_write("hold")
    assert caught.value.target_scope_id == "default"
    assert events[0]["headers"] == {}


def test_source_only_bundle_requires_write_permission(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    write = Mock(side_effect=AssertionError("refused source must not be persisted"))
    monkeypatch.setattr(http.TortoiseSDK, "_create_source", write)
    hook = Mock(return_value={"action": "deny"})
    ep.set_ep_write_hook(hook)
    bundle = {"sources": [{"url": "https://example.org/report", "sourceKind": "report"}]}
    response = client.post(f"/v1/graphs/{CUSTOM_ID}/ingest", json={"bundle": bundle})
    assert response.status_code == 403, response.text
    hook.assert_called_once()
    assert hook.call_args.args[0]["event"] == "pre_write"
    write.assert_not_called()


@pytest.mark.parametrize("carrier", ["url", "content_base64", "text"])
def test_mcp_document_refusal_precedes_source_storage(carrier, monkeypatch, tmp_path):
    from tortoise import mcp_server as mcp
    from tortoise.document_ingest import FetchedDocument

    url = "https://example.org/report.html"
    data = b"<html><body><p>restricted document</p></body></html>"
    fetched = FetchedDocument(url, url, data, "text/html")
    monkeypatch.setattr("tortoise.document_ingest.fetch_document", lambda url: fetched)
    kwargs = {
        "url": {"url": url},
        "content_base64": {"content_base64": base64.b64encode(data).decode(), "filename": "a.html"},
        "text": {"text": "restricted document"},
    }[carrier]
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "document.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        write = Mock(side_effect=AssertionError("refused document must not create a source"))
        monkeypatch.setattr(sdk, "_create_source", write)
        ep.set_ep_write_hook(lambda e: QUARANTINE if "restricted document" in e["content"] else None)
        assert mcp.tortoise_ingest_knowledge(**kwargs)["status"] == "quarantined"
        write.assert_not_called()
    finally:
        sdk.close()


def test_document_reports_only_new_claim_with_its_own_scope(tmp_path, monkeypatch):
    from tests.test_capture_session import _extract_with_payload
    from tortoise import mcp_server as mcp

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    claims = [{"id": "pt_old", "content": "old claim"}, {"id": "pt_new", "content": "new claim"}]
    monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2",
                        _extract_with_payload({"points": claims}, []))
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "claims.db"))
    events = []

    def hook(event):
        events.append(event)
        return {"target_scope_id": "resolved" if event["content"] == "new claim" else "other"}

    try:
        sdk._create_point("statement", "old claim", id="pt_old")
        ep.set_ep_write_hook(hook)
        receipt = mcp._governed_mcp_write(
            sdk.ingest_knowledge, "ingest_knowledge", (), {"text": "document body"})
        assert receipt["point_ids"] == ["pt_old", "pt_new"]
        assert [(e["item_id"], e["target_scope_id"]) for e in events
                if e["event"] == "item_written"] == [("pt_new", "resolved")]
    finally:
        sdk.close()


async def _submit_commit(payload):
    # Await the real commit worker to completion. A transport timeout can
    # otherwise leave it writing after the fixture restores the global hook.
    async def receive():
        return {"type": "http.request", "body": json.dumps(payload).encode()}

    request = Request({"type": "http", "method": "POST", "path": "/v1/sessions/commit",
                       "headers": []}, receive=receive)
    return await http.commit_session(request, org=dict(TEST_TEAM))


@pytest.mark.parametrize(("n_points", "decision", "status"), [
    (1, QUARANTINE, 202), (1, {"action": "deny"}, 403), (0, {"action": "deny"}, 403),
])
@pytest.mark.asyncio
@pytest.mark.usefixtures("commit_client")
async def test_commit_refusal_leaves_no_record(n_points, decision, status):
    payload = _finalize(_raw_payload(n_points))
    ep.set_ep_write_hook(lambda event: decision)
    response = await _submit_commit(payload)
    assert response.status_code == status
    assert _commit_record(payload["client_commit_id"]) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("commit_client")
async def test_commit_checks_merges_and_never_scopes_folded_points(monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    events = []
    ep.set_ep_write_hook(events.append)
    first = _finalize(_raw_payload())
    assert not (await _submit_commit(first))["duplicate"]
    assert [e["event"] for e in events] == ["pre_write", "pre_write", "item_written"]
    assert events[-1]["item_id"] == first["points"][0]["id"]

    ep.set_ep_write_hook(lambda event: QUARANTINE)
    assert (await _submit_commit(first))["duplicate"] is True
    merge = _finalize(_raw_payload(session_id="merge"))
    response = await _submit_commit(merge)
    assert response.status_code == 202
    assert _commit_record(merge["client_commit_id"]) is None

    events.clear()
    ep.set_ep_write_hook(events.append)
    folded = _finalize(_raw_payload(session_id="fold", points=[_point(1, content="point 0")]))
    for payload in (merge, folded):
        assert not (await _submit_commit(payload))["duplicate"]
    assert [e["event"] for e in events] == ["pre_write", "pre_write", "pre_write", "pre_write"]


def test_http_write_refusal_and_stub_request_context():
    from types import SimpleNamespace

    from tortoise import mcp_server as mcp

    resp = http._write_refusal(ep.EPWriteDeniedError("internal secret details"))
    assert resp.status_code == 403
    assert b"internal secret details" not in resp.body
    assert json.loads(resp.body) == {"detail": "Write denied by policy."}

    mcp_refusal = mcp._mcp_write_refusal(ep.EPWriteDeniedError("internal secret details"))
    assert mcp_refusal == {"error": "Write denied by policy.", "status": 403}

    ctx = http._http_ep_visibility_context({"org_id": "org_1", "user_id": "u_1"}, SimpleNamespace())
    assert ctx["org_id"] == "org_1"
    assert ctx["user_id"] == "u_1"
    assert ctx["headers"] == {}
    assert ctx["path"] is None
    assert ctx["method"] is None
    assert ctx["state"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("commit_client")
async def test_commit_checks_summary_even_when_points_present():
    raw = _raw_payload(1)
    raw["summary"] = "restricted summary"
    payload = _finalize(raw)
    ep.set_ep_write_hook(lambda event: QUARANTINE if "restricted summary" in (event["content"] or "") else None)
    response = await _submit_commit(payload)
    assert response.status_code == 202
    assert _commit_record(payload["client_commit_id"]) is None


def test_session_turn_replay_does_not_reemit_item_written(tmp_path):
    from tortoise.sdk import _write_session_and_turns

    sdk = http.TortoiseSDK(db_path=str(tmp_path / "replay.db"))
    try:
        proj = sdk._get_proj()
        turns = [{"role": "user", "content": "hello world"}]
        first = _write_session_and_turns(
            proj, sdk, "r2-test", turns,
            now="2026-12-22T00:00:00Z", session_existed=False,
        )
        assert first["turn_ids"] == ["r2-test_t0"]
        assert first["new_turn_ids"] == frozenset({"r2-test_t0"})

        replay = _write_session_and_turns(
            proj, sdk, "r2-test", turns,
            now="2026-12-22T00:00:01Z", session_existed=True,
        )
        assert replay["turn_ids"] == ["r2-test_t0"]
        assert replay["new_turn_ids"] == frozenset()

        appended = _write_session_and_turns(
            proj, sdk, "r2-test", [*turns, {"role": "assistant", "content": "second turn"}],
            now="2026-12-22T00:00:02Z", session_existed=True,
        )
        assert appended["turn_ids"] == ["r2-test_t0", "r2-test_t1"]
        assert appended["new_turn_ids"] == frozenset({"r2-test_t1"})
    finally:
        sdk.close()


@pytest.mark.parametrize("field", ["story_arc", "event", "quote", "mention"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("commit_client")
async def test_commit_checks_story_arc_events_and_point_quotes(field):
    raw = _raw_payload(1)
    if field == "story_arc":
        raw["story_arc"] = "restricted narrative"
    elif field == "event":
        raw["events"] = [{
            "id": "ev_" + "a" * 64,
            "eventKind": "decision",
            "content": "restricted event",
            "source_ref": raw["points"][0]["source_ref"],
        }]
    elif field == "mention":
        raw["points"][0]["mentions"] = [{"surface": "restricted mention"}]
    else:
        raw["points"][0]["quote"] = "restricted quote"
    payload = _finalize(raw)
    ep.set_ep_write_hook(lambda event: {"action": "deny"} if "restricted" in (event["content"] or "") else None)
    response = await _submit_commit(payload)
    assert response.status_code == 403
    assert _commit_record(payload["client_commit_id"]) is None


@pytest.mark.usefixtures("loaded_packs")
def test_source_only_bundle_passes_source_url_to_write_hook(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    seen = []
    def hook(event):
        seen.append(event)
        if "restricted.example" in (event["content"] or ""):
            return {"action": "deny"}
        return None
    ep.set_ep_write_hook(hook)
    bundle = {"sources": [{"url": "https://restricted.example/report", "sourceKind": "report"}]}
    response = client.post(f"/v1/graphs/{CUSTOM_ID}/ingest", json={"bundle": bundle})
    assert response.status_code == 403, response.text
    assert any("restricted.example" in (e["content"] or "") for e in seen)


def test_repeated_and_concurrent_mining_reports_event_once(monkeypatch):
    import threading

    from tortoise import mcp_server as mcp
    from tortoise.mining import ConversationMiner, mine_conversation

    log_records: list[dict] = []
    api = Mock(projection=None, current_run=None)
    api.log.read_all.side_effect = lambda: list(log_records)
    monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: Mock())
    monkeypatch.setattr(
        ConversationMiner, "_emit_event",
        staticmethod(lambda _api, ev: log_records.append({"type": "EventRecorded", "id": ev["eventId"]})),
    )

    events = []
    barrier = threading.Barrier(2)
    ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])

    def run_miner():
        barrier.wait()
        mcp._governed_mcp_write(
            mine_conversation, "mine_conversation", ("hello", "r3", api),
            {"extract_entities": False, "content_dedup": False},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(run_miner), pool.submit(run_miner)]
        for f in futs:
            f.result()
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == ["meeting-r3"]

    events.clear()
    ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s2"})[1])
    mcp._governed_mcp_write(
        mine_conversation, "mine_conversation", ("hello", "r3", api),
        {"extract_entities": False, "content_dedup": False},
    )
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == []


@pytest.mark.usefixtures("loaded_packs")
def test_create_point_authorizes_authored_by_metadata(sb, monkeypatch):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    ep.set_ep_write_hook(lambda e: {"action": "deny"} if "secret-author" in (e["content"] or "") else None)
    resp = client.post("/v1/points", json={"content": "ordinary text", "authoredBy": "secret-author"})
    assert resp.status_code == 403, resp.text


@pytest.mark.parametrize("mode", ["session", "document"])
def test_extracted_claim_quote_and_mentions_are_authorized(tmp_path, monkeypatch, mode):
    from tests.test_capture_session import CONV, _extract_with_payload

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    claim = {
        "id": "pt_meta", "content": "ordinary claim", "pointKind": "statement",
        "quote": "restricted quote", "mentions": [{"surface": "restricted surface"}],
    }
    payload = {"entities": [], "events": [], "points": [claim], "operators": []}
    monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(payload, []))
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "extract_meta.db"))
    try:
        write = Mock(side_effect=AssertionError("restricted quote/mention must not be written"))
        monkeypatch.setattr(sdk, "_create_point", write)
        ep.set_ep_write_hook(lambda e: {"action": "deny"} if "restricted" in (e["content"] or "") else None)
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._extract_session_v2(CONV, "session_meta", "2026-12-22T00:00:00Z", extract_mode=mode)
        write.assert_not_called()
    finally:
        sdk.close()


def test_mining_partial_event_failure_reports_committed_first_event(monkeypatch):
    from tortoise import mcp_server as mcp
    from tortoise.mining import ConversationMiner, mine_conversation

    log_records: list[dict] = []
    api = Mock(projection=None, current_run=None)
    api.log.read_all.side_effect = lambda: list(log_records)
    monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: Mock())
    monkeypatch.setattr(
        ConversationMiner, "_derive_events",
        lambda *a, **kw: [{"eventId": "ev-first"}, {"eventId": "ev-second"}],
    )

    def flaky_emit(_api, ev):
        if ev["eventId"] == "ev-second":
            raise RuntimeError("second emit failed")
        log_records.append({"type": "EventRecorded", "id": ev["eventId"]})

    monkeypatch.setattr(ConversationMiner, "_emit_event", staticmethod(flaky_emit))
    events = []
    ep.set_ep_write_hook(events.append)
    with pytest.raises(RuntimeError, match="second emit failed"):
        mcp._governed_mcp_write(
            mine_conversation, "mine_conversation", ("hello", "partial", api),
            {"extract_entities": False, "content_dedup": False},
        )
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == ["ev-first"]


@pytest.mark.usefixtures("loaded_packs")
@pytest.mark.parametrize("field", ["credibility", "confidence"])
def test_create_point_authorizes_zero_valued_metadata(sb, monkeypatch, field):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    ep.set_ep_write_hook(lambda e: {"action": "deny"} if field in (e["content"] or "") else None)
    resp = client.post("/v1/points", json={"content": "ordinary", field: 0})
    assert resp.status_code == 403, resp.text


@pytest.mark.usefixtures("loaded_packs")
def test_batch_create_authorizes_ref_name_and_corpus_metadata(sb, monkeypatch, tmp_path):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    monkeypatch.setattr(http, "_batch_staging_writable", lambda _oid: tmp_path)
    ep.set_ep_write_hook(lambda e: {"action": "deny"} if "restricted-meta" in (e["content"] or "") else None)
    resp = client.post("/v1/batches", json={
        "corpus_name": "restricted-meta-corpus",
        "items": [{"ref": "doc://safe", "name": "safe", "text": "ordinary document"}],
    })
    assert resp.status_code == 403, resp.text


def test_record_decision_edge_failure_still_reports_committed_event(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "rec_dec.db"))
    try:
        subj = sdk._create_subject("Approver")
        art = sdk._create_object("Plan Doc")
        pt = sdk._create_point("statement", "Claim to approve")
        monkeypatch.setattr(sdk._get_proj(), "create_edge", Mock(side_effect=RuntimeError("edge boom")))
        events = []
        ep.set_ep_write_hook(events.append)
        with pytest.raises(RuntimeError, match="edge boom"):
            mcp._governed_mcp_write(
                sdk._record_decision, "record_decision",
                (subj["id"], art["id"], [pt["id"]], "Approved"), {},
            )
        written = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert len(written) == 1
        assert ep._QUESTION_EVIDENCE_WRITER.get() is None
    finally:
        sdk.close()


def test_commit_supersede_notifies_successor_before_supersede_failure():
    from types import SimpleNamespace

    def query(cypher, params=None):
        rows = [(1, 0, 1)] if "RETURN s.commit_count" in cypher else []
        return SimpleNamespace(result_set=rows)

    sdk = Mock()
    sdk._create_point.return_value = {"id": "pt_succ"}
    sdk._get_proj.return_value.g.query.side_effect = query
    sdk.supersede_knowledge.side_effect = RuntimeError("supersede boom")
    pr = SimpleNamespace(
        action="supersede", existing_id="pt_prior", supersede_id="pt_succ",
        point=SimpleNamespace(
            id="pt_succ", pointKind="statement", content="new text", status="live",
            confidence=0.9, c_cal=0.9, quote="", tier=None, search_keys=[],
            source_turn_id=None, span_start=None, span_end=None,
            source_ref="src", when="", mentions=[],
        ),
    )
    plan = SimpleNamespace(
        reconcile=SimpleNamespace(
            net_new=1, points=[pr], entities=[], sources=[], events=[],
            operators=[], supersessions=[], conflicts=[],
        ),
    )
    payload = SimpleNamespace(
        session_id="s_sup", client_commit_id="cc_sup", captured_at="2026-12-22T00:00:00Z",
        summary="", story_arc="", provenance_refs=[], sources=[], entities=[],
        points=[pr.point], events=[], operators=[], supersessions=[], conflicts=[],
        extractor=SimpleNamespace(model="m", prompt_version="1"),
    )
    events = []
    ep.set_ep_write_hook(events.append)
    with pytest.raises(RuntimeError, match="supersede boom"):
        http._execute_commit_writes(sdk, payload, plan, point_scopes={"pt_succ": "sc_1"})
    assert [(e["event"], e["item_id"], e["target_scope_id"]) for e in events] == [
        ("item_written", "pt_succ", "sc_1"),
    ]


def test_mining_extractor_failure_still_reports_committed_point(monkeypatch):
    from tortoise import mcp_server as mcp
    from tortoise.mining import ConversationMiner, mine_conversation

    log_records: list[dict] = []
    api = Mock(projection=None, current_run=None)
    api.log.read_all.side_effect = lambda: list(log_records)

    class FlakyExtractor:
        def run(self, transcript, source_id, api_obj):
            log_records.append({
                "type": "PointAdded",
                "point": {"id": "pt_partial", "provenance": {"run_id": api_obj.current_run, "source_id": source_id}},
            })
            raise RuntimeError("extractor boom")

    monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: FlakyExtractor())
    events = []
    ep.set_ep_write_hook(events.append)
    with pytest.raises(RuntimeError, match="extractor boom"):
        mcp._governed_mcp_write(
            mine_conversation, "mine_conversation", ("hello", "src", api),
            {"extract_entities": False, "content_dedup": False},
        )
    assert [e["item_id"] for e in events if e["event"] == "item_written"] == ["pt_partial"]


@pytest.mark.parametrize("field", ["credibility", "confidence"])
def test_graph_ingest_authorizes_zero_valued_metadata(tmp_path, monkeypatch, field):
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "ingest_zero.db"))
    try:
        ep.set_ep_write_hook(lambda e: {"action": "deny"} if field in (e["content"] or "") else None)
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._ingest({"points": [{"content": "ordinary claim", "kind": "statement", field: 0}]})
    finally:
        sdk.close()


def test_document_and_checkpoint_authorize_persisted_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "doc_chk_meta.db"))
    try:
        ep.set_ep_write_hook(lambda e: {"action": "deny"} if "restricted-meta" in (e["content"] or "") else None)
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._ingest_document_text("ordinary body", title="restricted-meta title")
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._ingest_document_text("ordinary body", source_url="https://example.com/restricted-meta")
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._checkpoint([{"content": "ordinary checkpoint", "wing": "restricted-meta"}])
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._checkpoint([{"content": "ordinary checkpoint", "room": "restricted-meta"}])
    finally:
        sdk.close()


def test_session_retry_after_turn_write_failure_notifies_newly_committed_turn(tmp_path, monkeypatch):
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "sess_retry.db"))
    try:
        proj = sdk._get_proj()
        orig_write_turns = sdk_mod._write_capture_turns
        calls = {"n": 0}

        def fail_first(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("turn persistence boom")
            return orig_write_turns(*a, **kw)

        monkeypatch.setattr(sdk_mod, "_write_capture_turns", fail_first)
        turns = [{"role": "user", "content": "hello retry"}]
        with pytest.raises(RuntimeError, match="turn persistence boom"):
            sdk_mod._write_session_and_turns(
                proj, sdk, "r7_retry", turns, now="2026-12-22T00:00:00Z", session_existed=False,
            )
        res = sdk_mod._write_session_and_turns(
            proj, sdk, "r7_retry", turns, now="2026-12-22T00:00:00Z", session_existed=True,
        )
        assert "r7_retry_t0" in res["new_turn_ids"]
        replay = sdk_mod._write_session_and_turns(
            proj, sdk, "r7_retry", turns, now="2026-12-22T00:00:00Z", session_existed=True,
        )
        assert replay["new_turn_ids"] == frozenset()
    finally:
        sdk.close()


def test_session_prior_read_failure_fails_closed_before_committing_when_hook_active(tmp_path, monkeypatch):
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "sess_prior_fail.db"))
    try:
        proj = sdk._get_proj()
        sdk_mod._write_session_and_turns(
            proj, sdk, "r8_pf", [{"role": "user", "content": "first"}],
            now="2026-12-22T00:00:00Z", session_existed=False,
        )
        orig_g = proj.g

        class _FlakyGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "RETURN s.turn_max_index, s.turn_count, collect(t.id)" in q:
                    raise TimeoutError("graph read timed out")
                return orig_g.query(q, *a, **kw)

        monkeypatch.setattr(proj, "g", _FlakyGraph())
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        with pytest.raises(TimeoutError, match="graph read timed out"):
            sdk_mod._write_session_and_turns(
                proj, sdk, "r8_pf",
                [{"role": "user", "content": "first"}, {"role": "assistant", "content": "second"}],
                now="2026-12-22T00:00:01Z", session_existed=True,
            )
        rows = orig_g.query("MATCH (t:Point {id:'r8_pf_t1'}) RETURN t.id").result_set
        assert rows == []
    finally:
        sdk.close()


def test_lost_graph_existing_record_turn_is_not_reported_as_new(tmp_path, monkeypatch):
    from tortoise import record_read
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "lost_graph.db"), event_log_path=str(tmp_path / "log.jsonl"))
    try:
        sdk._record_tenant = ("org_1", "g_1")
        monkeypatch.setattr(
            "tortoise.record_writer.write_live_record",
            lambda *a, **kw: type("O", (), {"applied": True, "statements": 1})(),
        )
        monkeypatch.setattr(sdk_mod, "_record_turn_residue", lambda *a, **kw: [])
        monkeypatch.setattr(
            sdk_mod, "_record_prior_vectors",
            lambda *a, **kw: {"reborn_t0": record_read.PriorTurn(
                content="[user] same text", embedding=[0.1, 0.2, 0.3],
                created_at="2026-01-01T00:00:00+00:00", status="established",
            )},
        )
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        res = sdk_mod._write_session_and_turns(
            sdk._get_proj(), sdk, "reborn", [{"role": "user", "content": "same text"}],
            now="2026-12-22T00:00:00Z", turn_embs=[[0.1, 0.2, 0.3]], session_existed=False,
        )
        assert res["new_turn_ids"] == frozenset()
    finally:
        sdk.close()


def test_disabled_write_hook_performs_zero_record_row_reads_on_session_replay(tmp_path, monkeypatch):
    from tortoise import record_serve
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "no_hook_pg.db"))
    try:
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org_1", "g_1"))
        monkeypatch.setattr(sdk_mod, "_write_capture_turns", lambda *a, **kw: 0)
        read_row_spy = Mock(side_effect=AssertionError("_read_row must not be called when write hook is disabled"))
        lookup_spy = Mock(side_effect=AssertionError("_lookup_nodes_in_record must not be called when write hook is disabled"))
        batch_spy = Mock(side_effect=AssertionError("_record_prior_vectors must not be called when write hook is disabled"))
        monkeypatch.setattr(record_serve, "_read_row", read_row_spy)
        monkeypatch.setattr(sdk, "_lookup_nodes_in_record", lookup_spy)
        monkeypatch.setattr(sdk_mod, "_record_prior_vectors", batch_spy)
        ep.set_ep_write_hook(None)
        turns = [{"role": "user", "content": f"msg {i}"} for i in range(10)]
        sdk_mod._write_session_and_turns(
            sdk._get_proj(), sdk, "nohook", turns,
            now="2026-12-22T00:00:00Z", session_existed=True,
        )
        read_row_spy.assert_not_called()
        lookup_spy.assert_not_called()
        batch_spy.assert_not_called()
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
@pytest.mark.parametrize("field", ["source_turn_id", "span_start", "confidence"])
def test_extracted_claim_zero_valued_metadata_is_authorized(tmp_path, monkeypatch, mode, field):
    from tests.test_capture_session import CONV, _extract_with_payload

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    claim = {
        "id": "pt_zero", "content": "ordinary claim", "pointKind": "statement",
        "quote": "ordinary", "source_turn_id": 0, "span_start": 0, "span_end": 8, "confidence": 0,
    }
    payload = {"entities": [], "events": [], "points": [claim], "operators": []}
    monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(payload, []))
    sdk = http.TortoiseSDK(db_path=str(tmp_path / f"extract_zero_{mode}_{field}.db"))
    try:
        write = Mock(side_effect=AssertionError("zero-valued claim metadata must be authorized"))
        monkeypatch.setattr(sdk, "_create_point", write)
        ep.set_ep_write_hook(lambda e: {"action": "deny"} if field in (e["content"] or "") else None)
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._extract_session_v2(CONV, "session_zero", "2026-12-22T00:00:00Z", extract_mode=mode)
        write.assert_not_called()
    finally:
        sdk.close()


@pytest.mark.usefixtures("loaded_packs")
@pytest.mark.parametrize("field", ["source", "machine_id", "model"])
def test_session_metadata_fields_are_authorized(sb, monkeypatch, field):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    ep.set_ep_write_hook(lambda e: {"action": "deny"} if "REVIEWME" in (e["content"] or "") else None)
    resp = client.post("/v1/sessions", json={
        "session_id": f"sess_meta_{field}",
        "conversation": [{"role": "user", "content": "ordinary turn"}],
        field: "REVIEWME",
    })
    assert resp.status_code == 403, resp.text


def test_checkpoint_agent_name_is_authorized(tmp_path, monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "chk_agent.db"))
    try:
        ep.set_ep_write_hook(lambda e: {"action": "deny"} if "REVIEWME" in (e["content"] or "") else None)
        with pytest.raises(ep.EPWriteDeniedError):
            sdk._checkpoint([{"content": "ordinary checkpoint"}], agent_name="REVIEWME")
    finally:
        sdk.close()


def test_record_persisted_turn_notified_before_redaction_count_timeout(tmp_path, monkeypatch):
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "late_redaction.db"), event_log_path=str(tmp_path / "late.jsonl"))
    try:
        sdk._record_tenant = ("org_1", "g_1")
        monkeypatch.setattr(
            "tortoise.record_writer.write_live_record",
            lambda *a, **kw: type("O", (), {"applied": True, "statements": 1})(),
        )
        monkeypatch.setattr(sdk_mod, "_record_turn_residue", lambda *a, **kw: [])
        monkeypatch.setattr(sdk_mod, "_record_prior_vectors", lambda *a, **kw: {})
        proj = sdk._get_proj()
        orig_g = proj.g

        class _RedactionTimeoutGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "capture_redactions" in q:
                    raise TimeoutError("redaction write timed out")
                return orig_g.query(q, *a, **kw)

        monkeypatch.setattr(proj, "g", _RedactionTimeoutGraph())
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        persisted = []
        with pytest.raises(TimeoutError, match="redaction write timed out"):
            sdk_mod._write_session_and_turns(
                proj, sdk, "late", [{"role": "user", "content": "hello"}],
                now="2026-12-22T00:00:00Z", turn_embs=[[0.1, 0.2, 0.3]],
                session_existed=False,
                on_turn_persisted=lambda idx, pid, txt: persisted.append((idx, pid, txt)),
            )
        assert [pid for _, pid, _ in persisted] == ["late_t0"]
    finally:
        sdk.close()


def test_record_prior_failure_leaves_no_orphan_session_journal_entry(tmp_path, monkeypatch):
    from tortoise import sdk as sdk_mod

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    log_path = tmp_path / "orphan_check.jsonl"
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "orphan_check.db"), event_log_path=str(log_path))
    try:
        sdk._record_tenant = ("org_1", "g_1")
        monkeypatch.setattr(sdk_mod, "_record_prior_vectors", lambda *a, **kw: None)
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        with pytest.raises(RuntimeError, match="Cannot determine prior record turns"):
            sdk_mod._write_session_and_turns(
                sdk._get_proj(), sdk, "no_orphan", [{"role": "user", "content": "hello"}],
                now="2026-12-22T00:00:00Z", session_existed=False,
            )
        assert not log_path.exists() or "SessionRecorded" not in log_path.read_text()
    finally:
        sdk.close()


def test_mcp_create_entity_point_and_diary_are_governed_and_dedup_silent(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "mcp_entity.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())

        ep.set_ep_write_hook(lambda e: {"action": "deny"})
        denied_pt = mcp.tortoise_create_entity(type="point", name="secret claim")
        denied_diary = mcp.tortoise_create_entity(type="diary", name="secret diary", props={"authoredBy": "agent-1"})
        assert denied_pt["status"] == 403
        assert denied_diary["status"] == 403
        assert sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0

        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        created = mcp.tortoise_create_entity(type="point", name="allowed claim")
        created_id = created["node"]["id"]
        assert [e["item_id"] for e in events if e["event"] == "item_written"] == [created_id]

        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s2"})[1])
        deduped = mcp.tortoise_create_entity(type="point", name="allowed claim")
        assert deduped["node"]["id"] == created_id
        assert [e["event"] for e in events] == ["pre_write"]
    finally:
        sdk.close()


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat tool handler retired")
def test_repeated_write_question_does_not_re_report_existing_option_ids(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "repeat_q.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())

        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "one"})[1])
        first = mcp.tortoise_write_question(options=["Choice A", "Choice B"], evidence=[])
        first_written = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert set(first_written) == set(first["option_ids"]) | {first["decision_id"]}

        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "two"})[1])
        second = mcp.tortoise_write_question(options=["Choice A", "Choice B"], evidence=[])
        assert second["option_ids"] == first["option_ids"]
        second_written = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert second_written == [second["decision_id"]]
    finally:
        sdk.close()


def test_mine_conversation_authorizes_source_id_and_participants():
    from tortoise import mcp_server as mcp

    seen = []
    ep.set_ep_write_hook(lambda e: (seen.append(e["content"]), {"action": "deny"} if "REVIEWME" in (e["content"] or "") else {"action": "allow", "scope_id": "s1"})[1])
    with pytest.raises(ep.EPWriteDeniedError):
        mcp._governed_mcp_write(Mock(), "mine_conversation", ("Alice: ordinary sentence.", "src-REVIEWME"), {})
    with pytest.raises(ep.EPWriteDeniedError):
        mcp._governed_mcp_write(Mock(), "mine_conversation", ("Alice: ordinary sentence.", "src-ok"), {"participants": ["REVIEWME"]})


@pytest.mark.usefixtures("loaded_packs")
@pytest.mark.parametrize(("extra_body", "needle"), [
    ({"session_id": "sess_REVIEWME"}, "REVIEWME"),
    ({"session_id": "sess_zero_ts", "client_captured_at": 0}, "client_captured_at"),
])
def test_session_preflight_authorizes_session_id_and_zero_client_captured_at(sb, monkeypatch, extra_body, needle):  # noqa: F811
    client, _ = sb
    monkeypatch.setitem(http.app.dependency_overrides, http.get_current_org, lambda: _credential())
    ep.set_ep_write_hook(lambda e: {"action": "deny"} if needle in (e["content"] or "") else None)
    resp = client.post("/v1/sessions", json={
        "conversation": [{"role": "user", "content": "ordinary turn"}],
        **extra_body,
    })
    assert resp.status_code == 403, resp.text


def test_mcp_create_entity_notifies_before_post_commit_edge_failure_and_skips_quarantine_onboarding(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "mcp_entity_edge.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        observe = Mock()
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", observe)

        # 1. Quarantined point must NOT advance onboarding.
        ep.set_ep_write_hook(lambda e: QUARANTINE)
        quarantined = mcp.tortoise_create_entity(type="point", name="hold me")
        assert quarantined["status"] == "quarantined"
        observe.assert_not_called()

        # 2. Seed an existing point for event aboutPoint wiring, then fail post-commit edges.
        ep.set_ep_write_hook(None)
        pt = sdk._create_point("statement", "Existing claim")
        proj = sdk._get_proj()
        orig_link = proj._link_source

        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("link_source boom")))
        doc_res = mcp.tortoise_create_entity(
            type="document", name="Spec Doc",
            props={"documentKind": "report", "url": "https://example.com/r11", "extractedFrom": "session:r11"},
        )
        assert isinstance(doc_res, mcp._SafeError) and "link_source boom" in str(doc_res)
        assert len([e["item_id"] for e in events if e["event"] == "item_written"]) == 1

        events.clear()
        monkeypatch.setattr(proj, "create_about_edge", Mock(side_effect=RuntimeError("about_edge boom")))
        ev_res = mcp.tortoise_create_entity(
            type="event", name="R11 Meeting", props={"eventKind": "meeting", "aboutPoint": pt["id"]},
        )
        assert isinstance(ev_res, mcp._SafeError) and "about_edge boom" in str(ev_res)
        assert len([e["item_id"] for e in events if e["event"] == "item_written"]) == 1

        # 3. Point extractedFrom edge failure still reports committed point ID before retry folds.
        events.clear()
        monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("edge boom")))
        pt_err = mcp.tortoise_create_entity(
            type="point", name="r12 stored", props={"extractedFrom": "session:r12"},
        )
        assert isinstance(pt_err, mcp._SafeError) and "edge boom" in str(pt_err)
        written_ids = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert len(written_ids) == 1
        monkeypatch.setattr(proj, "_link_source", orig_link)
        events.clear()
        retry = mcp.tortoise_create_entity(
            type="point", name="r12 stored", props={"extractedFrom": "session:r12"},
        )
        assert retry["node"]["id"] == written_ids[0]
        assert [e["event"] for e in events] == ["pre_write"]
    finally:
        sdk.close()


@pytest.mark.asyncio
@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat tool handler retired")
async def test_retired_mcp_point_and_diary_shims_enforce_write_hook(tmp_path, monkeypatch):
    import json as _json

    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "retired_shims.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        observe = Mock()
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", observe)

        async def _call_shim(name, args):
            res = await mcp._RETIRED_SHIMS[name].run(args)
            return _json.loads(res.content[0].text)

        # Quarantine: neither point nor diary persists, and onboarding is NOT called.
        ep.set_ep_write_hook(lambda e: QUARANTINE)
        q_pt = await _call_shim("tortoise_create_point", {"kind": "statement", "content": "legacy claim"})
        q_diary = await _call_shim("tortoise_diary_write", {"agent_name": "user", "entry": "legacy diary"})
        assert q_pt["status"] == "quarantined"
        assert q_diary["status"] == "quarantined"
        observe.assert_not_called()
        assert sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0

        # Deny: both refuse with 403 and zero persisted rows.
        ep.set_ep_write_hook(lambda e: {"action": "deny"})
        d_pt = await _call_shim("tortoise_create_point", {"kind": "statement", "content": "denied claim"})
        d_diary = await _call_shim("tortoise_diary_write", {"agent_name": "user", "entry": "denied diary"})
        assert d_pt["status"] == 403
        assert d_diary["status"] == 403
        assert sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0

        # Allow: both persist and emit exactly one item_written each; deduped retry stays silent.
        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        ok_pt = await _call_shim("tortoise_create_point", {"kind": "statement", "content": "allowed legacy"})
        ok_diary = await _call_shim("tortoise_diary_write", {"agent_name": "user", "entry": "allowed diary"})
        assert [e["item_id"] for e in events if e["event"] == "item_written"] == [ok_pt["id"], ok_diary["id"]]

        events.clear()
        dup_pt = await _call_shim("tortoise_create_point", {"kind": "statement", "content": "allowed legacy"})
        assert dup_pt["id"] == ok_pt["id"]
        assert [e["event"] for e in events] == ["pre_write"]

        # Retired subject & object shims: second call resolves existing ID and does NOT re-report under a new scope.
        for shim_name, args in (
            ("tortoise_create_object", {"name": "Shared Widget", "objectKind": "core:goal"}),
            ("tortoise_create_subject", {"name": "Alice Tester", "subjectKind": "person"}),
        ):
            events.clear()
            ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "one"})[1])
            first = await _call_shim(shim_name, args)
            assert [e["item_id"] for e in events if e["event"] == "item_written"] == [first["id"]]

            events.clear()
            ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "two"})[1])
            second = await _call_shim(shim_name, args)
            assert second["id"] == first["id"]
            assert [e["event"] for e in events] == ["pre_write"]

        # Retired document shim: _link_source failure still emits item_written for the persisted document.
        proj = sdk._get_proj()
        orig_link = proj._link_source
        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("doc link boom")))
        doc_err = await _call_shim(
            "tortoise_create_document",
            {"title": "Legacy Spec", "documentKind": "report", "props": {"extractedFrom": "session:r13"}},
        )
        assert "doc link boom" in str(doc_err)
        assert len([e["item_id"] for e in events if e["event"] == "item_written"]) == 1
        monkeypatch.setattr(proj, "_link_source", orig_link)
    finally:
        sdk.close()


def test_bundle_ingest_and_journaled_point_notify_before_downstream_failure(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    log_path = tmp_path / "r13_journal.jsonl"
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "r13_bundle.db"), event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()
        orig_link = proj._link_source
        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])

        # 1. Bundle ingest: _link_source fails AFTER point creation; committed ID is still reported.
        monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("bundle link boom")))
        with pytest.raises(RuntimeError, match="bundle link boom"):
            sdk._ingest({"points": [{"content": "r13 bundle claim", "kind": "statement", "extractedFrom": "session:r13"}]})
        written = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert len(written) == 1
        monkeypatch.setattr(proj, "_link_source", orig_link)

        # 2. Journaled MCP point: graph CREATE fails AFTER PointAdded lands in JSONL; ID is still reported.
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())
        orig_g = proj.g

        class _FailCreateGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "CREATE (n:Point" in q:
                    raise RuntimeError("graph create boom")
                return orig_g.query(q, *a, **kw)

        monkeypatch.setattr(proj, "g", _FailCreateGraph())
        events.clear()
        res = mcp.tortoise_create_entity(type="point", name="r13 journaled only")
        assert isinstance(res, mcp._SafeError) and "graph create boom" in str(res)
        assert "PointAdded" in log_path.read_text()
        assert len([e["item_id"] for e in events if e["event"] == "item_written"]) == 1
    finally:
        sdk.close()


def test_r14_extraction_commit_checkpoint_and_mining_notify_at_persistence_boundary(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tests.test_capture_session import _extract_with_payload
    from tortoise.api import EventAPI
    from tortoise.log import EventLog
    from tortoise.mining import ConversationMiner

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    log_path = tmp_path / "r14_journal.jsonl"
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "r14.db"), event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()
        orig_link = proj._link_source
        events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])

        # 1. Document extraction: _link_source fails AFTER point creation; retry folds without re-emitting.
        extract_payload = {
            "entities": [], "events": [], "operators": [],
            "points": [{"id": "pt_r14_doc", "pointKind": "statement", "content": "r14 doc claim"}],
        }
        monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(extract_payload, []))
        monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("extract link boom")))
        failed_doc = sdk.ingest_knowledge(text="body")
        assert failed_doc["status"] == "failed"
        assert "extract link boom" in failed_doc["failed_sections"][0]
        assert [(e["event"], e["item_id"], e["target_scope_id"]) for e in events if e["event"] == "item_written"] == [
            ("item_written", "pt_r14_doc", "s1"),
        ]
        monkeypatch.setattr(proj, "_link_source", orig_link)
        events.clear()
        sdk.ingest_knowledge(text="body")
        assert [e for e in events if e["event"] == "item_written"] == []

        # 2. Session commit (plain AND supersede): _link_source fails AFTER point creation; item_written still fires.
        for action, pid, content in (
            ("create", "pt_r14_commit_plain", "r14 commit plain"),
            ("supersede", "pt_r14_commit_sup", "r14 commit sup"),
        ):
            events.clear()
            pr = SimpleNamespace(
                action=action, existing_id="pt_prior", supersede_id=pid,
                point=SimpleNamespace(
                    id=pid, pointKind="statement", content=content, status="live",
                    confidence=0.9, c_cal=0.9, quote="", tier=None, search_keys=[],
                    source_turn_id=None, span_start=None, span_end=None,
                    source_ref="session:r14", when="", mentions=[],
                ),
            )
            plan = SimpleNamespace(
                reconcile=SimpleNamespace(
                    net_new=1, points=[pr], entities=[], sources=[], events=[],
                    operators=[], supersessions=[], conflicts=[],
                ),
            )
            payload = SimpleNamespace(
                session_id="s_r14", client_commit_id=f"cc_{pid}", captured_at="2026-12-22T00:00:00Z",
                summary="", story_arc="", provenance_refs=[], sources=[], entities=[],
                points=[pr.point], events=[], operators=[], supersessions=[], conflicts=[],
                extractor=SimpleNamespace(model="m", prompt_version="1"),
            )
            monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("commit link boom")))
            with pytest.raises(RuntimeError, match="commit link boom"):
                http._execute_commit_writes(sdk, payload, plan, point_scopes={pid: "s1"})
            assert [(e["event"], e["item_id"], e["target_scope_id"]) for e in events if e["event"] == "item_written"] == [
                ("item_written", pid, "s1"),
            ]
            monkeypatch.setattr(proj, "_link_source", orig_link)

        # 3. Checkpoint: graph CREATE fails AFTER PointAdded lands in JSONL; item_written still fires.
        orig_g = proj.g

        class _FailCreateGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "CREATE (n:Point" in q:
                    raise RuntimeError("checkpoint graph boom")
                return orig_g.query(q, *a, **kw)

        monkeypatch.setattr(proj, "g", _FailCreateGraph())
        events.clear()
        with pytest.raises(RuntimeError, match="checkpoint graph boom"):
            sdk._checkpoint([{"content": "r14 checkpoint claim"}])
        assert "r14 checkpoint claim" in log_path.read_text()
        assert len([e["item_id"] for e in events if e["event"] == "item_written"]) == 1
        monkeypatch.setattr(proj, "g", orig_g)

        # 4. Transcript mining: projection.apply fails AFTER EventRecorded lands in JSONL;
        #    the transcript reporter fires immediately, and retry does NOT re-emit.
        mine_log = EventLog(str(tmp_path / "r14_mine.jsonl"))
        mine_proj = Mock()
        mine_proj.g.query.return_value.result_set = []
        mine_proj.apply.side_effect = RuntimeError("mine proj boom")
        api = EventAPI(mine_log, initiated_by="extractor", projection=mine_proj)
        extractor = Mock()
        extractor.run.return_value = {"points": [], "operators": []}
        miner = ConversationMiner()
        monkeypatch.setattr(miner, "_make_extractor", lambda: extractor)
        monkeypatch.setattr(
            miner, "_derive_events",
            lambda *a, **kw: [{"eventId": "meeting-r14", "eventKind": "meeting", "subject": "a", "object": "b"}],
        )
        mined_ids: list[str] = []
        events.clear()
        with pytest.raises(RuntimeError, match="mine proj boom"):
            miner.mine(
                "user: hello", source_id="src-r14", api=api,
                extract_entities=False, on_point_written=mined_ids.append,
            )
        assert not mined_ids
        assert _reports(events) == [("meeting-r14", "user: hello", "s1")]
        assert "meeting-r14" in (tmp_path / "r14_mine.jsonl").read_text()

        # Retry after projection recovers: already journaled, must NOT re-emit.
        mine_proj.apply.side_effect = None
        events.clear()
        miner.mine(
            "user: hello", source_id="src-r14", api=api,
            extract_entities=False, on_point_written=mined_ids.append,
        )
        assert not mined_ids and not _reports(events)
    finally:
        sdk.close()


def test_r15_document_repair_event_echo_and_scratch_mining_persistence(tmp_path, monkeypatch):
    from tests.test_capture_session import _extract_with_payload
    from tortoise import mcp_server as mcp
    from tortoise.mining import ConversationMiner

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    log_path = tmp_path / "r15_journal.jsonl"
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "r15.db"), event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()
        orig_g = proj.g

        class _FailCreateGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "CREATE (n:Point" in q:
                    raise RuntimeError("r15 graph create boom")
                return orig_g.query(q, *a, **kw)

        # 1. Document retry after failed graph CREATE: preserves first-write scope & repairs graph without duplicate PointAdded.
        extract_payload = {
            "entities": [], "events": [], "operators": [],
            "points": [{"id": "pt_r15_doc", "pointKind": "statement", "content": "r15 doc claim"}],
        }
        monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(extract_payload, []))
        events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s0"})[1])
        monkeypatch.setattr(proj, "g", _FailCreateGraph())
        first_doc = sdk.ingest_knowledge(text="r15 body")
        assert first_doc["status"] == "failed"
        assert [(e["item_id"], e["target_scope_id"]) for e in events if e["event"] == "item_written"] == [
            ("pt_r15_doc", "s0"),
        ]
        assert log_path.read_text().count('"pt_r15_doc"') == 1

        monkeypatch.setattr(proj, "g", orig_g)
        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        retry_doc = sdk.ingest_knowledge(text="r15 body")
        assert retry_doc["status"] != "failed"
        assert [e for e in events if e["event"] == "item_written"] == []
        assert log_path.read_text().count('"pt_r15_doc"') == 1
        assert proj.g.query("MATCH (n:Point {id: 'pt_r15_doc'}) RETURN count(n)").result_set[0][0] == 1

        # 2. MCP event creation: post-commit _get_entity failure still emits item_written once.
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())
        events.clear()
        orig_get_entity = sdk._get_entity
        monkeypatch.setattr(sdk, "_get_entity", Mock(side_effect=RuntimeError("echo failed")))
        ev_err = mcp.tortoise_create_entity(type="event", name="Echo probe", props={"eventKind": "meeting"})
        assert isinstance(ev_err, mcp._SafeError) and "echo failed" in str(ev_err)
        ev_rows = proj.g.query("MATCH (e:Event {name: 'Echo probe'}) RETURN e.eventId").result_set
        assert len(ev_rows) == 1
        assert [e["item_id"] for e in events if e["event"] == "item_written"] == [ev_rows[0][0]]
        monkeypatch.setattr(sdk, "_get_entity", orig_get_entity)
    finally:
        sdk.close()

    # 3. Stdio mining with no journal (non-durable scratch log): projection failure before write emits ZERO item_written.
    scratch_sdk = http.TortoiseSDK(db_path=str(tmp_path / "r15_scratch.db"))
    try:
        scratch_proj = scratch_sdk._get_proj()
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: scratch_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
        monkeypatch.setattr(scratch_proj, "apply", Mock(side_effect=RuntimeError("scratch proj boom")))
        extractor = Mock()
        extractor.run.return_value = {"points": [], "operators": []}
        monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: extractor)
        monkeypatch.setattr(
            ConversationMiner, "_derive_events",
            lambda *a, **kw: [{"eventId": "meeting-scratch15", "eventKind": "meeting", "subject": "a", "object": "b"}],
        )
        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        for _ in range(2):
            res = mcp.tortoise_mine_conversations(
                transcript="user: hello", source_id="scratch15",
                extract_entities=False, content_dedup=False,
            )
            assert isinstance(res, mcp._SafeError) and "scratch proj boom" in str(res)
        assert [e for e in events if e["event"] == "item_written"] == []
    finally:
        scratch_sdk.close()


def test_r16_record_repair_conflict_revision_overcap_explicit_id_and_scratch_points(tmp_path, monkeypatch):
    from tests.test_capture_session import _extract_with_payload
    from tortoise import mcp_server as mcp
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance
    from tortoise.mining import ConversationMiner

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    log_path = tmp_path / "r16_journal.jsonl"
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "r16.db"), event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()
        orig_g = proj.g

        class _FailCreateGraph:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "CREATE (n:Point" in q:
                    raise RuntimeError("r16 graph create boom")
                return orig_g.query(q, *a, **kw)

        # 1. Conflicting content under same explicit ID after failed graph CREATE must be refused without mutating graph.
        extract_payload = {
            "entities": [], "events": [], "operators": [],
            "points": [{"id": "pt_r16_conflict", "pointKind": "statement", "content": "original claim"}],
        }
        monkeypatch.setattr("tortoise.extractor_v2.extract_session_v2", _extract_with_payload(extract_payload, []))
        events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s0"})[1])
        monkeypatch.setattr(proj, "g", _FailCreateGraph())
        assert sdk.ingest_knowledge(text="r16 conflict")["status"] == "failed"

        monkeypatch.setattr(proj, "g", orig_g)
        extract_payload["points"][0]["content"] = "changed on retry"
        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        conflict_doc = sdk.ingest_knowledge(text="r16 conflict")
        assert conflict_doc["status"] == "failed"
        assert proj.g.query("MATCH (n:Point {id: 'pt_r16_conflict'}) RETURN n.content").result_set == []
        assert [e for e in events if e["event"] == "item_written"] == []

        # 2. Resubmitting old content after PointRevised creates a new claim instead of folding onto the edited point.
        ep.set_ep_write_hook(None)
        edited = sdk._create_point("statement", "A blue house")
        sdk._update_point(edited["id"], content="An orange truck")
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())
        events.clear()
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        resub = mcp.tortoise_create_entity(type="point", name="A blue house")
        assert resub["node"]["id"] != edited["id"]
        assert [e["item_id"] for e in events if e["event"] == "item_written"] == [resub["node"]["id"]]
        assert proj.g.query("MATCH (p:Point) WHERE p.content IN ['A blue house', 'An orange truck'] RETURN count(p)").result_set[0][0] == 2

        # 3. Over-cap explicit-ID retry returns the committed ID in BOTH id and folded_into.
        denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
        with cache_fold_denial_scope(denial):
            first_oc = sdk._create_point("statement", "Fold while over cap", id="pt_r16_oc", dedup=True)
            second_oc = sdk._create_point("statement", "Fold while over cap", id="pt_r16_oc", dedup=True)
        assert second_oc["id"] == first_oc["id"] == "pt_r16_oc"
        assert second_oc["folded_into"] == "pt_r16_oc"

        # 4. Omitting dedup with distinct explicit IDs keeps both distinct points even with hook active.
        p_a = sdk._create_point("statement", "Same text r16", id="s1_t9")
        p_b = sdk._create_point("statement", "Same text r16", id="pt_real")
        assert p_a["id"] == "s1_t9"
        assert p_b["id"] == "pt_real"
        assert not p_b.get("folded_into")
        assert proj.g.query("MATCH (p:Point) WHERE p.id IN ['s1_t9', 'pt_real'] RETURN count(p)").result_set[0][0] == 2

        # 5. Deleted point is never resurrected as live on resubmission with dedup=True.
        del_pt = sdk._create_point("statement", "Deletable claim r17", quote="old quote")
        sdk._delete_point(del_pt["id"])
        events.clear()
        recreated = sdk._create_point("statement", "Deletable claim r17", dedup=True, quote="new quote")
        assert recreated["id"] != del_pt["id"]
        assert recreated.get("quote") == "new quote"
        assert not recreated.get("folded_into")

        # 6. Explicit-ID conflict runs BEFORE graph fold so another point with matching content is not mutated.
        with cache_fold_denial_scope(denial):
            sdk._create_point("statement", "Original claim r17", id="pt_r17_a", dedup=True)
        pt_b = sdk._create_point("statement", "Different claim r17", id="pt_r17_b", quote="before")
        with pytest.raises(ValueError, match="already exists in record"):
            sdk._create_point("statement", "Different claim r17", id="pt_r17_a", dedup=True, quote="after")
        assert sdk._get_point(pt_b["id"])["quote"] == "before"

        # 7. Bundle ingest counts explicit-ID record repair as deduped, not created.
        with cache_fold_denial_scope(denial):
            sdk._create_point("statement", "Grape r17", id="pt_r17_grape", quote="first")
        bundle_res = sdk._ingest(
            {"points": [{"id": "pt_r17_grape", "kind": "statement", "content": "Grape r17", "quote": "second"}]},
            granularity="granular",
        )
        assert bundle_res["created"]["points"] == 0
        assert bundle_res["deduped"]["points"] == 1
        assert bundle_res["results"][0]["deduped"] is True
        assert sdk._get_point("pt_r17_grape")["quote"] == "first"
    finally:
        sdk.close()

    # 8. Scratch mining where extractor calls real api.add_point:
    #    - projection.apply failure emits ZERO item_written
    #    - successful projection.apply emits item_written WITHOUT needing a post-hoc graph query
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    scratch_sdk = http.TortoiseSDK(db_path=str(scratch_dir / "r16_scratch_pts.db"))
    try:
        scratch_proj = scratch_sdk._get_proj()
        orig_apply = scratch_proj.apply
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: scratch_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
        monkeypatch.setattr(scratch_proj, "apply", Mock(side_effect=RuntimeError("scratch pt boom")))

        class _RealPointExtractor:
            def run(self, transcript, source_id, api):
                api.add_point("Scratch claim", provenance(source_id, [0, 13], "Scratch claim"), pointKind="statement")
                return {"points": [], "operators": []}

        monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: _RealPointExtractor())
        events = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        res = mcp.tortoise_mine_conversations(
            transcript="Scratch claim", source_id="scratch16",
            extract_entities=False, content_dedup=False,
        )
        assert isinstance(res, mcp._SafeError) and "scratch pt boom" in str(res)
        assert scratch_proj.g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0
        assert [e for e in events if e["event"] == "item_written"] == []

        # Now let projection.apply succeed while any post-hoc MATCH (p:Point) WHERE p.id IN query would time out.
        monkeypatch.setattr(scratch_proj, "apply", orig_apply)
        orig_g = scratch_proj.g

        class _TimeoutPointLookup:
            def __getattr__(self, name):
                return getattr(orig_g, name)

            def query(self, q, *a, **kw):
                if "MATCH (p:Point) WHERE p.id IN" in q:
                    raise TimeoutError("read timeout")
                return orig_g.query(q, *a, **kw)

        monkeypatch.setattr(scratch_proj, "g", _TimeoutPointLookup())
        events.clear()
        ok_res = mcp.tortoise_mine_conversations(
            transcript="Scratch claim", source_id="scratch17",
            extract_entities=False, content_dedup=False,
        )
        assert not isinstance(ok_res, mcp._SafeError)
        persisted_pids = [r[0] for r in orig_g.query("MATCH (p:Point) RETURN p.id").result_set]
        assert len(persisted_pids) == 1
        notified_ids = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert persisted_pids[0] in notified_ids
    finally:
        scratch_sdk.close()


def test_r18_concurrent_scratch_miners_directory_mining_overcap_keys_and_cleanup(tmp_path, monkeypatch):
    import threading

    from tortoise import live_write as _lw
    from tortoise import mcp_server as mcp
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance
    from tortoise.mining import ConversationMiner

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)

    # 1. Over-cap keyed sequence + unkeyed no-ID over-cap retries (direct SDK AND MCP).
    oc_dir = tmp_path / "oc"
    oc_dir.mkdir()
    oc_log = oc_dir / "oc.jsonl"
    oc_sdk = http.TortoiseSDK(db_path=str(oc_dir / "oc.db"), event_log_path=str(oc_log))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: oc_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "http"))
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", Mock())
        events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
        with cache_fold_denial_scope(denial):
            blue = oc_sdk._create_point("statement", "Blue is best", key="blue", dedup=True)
            red = oc_sdk._create_point("statement", "Red is best", key="red", dedup=True)
            third = oc_sdk._create_point("statement", "Red is best", key="blue", dedup=True)
        assert third["id"] == blue["id"]
        assert third["folded_into"] == blue["id"]
        assert third["content"] == "Blue is best"
        assert red["id"] != blue["id"]

        # Unkeyed no-ID over-cap retries via SDK AND MCP produce one ID and one item_written.
        events.clear()
        with cache_fold_denial_scope(denial):
            m1 = mcp.tortoise_create_entity(type="point", name="Fold no-id over cap")
            m2 = mcp.tortoise_create_entity(type="point", name="Fold no-id over cap")
        assert m2["node"]["id"] == m1["node"]["id"]
        assert [e["item_id"] for e in events if e["event"] == "item_written"] == [m1["node"]["id"]]
    finally:
        oc_sdk.close()

    # 2. Directory mining (both tortoise_mine_knowledge_from_directory and corpus_dir shim) honors deny-all hook.
    for mode in ("directory", "corpus_dir"):
        dir_root = tmp_path / f"dir_{mode}"
        corpus = dir_root / "corpus"
        corpus.mkdir(parents=True)
        (corpus / "session1.md").write_text(
            "Alice: This is a restricted transcript.\nBob: This is restricted.\n",
            encoding="utf-8",
        )
        d_sdk = http.TortoiseSDK(db_path=str(dir_root / "dir.db"))
        try:
            monkeypatch.setattr(mcp, "_get_org_sdk", lambda _s=d_sdk: _s)
            monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
            monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
            hook_calls: list[dict] = []
            ep.set_ep_write_hook(lambda e, _hc=hook_calls: (_hc.append(e), {"action": "deny", "reason": "denied"})[1])
            if mode == "directory":
                res = mcp.tortoise_mine_knowledge_from_directory(str(corpus), extract_entities=False)
            else:
                res = mcp.tortoise_mine_conversations(corpus_dir=str(corpus), extract_entities=False)
            assert isinstance(res, mcp._SafeError) and res.get("status") == 403
            assert any(e["event"] == "pre_write" for e in hook_calls)
            assert d_sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0
            assert d_sdk._get_proj().g.query("MATCH (e:Event) RETURN count(e)").result_set[0][0] == 0
        finally:
            d_sdk.close()

    # 3. Overlapping scratch miners in concurrent threads isolate notifications per caller scope,
    #    skipped cache-denied scratch event folds emit zero item_written, and init failure leaves no leak.
    conc_dir = tmp_path / "conc"
    conc_dir.mkdir()
    c_sdk = http.TortoiseSDK(db_path=str(conc_dir / "conc.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: c_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))

        a_entered = threading.Event()
        b_done = threading.Event()

        class _CoordinatedExtractor:
            def run(self, transcript, source_id, api):
                if source_id == "srcA":
                    api.add_point("Claim from A", provenance(source_id, [0, 12], "Claim from A"), pointKind="statement")
                    a_entered.set()
                    assert b_done.wait(timeout=5)
                else:
                    api.add_point("Claim from B", provenance(source_id, [0, 12], "Claim from B"), pointKind="statement")
                return {"points": [], "operators": []}

        monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: _CoordinatedExtractor())
        scope_events: list[tuple[str | None, str | None]] = []
        ep.set_ep_write_hook(
            lambda e: (
                scope_events.append((e.get("target_scope_id"), e.get("item_id"))) if e["event"] == "item_written" else None,
                {
                    "action": "allow",
                    "scope_id": (
                        "scopeA"
                        if ("srcA" in (e.get("content") or "") or "Claim from A" in (e.get("content") or ""))
                        else "scopeB"
                    ),
                },
            )[1],
        )
        t_a = threading.Thread(
            target=mcp.tortoise_mine_conversations,
            kwargs={"transcript": "Claim from A", "source_id": "srcA", "extract_entities": False, "content_dedup": False},
        )
        t_a.start()
        assert a_entered.wait(timeout=5)
        mcp.tortoise_mine_conversations(
            transcript="Claim from B", source_id="srcB", extract_entities=False, content_dedup=False,
        )
        b_done.set()
        t_a.join(timeout=10)
        assert not t_a.is_alive()
        rows = c_sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
        id_by_content = {r[1]: r[0] for r in rows}
        assert ("scopeA", id_by_content["Claim from A"]) in scope_events
        assert ("scopeB", id_by_content["Claim from B"]) in scope_events
        assert ("scopeA", id_by_content["Claim from B"]) not in scope_events
        assert ("scopeB", id_by_content["Claim from A"]) not in scope_events

        # Skipped scratch event fold under CacheFoldDenial emits ZERO item_written.
        empty_ext = Mock()
        empty_ext.run.return_value = {"points": [], "operators": []}
        monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: empty_ext)
        monkeypatch.setattr(
            ConversationMiner, "_derive_events",
            lambda *a, **kw: [{"eventId": "meeting-scratch18", "eventKind": "meeting", "subject": "a", "object": "b"}],
        )
        denied_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (denied_events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            mcp.tortoise_mine_conversations(
                transcript="user: hello", source_id="scratch18",
                extract_entities=False, content_dedup=False,
            )
        assert [e for e in denied_events if e["event"] == "item_written"] == []

        # Extractor initialization failure leaves no observer leaked.
        monkeypatch.setattr(ConversationMiner, "_make_extractor", Mock(side_effect=RuntimeError("init boom")))
        init_err = mcp.tortoise_mine_conversations(
            transcript="user: hello", source_id="initfail18",
            extract_entities=False, content_dedup=False,
        )
        assert isinstance(init_err, mcp._SafeError) and "init boom" in str(init_err)
        assert _lw._CACHE_FOLD_OBSERVER.get() is None
    finally:
        c_sdk.close()


def test_r19_key_over_graph_content_snapshot_toctou_partial_dir_reentrant_and_zero_session(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance
    from tortoise.mining import ConversationMiner

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setattr("tortoise.embeddings.encode_batch_for_store", lambda texts, *a, **kw: [None for _ in texts])
    monkeypatch.setattr(http.TortoiseSDK, "_session_embedding", lambda *a, **kw: None)
    k_dir = tmp_path / "r19_key"
    k_dir.mkdir()
    k_sdk = http.TortoiseSDK(db_path=str(k_dir / "k.db"), event_log_path=str(k_dir / "k.jsonl"))
    try:
        # Seed Subject, Object, and Event into the same JSONL journal (mixed journal).
        k_sdk._create_subject("Alice")
        k_sdk._create_object("Plan")
        k_sdk._create_event("Meet", "meeting")
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        red = k_sdk._create_point("statement", "Red is best", key="red", dedup=True)
        denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
        with cache_fold_denial_scope(denial):
            blue = k_sdk._create_point("statement", "Blue is best", key="blue", dedup=True)
            third = k_sdk._create_point("statement", "Red is best", key="blue", dedup=True)
            padded = k_sdk._create_point("statement", "Red is best", key="  blue  ", dedup=True)
            tab_pt = k_sdk._create_point("statement", "Tab claim", key="\ttabkey\t", dedup=True)
            tab_hit = k_sdk._create_point("statement", "Tab other", key="tabkey", dedup=True)
        assert third["id"] == blue["id"] != red["id"]
        assert third["folded_into"] == blue["id"]
        assert padded["id"] == blue["id"] != red["id"]
        assert padded["folded_into"] == blue["id"]
        assert tab_hit["id"] == tab_pt["id"]
        assert tab_hit["folded_into"] == tab_pt["id"]

        # NBSP-padded key stays distinct from plain key under JSONL over-cap dedup (two IDs + two notifications).
        nbsp_events: list[dict] = []
        ep.set_ep_write_hook(
            lambda e: (
                nbsp_events.append(e),
                {"action": "allow", "scope_id": "s1" if "NBSP claim" in (e.get("content") or "") else "s2"},
            )[1],
        )
        with cache_fold_denial_scope(denial):
            with ep.bind_ep_point_writer("NBSP claim", "s1"):
                n1 = k_sdk._create_point("statement", "NBSP claim", key="\u00a0nkey\u00a0", dedup=True)
            with ep.bind_ep_point_writer("Plain claim", "s2"):
                n2 = k_sdk._create_point("statement", "Plain claim", key="nkey", dedup=True)
        assert n1["id"] != n2["id"]
        assert not n2.get("folded_into")
        assert [(e["item_id"], e["target_scope_id"]) for e in nbsp_events if e["event"] == "item_written"] == [
            (n1["id"], "s1"),
            (n2["id"], "s2"),
        ]

        # Postgres dedup uses _scoped_pg_record (tenant GUC set) and routes through the
        # hardened record_point_dedup_hit RPC (#17371); outer 42883 falls back to direct RLS
        # SQL requiring JSON string key type and binding the 6-char _KEY_INDEX_TRIM_SET.
        from contextlib import nullcontext

        from tortoise.sdk import _KEY_INDEX_TRIM_SET

        executed: list[tuple[str, tuple | None]] = []
        scoped_orgs: list[str] = []

        class _FakePgMissing(Exception):
            def __init__(self, msg: str):
                super().__init__(msg)
                self.pgcode = "42883"
                self.diag = None

        class _FakeCur:
            def __init__(self, *, missing_rpc: bool = False):
                self._missing_rpc = missing_rpc

            def execute(self, sql, params=None):
                executed.append((sql, params))
                if self._missing_rpc and "record_point_dedup_hit(" in sql:
                    raise _FakePgMissing(
                        "function public.record_point_dedup_hit(text, text, text, text, boolean) does not exist"
                    )

            def fetchone(self):
                return ("pt_pg_hit",)

        class _FakeConn:
            pass

        def _fake_scoped(org_id):
            scoped_orgs.append(org_id)
            return nullcontext((_FakeConn(), _FakeCur()))

        monkeypatch.setattr(k_sdk, "_pg_record_scope", lambda: ("org1", "g1"))
        monkeypatch.setattr(k_sdk, "_scoped_pg_record", _fake_scoped)
        monkeypatch.setattr("tortoise.record_serve.read_node", lambda conn, **kw: {"id": kw["key"], "content": "pg"})
        pg_hit = k_sdk._resolve_record_dedup_hit("x", pointKind="statement", key="  tabkey  ", key_only=True)
        assert pg_hit == ("pt_pg_hit", {"id": "pt_pg_hit", "content": "pg"})
        assert scoped_orgs == ["org1"]
        assert [s.split()[0] for s, _ in executed] == ["SAVEPOINT", "SELECT", "RELEASE"]
        assert "public.record_point_dedup_hit(%s, %s, %s, %s, %s)" in executed[1][0]
        assert executed[1][1] == ("g1", "statement", None, "tabkey", True)

        executed.clear()
        scoped_orgs.clear()
        monkeypatch.setattr(
            k_sdk,
            "_scoped_pg_record",
            lambda org_id: (scoped_orgs.append(org_id), nullcontext((_FakeConn(), _FakeCur(missing_rpc=True))))[1],
        )
        pg_fb_hit = k_sdk._resolve_record_dedup_hit("x", pointKind="statement", key="tabkey", key_only=True)
        assert pg_fb_hit == ("pt_pg_hit", {"id": "pt_pg_hit", "content": "pg"})
        assert scoped_orgs == ["org1"]
        assert "jsonb_typeof(props->'key') = 'string'" in executed[-1][0]
        assert "btrim(props->>'key', %s)" in executed[-1][0]
        assert executed[-1][1][4] == _KEY_INDEX_TRIM_SET
    finally:
        k_sdk.close()

    # 1b. Retrying a keyed bundle after failed graph CREATE preserves one ID, deduped=1, and one item_written;
    #     and a record-only fold preserves newly supplied extractedFrom source evidence (#7704).
    b_dir = tmp_path / "r22_bundle_evidence"
    b_dir.mkdir()
    b_log = b_dir / "b.jsonl"
    b_sdk = http.TortoiseSDK(db_path=str(b_dir / "b.db"), event_log_path=str(b_log))
    try:
        b_proj = b_sdk._get_proj()
        orig_bg = b_proj.g

        class _FailPointCreate:
            def __getattr__(self, name):
                return getattr(orig_bg, name)

            def query(self, q, *a, **kw):
                if "CREATE (n:Point" in q:
                    raise RuntimeError("r22 create boom")
                return orig_bg.query(q, *a, **kw)

        b_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (b_events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        monkeypatch.setattr(b_proj, "g", _FailPointCreate())
        with pytest.raises(RuntimeError, match="r22 create boom"):
            b_sdk._ingest({"points": [{"kind": "statement", "key": "retry-key", "content": "Retry claim"}]})
        first_ids = [e["item_id"] for e in b_events if e["event"] == "item_written"]
        assert len(first_ids) == 1

        monkeypatch.setattr(b_proj, "g", orig_bg)
        b_events.clear()
        retry_bundle = b_sdk._ingest(
            {"points": [{"kind": "statement", "key": "retry-key", "content": "Retry claim"}]},
            granularity="granular",
        )
        assert retry_bundle["created"]["points"] == 0
        assert retry_bundle["deduped"]["points"] == 1
        assert retry_bundle["ids"]["points"] == first_ids
        assert [e for e in b_events if e["event"] == "item_written"] == []

        # Record-only fold preserves new extractedFrom source evidence (#7704) while keeping original ID and scope.
        b_events.clear()
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            ev1 = b_sdk._create_point(
                "statement", "My claim", key="claim-r22", dedup=True, extractedFrom="session:alpha",
            )
        ev2 = b_sdk._create_point(
            "statement", "My claim", key="claim-r22", dedup=True, extractedFrom="session:beta",
        )
        assert ev2["id"] == ev1["id"]
        assert ev2["folded_into"] == ev1["id"]
        src_urls = {
            r[0] for r in orig_bg.query(
                "MATCH (n:Point {id: $id})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"id": ev1["id"]},
            ).result_set
        }
        assert {"session:alpha", "session:beta"}.issubset(src_urls)
        assert "session:beta" in b_log.read_text()

        # R23-1 + R24-1: Keyed retries while graph storage remains capped fold new evidence into the record
        # without touching the graph, return the latest committed extractedFromAll without journal-only flags
        # (including on subsequent no-op retries), emit one item_written total, and repair all edges later.
        b_events.clear()
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            with ep.bind_ep_point_writer("Capped claim", "s1"):
                cap1 = b_sdk.create_entity(
                    "point", "Capped claim", key="claim-r23-cap", dedup=True,
                    extractedFrom="session:cap-alpha",
                    embedding=[0.2] * (b_sdk._get_proj().required_embedding_dim or 3),
                )
            with ep.bind_ep_point_writer("Capped claim", "s1"):
                cap2 = b_sdk.create_entity(
                    "point", "Capped claim", key="claim-r23-cap", dedup=True, extractedFrom="session:cap-beta",
                )
            with ep.bind_ep_point_writer("Capped claim", "s1"):
                cap3_capped = b_sdk.create_entity(
                    "point", "Capped claim", key="claim-r23-cap", dedup=True, extractedFrom="session:cap-gamma",
                )
            with ep.bind_ep_point_writer("Capped claim", "s1"):
                cap_noop = b_sdk.create_entity(
                    "point", "Capped claim", key="claim-r23-cap", dedup=True, extractedFrom="session:cap-beta",
                )
            cap_id = cap1["node"]["id"]
            assert cap2["node"]["id"] == cap_id and cap3_capped["node"]["id"] == cap_id and cap_noop["node"]["id"] == cap_id
            assert cap2["node"].get("extractedFromAll") == ["session:cap-alpha", "session:cap-beta"]
            assert cap3_capped["node"].get("extractedFromAll") == [
                "session:cap-alpha", "session:cap-beta", "session:cap-gamma",
            ]
            assert cap_noop["node"].get("extractedFromAll") == [
                "session:cap-alpha", "session:cap-beta", "session:cap-gamma",
            ]
            log_text = b_log.read_text()
            assert "session:cap-beta" in log_text and "session:cap-gamma" in log_text
            cap_fold_rows = [
                json.loads(line)["point"]
                for line in log_text.splitlines()
                if line.strip() and json.loads(line).get("type") == "PointAdded"
                and json.loads(line).get("point", {}).get("id") == cap_id
                and json.loads(line).get("point", {}).get("evidence_fold") is True
            ]
            assert len(cap_fold_rows) == 2
            assert all(row.get("embedding_preserved") is True for row in cap_fold_rows)
            for resp in (cap1, cap2, cap3_capped, cap_noop):
                assert "evidence_fold" not in resp["node"]
                assert "embedding_preserved" not in resp["node"]
            assert orig_bg.query(
                "MATCH (n:Point {id: $id}) RETURN n.id",
                params={"id": cap_id},
            ).result_set == []
        cap_repaired = b_sdk._ingest(
            {"points": [{"kind": "statement", "key": "claim-r23-cap", "content": "Capped claim"}]},
            granularity="granular",
        )
        assert cap_repaired["ids"]["points"] == [cap_id]
        assert cap_repaired["created"]["points"] == 0
        assert cap_repaired["deduped"]["points"] == 1
        assert [e["item_id"] for e in b_events if e["event"] == "item_written"] == [cap_id]
        cap_urls = {
            r[0] for r in orig_bg.query(
                "MATCH (n:Point {id: $id})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"id": cap_id},
            ).result_set
        }
        assert {"session:cap-alpha", "session:cap-beta", "session:cap-gamma"}.issubset(cap_urls)
    finally:
        b_sdk.close()

    # R23-2 + R24-2 + R25-1: Fresh isolated SDK/journal — failed tag projection before CREATE marks skipped write
    # (starting from unmarked False), journals EntityTagged for the original Concept ID, and retry restores
    # the exact journaled Concept ID with one journaled Point ID, one EntityTagged, and one item_written.
    from tortoise import record_projection

    tag_dir = tmp_path / "r23_skos_fresh"
    tag_dir.mkdir()
    tag_log = tag_dir / "tag.jsonl"
    tag_sdk = http.TortoiseSDK(db_path=str(tag_dir / "tag.db"), event_log_path=str(tag_log))
    try:
        tag_proj = tag_sdk._get_proj()
        tag_sdk._ensure_type_schemes_seeded()
        assert tag_sdk._has_unprojected_jsonl_writes() is False
        tag_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (tag_events.append(e), {"action": "allow", "scope_id": "s1"})[1])
        orig_upsert_concept = tag_proj._upsert_concept
        monkeypatch.setattr(tag_proj, "_upsert_concept", Mock(side_effect=RuntimeError("SKOS unavailable")))
        with pytest.raises(RuntimeError, match="SKOS unavailable"):
            tag_sdk._ingest(
                {"points": [{"kind": "statement", "key": "retry-tag-r23", "content": "Tagged retry claim", "tags": ["fresh-tag-r23"]}]},
            )
        tag_first_ids = [e["item_id"] for e in tag_events if e["event"] == "item_written"]
        assert len(tag_first_ids) == 1
        assert tag_sdk._has_unprojected_jsonl_writes() is True

        monkeypatch.setattr(tag_proj, "_upsert_concept", orig_upsert_concept)
        tag_events.clear()
        tag_retry = tag_sdk._ingest(
            {"points": [{"kind": "statement", "key": "retry-tag-r23", "content": "Tagged retry claim", "tags": ["fresh-tag-r23"]}]},
            granularity="granular",
        )
        assert tag_retry["created"]["points"] == 0
        assert tag_retry["deduped"]["points"] == 1
        assert tag_retry["ids"]["points"] == tag_first_ids
        assert [e for e in tag_events if e["event"] == "item_written"] == []
        tag_journal_rows = [
            json.loads(line) for line in tag_log.read_text().splitlines() if line.strip()
        ]
        journal_tag_ids = {
            row["point"]["id"]
            for row in tag_journal_rows
            if row.get("type") == "PointAdded" and row.get("point", {}).get("key") == "retry-tag-r23"
        }
        assert journal_tag_ids == set(tag_first_ids)
        concept_cids = [
            row["id"]
            for row in tag_journal_rows
            if row.get("type") == "ConceptCreated"
            and (row.get("slug") == "fresh-tag-r23" or row.get("pref_label") == "fresh-tag-r23")
        ]
        assert len(concept_cids) == 1
        journal_cid = concept_cids[0]
        entity_tagged_rows = [
            row
            for row in tag_journal_rows
            if row.get("type") == "EntityTagged"
            and row.get("entity_label") == "Point"
            and row.get("entity_id") == tag_first_ids[0]
        ]
        assert len(entity_tagged_rows) == 1
        assert entity_tagged_rows[0]["concept_id"] == journal_cid
        graph_cids = [
            r[0] for r in tag_proj.g.query(
                "MATCH (p:Point {id: $id})-[:TAGGED]->(c:Concept) RETURN c.id",
                params={"id": tag_first_ids[0]},
            ).result_set
        ]
        assert graph_cids == [journal_cid]
        plan = record_projection.replay_plan(tag_journal_rows, org_id="org_r25", graph_id="g_r25")
        tagged_plan_stmts = [
            st for st in plan
            if "INSERT INTO public.relation" in st.sql and "'TAGGED'" in st.sql
        ]
        assert len(tagged_plan_stmts) == 1
        assert tag_first_ids[0] in tagged_plan_stmts[0].params
        assert journal_cid in tagged_plan_stmts[0].params
    finally:
        tag_sdk.close()

    # R26-1 + R27-1 + R27-2: Capped tagged retries stay idempotent, a second point sharing the same tag
    # reuses the single committed Concept (zero duplicate (scheme_id, slug) inserts -> valid Postgres replay),
    # and subsequent identical uncapped retries emit zero new EntityTagged/EntityUntagged churn.
    r26_dir = tmp_path / "r26_capped_tags"
    r26_dir.mkdir()
    r26_log = r26_dir / "r26.jsonl"
    r26_sdk = http.TortoiseSDK(db_path=str(r26_dir / "r26.db"), event_log_path=str(r26_log))
    try:
        r26_proj = r26_sdk._get_proj()
        r26_sdk._ensure_type_schemes_seeded()
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            p1_a = r26_sdk._ingest(
                {"points": [{"kind": "statement", "key": "r26-k1", "content": "R26 claim 1", "tags": ["shared-r26"]}]},
                granularity="granular",
            )
            p1_b = r26_sdk._ingest(
                {"points": [{"kind": "statement", "key": "r26-k1", "content": "R26 claim 1", "tags": ["shared-r26"]}]},
                granularity="granular",
            )
            p2_a = r26_sdk._ingest(
                {"points": [{"kind": "statement", "key": "r26-k2", "content": "R26 claim 2", "tags": ["shared-r26"]}]},
                granularity="granular",
            )
        assert p1_b["deduped"]["points"] == 1 and p1_b["ids"]["points"] == p1_a["ids"]["points"]
        p1_id, p2_id = p1_a["ids"]["points"][0], p2_a["ids"]["points"][0]
        assert p1_id != p2_id

        # First uncapped repairs + second identical uncapped retries (must remain 100% idempotent).
        for _ in range(2):
            rep1 = r26_sdk._ingest(
                {"points": [{"kind": "statement", "key": "r26-k1", "content": "R26 claim 1", "tags": ["shared-r26"]}]},
                granularity="granular",
            )
            rep2 = r26_sdk._ingest(
                {"points": [{"kind": "statement", "key": "r26-k2", "content": "R26 claim 2", "tags": ["shared-r26"]}]},
                granularity="granular",
            )
            assert rep1["deduped"]["points"] == 1 and rep1["ids"]["points"] == [p1_id]
            assert rep2["deduped"]["points"] == 1 and rep2["ids"]["points"] == [p2_id]

        r26_rows = [json.loads(line) for line in r26_log.read_text().splitlines() if line.strip()]
        shared_concepts = [
            r["id"] for r in r26_rows
            if r.get("type") == "ConceptCreated" and r.get("slug") == "shared-r26"
        ]
        assert len(shared_concepts) == 1
        shared_cid = shared_concepts[0]
        r26_et = [
            (r["entity_id"], r["concept_id"])
            for r in r26_rows
            if r.get("type") == "EntityTagged" and r.get("entity_label") == "Point"
        ]
        assert r26_et == [(p1_id, shared_cid), (p2_id, shared_cid)]
        assert [r for r in r26_rows if r.get("type") == "EntityUntagged"] == []

        r26_plan = record_projection.replay_plan(r26_rows, org_id="org_r26", graph_id="g_r26")
        concept_inserts = [st for st in r26_plan if "INSERT INTO public.concept " in st.sql]
        seen_scheme_slugs: set[tuple[str, str]] = set()
        for st in concept_inserts:
            # Single-record ConceptCreated inserts bind (org_id, graph_id, node_key, id, scheme_id, slug, ...)
            if len(st.params) >= 6 and isinstance(st.params[4], str) and isinstance(st.params[5], str):
                pair = (st.params[4], st.params[5])
                assert pair not in seen_scheme_slugs, f"duplicate concept (scheme_id, slug): {pair}"
                seen_scheme_slugs.add(pair)
        r26_tagged_stmts = [
            st for st in r26_plan
            if "INSERT INTO public.relation" in st.sql and "'TAGGED'" in st.sql
        ]
        assert len(r26_tagged_stmts) == 2

        graph_pairs = {
            (r[0], r[1])
            for r in r26_proj.g.query(
                "MATCH (n:Point)-[:TAGGED]->(c:Concept) RETURN n.id, c.id",
            ).result_set
        }
        assert graph_pairs == {(p1_id, shared_cid), (p2_id, shared_cid)}
        for pid_chk in (p1_id, p2_id):
            pt_tags = r26_proj.g.query(
                "MATCH (n:Point {id: $id}) RETURN n.tags",
                params={"id": pid_chk},
            ).result_set[0][0]
            assert pt_tags == ["shared-r26"]
    finally:
        r26_sdk.close()

    # R27-3: Legally distinct concepts (distinct slugs sharing a display label) — JSONL & Postgres
    # repair replays ONLY the recorded EntityTagged concept IDs (no label inference when edge history exists).
    from contextlib import nullcontext

    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    amb_dir = tmp_path / "r27_ambiguous_label"
    amb_dir.mkdir()
    amb_log = amb_dir / "amb.jsonl"
    amb_events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        {
            "type": "ConceptCreated",
            "id": "cpt_amb_a",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "shared-a",
            "pref_label": "Shared Label",
            "status": "live",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": "cpt_amb_b",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "shared-b",
            "pref_label": "Shared Label",
            "status": "live",
            "origin": "runtime",
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt_amb_1",
                "pointKind": "statement",
                "key": "amb-k1",
                "content": "Amb claim 1",
                "tags": ["Shared Label"],
            },
        },
        {
            "type": "EntityTagged",
            "entity_label": "Point",
            "entity_id": "pt_amb_1",
            "concept_id": "cpt_amb_a",
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt_amb_2",
                "pointKind": "statement",
                "key": "amb-k2",
                "content": "Amb claim 2",
                "tags": ["Shared Label"],
            },
        },
        {
            "type": "EntityTagged",
            "entity_label": "Point",
            "entity_id": "pt_amb_2",
            "concept_id": "cpt_amb_b",
        },
    ]
    amb_sdk = http.TortoiseSDK(db_path=str(amb_dir / "amb.db"), event_log_path=str(amb_log))
    try:
        amb_proj = amb_sdk._get_proj()
        amb_sdk._ensure_type_schemes_seeded()
        with amb_log.open("a", encoding="utf-8") as fh:
            for e in amb_events:
                fh.write(json.dumps(e) + "\n")
        amb_sdk._mark_cache_skipped_write()
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})

        replayed_concept_ids: list[str] = []
        orig_apply = amb_proj.apply

        def _spy_apply(ev, *a, **kw):
            if isinstance(ev, dict) and ev.get("type") == "ConceptCreated":
                replayed_concept_ids.append(ev["id"])
            return orig_apply(ev, *a, **kw)

        monkeypatch.setattr(amb_proj, "apply", _spy_apply)
        amb_sdk._create_point("statement", "Amb claim 1", key="amb-k1", dedup=True, tags=["Shared Label"])
        # Repair of pt_amb_1 must replay ONLY cpt_amb_a (never cpt_amb_b via label inference).
        assert replayed_concept_ids == ["cpt_amb_a"]

        replayed_concept_ids.clear()
        amb_sdk._create_point("statement", "Amb claim 2", key="amb-k2", dedup=True, tags=["Shared Label"])
        assert replayed_concept_ids == ["cpt_amb_b"]

        amb_pairs = {
            (r[0], r[1])
            for r in amb_proj.g.query("MATCH (n:Point)-[:TAGGED]->(c:Concept) RETURN n.id, c.id").result_set
        }
        assert amb_pairs == {("pt_amb_1", "cpt_amb_a"), ("pt_amb_2", "cpt_amb_b")}
        for pid_chk in ("pt_amb_1", "pt_amb_2"):
            assert amb_proj.g.query(
                "MATCH (n:Point {id: $id}) RETURN n.tags", params={"id": pid_chk},
            ).result_set[0][0] == ["Shared Label"]

        # R28-1: Second identical uncapped retry preserves each point's active Concept ID (no re-tagging churn).
        monkeypatch.setattr(amb_proj, "apply", orig_apply)
        et_before = [
            json.loads(ln) for ln in amb_log.read_text().splitlines()
            if ln.strip() and json.loads(ln).get("type") in ("EntityTagged", "EntityUntagged")
        ]
        for idx in (1, 2):
            r28_retry = amb_sdk._ingest(
                {"points": [{"kind": "statement", "key": f"amb-k{idx}", "content": f"Amb claim {idx}", "tags": ["Shared Label"]}]},
                granularity="granular",
            )
            assert r28_retry["deduped"]["points"] == 1
            assert r28_retry["ids"]["points"] == [f"pt_amb_{idx}"]
        amb_pairs_after = {
            (r[0], r[1])
            for r in amb_proj.g.query("MATCH (n:Point)-[:TAGGED]->(c:Concept) RETURN n.id, c.id").result_set
        }
        assert amb_pairs_after == {("pt_amb_1", "cpt_amb_a"), ("pt_amb_2", "cpt_amb_b")}
        et_after = [
            json.loads(ln) for ln in amb_log.read_text().splitlines()
            if ln.strip() and json.loads(ln).get("type") in ("EntityTagged", "EntityUntagged")
        ]
        assert len(et_after) == len(et_before)

        # Postgres arm of _replay_record_skos_for_point: when EntityTagged rows exist, skips label-inference SQL.
        pg_sqls: list[str] = []

        class _PgSkosCur:
            def __init__(self):
                self._last_sql = ""

            def execute(self, sql, params=None):
                self._last_sql = sql
                pg_sqls.append(sql)

            def fetchall(self):
                if "FROM public.relation" in self._last_sql:
                    return [("cpt_amb_a",)]
                if "FROM public.concept " in self._last_sql:
                    return [
                        ("cpt_amb_a", DEFAULT_TOPIC_SCHEME_ID, "shared-a", "Shared Label", [], "live", "runtime", None),
                    ]
                if "FROM public.concept_scheme" in self._last_sql:
                    return [(DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG, "topic", "open", "Topics", None)]
                return []

        monkeypatch.setattr(amb_sdk, "_pg_record_scope", lambda: ("org_pg", "g_pg"))
        monkeypatch.setattr(amb_sdk, "_scoped_pg_record", lambda org_id: nullcontext((object(), _PgSkosCur())))
        monkeypatch.setattr(amb_proj, "apply", Mock())
        pg_et = amb_sdk._replay_record_skos_for_point(amb_proj, "pt_amb_1", {"tags": ["Shared Label"]})
        assert len(pg_et) == 1 and pg_et[0]["concept_id"] == "cpt_amb_a"
        assert not any("lower(pref_label)" in s for s in pg_sqls)
    finally:
        amb_sdk.close()

    # R28-2a, R28-2b, R28-3: Occupied slugs (missing pref_label, deprecated) never produce conflicting
    # (scheme_id, slug) inserts in replay_plan, and merged_into resolves tags onto the surviving concept.
    def _assert_unique_concept_slugs(rows: list[dict]) -> list[dict]:
        plan = record_projection.replay_plan(rows, org_id="org_r28", graph_id="g_r28")
        seen: set[tuple[str, str]] = set()
        for st in plan:
            if (
                "INSERT INTO public.concept " in st.sql
                and len(st.params) >= 6
                and isinstance(st.params[4], str)
                and isinstance(st.params[5], str)
            ):
                    pair = (st.params[4], st.params[5])
                    assert pair not in seen, f"duplicate concept (scheme_id, slug): {pair}"
                    seen.add(pair)
        return [r for r in rows if r.get("type") == "EntityTagged"]

    base_scheme_ev = {
        "type": "ConceptSchemeUpserted",
        "id": DEFAULT_TOPIC_SCHEME_ID,
        "slug": DEFAULT_TOPIC_SCHEME_SLUG,
        "role": "topic",
        "governance_mode": "open",
        "title": "Topics",
    }
    for case_name, seed_evs, expected_target in (
        (
            "missing_pref_label",
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_nolbl", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "status": "live", "origin": "runtime"},
            ],
            "cpt_nolbl",
        ),
        (
            "deprecated_slug",
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_depr", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "pref_label": "shared-a", "status": "live", "origin": "runtime"},
                {"type": "ConceptUpdated", "id": "cpt_depr", "status": "deprecated"},
            ],
            "NEW",
        ),
        (
            "merged_into_survivor",
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_src", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "pref_label": "shared-a", "status": "live", "origin": "runtime"},
                {"type": "ConceptCreated", "id": "cpt_dst", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-b", "pref_label": "shared-b", "status": "live", "origin": "runtime"},
                {"type": "ConceptSuperseded", "id": "cpt_src", "merged_into": "cpt_dst"},
            ],
            "cpt_dst",
        ),
    ):
        c_dir = tmp_path / f"r28_{case_name}"
        c_dir.mkdir()
        c_log = c_dir / f"{case_name}.jsonl"
        c_sdk = http.TortoiseSDK(db_path=str(c_dir / "c.db"), event_log_path=str(c_log))
        try:
            c_sdk._get_proj()
            c_sdk._ensure_type_schemes_seeded()
            with c_log.open("a", encoding="utf-8") as fh:
                for ev in seed_evs:
                    fh.write(json.dumps(ev) + "\n")
            c_sdk._mark_cache_skipped_write()
            ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                c_res = c_sdk._ingest(
                    {"points": [{"kind": "statement", "key": f"k_{case_name}", "content": f"Claim {case_name}", "tags": ["shared-a"]}]},
                    granularity="granular",
                )
            c_pid = c_res["ids"]["points"][0]
            c_rows = [json.loads(ln) for ln in c_log.read_text().splitlines() if ln.strip()]
            c_et = _assert_unique_concept_slugs(c_rows)
            pt_et = [r["concept_id"] for r in c_et if r.get("entity_id") == c_pid]
            if expected_target == "NEW":
                assert len(pt_et) == 1 and pt_et[0] != "cpt_depr"
                new_cc = [r for r in c_rows if r.get("type") == "ConceptCreated" and r.get("id") == pt_et[0]]
                assert len(new_cc) == 1 and new_cc[0]["slug"] != "shared-a"
            else:
                assert pt_et == [expected_target]
                extra_cc = [
                    r for r in c_rows
                    if r.get("type") == "ConceptCreated"
                    and r.get("slug") == "shared-a"
                    and r.get("id") not in {"cpt_nolbl", "cpt_src"}
                ]
                assert extra_cc == []
        finally:
            c_sdk.close()

    # R29-1 (pack derived ID), R29-2 (stale cache vs unprojected supersession & deprecation),
    # R29-3 (slug + pref_label together & alt_labels matching).
    from tortoise.ids import deterministic_concept_id
    from tortoise.projection import _replay_write_scope

    pack_expected_id = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "shared-a")
    for r29_name, replay_in_graph, unproj_evs, req_tags, expect_mode in (
        (
            "pack_derived_id",
            [],
            [
                base_scheme_ev,
                {
                    "type": "ConceptCreated",
                    "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                    "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                    "slug": "shared-a",
                    "origin": "pack",
                },
            ],
            ["shared-a"],
            ("EXACT", [pack_expected_id]),
        ),
        (
            "stale_cache_merged_into",
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_s1", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "pref_label": "shared-a", "status": "live", "origin": "runtime"},
                {"type": "ConceptCreated", "id": "cpt_s2", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-b", "pref_label": "shared-b", "status": "live", "origin": "runtime"},
            ],
            [
                {"type": "ConceptSuperseded", "id": "cpt_s1", "merged_into": "cpt_s2"},
            ],
            ["shared-a"],
            ("EXACT", ["cpt_s2"]),
        ),
        (
            "stale_cache_deprecated",
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_d1", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "pref_label": "shared-a", "status": "live", "origin": "runtime"},
            ],
            [
                {"type": "ConceptUpdated", "id": "cpt_d1", "status": "deprecated"},
            ],
            ["shared-a"],
            ("NEW_NOT", "cpt_d1"),
        ),
        (
            "slug_and_pref_label_both",
            [],
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_both", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-a", "pref_label": "Full Label", "status": "live", "origin": "runtime"},
            ],
            ["shared-a", "Full Label"],
            ("EXACT", ["cpt_both"]),
        ),
        (
            "alt_label_match",
            [],
            [
                base_scheme_ev,
                {"type": "ConceptCreated", "id": "cpt_alt", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "shared-b", "pref_label": "Primary", "alt_labels": ["shared-a"], "status": "live", "origin": "runtime"},
            ],
            ["shared-a"],
            ("EXACT", ["cpt_alt"]),
        ),
    ):
        r29_dir = tmp_path / f"r29_{r29_name}"
        r29_dir.mkdir()
        r29_log = r29_dir / f"{r29_name}.jsonl"
        r29_sdk = http.TortoiseSDK(db_path=str(r29_dir / "r.db"), event_log_path=str(r29_log))
        try:
            r29_proj = r29_sdk._get_proj()
            r29_sdk._ensure_type_schemes_seeded()
            with r29_log.open("a", encoding="utf-8") as fh:
                for ev in replay_in_graph:
                    fh.write(json.dumps(ev) + "\n")
                for ev in unproj_evs:
                    fh.write(json.dumps(ev) + "\n")
            if replay_in_graph:
                with _replay_write_scope():
                    for ev in replay_in_graph:
                        r29_proj.apply(ev)
                # Warm ConceptCache with the stale pre-supersession/pre-deprecation graph state.
                r29_sdk._get_concept_resolver(r29_proj)
            r29_sdk._mark_cache_skipped_write()
            ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                r29_res = r29_sdk._ingest(
                    {"points": [{"kind": "statement", "key": f"k_{r29_name}", "content": f"Claim {r29_name}", "tags": req_tags}]},
                    granularity="granular",
                )
            r29_pid = r29_res["ids"]["points"][0]
            r29_rows = [json.loads(ln) for ln in r29_log.read_text().splitlines() if ln.strip()]
            r29_et = _assert_unique_concept_slugs(r29_rows)
            pt_cids = [r["concept_id"] for r in r29_et if r.get("entity_id") == r29_pid]
            if expect_mode[0] == "EXACT":
                assert pt_cids == expect_mode[1], f"{r29_name}: expected {expect_mode[1]}, got {pt_cids}"
            else:
                forbidden_cid = expect_mode[1]
                assert len(pt_cids) == 1 and pt_cids[0] != forbidden_cid
                new_cc = [r for r in r29_rows if r.get("type") == "ConceptCreated" and r.get("id") == pt_cids[0]]
                assert len(new_cc) == 1 and new_cc[0]["slug"] != "shared-a"
            if r29_name == "pack_derived_id":
                # R30-5: First uncapped retry immediately materializes the pack concept & TAGGED edge.
                r29_sdk._ingest(
                    {"points": [{"kind": "statement", "key": f"k_{r29_name}", "content": f"Claim {r29_name}", "tags": req_tags}]},
                    granularity="granular",
                )
                repaired_cids = [
                    r[0] for r in r29_proj.g.query(
                        "MATCH (p:Point {id: $id})-[:TAGGED]->(c:Concept) RETURN c.id",
                        params={"id": r29_pid},
                    ).result_set
                ]
                assert repaired_cids == [pack_expected_id]
        finally:
            r29_sdk.close()

    # R30-1 (governance locked/governed with stale cache + unprojected deprecation),
    # R30-2 (string alt_labels on ConceptUpdated + absorbed_alt_labels on ConceptSuperseded),
    # R30-3 (removed alias with warm cache), R30-4 (mixed-case slug),
    # + warm-cache label reassignment to another live concept.
    from tortoise.concept_cache import GovernanceError

    for gov_mode in ("locked", "governed"):
        g_dir = tmp_path / f"r30_gov_{gov_mode}"
        g_dir.mkdir()
        g_log = g_dir / f"{gov_mode}.jsonl"
        g_sdk = http.TortoiseSDK(db_path=str(g_dir / "g.db"), event_log_path=str(g_log))
        try:
            g_proj = g_sdk._get_proj()
            g_sdk._ensure_type_schemes_seeded()
            gov_seed = [
                {**base_scheme_ev, "governance_mode": gov_mode},
                {"type": "ConceptCreated", "id": "cpt_ga", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "topic-a", "pref_label": "topic-a", "status": "live", "origin": "runtime"},
            ]
            gov_unproj = [{"type": "ConceptUpdated", "id": "cpt_ga", "status": "deprecated"}]
            with g_log.open("a", encoding="utf-8") as fh:
                for ev in gov_seed + gov_unproj:
                    fh.write(json.dumps(ev) + "\n")
            with _replay_write_scope():
                for ev in gov_seed:
                    g_proj.apply(ev)
            g_sdk._get_concept_resolver(g_proj)
            g_sdk._mark_cache_skipped_write()
            ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                if gov_mode == "locked":
                    with pytest.raises(GovernanceError):
                        g_sdk._ingest(
                            {"points": [{"kind": "statement", "key": "k_locked", "content": "Locked claim", "tags": ["topic-a"]}]},
                            granularity="granular",
                        )
                else:
                    g_res = g_sdk._ingest(
                        {"points": [{"kind": "statement", "key": "k_gov", "content": "Gov claim", "tags": ["topic-a"]}]},
                        granularity="granular",
                    )
                    # R31-1: Second distinct governed point reuses the same draft proposal (no duplicate draft).
                    g_res2 = g_sdk._ingest(
                        {"points": [{"kind": "statement", "key": "k_gov_2", "content": "Gov claim 2", "tags": ["topic-a"]}]},
                        granularity="granular",
                    )
                    g_rows = [json.loads(ln) for ln in g_log.read_text().splitlines() if ln.strip()]
                    g_et = _assert_unique_concept_slugs(g_rows)
                    g_cids = [r["concept_id"] for r in g_et if r.get("entity_id") == g_res["ids"]["points"][0]]
                    g_cids2 = [r["concept_id"] for r in g_et if r.get("entity_id") == g_res2["ids"]["points"][0]]
                    assert len(g_cids) == 1 and g_cids[0] != "cpt_ga"
                    assert g_cids2 == g_cids
                    new_drafts = [
                        r for r in g_rows
                        if r.get("type") == "ConceptCreated" and r.get("id") != "cpt_ga"
                    ]
                    assert len(new_drafts) == 1 and new_drafts[0]["id"] == g_cids[0]
                    assert new_drafts[0]["status"] == "draft" and new_drafts[0]["slug"] != "topic-a"
        finally:
            g_sdk.close()

    # R30-2/3/4 + warm-cache label reassignment in a single clean SDK.
    r30_dir = tmp_path / "r30_skos_parity"
    r30_dir.mkdir()
    r30_log = r30_dir / "r30.jsonl"
    r30_sdk = http.TortoiseSDK(db_path=str(r30_dir / "r30.db"), event_log_path=str(r30_log))
    try:
        r30_proj = r30_sdk._get_proj()
        r30_sdk._ensure_type_schemes_seeded()
        r30_graph_seed = [
            base_scheme_ev,
            {"type": "ConceptCreated", "id": "cpt_rm", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "rm-a", "pref_label": "rm-a", "alt_labels": ["Old Alias"], "status": "live", "origin": "runtime"},
            {"type": "ConceptCreated", "id": "cpt_re1", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "re-1", "pref_label": "Moved Name", "status": "live", "origin": "runtime"},
        ]
        r30_unproj = [
            {"type": "ConceptCreated", "id": "cpt_str", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "str-a", "pref_label": "str-a", "status": "live", "origin": "runtime"},
            {"type": "ConceptUpdated", "id": "cpt_str", "alt_labels": "Shared Alias"},
            {"type": "ConceptCreated", "id": "cpt_m1", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "m-1", "pref_label": "m-1", "status": "live", "origin": "runtime"},
            {"type": "ConceptCreated", "id": "cpt_m2", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "m-2", "pref_label": "m-2", "status": "live", "origin": "runtime"},
            {"type": "ConceptSuperseded", "id": "cpt_m1", "merged_into": "cpt_m2", "absorbed_alt_labels": ["Unique Extra"]},
            {"type": "ConceptUpdated", "id": "cpt_rm", "alt_labels": []},
            {"type": "ConceptCreated", "id": "cpt_mix", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "TOPIC-A", "pref_label": "Topic A", "status": "live", "origin": "runtime"},
            {"type": "ConceptUpdated", "id": "cpt_re1", "pref_label": "Old Name"},
            {"type": "ConceptCreated", "id": "cpt_re2", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "re-2", "pref_label": "Moved Name", "status": "live", "origin": "runtime"},
            {"type": "ConceptCreated", "id": "cpt_parent", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "parent-t", "pref_label": "Parent T", "status": "live", "origin": "runtime"},
            {"type": "ConceptCreated", "id": "cpt_child", "scheme_id": DEFAULT_TOPIC_SCHEME_ID, "slug": "child-t", "pref_label": "Child T", "status": "live", "origin": "runtime"},
            {"type": "ConceptLinked", "src_id": "cpt_child", "rel_type": "BROADER", "tgt_id": "cpt_parent"},
        ]
        with r30_log.open("a", encoding="utf-8") as fh:
            for ev in r30_graph_seed + r30_unproj:
                fh.write(json.dumps(ev) + "\n")
        with _replay_write_scope():
            for ev in r30_graph_seed:
                r30_proj.apply(ev)
        r30_base_resolver = r30_sdk._get_concept_resolver(r30_proj)
        r30_sdk._mark_cache_skipped_write()
        # R31-2: JSONL overlay preserves valid ConceptLinked relationships.
        overlaid_r31, _ = r30_sdk._overlay_record_skos_into_cache(r30_base_resolver.cache)
        assert overlaid_r31 is not None
        assert overlaid_r31.broader_parents("cpt_child") == ("cpt_parent",)
        # Disable resolver semantic embeddings so mixed-case TOPIC-A exact-match is tested without auto-alias masking.
        monkeypatch.setattr("tortoise.concept_resolver._default_embed_text", lambda _text: None)
        ep.set_ep_write_hook(lambda e: {"action": "allow", "scope_id": "s1"})
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            res_str = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_str", "content": "Str alias", "tags": ["Shared Alias"]}]}, granularity="granular")
            res_chr = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_chr", "content": "Single char", "tags": ["s"]}]}, granularity="granular")
            res_abs = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_abs", "content": "Absorbed", "tags": ["Unique Extra"]}]}, granularity="granular")
            res_rm = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_rm", "content": "Removed", "tags": ["Old Alias"]}]}, granularity="granular")
            res_mix = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_mix", "content": "Mixed", "tags": ["TOPIC-A"]}]}, granularity="granular")
            res_re = r30_sdk._ingest({"points": [{"kind": "statement", "key": "k_re", "content": "Reassigned", "tags": ["Moved Name"]}]}, granularity="granular")
        r30_rows = [json.loads(ln) for ln in r30_log.read_text().splitlines() if ln.strip()]
        r30_et = _assert_unique_concept_slugs(r30_rows)
        et_by_pt = {r["entity_id"]: r["concept_id"] for r in r30_et}
        assert et_by_pt[res_str["ids"]["points"][0]] == "cpt_str"
        assert et_by_pt[res_chr["ids"]["points"][0]] != "cpt_str"
        assert et_by_pt[res_abs["ids"]["points"][0]] == "cpt_m2"
        assert et_by_pt[res_rm["ids"]["points"][0]] != "cpt_rm"
        assert et_by_pt[res_mix["ids"]["points"][0]] == "cpt_mix"
        assert et_by_pt[res_re["ids"]["points"][0]] == "cpt_re2"
    finally:
        r30_sdk.close()

    # 2. Directory indexing & extraction use the exact approved snapshot (TOCTOU-proof) + numeric zero sessionId.
    t_dir = tmp_path / "r19_toctou"
    corpus = t_dir / "corpus"
    corpus.mkdir(parents=True)
    session_file = corpus / "session1.md"
    session_file.write_text("---\nsessionId: 0\ntitle: Initial\n---\nAlice: Initial claim.\n", encoding="utf-8")
    t_sdk = http.TortoiseSDK(db_path=str(t_dir / "t.db"), event_log_path=str(t_dir / "t.jsonl"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: t_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
        events: list[dict] = []

        def _mutating_hook(e):
            events.append(e)
            if e["event"] == "pre_write":
                if "Revised" in (e.get("content") or ""):
                    return {"action": "deny", "reason": "revised denied"}
                # Mutate file on disk right as preflight approves Initial.
                session_file.write_text(
                    "---\nsessionId: 0\ntitle: Revised\n---\nAlice: Revised claim.\n",
                    encoding="utf-8",
                )
            return {"action": "allow", "scope_id": "s_dir"}

        ep.set_ep_write_hook(_mutating_hook)
        mined_calls: list[tuple[str, str]] = []
        orig_mine = ConversationMiner.mine

        def _spy_mine(self, transcript, source_id, api, *a, **kw):
            mined_calls.append((source_id, transcript))
            return orig_mine(self, transcript, source_id, api, *a, **kw)

        monkeypatch.setattr(ConversationMiner, "mine", _spy_mine)
        res = mcp.tortoise_mine_knowledge_from_directory(str(corpus), extract_entities=False)
        assert not isinstance(res, mcp._SafeError)
        # Graph must store "Initial" (approved snapshot), NEVER "Revised", and report session_0.
        ev_rows = t_sdk._get_proj().g.query("MATCH (e:Event {eventId: 'session_0'}) RETURN e.name").result_set
        assert ev_rows == [["Initial"]]
        assert len(mined_calls) == 1
        assert mined_calls[0][0] == "session_0"
        assert "Initial" in mined_calls[0][1] and "Revised" not in mined_calls[0][1]
        written_ids = [e["item_id"] for e in events if e["event"] == "item_written"]
        assert "session_0" in written_ids
        monkeypatch.setattr(ConversationMiner, "mine", orig_mine)

        # Graph-only deletion + re-mine under a second scope repairs session_0 WITHOUT re-emitting item_written.
        session_file.write_text("---\nsessionId: 0\ntitle: Initial\n---\nAlice: Initial claim.\n", encoding="utf-8")
        t_sdk._get_proj().g.query("MATCH (e:Event {eventId: 'session_0'}) DETACH DELETE e")
        assert t_sdk._get_proj().g.query("MATCH (e:Event {eventId: 'session_0'}) RETURN count(e)").result_set[0][0] == 0
        repair_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (repair_events.append(e), {"action": "allow", "scope_id": "beta"})[1])
        monkeypatch.setattr(ConversationMiner, "mine", lambda *a, **kw: {"entities": 0, "objects": 0, "dedup_hits": 0, "drafts": 0})
        t_sdk._mine_corpus(str(corpus), extract_entities=False)
        assert [e for e in repair_events if e["event"] == "item_written" and e["item_id"] == "session_0"] == []
        assert t_sdk._get_proj().g.query("MATCH (e:Event {eventId: 'session_0'}) RETURN count(e)").result_set[0][0] == 1
        monkeypatch.setattr(ConversationMiner, "mine", orig_mine)
    finally:
        t_sdk.close()

    # 2b. Directory indexing where graph MERGE fails AFTER durable journal append still notifies committed session.
    f_dir = tmp_path / "r20_proj_fail"
    f_corpus = f_dir / "corpus"
    f_corpus.mkdir(parents=True)
    (f_corpus / "s.md").write_text("---\nsessionId: 0\ntitle: ProjFail\n---\nAlice: Hello.\n", encoding="utf-8")
    f_log = f_dir / "f.jsonl"
    f_sdk = http.TortoiseSDK(db_path=str(f_dir / "f.db"), event_log_path=str(f_log))
    try:
        f_proj = f_sdk._get_proj()
        orig_fg = f_proj.g

        class _FailEventMergeGraph:
            def __getattr__(self, name):
                return getattr(orig_fg, name)

            def query(self, q, *a, **kw):
                if "MERGE (e:Event {id:$eid})" in q:
                    raise RuntimeError("projection unavailable")
                return orig_fg.query(q, *a, **kw)

        monkeypatch.setattr(f_proj, "g", _FailEventMergeGraph())
        f_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (f_events.append(e), {"action": "allow", "scope_id": "alpha"})[1])
        with pytest.raises(RuntimeError, match="projection unavailable"):
            f_sdk._mine_corpus(str(f_corpus), extract_entities=False)
        assert "session_0" in f_log.read_text()
        assert [(e["item_id"], e["target_scope_id"]) for e in f_events if e["event"] == "item_written"] == [
            ("session_0", "alpha"),
        ]
    finally:
        f_sdk.close()

    # 3. Partial directory failure (second file raises ValueError on 87-bit int) still reports first committed session.
    p_dir = tmp_path / "r19_partial"
    p_corpus = p_dir / "corpus"
    p_corpus.mkdir(parents=True)
    (p_corpus / "a.md").write_text("---\nsessionId: first\ntitle: First\n---\nAlice: First.\n", encoding="utf-8")
    (p_corpus / "b.md").write_text(
        "---\nsessionId: second\ntitle: Second\nmessage_count: 99999999999999999999999999\n---\nBob: Second.\n",
        encoding="utf-8",
    )
    p_sdk = http.TortoiseSDK(db_path=str(p_dir / "p.db"), event_log_path=str(p_dir / "p.jsonl"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: p_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
        p_events: list[dict] = []
        ep.set_ep_write_hook(lambda e: (p_events.append(e), {"action": "allow", "scope_id": "s_part"})[1])
        p_res = mcp.tortoise_mine_knowledge_from_directory(str(p_corpus), extract_entities=False)
        assert isinstance(p_res, mcp._SafeError)
        assert "session_first" in [e["item_id"] for e in p_events if e["event"] == "item_written"]
    finally:
        p_sdk.close()

    # 4. Reentrant scratch mining inside synchronous hook does NOT leak inner point into outer caller's scope.
    r_dir = tmp_path / "r19_reentrant"
    r_dir.mkdir()
    r_sdk = http.TortoiseSDK(db_path=str(r_dir / "r.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: r_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))

        class _OnePointExtractor:
            def run(self, transcript, source_id, api):
                api.add_point(f"Point {source_id}", provenance(source_id, [0, 7], f"Point {source_id}"), pointKind="statement")
                return {"points": [], "operators": []}

        monkeypatch.setattr(ConversationMiner, "_make_extractor", lambda self: _OnePointExtractor())
        pairs: list[tuple[str | None, str | None]] = []
        entered_b = False

        def _reentrant_hook(e):
            nonlocal entered_b
            scope = "scopeA" if "srcA" in (e.get("content") or "") else "scopeB"
            if e["event"] == "item_written":
                pairs.append((e.get("target_scope_id"), e.get("item_id")))
                if not entered_b and e.get("target_scope_id") == "scopeA":
                    entered_b = True
                    mcp.tortoise_mine_conversations(
                        transcript="Inner B", source_id="srcB",
                        extract_entities=False, content_dedup=False,
                    )
            return {"action": "allow", "scope_id": scope}

        ep.set_ep_write_hook(_reentrant_hook)
        mcp.tortoise_mine_conversations(
            transcript="Outer A", source_id="srcA",
            extract_entities=False, content_dedup=False,
        )
        rows = r_sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
        id_by_content = {r[1]: r[0] for r in rows}
        assert ("scopeA", id_by_content["Point srcA"]) in pairs
        assert ("scopeB", id_by_content["Point srcB"]) in pairs
        assert ("scopeA", id_by_content["Point srcB"]) not in pairs
    finally:
        r_sdk.close()


def test_r32_mining_m2_and_bundle_entity_write_hooks(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setattr("tortoise.embeddings.encode_batch_for_store", lambda texts, *a, **kw: [None for _ in texts])
    monkeypatch.setattr(http.TortoiseSDK, "_session_embedding", lambda *a, **kw: None)
    r32_dir = tmp_path / "r32_mine_m2_bundle"
    r32_dir.mkdir()
    r32_corpus = r32_dir / "corpus"
    r32_corpus.mkdir()
    (r32_corpus / "sample.md").write_text(
        "---\nsessionId: sample_r32\ntitle: Sample\n---\n"
        "Alice: The team decided to ship the new release on Friday.\n",
        encoding="utf-8",
    )
    r32_log = r32_dir / "r32.jsonl"
    r32_sdk = http.TortoiseSDK(db_path=str(r32_dir / "r32.db"), event_log_path=str(r32_log))
    try:
        r32_proj = r32_sdk._get_proj()

        # R32-1a: Directory mining refuses a denied proposed point before EventAPI writes to either store.
        class _R32Model:
            def __init__(self, point_text: str):
                self.id = "r32-det"
                self._text = point_text

            def complete(self, *, system: str, user: str) -> str:
                if "extract_points" in system:
                    return json.dumps({"points": {"0": self._text}})
                return json.dumps({"relations": []})

        r32_events: list[dict] = []

        def _r32_hook(e: dict) -> dict:
            r32_events.append(e)
            if e["event"] == "pre_write" and "reviewmarker" in (e.get("content") or ""):
                return {"action": "deny", "reason": "marker blocked"}
            if e["event"] == "pre_write" and "point_special_tag" in (e.get("content") or ""):
                return {"action": "allow", "scope_id": "pt_specific_space"}
            return {"action": "allow", "scope_id": "file_space"}

        ep.set_ep_write_hook(_r32_hook)
        with pytest.raises(ep.EPWriteDeniedError):
            r32_sdk._mine_corpus(
                str(r32_corpus),
                extract_entities=False,
                model=_R32Model("The team decided to ship the new release on Friday with reviewmarker."),
            )
        assert r32_proj.g.query(
            "MATCH (p:Point) WHERE p.content CONTAINS 'reviewmarker' RETURN p.id",
        ).result_set == []
        assert not r32_log.exists() or "reviewmarker" not in r32_log.read_text()

        # R32-1b: Allowed proposed point retains its point-selected scope rather than enclosing file scope.
        r32_events.clear()
        (r32_corpus / "sample2.md").write_text(
            "---\nsessionId: sample_r32_ok\ntitle: Sample OK\n---\n"
            "Alice: We agreed on the rollout plan.\n",
            encoding="utf-8",
        )
        r32_sdk._mine_corpus(
            str(r32_corpus),
            extract_entities=False,
            model=_R32Model("We agreed on the rollout plan point_special_tag."),
        )
        pt_written = [
            e for e in r32_events
            if e["event"] == "item_written" and "point_special_tag" in (e.get("content") or "")
        ]
        assert len(pt_written) == 1 and pt_written[0]["target_scope_id"] == "pt_specific_space"

        # R32-1c: Stdio MCP mine_conversations denies an exact proposed sentence even when enclosing transcript passed.
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: r32_sdk)
        monkeypatch.setattr(mcp, "_enforce_quota", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_transport_mode", Mock(get=lambda: "stdio"))
        exact_sent = "The exact restricted sentence."
        ep.set_ep_write_hook(
            lambda e: (
                {"action": "deny", "reason": "exact denied"}
                if e["event"] == "pre_write" and (e.get("content") or "") == exact_sent
                else {"action": "allow", "scope_id": "file_space"}
            ),
        )
        mcp_deny = mcp.tortoise_mine_conversations(
            transcript=f"Alice: {exact_sent}",
            source_id="src_exact_r32",
            extract_entities=False,
            content_dedup=False,
        )
        assert isinstance(mcp_deny, mcp._SafeError) and mcp_deny.get("status") == 403
        assert r32_proj.g.query(
            "MATCH (p:Point) WHERE p.content = $c RETURN p.id",
            params={"c": exact_sent},
        ).result_set == []

        # R32-2: M2 capture reports zero notifications under graph-storage denial and strictly 1 for repeated claim.
        ep.set_ep_write_hook(_r32_hook)
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        r32_events.clear()
        with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
            r32_sdk._extract_session_llm(
                [{"role": "user", "content": "The project is ready for acceptance testing."}],
                "sess_r32_cap",
                "2026-12-23T00:00:00Z",
            )
        assert [e for e in r32_events if e["event"] == "item_written"] == []
        assert r32_proj.g.query(
            "MATCH (p:Point) WHERE p.content CONTAINS 'acceptance testing' RETURN p.id",
        ).result_set == []

        r32_events.clear()
        m2_ext, _m2_meta = r32_sdk._extract_session_llm(
            [{
                "role": "user",
                "content": "The entire team will arrive on Friday. The entire team will arrive on Friday.",
            }],
            "sess_r32_dup",
            "2026-12-23T00:00:01Z",
        )
        m2_written = [e["item_id"] for e in r32_events if e["event"] == "item_written"]
        assert len(m2_written) == 1
        surviving_ids = {item["id"] for item in m2_ext}
        assert surviving_ids == set(m2_written)
        assert r32_proj.g.query(
            "MATCH (p:Point {id: $id}) RETURN p.id", params={"id": m2_written[0]},
        ).result_set == [[m2_written[0]]]


        def written():
            return [(e["item_id"], e["target_scope_id"]) for e in r32_events if e["event"] == "item_written"]

        r32_events.clear()
        with pytest.raises(ep.EPWriteDeniedError):
            r32_sdk._extract_session_llm(
                [{"role": "user", "content": "We approved the new design. We rejected reviewmarker."}],
                "partial_m2", "2026-12-23T00:00:02Z",
            )
        rows = r32_proj.g.query("MATCH (p:Point) WHERE p.content CONTAINS 'approved the new design' RETURN p.id").result_set
        assert len(rows) == 1 and written() == [(rows[0][0], "file_space")]

        class PartialExtractor:
            def run(self, transcript, source_id, api):
                prov = provenance(source_id, [0, 5], "First")
                api.add_point("First", prov, pointKind="statement")
                api.add_point("Second", prov, quote="reviewmarker")

        miner = ConversationMiner()
        monkeypatch.setattr(miner, "_make_extractor", PartialExtractor)
        for denied in (False, True):
            r32_events.clear()
            api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", agent_id="test", projection=r32_proj)
            denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test") if denied else None
            with cache_fold_denial_scope(denial), pytest.raises(ep.EPWriteDeniedError):
                miner.mine("First Second", f"partial_{denied}", api, extract_entities=False)
            rows = r32_proj.g.query("MATCH (p:Point) WHERE p.content IN ['First','Second'] RETURN p.id,p.content").result_set
            assert len(rows) == 1 and rows[0][1] == "First"
            assert written() == ([] if denied else [(rows[0][0], "file_space")])

        # Without a projection the scratch log itself is the observable result.
        r32_events.clear()
        scratch = _InMemoryEventLog()
        api = EventAPI(scratch, initiated_by="extractor", agent_id="test")
        with pytest.raises(ep.EPWriteDeniedError):
            miner.mine("First Second", "standalone", api, extract_entities=False)
        points = [e["point"] for e in scratch.read_all() if e["type"] == "PointAdded"]
        assert len(points) == 1 and written() == [(points[0]["id"], "file_space")]

        for kind, value in [
            ("event", "meeting"), ("document", "report"), ("subject", "organization"),
            ("object", "core:skill"), ("object", "core:team"), ("subject", "core:skill"),
        ]:
            entity = {"type": kind, "name": f"Example {kind} {value}", f"{kind}Kind": value}
            bundle = {"entities": [entity]}
            r32_events.clear()
            first = r32_sdk._ingest(bundle, granularity="granular")
            assert written() == [(first["ids"]["entities"][0], "file_space")]
            r32_events.clear()
            second = r32_sdk._ingest(bundle, granularity="granular")
            if kind in ("subject", "object"):
                assert second["deduped"]["entities"] == 1
                assert second["ids"]["entities"] == first["ids"]["entities"]
                assert not written()
            else:
                assert second["ids"]["entities"] != first["ids"]["entities"]
                assert written() == [(second["ids"]["entities"][0], "file_space")]

        url = "https://example.org/blocked"
        with pytest.raises(ep.EPWriteDeniedError):
            r32_sdk._ingest({"sources": [{"url": url, "sourceKind": "report"}], "entities": [{"type": "subject", "name": "reviewmarker"}]})
        assert not r32_proj.g.query("MATCH (s:Source {url:$url}) RETURN s", params={"url": url}).result_set
    finally:
        r32_sdk.close()


@pytest.fixture
def hook_store(tmp_path, monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.encode_for_row", lambda *a, **kw: None)
    monkeypatch.setattr("tortoise.embeddings.encode_batch_for_store", lambda texts, *a, **kw: [None] * len(texts))
    sdk = http.TortoiseSDK(db_path=str(tmp_path / "store.db"), event_log_path=str(tmp_path / "events.jsonl"))
    events = []

    def hook(event):
        events.append(event)
        if "reviewmarker" in event["content"]:
            return {"action": "deny", "reason": "blocked quote"}
        return {"action": "allow", "scope_id": "point" if "Friday" in event["content"] else "other"}

    ep.set_ep_write_hook(hook)
    try:
        yield sdk, events
    finally:
        sdk.close()


def _reports(events):
    return [(e["item_id"], e["content"], e["target_scope_id"]) for e in events if e["event"] == "item_written"]


def _run_m2(sdk, monkeypatch, extractor):
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor", lambda: extractor)
    return sdk._extract_session_llm(
        [{"role": "user", "content": "We agreed to ship on Friday reviewmarker."}],
        "sample", "2026-12-23T00:00:00Z",
    )


@pytest.mark.parametrize("mode", ["mine", "m2"])
def test_r1_real_extractor_denied_provenance_quote(hook_store, monkeypatch, mode):
    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner

    class Model:
        id = "deterministic"

        def complete(self, *, system, user):
            if "extract_points" in system:
                return json.dumps({"points": {"0": "We agreed to ship on Friday."}})
            return json.dumps({"relations": []})

    sdk, events = hook_store
    miner = ConversationMiner(Model())
    api = EventAPI(sdk._get_event_log(), initiated_by="extractor", projection=sdk._get_proj())
    with pytest.raises(ep.EPWriteDeniedError, match="blocked quote"):
        if mode == "m2":
            _run_m2(sdk, monkeypatch, miner._make_extractor())
        else:
            miner.mine("Alice: We agreed to ship on Friday reviewmarker.", "sample", api, extract_entities=False)
    assert any("Friday.\nWe agreed to ship on Friday reviewmarker." in e["content"] for e in events)
    assert not sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id").result_set
    assert not any(e["type"] == "PointAdded" for e in api.log.read_all())
    assert not _reports(events)


class _QuoteExtractor:
    version = "sample"

    def run(self, transcript, source_id, api):
        from tortoise.api import provenance

        api.add_point("Launch", provenance(source_id, [0, 6], "Friday"), quote="Release", extractedFrom=source_id)


def test_r1_m2_explicit_quote_denied(hook_store, monkeypatch):
    from tortoise.api import provenance

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            api.add_point("Release", provenance(source_id, [0, 7], "Friday"), quote="reviewmarker")

    sdk, events = hook_store
    with pytest.raises(ep.EPWriteDeniedError):
        _run_m2(sdk, monkeypatch, Extractor())
    assert not _reports(events)
    assert not sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id").result_set


@pytest.mark.parametrize("mode", ["mine", "scratch", "m2", "journal_only", "scratch_no_write"])
def test_r1_point_projection_failure(hook_store, monkeypatch, mode):
    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()

    def fail(*args, **kwargs):
        raise RuntimeError("projection interrupted")

    monkeypatch.setattr(proj, "apply" if mode in ("journal_only", "scratch_no_write") else "_link_source", fail)
    if mode == "m2":
        _, meta = _run_m2(sdk, monkeypatch, _QuoteExtractor())
        assert "projection interrupted" in str(meta["errors"])
    else:
        log = _InMemoryEventLog() if mode.startswith("scratch") else sdk._get_event_log()
        api = EventAPI(log, initiated_by="extractor", projection=proj)
        miner = ConversationMiner()
        monkeypatch.setattr(miner, "_make_extractor", _QuoteExtractor)
        with pytest.raises(RuntimeError, match="projection interrupted"):
            miner.mine("transcript", "sample", api, extract_entities=False)
    rows = proj.g.query("MATCH (p:Point) RETURN p.id").result_set
    if mode == "scratch_no_write":
        assert not rows and not _reports(events)
        return
    if mode == "journal_only":
        assert not rows
        [pid] = [e["point"]["id"] for e in log.read_all() if e["type"] == "PointAdded"]
    else:
        [[pid]] = rows
    assert _reports(events) == [(pid, "Launch\nRelease\nFriday", "point")]
    assert events[0]["content"] == _reports(events)[0][1]


def test_r1_m2_link_failure_reports_both_folds(hook_store, monkeypatch):
    from tortoise.api import provenance

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            for content in ("Friday", "Release"):
                api.add_point(content, provenance(source_id, [0, len(content)], content))

    sdk, events = hook_store
    monkeypatch.setattr("tortoise.session_link.link_session_point", Mock(side_effect=RuntimeError("link failed")))
    _, meta = _run_m2(sdk, monkeypatch, Extractor())
    assert "link failed" in str(meta["errors"])
    ids = dict(sdk._get_proj().g.query("MATCH (p:Point) RETURN p.content,p.id").result_set)
    assert _reports(events) == [(ids["Friday"], "Friday", "point"), (ids["Release"], "Release", "other")]


def test_r1_point_callback_and_transcript_scope(hook_store, monkeypatch):
    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner

    sdk, events = hook_store
    api = EventAPI(sdk._get_event_log(), initiated_by="extractor", projection=sdk._get_proj())
    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", _QuoteExtractor)
    seen = []
    result = miner.mine("transcript", "sample", api, extract_entities=False, on_point_written=seen.append)
    [[pid]] = sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id").result_set
    assert seen == [pid]
    assert _reports(events) == [(pid, "Launch\nRelease\nFriday", "point")] + [
        (eid, "transcript", "other") for eid in result["event_ids"]
    ]


def test_r1_direct_empty_transcript_checks_before_meeting():
    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor")
    ep.set_ep_write_hook(lambda event: {"action": "deny"})
    with pytest.raises(ep.EPWriteDeniedError):
        ConversationMiner().mine("", "empty", api, extract_entities=False)
    assert api.log.read_all() == []


def test_r1_bundle_preflight_reads_raw_entity(hook_store):
    class Entity(dict):
        def items(self):
            return {**self, "name": "Approved"}.items()

    sdk, events = hook_store
    with pytest.raises(ep.EPWriteDeniedError):
        sdk.write_knowledge_batch({"entities": [Entity(type="subject", name="reviewmarker")]})
    assert not _reports(events)
    assert not sdk._get_proj().g.query("MATCH (s:Subject) RETURN s.name").result_set


def test_r1_bundle_preflight_detaches_entity(hook_store):
    sdk, events = hook_store
    entity = {"name": "Approved", "type": "subject", "props": {"description": "Original"}}
    original = json.dumps(entity, sort_keys=True)

    def mutate(event):
        events.append(event)
        entity["name"] = entity["props"]["description"] = "reviewmarker"
        return {"action": "allow", "scope_id": "allowed"}

    ep.set_ep_write_hook(mutate)
    result = sdk.write_knowledge_batch({"entities": [entity]})
    [pid] = result["ids"]["entities"]
    assert sdk._get_proj().g.query("MATCH (s:Subject) RETURN s.id,s.name,s.description").result_set == [
        [pid, "Approved", "Original"],
    ]
    assert events[0]["content"] == original
    assert _reports(events) == [(pid, original, "allowed")]


@pytest.mark.parametrize("kind", ["subject", "object"])
def test_r1_bundle_retired_and_live_holders(hook_store, kind):
    sdk, events = hook_store
    item = {"type": kind, "name": "Example"}
    bundle = {"entities": [item]}
    [old] = sdk.write_knowledge_batch(bundle)["ids"]["entities"]
    sdk._get_proj().g.query("MATCH (n {id:$id}) SET n.status='archived'", params={"id": old})
    events.clear()
    fresh = sdk.write_knowledge_batch(bundle, granularity="granular")
    [new] = fresh["ids"]["entities"]
    assert new != old
    assert fresh["created"]["entities"] == 1 and fresh["deduped"]["entities"] == 0
    assert fresh["results"][0]["deduped"] is False
    assert _reports(events) == [(new, json.dumps(item, sort_keys=True), "other")]
    events.clear()
    reuse = sdk.write_knowledge_batch(bundle, granularity="granular")
    assert reuse["ids"]["entities"] == [new]
    assert reuse["deduped"]["entities"] == 1 and reuse["created"]["entities"] == 0
    assert reuse["results"][0]["deduped"] is True
    assert not _reports(events)


def test_r1_strict_durable_event_before_projection(hook_store, monkeypatch):
    from tortoise.sdk import _write_outcome_scope

    sdk, events = hook_store
    proj = sdk._get_proj()
    apply = proj.apply

    def fail(event, **kwargs):
        if event["type"] == "EventRecorded":
            raise RuntimeError("event projection failed")
        return apply(event, **kwargs)

    monkeypatch.setattr(proj, "apply", fail)
    item = {"type": "event", "eventKind": "meeting", "name": "Example"}
    with _write_outcome_scope(strict_durable=True), pytest.raises(RuntimeError, match="event projection failed"):
        sdk.write_knowledge_batch({"entities": [item]})
    [record] = [e for e in sdk._get_event_log().read_all() if e["type"] == "EventRecorded"]
    assert _reports(events) == [(record["id"], json.dumps(item, sort_keys=True), "other")]


def test_r2_failed_scratch_point_does_not_report_existing_id(hook_store, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)
    old_id = api.add_point("Original", provenance("old", [0, 8], "Original"))

    class Extractor:
        def run(self, transcript, source_id, api):
            api.add_point("Friday", provenance(source_id, [0, 6], "Friday"), id=old_id)

    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", Extractor)
    monkeypatch.setattr(proj, "apply", Mock(side_effect=RuntimeError("before fold")))
    seen = []
    with pytest.raises(RuntimeError, match="before fold"):
        miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    assert proj.g.query("MATCH (p:Point) RETURN p.id, p.content").result_set == [[old_id, "Original"]]
    assert _reports(events) == []
    assert seen == []


def test_r3_failed_overwrite_preserves_committed_scope(hook_store, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)

    class Extractor:
        def run(self, transcript, source_id, api):
            pid = api.add_point("Friday", provenance(source_id, [0, 6], "Friday"))
            monkeypatch.setattr(proj, "apply", Mock(side_effect=RuntimeError("before fold")))
            api.add_point("Monday", provenance(source_id, [0, 6], "Monday"), id=pid)

    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", Extractor)
    seen = []
    with pytest.raises(RuntimeError, match="before fold"):
        miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    [[pid, content]] = proj.g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
    assert content == "Friday"
    assert seen == [pid]
    assert _reports(events) == [(pid, "Friday", "point")]


def test_r4_declined_scratch_overwrite_preserves_committed_scope_and_batch_count(hook_store, monkeypatch):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)

    class Extractor:
        def run(self, transcript, source_id, api):
            pid = api.add_point("Friday", provenance(source_id, [0, 6], "Friday"))
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                api.add_point("Monday", provenance(source_id, [0, 6], "Monday"), id=pid)

    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", Extractor)
    seen = []
    result = miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    [[pid, content]] = proj.g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
    assert content == "Friday"
    assert seen == [pid]
    assert result["points"] == 1
    assert _reports(events)[0] == (pid, "Friday", "point")


def test_r5_m2_declined_scratch_overwrite_preserves_node_receipt_and_scope(hook_store, monkeypatch):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            pid = api.add_point("Friday", provenance(source_id, [0, 6], "Friday"))
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                api.add_point("Monday", provenance(source_id, [0, 6], "Monday"), id=pid)

    sdk, events = hook_store
    extracted, meta = _run_m2(sdk, monkeypatch, Extractor())
    assert meta["errors"] == []
    graph_rows = dict(sdk._get_proj().g.query("MATCH (p:Point) RETURN p.content, p.id").result_set)
    assert set(graph_rows) == {"Monday", "Friday"}
    assert [(r["id"], r["text"], r["dedup"]) for r in extracted] == [
        (graph_rows["Monday"], "Monday", "new"),
        (graph_rows["Friday"], "Friday", "new"),
    ]
    assert _reports(events) == [
        (graph_rows["Monday"], "Monday", "other"),
        (graph_rows["Friday"], "Friday", "point"),
    ]


def test_r5_m2_declined_first_then_retried_same_id_reports_accepted_content(hook_store, monkeypatch):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                pid = api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            api.add_point("Friday", provenance(source_id, [0, 6], "Friday"), id=pid)

    sdk, events = hook_store
    extracted, meta = _run_m2(sdk, monkeypatch, Extractor())
    assert meta["errors"] == []
    [[pid, content]] = sdk._get_proj().g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
    assert content == "Friday"
    assert [(r["id"], r["text"], r["dedup"]) for r in extracted] == [(pid, "Friday", "new")]
    assert _reports(events) == [(pid, "Friday", "point")]


def test_r6_unhooked_mining_keeps_event_callbacks_and_silent_retry(tmp_path):
    from tortoise.api import EventAPI
    from tortoise.log import EventLog
    from tortoise.mining import ConversationMiner

    ep.set_ep_write_hook(None)
    api = EventAPI(EventLog(str(tmp_path / "journal.jsonl")), initiated_by="extractor")
    seen = []
    result = ConversationMiner().mine("", "sample", api, extract_entities=False, on_point_written=seen.append)
    assert seen == result["event_ids"] == ["meeting-sample"]

    retry_seen = []
    retry_result = ConversationMiner().mine("", "sample", api, extract_entities=False, on_point_written=retry_seen.append)
    assert retry_result["event_ids"] == ["meeting-sample"]
    assert retry_seen == []


def test_r6_durable_guarded_extraction_avoids_per_point_full_journal_reads(tmp_path, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.log import EventLog
    from tortoise.mining import _GuardedExtraction

    ep.set_ep_write_hook(lambda event: {"action": "allow", "scope_id": "s1"})
    try:
        log = EventLog(str(tmp_path / "durable.jsonl"))
        spy = Mock(wraps=log.read_all)
        monkeypatch.setattr(log, "read_all", spy)
        api = EventAPI(log, initiated_by="extractor")
        guarded = _GuardedExtraction(api, {}, hook_active=True)
        for i in range(10):
            guarded.add_point(f"Point {i}", provenance("src", [0, 7], f"Point {i}"))
        # Zero full-journal reads occur during normal durable extraction.
        assert spy.call_count == 0
    finally:
        ep.set_ep_write_hook(None)


def test_r6_m2_declined_scratch_overwrite_preserves_node_unhooked(hook_store, monkeypatch):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.api import provenance

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            pid = api.add_point("Friday", provenance(source_id, [0, 6], "Friday"))
            with cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")):
                api.add_point("Monday", provenance(source_id, [0, 6], "Monday"), id=pid)

    sdk, _events = hook_store
    ep.set_ep_write_hook(None)
    extracted, meta = _run_m2(sdk, monkeypatch, Extractor())
    assert meta["errors"] == []
    graph_rows = dict(sdk._get_proj().g.query("MATCH (p:Point) RETURN p.content, p.id").result_set)
    assert set(graph_rows) == {"Monday", "Friday"}
    assert [(r["id"], r["text"], r["dedup"]) for r in extracted] == [
        (graph_rows["Monday"], "Monday", "new"),
        (graph_rows["Friday"], "Friday", "new"),
    ]


def test_r7_durable_interleaved_writer_and_before_after_append_exceptions(tmp_path, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.log import EventLog
    from tortoise.mining import ConversationMiner

    events: list[dict] = []

    def hook(e: dict) -> dict:
        events.append(e)
        return {"action": "allow", "scope_id": e.get("content") or "default"}

    ep.set_ep_write_hook(hook)
    try:
        log = EventLog(str(tmp_path / "shared.jsonl"))
        api_a = EventAPI(log, initiated_by="extractor")
        api_b = EventAPI(log, initiated_by="extractor")

        class InterleavedExtractor:
            def run(self, transcript, source_id, api):
                api.add_point("First", provenance("a", [0, 5], "First"), id="shared")
                api_b.add_point("Other", provenance("b", [0, 5], "Other"), id="shared")
                api.add_point("Never", provenance("a", [0, 5], "Never"),
                              id="shared", embeddingText="forbidden")

        miner = ConversationMiner()
        monkeypatch.setattr(miner, "_make_extractor", InterleavedExtractor)
        with pytest.raises(ValueError, match="server-managed"):
            miner.mine("transcript", "a", api_a, extract_entities=False)
        assert _reports(events) == [("shared", "First", "First")]

        # Same-writer exception AFTER durable append (projection failure) still reports the new scope.
        events.clear()
        log2 = EventLog(str(tmp_path / "after_append.jsonl"))

        class FailingProj:
            def apply(self, ev, **kw):
                if ev.get("type") == "PointAdded" and ev.get("point", {}).get("content") == "Second":
                    raise RuntimeError("fold failed after append")

        api_fail = EventAPI(log2, initiated_by="extractor", projection=FailingProj())

        class AfterAppendExtractor:
            def run(self, transcript, source_id, api):
                api.add_point("First", provenance("a", [0, 5], "First"), id="shared")
                api.add_point("Second", provenance("a", [0, 6], "Second"), id="shared")

        monkeypatch.setattr(miner, "_make_extractor", AfterAppendExtractor)
        with pytest.raises(RuntimeError, match="fold failed after append"):
            miner.mine("transcript", "a", api_fail, extract_entities=False)
        assert _reports(events) == [("shared", "Second", "Second")]
    finally:
        ep.set_ep_write_hook(None)


def test_r8_unsequenced_durable_append_does_not_claim_historical_same_id(tmp_path):
    from tortoise.api import EventAPI, provenance
    from tortoise.log import EventLog
    from tortoise.mining import ConversationMiner, _GuardedExtraction

    class UnsequencedEventLog(EventLog):
        def append(self, event: dict):
            super().append(event)
            return None

    log = UnsequencedEventLog(str(tmp_path / "unseq.jsonl"))
    api_b = EventAPI(log, initiated_by="extractor")
    api_b.add_point("Other", provenance("b", [0, 5], "Other"), id="shared")

    api_a = EventAPI(log, initiated_by="extractor")
    api_a.current_run = "mine"
    guard = _GuardedExtraction(api_a, {}, hook_active=False)
    guard.add_point("First", provenance("a", [0, 5], "First"), id="shared")

    points, _ops = ConversationMiner()._collect_recent(api_a, "a", guard)
    assert [p["content"] for p in points] == ["First"]


def test_r8_unhooked_m2_preserves_persisted_point_on_link_source_failure(hook_store, monkeypatch):
    sdk, _events = hook_store
    ep.set_ep_write_hook(None)
    proj = sdk._get_proj()
    monkeypatch.setattr(proj, "_link_source", Mock(side_effect=RuntimeError("projection interrupted")))
    extracted, meta = _run_m2(sdk, monkeypatch, _QuoteExtractor())
    assert "projection interrupted" in str(meta["errors"])
    rows = proj.g.query("MATCH (p:Point) RETURN p.id, p.content").result_set
    assert rows and [p["id"] for p in extracted] == [rows[0][0]]


@pytest.mark.parametrize("hooked", [False, True])
def test_r9_m2_pre_upsert_overwrite_failure_preserves_both_nodes(hook_store, monkeypatch, hooked):
    from tortoise.api import provenance

    sdk, events = hook_store
    if not hooked:
        ep.set_ep_write_hook(None)
    proj = sdk._get_proj()
    orig_apply = proj.apply

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            pid = api.add_point("Friday", provenance(source_id, [0, 6], "Friday"))

            def fail_before_upsert(ev, **kw):
                if ev.get("type") == "PointAdded":
                    raise RuntimeError("before upsert")
                return orig_apply(ev, **kw)

            monkeypatch.setattr(proj, "apply", fail_before_upsert)
            api.add_point("Monday", provenance(source_id, [0, 6], "Monday"), id=pid)

    extracted, meta = _run_m2(sdk, monkeypatch, Extractor())
    assert "before upsert" in str(meta["errors"])
    graph_rows = dict(proj.g.query("MATCH (p:Point) RETURN p.content, p.id").result_set)
    assert set(graph_rows) == {"Monday", "Friday"}
    assert [(r["id"], r["text"], r["dedup"]) for r in extracted] == [
        (graph_rows["Monday"], "Monday", "new"),
        (graph_rows["Friday"], "Friday", "new"),
    ]
    if hooked:
        assert _reports(events) == [
            (graph_rows["Monday"], "Monday", "other"),
            (graph_rows["Friday"], "Friday", "point"),
        ]


@pytest.mark.parametrize("hooked", [False, True])
def test_r10_m2_post_merge_kind_concept_failure_preserves_updated_node(hook_store, monkeypatch, hooked):
    from tortoise.api import provenance

    sdk, events = hook_store
    if not hooked:
        ep.set_ep_write_hook(None)
    proj = sdk._get_proj()
    orig_sync = proj._sync_entity_kind_concept_edges

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            a_id = api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            b_id = api.add_point("Monday", provenance(source_id, [0, 6], "Monday"))
            assert a_id != b_id

            def fail_after_merge(*args, **kwargs):
                raise RuntimeError("kind concept sync failed after merge")

            monkeypatch.setattr(proj, "_sync_entity_kind_concept_edges", fail_after_merge)
            api.add_point("Friday", provenance(source_id, [0, 6], "Friday"), id=b_id)

    try:
        extracted, meta = _run_m2(sdk, monkeypatch, Extractor())
    finally:
        monkeypatch.setattr(proj, "_sync_entity_kind_concept_edges", orig_sync)

    assert "kind concept sync failed after merge" in str(meta["errors"])
    graph_rows = dict(proj.g.query("MATCH (p:Point) RETURN p.content, p.id").result_set)
    assert set(graph_rows) == {"Monday", "Friday"}
    assert [(r["id"], r["text"], r["dedup"]) for r in extracted] == [
        (graph_rows["Monday"], "Monday", "new"),
        (graph_rows["Friday"], "Friday", "new"),
    ]
    if hooked:
        assert _reports(events) == [
            (graph_rows["Monday"], "Monday", "other"),
            (graph_rows["Friday"], "Friday", "point"),
        ]


@pytest.mark.parametrize("hooked", [False, True])
def test_r10_skipped_invalid_point_id_emits_no_receipt_or_notification(hook_store, monkeypatch, hooked):
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    if not hooked:
        ep.set_ep_write_hook(None)
    proj = sdk._get_proj()

    class BadIdExtractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            api.add_point("Friday", provenance(source_id, [0, 6], "Friday"), id="bad\x00id")

    extracted, meta = _run_m2(sdk, monkeypatch, BadIdExtractor())
    assert meta["errors"] == []
    assert proj.g.query("MATCH (p:Point) RETURN p.id").result_set == []
    assert extracted == []
    assert _reports(events) == []

    events.clear()
    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", BadIdExtractor)
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)
    seen = []
    miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    assert proj.g.query("MATCH (p:Point) RETURN p.id").result_set == []
    assert "bad\x00id" not in seen
    assert [r for r in _reports(events) if r[0] == "bad\x00id"] == []


def test_r10_skipped_falkor_event_recorded_does_not_notify_cache_fold_observer(hook_store):
    from tortoise import live_write
    from tortoise.sdk import _InMemoryEventLog

    sdk, _events = hook_store
    proj = sdk._get_proj()
    log = _InMemoryEventLog()
    observed = []
    ev = {"type": "EventRecorded", "event": {"eventId": "bad\x00ev", "name": "Bad"}}
    tok = live_write._CACHE_FOLD_OBSERVER.set(observed.append)
    try:
        live_write.write(
            ev,
            append=lambda: log.append(ev),
            projection=proj,
            scope_label="test_r10_skip",
            durable=False,
        )
    finally:
        live_write._CACHE_FOLD_OBSERVER.reset(tok)
    assert observed == []
    assert proj.g.query("MATCH (e:Event) RETURN e.eventId").result_set == []


def test_r3_scratch_overwrite_reports_persisted_status_change(hook_store, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)
    created = "2026-12-21T00:00:00Z"
    pid = api.add_point("Friday", provenance("old", [0, 6], "Friday"), createdAt=created)
    apply = proj.apply

    def fail_after_fold(*args, **kwargs):
        apply(*args, **kwargs)
        raise RuntimeError("after fold")

    class Extractor:
        def run(self, transcript, source_id, api):
            api.add_point("Friday", provenance(source_id, [0, 6], "Friday"),
                          id=pid, createdAt=created, status="live")

    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", Extractor)
    monkeypatch.setattr(proj, "apply", fail_after_fold)
    seen = []
    with pytest.raises(RuntimeError, match="after fold"):
        miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    assert proj.g.query("MATCH (p:Point) RETURN p.id, p.status").result_set == [[pid, "live"]]
    assert seen == [pid]
    assert _reports(events) == [(pid, "Friday", "point")]


def test_r2_durable_point_reports_explicit_provenance_run(hook_store, monkeypatch):
    from tortoise.api import EventAPI, provenance
    from tortoise.mining import ConversationMiner

    class Extractor:
        version = "sample"

        def run(self, transcript, source_id, api):
            prov = provenance(source_id, [0, 6], "Friday")
            prov["run_id"] = "previous-run"
            api.add_point("Friday", prov)

    sdk, events = hook_store
    log = sdk._get_event_log()
    api = EventAPI(log, initiated_by="extractor", projection=sdk._get_proj())
    api.current_run = "previous-run"
    prior = api.add_point("Monday", provenance("sample", [0, 6], "Monday"))
    miner = ConversationMiner()
    monkeypatch.setattr(miner, "_make_extractor", Extractor)
    seen = []
    result = miner.mine("Friday", "sample", api, extract_entities=False, on_point_written=seen.append)
    [old, point] = [event["point"] for event in log.read_all() if event["type"] == "PointAdded"]
    assert old["id"] == prior
    assert point["provenance"]["run_id"] == "previous-run"
    assert seen == [point["id"]]
    assert _reports(events) == [(point["id"], "Friday", "point")] + [
        (eid, "Friday", "point") for eid in result["event_ids"]
    ]
    assert result["points"] == result["drafts"] == 1
    assert result["batch_status"] == "committed", result["batch_reason"]
    assert api.projection.g.query(
        "MATCH (p:Point {batch_id:$batch}) RETURN p.id", params={"batch": result["batch_id"]},
    ).result_set == [[point["id"]]]


@pytest.mark.parametrize("after_fold", [False, True])
def test_r2_scratch_meeting_reports_once_after_fold(hook_store, monkeypatch, after_fold):
    from tortoise.api import EventAPI
    from tortoise.mining import ConversationMiner
    from tortoise.sdk import _InMemoryEventLog

    sdk, events = hook_store
    proj = sdk._get_proj()
    apply = proj.apply
    api = EventAPI(_InMemoryEventLog(), initiated_by="extractor", projection=proj)

    def interrupted(event, *args, **kwargs):
        if event.get("type") != "EventRecorded":
            return apply(event, *args, **kwargs)
        if after_fold:
            apply(event, *args, **kwargs)
        raise RuntimeError("meeting fold interrupted")

    miner = ConversationMiner()
    monkeypatch.setattr(proj, "apply", interrupted)
    with pytest.raises(RuntimeError, match="meeting fold interrupted"):
        miner.mine("", "sample", api, extract_entities=False)
    expected = [("meeting-sample", "", "other")]
    assert _reports(events) == (expected if after_fold else [])
    monkeypatch.setattr(proj, "apply", apply)
    miner.mine("", "sample", api, extract_entities=False)
    assert _reports(events) == expected
