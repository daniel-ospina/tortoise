"""MCP v2 hybrid surface contract tests (#17543, AD-6 / AD-6b / AD-6e / AD-6g / AD-6h)."""
from __future__ import annotations

import json

from tests.test_13036_capstone_v2 import _parse_sse_json
from tests.test_13036_capstone_v2 import seeded as _capstone_seeded

seeded = _capstone_seeded


def _fill(obj, s):
    if isinstance(obj, str):
        if obj.startswith("@") and obj.endswith("@"):
            return s[obj[1:-1]]
        return obj
    if isinstance(obj, list):
        return [_fill(v, s) for v in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, s) for k, v in obj.items()}
    return obj


def _keys_recursive(obj):
    out = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(k)
            out |= _keys_recursive(v)
    elif isinstance(obj, list):
        for v in obj:
            out |= _keys_recursive(v)
    return out


def _list_tools(tc, path="/mcp"):
    r = tc.post(path, json={
        "jsonrpc": "2.0", "id": 7001, "method": "tools/list", "params": {},
    })
    return _parse_sse_json(r)["result"]["tools"]


def test_schema_budget_and_union_free():
    import asyncio

    from tortoise import mcp_server as m
    tools = asyncio.run(m.mcp._list_tools())
    assert len(tools) == 8
    assert {t.name for t in tools} == {
        "tortoise_search", "tortoise_get", "tortoise_explore", "tortoise_ingest",
        "tortoise_discover_tools", "tortoise_read_tool", "tortoise_write_tool",
        "tortoise_admin_tool",
    }
    payload = []
    for t in tools:
        schema = t.parameters
        blob = json.dumps(schema)
        assert "anyOf" not in blob, t.name
        assert "oneOf" not in blob, t.name
        assert "$defs" not in blob, t.name
        payload.append({"name": t.name, "description": t.description,
                        "inputSchema": schema})
    wire = json.dumps({"tools": payload})
    try:
        import tiktoken
        enc = tiktoken.get_encoding("cl100k_base")
        tokens = len(enc.encode(wire))
    except Exception:
        tokens = len(wire) // 4
    assert tokens <= 2000, f"Layer 1 schema budget exceeded: {tokens} tokens"

    # Real enums on closed-choice params
    by_name = {t.name: t.parameters for t in tools}
    search = by_name["tortoise_search"]["properties"]
    assert search["scope"]["enum"] == ["current", "history", "all"]
    assert search["sort"]["enum"] == ["relevance", "confidence", "graph"]
    assert by_name["tortoise_admin_tool"]["properties"]["name"]["type"] == "string"


def test_default_eight_and_toolsets_profile_and_resources(seeded):
    door, _s, _sdk = seeded
    default = _list_tools(door._tc)
    assert len(default) == 8
    assert {t["name"] for t in default} == {
        "tortoise_search", "tortoise_get", "tortoise_explore", "tortoise_ingest",
        "tortoise_discover_tools", "tortoise_read_tool", "tortoise_write_tool",
        "tortoise_admin_tool",
    }
    profiled = _list_tools(door._tc, "/mcp?toolsets=core,author,decide")
    assert len(profiled) == 22
    names = {t["name"] for t in profiled}
    assert {"create_entity", "link_evidence", "rank_options", "conclude_decision"} <= names
    assert "get_at_date" not in names and "graph_overview" not in names
    # Every deferred schema is union-free too.
    for t in profiled[8:]:
        blob = json.dumps(t.get("inputSchema") or t.get("parameters") or {})
        assert "anyOf" not in blob and "oneOf" not in blob and "$defs" not in blob, t["name"]
    # Read-only tortoise:// resources exist.
    r = door._tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 7002, "method": "resources/list", "params": {},
    })
    uris = [x["uri"] for x in _parse_sse_json(r)["result"]["resources"]]
    assert any(u.startswith("tortoise://") for u in uris), uris


def test_core_search_get_explore_and_hygiene(seeded):
    door, s, sdk = seeded
    _, res = door.call("tortoise_search", {"query": "A calibrated seeded claim for the confidence arm."})
    rows = res.get("results") or []
    assert rows and rows[0]["id"] == s["calibrated"]
    keys = _keys_recursive(res)
    assert "embedding" not in keys and "alpha" not in keys and "beta" not in keys
    assert "contentiousness" in rows[0]
    assert rows[0]["contentiousness"] in ("uncontested", "debated", "contested")
    # Browse with no query (replaces list_knowledge overlap)
    _, browse = door.call("tortoise_search", {"limit": 5})
    assert "results" in browse and len(browse["results"]) <= 5
    # scope=history + query is supported (no illegal combo error)
    _, hist = door.call("tortoise_search", {"query": "anything", "scope": "history"})
    assert isinstance(hist, dict) and "results" in hist and "error" not in hist

    _, got = door.call("tortoise_get", {
        "id_or_url": s["claim"], "include_evidence": True,
        "include_source_context": True,
    })
    assert got["id"] == s["claim"]
    assert "why" in got["evidence"] and "provenance" in got["evidence"]
    assert got["source_context"]["available"] in (True, False)
    gkeys = _keys_recursive(got)
    for banned in ("embedding", "alpha", "beta", "variance", "effective_n",
                   "does_not_invalidate_on"):
        assert banned not in gkeys, banned
    assert "contentiousness" in got
    assert "confidence_freshness" in got

    # fresh=True is strictly read-only
    before = sdk._get_point(s["claim"])
    _, fresh = door.call("tortoise_get", {"id_or_url": s["claim"], "fresh": True})
    after = sdk._get_point(s["claim"])
    assert fresh["fresh"]["read_only"] is True
    assert before.get("updatedAt") == after.get("updatedAt")
    assert before.get("ep_dirty_at") == after.get("ep_dirty_at")

    _, explored = door.call("tortoise_explore", {"node_id_or_query": s["claim"], "hops": 1})
    assert explored["entity"]["id"] == s["claim"]


def test_visibility_redaction_on_get_evidence(seeded, monkeypatch):
    from tortoise import mcp_server as m
    from tortoise.ep_visibility import ep_visibility_scope
    _door, s, sdk = seeded  # door fixture establishes the embedded DB
    import tortoise.mcp_v2 as v2
    monkeypatch.setattr(m, "_get_org_sdk", lambda: sdk)
    tok = m._transport_mode.set("stdio")
    try:
        with ep_visibility_scope({s["claim"]}):
            hidden = v2.tortoise_get(s["claim"], include_evidence=True)
    finally:
        m._transport_mode.reset(tok)
    blob = json.dumps(hidden.get("evidence") or {})
    assert s["claim2"] not in blob, "hidden neighbour leaked through why-blocks"
    hkeys = _keys_recursive(hidden)
    assert not ({"alpha", "beta", "variance", "effective_n"} & hkeys)


def test_three_tier_dispatch_and_retired_errors(seeded):
    door, s, _sdk = seeded
    # read tier accepts read, refuses write
    _, r_ok = door.call("tortoise_read_tool", {
        "name": "rank_options", "arguments": {"decision": s["rank_decision"]},
    })
    assert r_ok.get("decision_id") == s["rank_decision"]
    _, r_bad = door.call("tortoise_read_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "nope"},
    })
    assert r_bad.get("code") == "tier_mismatch"

    # write tier accepts additive write, refuses destructive/admin
    _, w_ok = door.call("tortoise_write_tool", {
        "name": "link_entities",
        "arguments": {"relation": "related", "from_id": s["claim"], "to_id": s["claim2"]},
    })
    assert not (isinstance(w_ok, dict) and w_ok.get("error")), w_ok
    _, w_dest = door.call("tortoise_write_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "v2 created point"},
    })
    assert w_dest.get("code") == "tier_mismatch"
    _, w_bad = door.call("tortoise_write_tool", {
        "name": "delete_entity", "arguments": {"id": s["claim2"]},
    })
    assert w_bad.get("code") == "tier_mismatch"

    # admin tier is 2-step preview -> confirmation token (#9660)
    _, preview = door.call("tortoise_admin_tool", {
        "name": "delete_entity", "arguments": {"id": s["claim2"]},
    })
    assert preview.get("deleted") is False and preview.get("preview") is True
    token = preview.get("confirmation")
    assert token
    _, done = door.call("tortoise_admin_tool", {
        "name": "delete_entity",
        "arguments": {"id": s["claim2"], "confirmation": token},
    })
    assert done.get("deleted") is True

    # removed pre-v2 name returns crisp actionable error naming replacement + refresh
    status, err = door.call("tortoise_check_confidence", {"claim_id": s["claim"]})
    assert status == 200
    msg = str(err)
    assert "removed" in msg.lower() or "no longer" in msg.lower()
    assert "refresh" in msg.lower()
    assert "tortoise_get" in msg or "find_knowledge_gaps" in msg

    _, disc = door.call("tortoise_discover_tools", {"domain": "decide"})
    assert disc["count"] == 5 and all(t["toolset"] == "decide" for t in disc["tools"])


def test_deferred_author_decide_history_workspace(seeded, monkeypatch):
    door, s, sdk = seeded
    # author: annotate evidence partial update preserves omitted axes
    door.call("tortoise_admin_tool", {
        "name": "annotate_evidence",
        "arguments": {"id": s["operator"], "bias": 0.1, "precision": 0.9,
                      "consistency": 0.8, "directness": 0.7},
    })
    _, a2 = door.call("tortoise_admin_tool", {
        "name": "annotate_evidence", "arguments": {"id": s["operator"], "bias": 0.3},
    })
    assert a2["annotator_bias"] == 0.3
    assert a2["annotator_precision"] == 0.9
    assert a2["annotator_consistency"] == 0.8
    assert a2["annotator_directness"] == 0.7

    # link_evidence provides supports/refutes + target_ids fan-out
    _, ev = door.call("tortoise_write_tool", {
        "name": "link_evidence",
        "arguments": {"relation": "supports", "from_id": s["claim"], "to_id": s["object"]},
    })
    assert ev.get("is_operator") is True

    # link_provenance: references anchored + extractedFrom post-creation
    _, lp = door.call("tortoise_write_tool", {
        "name": "link_provenance",
        "arguments": {"relation": "references", "from_id": s["source"],
                      "to_id": s["event"], "entity_label": "Event"},
    })
    assert lp.get("linked") is True
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source {url:$u})-[r:references]->(e:Event) RETURN r.sourceVersion",
        params={"u": s["source"]}).result_set
    assert rows, "references edge missing"

    _, lp2 = door.call("tortoise_write_tool", {
        "name": "link_provenance",
        "arguments": {"relation": "extractedFrom", "from_id": s["claim"],
                      "to_id": s["source"]},
    })
    assert lp2.get("linked") is True
    xrows = sdk._get_proj().g.ro_query(
        "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) RETURN s.url",
        params={"id": s["claim"]}).result_set
    assert xrows and xrows[0][0] == s["source"]

    # retract_entity unknown precision + supersede_entity
    _, made = door.call("tortoise_admin_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "to retract"},
    })
    rid = (made.get("node") or made)["id"]
    _, rr = door.call("tortoise_admin_tool", {
        "name": "retract_entity",
        "arguments": {"id": rid, "valid_to_precision": "unknown"},
    })
    assert rr.get("status") == "retracted"
    assert rr.get("validToPrecision") == "unknown"
    _, old = door.call("tortoise_admin_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "old v2"},
    })
    _, new = door.call("tortoise_admin_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "new v2"},
    })
    _, sup = door.call("tortoise_admin_tool", {
        "name": "supersede_entity",
        "arguments": {"old_id": (old.get("node") or old)["id"],
                      "new_id": (new.get("node") or new)["id"]},
    })
    assert sup.get("invalidated") is True or sup.get("superseded") is True

    # decide: find_knowledge_gaps, conclude_decision
    _, gaps = door.call("tortoise_read_tool", {
        "name": "find_knowledge_gaps", "arguments": {"query": "capstone", "limit": 3},
    })
    assert "results" in gaps
    _, dec = door.call("tortoise_admin_tool", {
        "name": "create_entity",
        "arguments": {"type": "event", "name": "decide v2",
                      "props": {"eventKind": "decision"}},
    })
    did = (dec.get("node") or dec)["id"]
    _, opt = door.call("tortoise_admin_tool", {
        "name": "create_entity",
        "arguments": {"type": "object", "name": "opt v2",
                      "props": {"objectKind": "core:thing"}},
    })
    oid = (opt.get("node") or opt)["id"]
    _, concl = door.call("tortoise_write_tool", {
        "name": "conclude_decision",
        "arguments": {"decision_id": did, "option_id": oid},
    })
    assert concl["decision_id"] == did and concl["selected"] == [oid]

    # history: get_at_date, belief_timeline
    _, hist = door.call("tortoise_read_tool", {
        "name": "get_at_date",
        "arguments": {"point_id": s["claim"], "at_date": "2030-01-01"},
    })
    assert hist.get("status") == "found"
    _, tl = door.call("tortoise_read_tool", {
        "name": "belief_timeline", "arguments": {"topic": "capstone-topic"},
    })
    assert tl["result"] and tl["result"][0]["decision_id"] == s["topic_decision"]

    # workspace: graph_overview trimmed sections, sources, check_connection, URL elicitation
    _, ov = door.call("tortoise_read_tool", {
        "name": "graph_overview", "arguments": {"section": "taxonomy"},
    })
    assert "Point" in ov
    _, sources = door.call("tortoise_read_tool", {
        "name": "list_workspace_sources", "arguments": {},
    })
    assert "sources" in sources
    _, conn = door.call("tortoise_read_tool", {
        "name": "check_connection", "arguments": {},
    })
    assert "connected" in conn
    from tortoise import mcp_server as _m
    monkeypatch.setattr(
        _m, "tortoise_onboarding_github_connect",
        lambda: {"auth_url": "https://example.test/github/connect"})
    _, cfg = door.call("tortoise_admin_tool", {
        "name": "configure_workspace_source",
        "arguments": {"source": "github", "action": "connect"},
    })
    assert cfg.get("requires_user") is True
    assert cfg.get("auth_url") == "https://example.test/github/connect"
    assert cfg.get("elicitation")


def test_conclude_decision_fails_closed_when_prior_menu_unreadable(monkeypatch):
    """A failed prior-menu read must abort before any selectedIn write/rollback."""
    from tortoise import mcp_v2

    calls = []

    class _G:
        def ro_query(self, *a, **k):
            raise RuntimeError("menu read unavailable")

    class _Sdk:
        def get_entity(self, eid):
            if eid == "d1":
                return {"id": "d1", "eventKind": "decision"}
            return {"id": eid}

        def _get_proj(self):
            return type("P", (), {"g": _G()})()

        def link_entities(self, *a, **k):
            calls.append(("link", a, k))

        def update_knowledge(self, *a, **k):
            calls.append(("update", a, k))

    monkeypatch.setattr(mcp_v2, "_sdk", lambda: _Sdk())
    monkeypatch.setattr(mcp_v2, "_call", lambda fn, *a, **k: fn(*a, **k))
    out = mcp_v2.conclude_decision("d1", "o1")
    assert isinstance(out, dict) and "menu read unavailable" in str(out)
    assert calls == []


def test_registry_and_live_surface_match_and_all_targets_resolve():
    """Replacement for the retired pre-v2 surface-resolution guard."""
    import asyncio

    from tortoise import mcp_server as m
    from tortoise import mcp_v2
    from tortoise.tool_registry import TOOL_REGISTRY

    tools = asyncio.run(m.mcp.list_tools())
    assert {t.name for t in tools} == {t.name for t in TOOL_REGISTRY}
    assert {t.name for t in TOOL_REGISTRY} == set(mcp_v2.CORE_TOOLS)
    for name in mcp_v2.CORE_TOOLS:
        handler = mcp_v2.CORE_HANDLERS[name]
        assert callable(handler), name
    for name, spec in mcp_v2.DEFERRED_TOOLS.items():
        assert spec.handler is None or callable(spec.handler), name
        assert spec.toolset in mcp_v2.TOOLSETS, name


def test_live_core_sdk_bindings_are_consumed():
    """#3904 carried to v2: every declared core sdk_method is approved and read."""
    import ast
    import inspect
    from pathlib import Path

    from tortoise import mcp_server, mcp_v2
    from tortoise.tool_registry import TOOL_REGISTRY

    decl_path = Path(__file__).resolve().parents[1] / "tortoise" / "__all__.py"
    ns: dict = {}
    exec(compile(decl_path.read_text(encoding="utf-8"), str(decl_path), "exec"), ns)
    approved = ns["__all__"]
    attrs: set[str] = set()
    for module in (mcp_v2, mcp_server):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.Attribute):
                attrs.add(node.attr)
    for t in TOOL_REGISTRY:
        if not t.sdk_method:
            continue
        assert t.sdk_method in approved, t.name
        assert t.sdk_method in attrs, (t.name, t.sdk_method)
