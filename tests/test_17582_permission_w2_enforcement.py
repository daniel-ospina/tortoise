"""#17582 (Perm-W2) — Space-ID pre-filter, entity coverage, raw-source altitude
stripping, and delete/share action gates on the policy-agnostic seam."""
from __future__ import annotations

import contextlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tortoise import entity_reads
from tortoise import ep_visibility as ep
from tortoise import hosted_api as ha
from tortoise.ep_visibility import (
    ActionDeniedError,
    VisibilityFrame,
    current_allowed_space_ids,
    current_visibility_frame,
    ep_visibility_scope,
    is_raw_source_allowed,
    require_action,
    resolve_request_visibility,
    set_ep_visibility_resolver,
    strip_raw_source_fields,
)
from tortoise.record_lexical import rpc_text_statement, text_statement
from tortoise.record_vector import knn_statement
from tortoise.sdk import TortoiseSDK

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase/migrations/20261228000000_permission_v2_tables.sql"


@pytest.fixture(autouse=True)
def _restore_resolver():
    previous = ep.get_ep_visibility_resolver()
    set_ep_visibility_resolver(None)
    try:
        yield
    finally:
        set_ep_visibility_resolver(previous)


def _frames(**overrides):
    gates = {
        "can_read": True,
        "can_write": True,
        "can_delete": True,
        "can_share_internal": True,
        "can_share_external": True,
    }
    gates.update(overrides.pop("action_gates", {}))
    return {
        "visible_ids": frozenset({"p1"}),
        "allowed_space_ids": frozenset({"space-a"}),
        "all_spaces": False,
        "allow_raw_sources": False,
        "raw_source_allowed_spaces": frozenset({"space-a"}),
        "action_gates": gates,
        **overrides,
    }


# ── 1. Migration contract ────────────────────────────────────────────────────

def test_migration_v2_contract():
    assert MIGRATION.name > "20261227015000_record_drop_legacy_float32_hnsw.sql"
    subprocess.run(
        ["bash", ".github/scripts/check-migration-append-only", "prefix"],
        cwd=ROOT, check=True,
    )
    sql = " ".join(MIGRATION.read_text().lower().split())
    for table in ("org_groups", "org_group_members", "org_agents",
                  "org_agent_grants", "org_space_grants"):
        assert f"create table if not exists public.{table} (" in sql
        assert f"alter table public.{table} enable row level security" in sql
        assert f"revoke all on public.{table} from public, anon, authenticated" in sql
        assert f"grant all on public.{table} to service_role" in sql
    for table in ("org_permission_settings", "graphs"):
        assert f"alter table public.{table} add column if not exists policy_epoch bigint not null default 1" in sql
    assert "create or replace function public.increment_policy_epoch(" in sql
    assert "security definer set search_path = ''" in sql
    assert "create or replace function public.record_item_allowed_by_space(" in sql
    assert sql.count("p_allowed_space_ids text[] default null") >= 5
    assert sql.count("p_graph_namespace text default null") >= 6
    assert sql.count("_ois.item_id = coalesce(t.id, t.node_key)") >= 7
    assert sql.count("_ois.graph_namespace = p_graph_namespace") >= 6
    assert "s.graph_namespace = p_graph_namespace" in sql
    assert "org_item_scopes" in sql and "any(p_allowed_space_ids)" in sql


# ── 2. Visibility frame seam ────────────────────────────────────────────────

def test_resolver_frame_noop_and_fail_closed():
    # No resolver: unfiltered single-tenant no-op fast path.
    assert current_visibility_frame() is None
    assert current_allowed_space_ids() is None
    assert is_raw_source_allowed() is True
    assert ep.action_allowed("can_delete") is True
    require_action("can_delete")

    set_ep_visibility_resolver(lambda _ctx: _frames())
    frame = resolve_request_visibility({"org_id": "o"})
    assert frame is not None
    assert frame.visible_ids == frozenset({"p1"})
    assert frame.allowed_space_ids == frozenset({"space-a"})
    assert frame.all_spaces is False
    assert frame.action_allowed("can_delete") is True
    assert frame.raw_allowed("space-a") is True
    assert frame.raw_allowed("space-b") is False

    # Invalid data and raises both fail closed.
    invalid_values = [
        "not-a-set",
        {"visible_ids": 42},
        {"visible_ids": ["p1"], "action_gates": {"can_delete": "yes"}},
        {"visible_ids": ["p1"], "all_spaces": "yes"},
    ]
    for bad in invalid_values:
        set_ep_visibility_resolver(lambda _ctx, value=bad: value)
        frame = resolve_request_visibility({"org_id": "o"})
        assert frame.visible_ids == frozenset()
        assert frame.allowed_space_ids == frozenset()
        assert frame.allow_raw_sources is False
        assert frame.action_allowed("can_delete") is False
        assert frame.action_allowed("can_share_external") is False
    for bad_frame in (
        VisibilityFrame(visible_ids=frozenset({"p1"}), all_spaces="false",
                        allow_raw_sources="false"),
        VisibilityFrame(visible_ids=frozenset({"p1"}), all_spaces=True,
                        allow_raw_sources=1),
    ):
        set_ep_visibility_resolver(lambda _ctx, value=bad_frame: value)
        frame = resolve_request_visibility({"org_id": "o"})
        assert frame.visible_ids == frozenset()
        assert frame.allowed_space_ids == frozenset()
        assert frame.all_spaces is False
        assert frame.allow_raw_sources is False
    # A space-scoped frame with no ID set fails closed on the graph-ID path.
    set_ep_visibility_resolver(lambda _ctx: VisibilityFrame(
        visible_ids=None, all_spaces=False,
        allowed_space_ids=frozenset({"space-a"})))
    frame = resolve_request_visibility({"org_id": "o"})
    assert frame.visible_ids == frozenset()
    assert frame.allowed_space_ids == frozenset({"space-a"})
    set_ep_visibility_resolver(lambda _ctx: {
        "visible_ids": None, "all_spaces": False,
        "allowed_space_ids": ["space-a"], "allow_raw_sources": True,
    })
    frame = resolve_request_visibility({"org_id": "o"})
    assert frame.visible_ids == frozenset()
    assert frame.allowed_space_ids == frozenset({"space-a"})
    with ep_visibility_scope(VisibilityFrame(
        visible_ids=frozenset({"p1"}), all_spaces=False,
        allowed_space_ids=None, allow_raw_sources=True,
    )):
        assert current_allowed_space_ids() == frozenset()
    set_ep_visibility_resolver(lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    frame = resolve_request_visibility({"org_id": "o"})
    assert frame.visible_ids == frozenset()
    assert frame.action_allowed("can_read") is False

    # Legacy iterable resolver stays the ID-only contract (raw + actions open).
    set_ep_visibility_resolver(lambda _ctx: frozenset({"n1"}))
    frame = resolve_request_visibility({"org_id": "o"})
    assert frame.visible_ids == frozenset({"n1"})
    assert frame.allow_raw_sources is True
    assert frame.action_gates is None
    assert frame.allowed_space_ids is None


def test_frame_scope_and_http_offload_bind_structured_fields():
    set_ep_visibility_resolver(
        lambda _ctx: _frames(
            action_gates={"can_delete": False, "can_share_external": False})
    )
    with ep_visibility_scope(VisibilityFrame(
        visible_ids=frozenset({"p1"}),
        allowed_space_ids=frozenset({"space-a"}),
        all_spaces=False,
        allow_raw_sources=False,
        raw_source_allowed_spaces=frozenset({"space-a"}),
        action_gates={**_frames()["action_gates"], "can_delete": False},
    )):
        assert current_visibility_frame().allowed_space_ids == frozenset({"space-a"})
        assert current_allowed_space_ids() == frozenset({"space-a"})
        assert is_raw_source_allowed("space-a") is True
        assert is_raw_source_allowed("space-b") is False
        with pytest.raises(ActionDeniedError) as caught:
            require_action("can_delete")
        assert caught.value.code == "delete_denied"

        # A nested scope can only narrow the restructured gates.
        with ep_visibility_scope(VisibilityFrame(
            visible_ids=None,
            all_spaces=True,
            allow_raw_sources=True,
            action_gates={"can_read": True, "can_write": True,
                          "can_delete": False, "can_share_internal": False,
                          "can_share_external": False},
        )):
            assert ep.action_allowed("can_read") is True
            assert ep.action_allowed("can_delete") is False

    with ep_visibility_scope(VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=False,
        raw_source_allowed_spaces=None, action_gates=None,
    )), ep_visibility_scope(VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=False,
        raw_source_allowed_spaces=frozenset({"space-a"}),
        action_gates=None,
    )):
        assert is_raw_source_allowed("space-a") is False

    # The declared target Space on the request context permits that Space's
    # raw fields when it is in the frame's raw allow-list.
    # pre_resolved frames are validated/normalized too: a malformed frame
    # fails closed instead of being trusted verbatim.
    with ep._request_ep_visibility_frame(
        {"surface": "http", "authenticated": True},
        pre_resolved=VisibilityFrame(
            visible_ids=frozenset({"p1"}), all_spaces="false",
            allow_raw_sources="false"),
    ):
        assert ep.current_ep_visibility_scope() == frozenset()
        assert is_raw_source_allowed() is False
        assert ep.action_allowed("can_read") is False
    with ep_visibility_scope(VisibilityFrame(
        visible_ids=None, all_spaces=False,
        allowed_space_ids=frozenset({"space-a"}),
    )):
        assert ep.current_ep_visibility_scope() == frozenset()
        assert current_allowed_space_ids() == frozenset({"space-a"})

    with ep._request_ep_visibility_frame(
        {"surface": "http", "authenticated": True,
         "headers": {"x-tortoise-scope": "space-a"}},
        pre_resolved=VisibilityFrame(
            visible_ids=None, all_spaces=True, allow_raw_sources=False,
            raw_source_allowed_spaces=frozenset({"space-a"}),
            action_gates=None),
    ):
        assert is_raw_source_allowed() is True
    with ep._request_ep_visibility_frame(
        {"surface": "http", "authenticated": True,
         "headers": {"x-tortoise-scope": "space-b"}},
        pre_resolved=VisibilityFrame(
            visible_ids=None, all_spaces=True, allow_raw_sources=False,
            raw_source_allowed_spaces=frozenset({"space-a"}),
            action_gates=None),
    ):
        assert is_raw_source_allowed() is False


@pytest.mark.asyncio
async def test_http_async_bind_binds_frame_through_offload():
    set_ep_visibility_resolver(
        lambda _ctx: _frames(action_gates={"can_delete": False})
    )
    with ep._request_ep_visibility_frame(None):
        await ha._bind_http_ep_visibility_async({"org_id": "org-17582"})
        assert current_allowed_space_ids() == frozenset({"space-a"})
        assert ep.action_allowed("can_delete") is False
        assert is_raw_source_allowed() is False
        assert ep.action_allowed("can_read") is True


# ── 3. Space pre-filter pushed into SQL before LIMIT ─────────────────────────

def test_space_prefilter_reaches_lexical_and_vector_sql():
    scope = SimpleNamespace(org_id="org-1", graph_id="g-1", graph_namespace="ns-1")
    frame = VisibilityFrame(
        visible_ids=frozenset({"p1", "p2"}),
        allowed_space_ids=frozenset({"space-b", "space-a"}),
        all_spaces=False,
        allow_raw_sources=True,
        action_gates=None,
    )
    with ep._request_ep_visibility_frame(
        {"surface": "http", "authenticated": True, "graph_namespace": "ns-1"},
        pre_resolved=frame,
    ):
        assert ep.current_graph_namespace() == "ns-1"
        for entity_type in ("point", "object", "subject", "event", "source"):
            sql, params = rpc_text_statement(entity_type, scope, "needle", 5)
            assert params[-2] == ["space-a", "space-b"]
            assert params[-1] == "ns-1"
            assert sql.count("%s") == len(params), (entity_type, sql, params)
        direct_sql, direct_params = text_statement(
            "point", scope, "needle", 5, engine="tsvector")
        assert "record_item_allowed_by_space" in direct_sql
        assert ["space-a", "space-b"] in direct_params
        assert "ns-1" in direct_params
        vector_sql, vector_params = knn_statement(
            "point", scope, [0.1, 0.2], 5)
        assert "record_item_allowed_by_space" in vector_sql
        assert ["space-a", "space-b"] in vector_params
        assert "ns-1" in vector_params

    # Unfiltered caller: legacy SQL shape, no space predicate.
    unfiltered_sql, _ = text_statement(
        "point", scope, "needle", 5, engine="tsvector")
    assert "record_item_allowed_by_space" not in unfiltered_sql
    vector_sql, _ = knn_statement("point", scope, [0.1, 0.2], 5)
    assert "record_item_allowed_by_space" not in vector_sql
    # The RPC still passes the optional NULL args so the upgraded function is
    # addressed, and its filter is a no-op.
    _, params = rpc_text_statement("point", scope, "needle", 5)
    assert params[-2] is None and params[-1] is None


# ── 4. Raw-source altitude stripping ────────────────────────────────────────

def test_raw_source_fields_strip_preserves_distilled_payload():
    payload = {
        "id": "p1",
        "content": "distilled claim",
        "summary": "distilled summary",
        "raw_content": "raw body",
        "transcript": "verbatim transcript",
        "raw_quote": "raw quote",
        "excerpt": "excerpt",
        "verbatim_text": "verbatim",
        "quote": "verbatim span",
        "turns": [{"text": "turn one"}],
        "nested": {"content": "keep me", "quote": "drop me"},
    }
    # No frame: unchanged.
    assert strip_raw_source_fields(payload) is payload
    with ep_visibility_scope(VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=False,
        raw_source_allowed_spaces=frozenset({"space-a"}),
        action_gates=None,
    )):
        stripped = strip_raw_source_fields(payload)
        assert stripped["content"] == "distilled claim"
        assert stripped["summary"] == "distilled summary"
        assert stripped["nested"] == {"content": "keep me"}
        for raw_key in ("raw_content", "transcript", "raw_quote", "excerpt",
                        "verbatim_text", "quote", "turns"):
            assert raw_key not in stripped
        # `turns` as a COUNT stays intact (session list parity).
        assert strip_raw_source_fields({"turns": 4}) == {"turns": 4}
        # The internal strip helper applies the same altitude rule.
        assert ep.strip_internal_ep_props(dict(payload))["content"] == "distilled claim"
        assert "quote" not in ep.strip_internal_ep_props(dict(payload))
        # Per-space raw allow: allowed for space-a, stripped for space-b,
        # including rows carrying their own scope_id/space_id property.
        assert strip_raw_source_fields(payload, space_id="space-a") is payload
        assert "quote" not in strip_raw_source_fields(payload, space_id="space-b")
        assert strip_raw_source_fields(
            {**payload, "space_id": "space-a"})["quote"] == "verbatim span"
        assert "quote" not in strip_raw_source_fields(
            {**payload, "space_id": "space-b"})
    with ep_visibility_scope(VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=True,
        action_gates=None,
    )):
        assert strip_raw_source_fields(payload) is payload
        assert ep.strip_internal_ep_props(dict(payload))["quote"] == "verbatim span"


def test_drop_vector_props_honors_row_and_request_space_for_raw_fields():
    from tortoise.sdk import _drop_vector_props

    frame = VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=False,
        raw_source_allowed_spaces=frozenset({"space-a"}),
        action_gates=None,
    )
    with ep_visibility_scope(frame):
        allowed_row = _drop_vector_props(
            {"space_id": "space-a", "quote": "allowed", "embedding": [1.0]})
        assert allowed_row["quote"] == "allowed"
        assert "embedding" not in allowed_row
        denied_row = _drop_vector_props(
            {"space_id": "space-b", "quote": "secret"})
        assert "quote" not in denied_row
    with ep._request_ep_visibility_frame(
        {"surface": "http", "authenticated": True,
         "headers": {"x-tortoise-scope": "space-a"}},
        pre_resolved=frame,
    ):
        assert _drop_vector_props({"quote": "from header"})["quote"] == "from header"


def test_sdk_entity_read_strips_quote_when_raw_denied(tmp_path):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "raw17582.db"),
        event_log_path=str(tmp_path / "events17582.jsonl"),
    )
    pid = sdk._create_point(
        "statement", "Distilled claim text", dedup=False,
        quote="verbatim raw span here",
    )["id"]
    visible = VisibilityFrame(
        visible_ids=frozenset({pid}), all_spaces=True,
        allow_raw_sources=True, action_gates=None,
    )
    with ep_visibility_scope(visible):
        props = sdk.get_entity(pid)
        assert props["content"] == "Distilled claim text"
        assert props["quote"] == "verbatim raw span here"
    denied = VisibilityFrame(
        visible_ids=frozenset({pid}), all_spaces=False,
        allowed_space_ids=frozenset({"space-a"}),
        allow_raw_sources=False, action_gates=None,
    )
    with ep_visibility_scope(denied):
        props = sdk.get_entity(pid)
        assert props["content"] == "Distilled claim text"
        assert "quote" not in props


# ── 5. Complete entity coverage: hidden root cannot leak via relations ──────

def test_entity_relations_hidden_root_and_neighbour_do_not_leak(tmp_path):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ent17582.db"),
        event_log_path=str(tmp_path / "events-ent17582.jsonl"),
    )
    hidden_root = sdk._create_point(
        "statement", "Hidden root claim", dedup=False)["id"]
    visible_neighbour = sdk._create_point(
        "statement", "Visible neighbour claim", dedup=False)["id"]
    sdk._create_direct_edge("IMPL", hidden_root, visible_neighbour, direction="->")
    proj = sdk._get_proj()

    with ep_visibility_scope(frozenset({visible_neighbour})):
        hidden_body, candidates = entity_reads.entity_relations(
            proj, hidden_root, limit=10)
        assert hidden_body["entity"] is None
        assert hidden_body["relations"] == []
        assert candidates == 0
        # Direct by-id lookup stays closed too.
        assert sdk.get_entity(hidden_root) == {}
        visible_body, _ = entity_reads.entity_relations(
            proj, visible_neighbour, limit=10)
        assert visible_body["entity"] is not None
        assert hidden_root not in str(visible_body)


# ── 6. Delete / share action gates (SDK + REST) ─────────────────────────────

def _seed_session_graph(proj, sid: str, pid: str) -> None:
    from operator import methodcaller

    from tortoise.projection import _replay_write_scope

    def _cypher(cypher: str, params: dict):
        with _replay_write_scope():
            return methodcaller("query", cypher, params=params)(proj.g).result_set

    _cypher(
        "MERGE (s:Session {id:$sid}) SET s.created_at='2026-12-20T01:00:00Z', "
        "s.turn_count=0",
        {"sid": sid},
    )
    _cypher(
        "MATCH (s:Session {id:$sid}) MERGE (p:Point {id:$pid}) "
        "SET p.content=$content, p.pointKind='statement' "
        "MERGE (s)-[:CONTAINS]->(p)",
        {"sid": sid, "pid": pid, "content": f"body of {pid}"},
    )


@pytest.fixture
def rest_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "rest17582.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    ha._FALLBACK_KEEPALIVE.clear()
    prev_overrides = dict(ha.app.dependency_overrides)
    org = {
        "org_id": "org-17582",
        "key_id": None,
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "org-17582",
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return dict(org)

    async def _override_user():
        return {"user_id": "u-17582", "email": "u@example.test"}

    ha.app.dependency_overrides[ha.get_current_org_session_ungated] = _override_org
    ha.app.dependency_overrides[ha.get_current_user] = _override_user
    client = TestClient(ha.app)
    sdk = TortoiseSDK(db_path=db_file, namespace="org-17582")
    proj = sdk._get_proj()
    try:
        yield SimpleNamespace(client=client, sdk=sdk, proj=proj, org=org)
    finally:
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()
        ha.app.dependency_overrides.clear()
        for key, value in prev_overrides.items():
            ha.app.dependency_overrides[key] = value


def test_sdk_delete_gate_denies_and_preserves_node(tmp_path):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "del17582.db"),
        event_log_path=str(tmp_path / "events-del17582.jsonl"),
    )
    pid = sdk._create_point(
        "statement", "Delete gate target", dedup=False)["id"]
    deny = VisibilityFrame(
        visible_ids=frozenset({pid}), all_spaces=True, allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": True, "can_delete": False,
                      "can_share_internal": True, "can_share_external": True},
    )
    with ep_visibility_scope(deny):
        for call in (
            lambda: sdk._delete_point(pid),
            lambda: sdk._delete(pid),
            lambda: sdk._delete_entity(pid),
            lambda: sdk.delete_memory_graph("org", "graph"),
            lambda: sdk.remove_member("user-1"),
            lambda: sdk.revoke_key("key-1"),
            lambda: sdk._apikey_revoke("key-1"),
        ):
            with pytest.raises(ActionDeniedError) as caught:
                call()
            assert caught.value.code == "delete_denied"
        assert sdk.get_entity(pid), "denied delete must not destroy the node"
    allow = VisibilityFrame(
        visible_ids=frozenset({pid}), all_spaces=True, allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": True, "can_delete": True,
                      "can_share_internal": True, "can_share_external": True},
    )
    with ep_visibility_scope(allow):
        assert sdk._delete_point(pid) is True


def test_rest_delete_share_and_raw_gates_fail_closed(rest_env, monkeypatch):
    sid, pid = "session_17582vis", "p-17582-vis"
    _seed_session_graph(rest_env.proj, sid, pid)
    full_gates = {
        "can_read": True, "can_write": True, "can_delete": True,
        "can_share_internal": True, "can_share_external": True,
    }

    def _set_frame(*, allow_raw=False, action_gates=None):
        set_ep_visibility_resolver(lambda _ctx: {
            "visible_ids": frozenset({sid, pid}),
            "allowed_space_ids": frozenset({"space-a"}),
            "all_spaces": False,
            "allow_raw_sources": allow_raw,
            "raw_source_allowed_spaces": frozenset(),
            "action_gates": {**full_gates, **(action_gates or {})},
        })

    # Raw transcript read refused 403 when raw access is denied.
    _set_frame(allow_raw=False)
    denied = rest_env.client.get(f"/v1/sessions/{sid}")
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"]["error_code"] == "raw_read_denied"

    # Delete route denied 403 with structured code, node survives.
    _set_frame(allow_raw=True, action_gates={"can_delete": False})
    deleted = rest_env.client.request("DELETE", f"/v1/sessions/{sid}")
    assert deleted.status_code == 403, deleted.text
    assert deleted.json()["detail"]["error_code"] == "delete_denied"
    rows = rest_env.proj.g.query(
        "MATCH (s:Session {id:$sid}) RETURN count(s)", params={"sid": sid}
    ).result_set
    assert rows[0][0] == 1

    # Share gates: invite (internal) and export (external).
    _set_frame(allow_raw=True, action_gates={"can_share_internal": False})
    invite = rest_env.client.post(
        "/v1/invites", json={"org_id": "org-17582", "email": "a@example.test"})
    assert invite.status_code == 403, invite.text
    assert invite.json()["detail"]["error_code"] == "share_internal_denied"

    async def _require_owner(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ha, "_require_owner", _require_owner)

    async def _org_node(*_args, **_kwargs):
        return {"id": "org-17582", "name": "Org", "graph_name": "org-17582",
                "deleted_at": None}

    monkeypatch.setattr(ha, "_org_node", _org_node)
    _set_frame(allow_raw=True, action_gates={"can_share_external": False})
    export = rest_env.client.get("/v1/organizations/org-17582/export")
    assert export.status_code == 403, export.text
    assert export.json()["detail"]["error_code"] == "share_external_denied"

    # Share gate must see the AUTHENTICATED frame on routes auth'd via
    # get_current_user (they bind the user/org frame before requiring action).
    set_ep_visibility_resolver(lambda ctx: {
        "visible_ids": frozenset({sid, pid}),
        "allowed_space_ids": frozenset({"space-a"}),
        "all_spaces": False,
        "allow_raw_sources": True,
        "action_gates": {**full_gates, "can_share_internal": False},
    } if ctx.get("authenticated") and ctx.get("user_id") else None)
    invite_auth = rest_env.client.post(
        "/v1/invites", json={"org_id": "org-17582", "email": "b@example.test"})
    assert invite_auth.status_code == 403, invite_auth.text
    assert invite_auth.json()["detail"]["error_code"] == "share_internal_denied"

    # Connector DELETE is gated; GET is a read and is not delete-denied.
    _set_frame(allow_raw=True, action_gates={"can_delete": False})
    conn_del = rest_env.client.delete("/v1/connectors/00000000-0000-4000-8000-000000000001")
    assert conn_del.status_code == 403, conn_del.text
    assert conn_del.json()["detail"]["error_code"] == "delete_denied"
    conn_get = rest_env.client.get("/v1/connectors/00000000-0000-4000-8000-000000000001")
    assert conn_get.status_code != 403 or "delete_denied" not in str(conn_get.text)

    # Allowed: legacy/raw-enabled frame reads the session detail normally.
    _set_frame(allow_raw=True)
    ok = rest_env.client.get(f"/v1/sessions/{sid}")
    assert ok.status_code == 200, ok.text


def test_mcp_action_denial_is_structured_not_server_fault():
    from tortoise import mcp_server
    from tortoise.ep_visibility import require_action

    deny = VisibilityFrame(
        visible_ids=None, all_spaces=True, allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": True, "can_delete": False,
                      "can_share_internal": True, "can_share_external": True},
    )
    token = mcp_server._transport_mode.set("http")
    try:
        with ep_visibility_scope(deny):
            refusal = mcp_server._safe(lambda: require_action("can_delete"))
    finally:
        mcp_server._transport_mode.reset(token)
    assert isinstance(refusal, dict)
    assert refusal["error_code"] == "delete_denied"
    assert refusal["code"] == "delete_denied"
    assert refusal["action"] == "can_delete"
    assert "err_" not in str(refusal.get("error", ""))
