"""#13036 capstone V2 — MCP v2 Hybrid surface payload contract (#17543).

Fresh-context successor to the pre-v2 flat-surface capstone: one embedded store, one
authenticated tenant MCP transport, and payload assertions on the 8-tool Layer 1 core,
deferred toolsets, tier dispatch, and clean-break removed-name errors.
"""
from __future__ import annotations

import os

# TORTOISE_SECRET_PEPPER is mandatory for auth module import.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import json

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.tool_registry import TOOL_REGISTRY

LIVE_TOOLS = frozenset(t.name for t in TOOL_REGISTRY)

def _parse_sse_json(r):
    """Parse a body that may be SSE-framed (event: message data: {...}).

    A tool may emit MCP notifications (e.g. tools/list_changed from deferred
    toolset discovery) before its JSON-RPC response; return the response event.
    """
    text = r.text
    if text.startswith("event:") or "\ndata: " in text:
        msgs = []
        for line in text.splitlines():
            if line.startswith("data: "):
                import json
                try:
                    msgs.append(json.loads(line[len("data: "):]))
                except ValueError:
                    continue
        for msg in reversed(msgs):
            if isinstance(msg, dict) and ("id" in msg or "result" in msg or "error" in msg):
                return msg
        return msgs[-1] if msgs else None
    return r.json()


class _NoPayload:
    """An answer that carried no payload at all: no content block, no
    ``structuredContent``, and ``isError`` false.

    ⛔ It is deliberately NEITHER a ``list`` NOR a ``dict``. The pre-r6 helper
    returned ``[]`` for this case, which made the *broken seam* answer identical
    to the *empty-but-correct collection* the arms assert — the helper created
    the collision its own docstring said it prevented (`#13886` r6, F2). A
    sentinel that satisfies no collection assertion cannot do that.

    ``result`` is kept so an arm can assert the WIRE shape it observed
    (``isError is False``) instead of asserting the helper's opinion of it.

    The spec is why NO wire reading can do better: ``CallToolResult.content`` is a
    required ``ContentBlock[]``, ``structuredContent`` is OPTIONAL, and a
    successful empty result may legitimately use an empty ``content`` array
    (MCP schema, ``tools/call``). So "empty payload" and "no payload" are the same
    wire shape — the arms that care are driven against SEEDED content, and the
    two that genuinely answer nothing assert this sentinel.
    """

    __slots__ = ("result",)

    def __init__(self, result):
        self.result = result

    def __repr__(self):
        return f"<_NoPayload isError={self.result.get('isError')!r}>"


class _PlainText(str):
    """A NON-JSON tool answer — the handler returned a bare string, so FastMCP
    serves it as ``content[0].text`` verbatim (a refusal's wording, e.g.
    ``deletion``'s token errors).

    A ``str`` SUBCLASS on purpose: the pre-r6 helper returned
    ``{"_text": text}``, and that dict satisfied ``isinstance(out, dict)`` plus
    ``"error" not in out`` — so a *text* refusal could pass a *structured-payload*
    arm (`#13886` r6, F2). A string can satisfy neither.

    ⛔ The guard is only guard-shaped if a revert REDS something. The two
    ``deletion`` token arms assert ``isinstance(out, str) and not
    isinstance(out, dict)``, because ``_text_of`` renders both forms and would
    otherwise pass on the dict this subclass exists to prevent (`#13886` r8, F2).
    """


def _text_of(out):
    """The refusal WORDING of a non-JSON answer, or the JSON rendering of a
    structured one — what the two `deletion` token cases read.

    ⛔ The two renderings are NOT interchangeable, and this helper must never be
    used to tell them apart: it renders a dict as well as a str, so a text
    refusal that regressed to ``{"_text": …}`` still "contains" its wording.
    The two token cases therefore ALSO assert the wire shape
    (``isinstance(out, str) and not isinstance(out, dict)``) — that is the half
    that reds on the regression (`#13886` r8, F2).
    """
    if isinstance(out, str):
        return str(out)
    return json.dumps(out, default=str)


def _tool_payload(body):
    """The PAYLOAD is ``content[0]``; later blocks are appended disclosures.

    Same rule as ``tests/test_mcp_http.py::_tool_result``: joining every block
    turns a write into ``{"text": …}`` once a disclosure block appears (#10084).

    An EMPTY collection is served EITHER as ``content: [{"text": "[]"}]`` or as
    ``content: []`` with the value carrying in ``structuredContent.result`` —
    BOTH measured on this surface (``graph_overview(section='tags')`` takes the
    first shape, ``check_structure`` the second). A response that carries NEITHER
    (measured: ``get_entity(type='governance')`` over a Point that owns nothing,
    and ``list_knowledge(kind='batch')`` against an unseeded batch set) is
    ``_NoPayload``, NOT ``[]`` — see the sentinel. Those two arms are driven
    against SEEDED content instead, so neither has to tell an empty answer from
    a missing one.
    """
    result = (body or {}).get("result", {}) or {}
    if isinstance(result, dict) and "content" in result:
        blocks = [c for c in result["content"] if isinstance(c, dict)]
        text = blocks[0].get("text", "") if blocks else ""
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return _PlainText(text)
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "result" in structured:
            return structured["result"]
        # Zero content blocks and no structuredContent: the answer carried no
        # payload. Say THAT (see `_NoPayload`) rather than manufacturing the
        # empty collection an empty-value arm wants to see.
        if not blocks and not result.get("isError"):
            return _NoPayload(result)
    return result


class _Door:
    """Authenticated MCP transport with a counter for JSON-RPC ids."""

    def __init__(self, tc, registry):
        self._tc = tc
        self._registry = registry
        self._n = 0

    def use_read_only_key(self, org):
        key = self._registry._apikey_create(org, "reader", scopes=["graphs:read"])["api_key"]
        self._tc.headers.update({"Authorization": f"Bearer {key}"})

    def call(self, name, arguments=None):
        self._n += 1
        r = self._tc.post("/mcp", json={
            "jsonrpc": "2.0", "id": self._n, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })
        return r.status_code, _tool_payload(_parse_sse_json(r))


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """One embedded store, seeded with the minimum real content every read needs.

    The team graph is ``namespace=<org_id>`` (``mcp_auth._get_org_sdk``), which is
    why the seeder opens that namespace on the same db file the request-scoped SDK
    will open. Embedded (no Docker) mirrors the ``test_mcp_http.py`` fixture.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_auth as _mcp_auth
    from tortoise.mcp_server import create_http_app

    # ── the ambient red this row must not inherit (#13886 r6, F6) ───────────
    # ``mcp_server._await_under_mcp_wait_bound`` spends
    # ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s — a MODULE CONSTANT with no env
    # knob ON PURPOSE, ``mcp_auth.py:792``: once a caller codes to the number a
    # silent env change is a client-visible contract change). This fixture
    # provisions an org, mints a key and makes a dozen transport calls PER TEST,
    # so on a contended box a dispatch can breach the bound, and the refusal then
    # describes the ENVIRONMENT rather than the payload this row exists to assert.
    # MEASURED as a red in a full-file run of this module:
    #
    #     transport wait bound (10s) exceeded: MCP tools/call tortoise_manage_sources
    #
    # A payload row that reds on ambient load pins nothing, so the bound is
    # widened FOR THIS MODULE's tests only. Both seams read the constant at CALL
    # time (``mcp_server.py:1680``/``:2994``), so a scoped attribute patch reaches
    # them, and every clamp derived from it only ever REDUCES. ⛔ This is the
    # UNIFORM half of the mitigation — it covers every arm, which is what the r6
    # review found missing when the only mitigation was the one tool-specific
    # projection stub below.
    monkeypatch.setattr(_mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 60.0)

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    db = str(tmp_path / "capstone.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db)

    reg = TortoiseSDK(db_path=db, namespace="registry")
    team = reg._org_create("capstone-v2-team")
    key = reg._apikey_create(team["id"], "capstone")["api_key"]
    org = team["id"]

    sdk = TortoiseSDK(db_path=db, namespace=org)
    s: dict[str, str] = {}
    s["org"] = org

    # ── the seed ────────────────────────────────────────────────────────────
    # ⛔ ``dedup=False`` ON THE TWIN POINTS BELOW: this seed deliberately holds
    # rows that differ ONLY in what the fixture wires around them (an operator
    # into a verbatim twin, a superseded twin beside a live one), so a write-door
    # fold would merge the pair the fixture exists to contrast. Since #15700
    # ``create_point`` folds identical content by default; every assertion in this
    # module and in `tests/test_mcp_surface_eval.py` is unchanged.
    s["claim"] = sdk._create_point(
        "statement", "The capstone V2 lane proves payloads, not statuses.",
        dedup=False)["id"]
    # A CALIBRATED claim: the `check_confidence(claim_id=…)` happy path refuses
    # an uncalibrated evidence point by name, so the happy path needs one that
    # carries a credibility prior.
    s["calibrated"] = sdk._create_point(
        "statement", "A calibrated seeded claim for the confidence arm.",
        credibility="high")["id"]
    # ⛔ The operator's TARGET restates the SOURCE verbatim ON PURPOSE.
    # `review_link_candidates(mode='add')` skips pairs that already share a
    # connection (`sdk._review_add`: `if frozenset((a, b)) in connected:
    # continue`), so a connected pair can only make that skip FALSIFIABLE if
    # its similarity clears the 0.72 band — otherwise "not proposed" is
    # indistinguishable from "scored too low" and deleting the skip reds
    # nothing (`#13886` r8, F1). Verbatim wording scores 1.000 under BOTH
    # scorers (bge-small cosine, and the TF-IDF fallback `_encode` degrades to
    # when the embeddings extra is absent — #399), so no box can change the
    # verdict.
    s["claim2"] = sdk._create_point(
        "statement", "The capstone V2 lane proves payloads, not statuses.",
        dedup=False)["id"]
    # ── the `check_confidence(topic=…)` seed ───────────────────────────────
    # That arm dispatches to `belief_timeline`, which RESOLVES the topic as an
    # ENTITY and returns the CONCLUDED DECISION EVENTS `aboutObject`-linked to it
    # (#15147 S7 — it used to return `decision` Points, and a decision Point is
    # the retired shape, #14910). A node carrying a `topic=` PROPERTY is a
    # different shape altogether: it is not an Object and owns no edge, so that
    # seed answers `[]` STRUCTURALLY. The earlier draft seeded the property and
    # recorded the empty answer as a measured "arm gap", i.e. it read as "this
    # tool is broken" when it was the seed. The seed is therefore a decision
    # Event that the served contract admits on all three counts it filters on:
    # `eventKind` names a decision, `endedAt` is set and an `outcome` is chosen
    # (§1 — a `live` row with an `endedAt` is CONCLUDED).
    s["topic"] = "capstone-topic"
    s["topic_object"] = sdk._create_object(
        "capstone-topic")["id"]
    s["topic_decision"] = sdk.create_entity(
        "event", "The capstone retrieval window ships in Q3.",
        eventKind="decision", status="live",
        startedAt="2026-12-01T00:00:00Z", endedAt="2026-12-04T00:00:00Z",
        aboutObject="capstone-topic")["node"]["id"]
    # ⛔ A concluded decision's selection is a `selectedIn` edge (#15195), not the
    # retired `outcome` field — `belief_timeline`'s population is CONCLUDED
    # decisions, so the seed needs the edge or the chain is legitimately empty.
    sdk._create_edge(
        "selectedIn",
        sdk._create_object("Q3 window option",
                           objectKind="WorkItem", status="live")["id"],
        s["topic_decision"])
    # ── the `rank_options` seed (#15147 S9) ───────────────────────────────
    # That arm ranks ONE decision's options, so the seed is a decision with a
    # real menu and a chosen outcome: `write_question` is the writer that mints
    # the concluded Event, one draft `WorkItem` per option and the
    # `consideredIn` participation edges (its own case above asserts that reply).
    # ⛔ NO evidence statement: `write_question` hangs each statement off the
    # CHOSEN option with an IMPL operator, and this shared seed is also what
    # `graph_overview(section='structure')` counts (`operators == 1` is asserted
    # there, and it is the seeded operator that assertion names). The numbers
    # this arm serves are asserted in `tests/test_15147_surface.py`, which owns a
    # seed carrying the evidence.
    _ranked = sdk._write_question(
        ["Capstone option A", "Capstone option B"], [], 0)
    s["rank_decision"] = _ranked["decision_id"]
    s["rank_options"] = _ranked["option_ids"]
    s["object"] = sdk._create_object("Widget")["id"]
    s["subject"] = sdk._create_subject("Alice")["id"]
    # ⛔ #15735 — TWO values, because they are two different things now: `id` is
    # the node's immutable canonical identity, `url` is the mutable LOOKUP
    # property. Every source door on this surface takes a `url` (a caller names a
    # source the way it always has), so the arms below address `source` (the url)
    # — `id == url` was the pre-slice-2 coincidence that let one value stand for
    # both. `source_id` is the canonical id, for the assertions that name an
    # identity.
    _src = sdk.register_source("https://example.test/a", "web")
    s["source"] = _src["url"]
    s["source_id"] = _src["id"]
    s["event"] = sdk._create_event("Deploy", eventKind="core:action")["id"]
    s["operator"] = sdk._create_operator("IMPL", s["claim"], [s["claim2"]])["id"]
    # ── the `review_link_candidates` seed ─────────────────────────────────
    # A related-but-UNCONNECTED pair the add arm must PROPOSE. The pre-r8 row
    # asserted `claim2` — the operator's target — so the pair it named is
    # excluded BY CONSTRUCTION and its pass rested on some other pair clearing
    # 0.72 incidentally, i.e. on the box having the embedding model (measured:
    # the same test code, `1 failed, 122 passed` on one box and `123 passed` on
    # another at a docstring-only head — `#13886` r7 ISSUE 2 / r8 F1). This
    # pair is engineered instead: verbatim wording ⇒ similarity 1.000 under
    # the embedding cosine AND under the TF-IDF fallback, and no edge between
    # the two, so "proposed" is the product's answer on every box.
    s["review_pair"] = [
        sdk._create_point(
            "statement",
            "A related-pair statement seeded for the link-candidate arm.",
            # ⛔ TWO points with VERBATIM-identical content is this pair's entire
            # premise ("it must PROPOSE the unconnected verbatim pair, and must
            # SKIP the connected one"), and since #15700 ``create_point`` folds
            # identical content by default — so the pair became ONE point and the
            # queue came back empty (`add.0` → IndexError). Assertions unchanged.
            dedup=False,
        )["id"]
        for _ in range(2)
    ]
    s["session"] = "sess-capstone-1"
    sdk._create_event("capstone session", eventKind="AgentSession",
                     session_id=s["session"], agent_name="capstone")

    # ── the `structure_check` seed ────────────────────────────────────────
    # `check_structure` runs the product-strategy chain validators, and against
    # a graph holding no chain kinds its CORRECT report is `[]` — so the arm was
    # proven only to answer a list (`#13886` r6, F3). One live `useCase` with no
    # parent JTBD is exactly the shape the `orphan_use_case` rule reports, which
    # is what lets the assertion below read a VIOLATION back out instead of
    # asserting an empty answer.
    s["use_case"] = sdk._create_point(
        "useCase",
        "An orphaned capstone useCase, seeded so the chain validator has "
        "something to report.")["id"]

    # ── the `batch` seed ──────────────────────────────────────────────────
    # `list_knowledge(kind='batch')` and `list_batches` against an UNSEEDED
    # batch set carry no payload at all over this transport (measured), which is
    # the same wire shape as a broken seam. A real ingest gives both arms an id
    # to read back, so neither assertion has to accept an empty answer.
    s["batch"] = sdk._ingest({
        "points": [{"content": "An ingested capstone batch point.",
                     "kind": "statement"}],
    })["batch_id"]

    # ── transport ───────────────────────────────────────────────────────────
    app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                          _registry_sdk=reg)

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    tc = TestClient(parent)
    tc.headers.update({
        "Authorization": f"Bearer {key}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    })
    with tc:
        yield _Door(tc, reg), s, sdk



# ══════════════════════════════════════════════════════════════════════════
# MCP v2 capstone — core + deferred + clean-break contract
# ══════════════════════════════════════════════════════════════════════════

V2_CORE = {
    "tortoise_search", "tortoise_get", "tortoise_explore", "tortoise_ingest",
    "tortoise_discover_tools", "tortoise_read_tool", "tortoise_write_tool",
    "tortoise_admin_tool",
}


def _list_tools(tc, path="/mcp"):
    r = tc.post(path, json={"jsonrpc": "2.0", "id": 9101, "method": "tools/list",
                            "params": {}})
    return _parse_sse_json(r)["result"]["tools"]


def test_v2_core_is_the_only_advertised_default_surface(seeded):
    assert LIVE_TOOLS == V2_CORE
    door, _s, _sdk = seeded
    tools = _list_tools(door._tc)
    assert {t["name"] for t in tools} == V2_CORE
    blob = json.dumps(tools)
    assert "anyOf" not in blob and "oneOf" not in blob and "$defs" not in blob
    # Deferred tools are discoverable and zero-upfront; ?toolsets= loads them.
    status, disc = door.call("tortoise_discover_tools", {})
    assert status == 200 and disc["count"] == 26
    _, decide = door.call("tortoise_discover_tools", {"domain": "decide"})
    assert decide["count"] == 5 and all(t["toolset"] == "decide" for t in decide["tools"])
    profiled = {t["name"] for t in _list_tools(door._tc, "/mcp?toolsets=core,author,decide")}
    assert {"create_entity", "rank_options", "conclude_decision"} <= profiled
    assert "graph_overview" not in profiled


def test_v2_core_search_get_explore_ingest_have_payloads(seeded):
    door, s, _sdk = seeded
    _, found = door.call("tortoise_search",
                         {"query": "A calibrated seeded claim for the confidence arm."})
    assert found["results"] and found["results"][0]["id"] == s["calibrated"]
    _, browse = door.call("tortoise_search", {"limit": 2})
    assert "results" in browse and len(browse["results"]) <= 2
    _, hist = door.call("tortoise_search", {"query": "anything", "scope": "history"})
    assert isinstance(hist, dict) and "results" in hist and "error" not in hist
    _, got = door.call("tortoise_get", {
        "id_or_url": s["claim"], "include_evidence": True,
        "include_source_context": True,
    })
    assert got["id"] == s["claim"]
    assert "why" in got["evidence"] and "provenance" in got["evidence"]
    assert got["source_context"]["available"] in (True, False)
    _, explored = door.call("tortoise_explore",
                            {"node_id_or_query": s["claim"], "hops": 1})
    assert explored["entity"]["id"] == s["claim"]
    status, ing = door.call("tortoise_ingest", {
        "text": "A capstone ingested statement for the v2 surface.",
        "title": "capstone v2", "source_url": "https://example.test/capstone-v2",
    })
    assert status == 200 and not (isinstance(ing, dict) and ing.get("error")), ing
    assert isinstance(ing, dict) and ing


def test_v2_deferred_dispatch_read_write_admin_and_clean_break(seeded):
    door, s, _sdk = seeded
    # read tier: rank_options, find_knowledge_gaps, get_at_date, graph_overview
    _, rank = door.call("tortoise_read_tool", {
        "name": "rank_options", "arguments": {"decision": s["rank_decision"]},
    })
    assert rank.get("decision_id") == s["rank_decision"]
    _, gaps = door.call("tortoise_read_tool", {
        "name": "find_knowledge_gaps", "arguments": {"query": "capstone", "limit": 3},
    })
    assert "results" in gaps
    _, hist = door.call("tortoise_read_tool", {
        "name": "get_at_date",
        "arguments": {"point_id": s["claim"], "at_date": "2030-01-01"},
    })
    assert hist.get("status") == "found"
    _, overview = door.call("tortoise_read_tool", {
        "name": "graph_overview", "arguments": {"section": "taxonomy"},
    })
    assert "Point" in overview

    # write tier: additive writes only; destructive/admin refused
    _, linked = door.call("tortoise_write_tool", {
        "name": "link_entities",
        "arguments": {"relation": "related", "from_id": s["claim"],
                      "to_id": s["claim2"]},
    })
    assert not (isinstance(linked, dict) and linked.get("error")), linked
    _, mismatch = door.call("tortoise_write_tool", {
        "name": "delete_entity", "arguments": {"id": s["claim2"]},
    })
    assert mismatch.get("code") == "tier_mismatch"
    _, admin_mismatch = door.call("tortoise_read_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "nope"},
    })
    assert admin_mismatch.get("code") == "tier_mismatch"

    # admin tier: destructive create + 2-step delete preview/confirm
    status, made = door.call("tortoise_admin_tool", {
        "name": "create_entity", "arguments": {"type": "point", "name": "v2 capstone point"},
    })
    assert status == 200 and not made.get("error"), made
    rid = (made.get("node") or made)["id"]
    _, preview = door.call("tortoise_admin_tool", {
        "name": "delete_entity", "arguments": {"id": rid},
    })
    assert preview.get("deleted") is False and preview.get("preview") is True
    token = preview.get("confirmation")
    assert token
    _, done = door.call("tortoise_admin_tool", {
        "name": "delete_entity",
        "arguments": {"id": rid, "confirmation": token},
    })
    assert done.get("deleted") is True

    # pre-v2 flat names fail closed with an actionable replacement + refresh hint
    _, removed = door.call("tortoise_check_confidence", {"claim_id": s["claim"]})
    msg = str(removed)
    assert "removed" in msg.lower() or "no longer" in msg.lower()
    assert "refresh" in msg.lower()
    assert "tortoise_get" in msg or "find_knowledge_gaps" in msg
    _, removed2 = door.call("tortoise_list_knowledge", {"kind": "claim"})
    assert "tortoise_search" in str(removed2)


def test_v2_graph_overview_discovers_reachable_graph_metadata(seeded, monkeypatch):
    from tortoise import mcp_auth

    door, seed, _sdk = seeded
    status, discovery = door.call("tortoise_discover_tools", {"query": "graph_overview"})
    assert status == 200
    overview = next(tool for tool in discovery["tools"] if tool["name"] == "graph_overview")
    assert "graph_metadata" in overview["parameters"]["properties"]["section"]["enum"]
    assert "display names, IDs, and namespaces" in overview["description"]

    reachable = mcp_auth.reachable_graph_rows
    with TortoiseSDK(db_path=os.environ["TORTOISE_DB_PATH"], namespace="registry") as registry:
        default = next(row for row in registry.list_memory_graphs(seed["org"])
                       if row["kind"] == "default")
        monkeypatch.setattr(mcp_auth, "reachable_graph_rows",
                            lambda org_id: reachable(org_id, sdk=registry))
        _, legacy = door.call("tortoise_read_tool", {
            "name": "graph_overview", "arguments": {"section": "graphs"},
        })
        status, current = door.call("tortoise_read_tool", {
            "name": "graph_overview", "arguments": {"section": "graph_metadata"},
        })

    namespace = f"org_{seed['org']}"
    assert legacy == {"result": [namespace]}, legacy
    assert status == 200
    assert current == {"graphs": [{
        "name": "default", "id": default["graph_id"], "namespace": namespace,
    }]}, current


def test_v2_approval_docs_read_the_eight_core_tools():
    from tools.mcp_surface_approval import load_approved_tools, mcp_target_count
    names = load_approved_tools()
    assert mcp_target_count() == 8
    assert set(names) == V2_CORE


def test_the_approval_reader_REFUSES_a_document_that_moved_without_it(tmp_path):
    from tools.mcp_surface_approval import (
        BETA_DOC,
        CANONICAL_DOC,
        ApprovalUnreadable,
        load_approved_tools,
        mcp_target_count,
    )
    beta_text = BETA_DOC.read_text(encoding="utf-8")
    canonical_text = CANONICAL_DOC.read_text(encoding="utf-8")

    def _docs(tag, beta=None, canonical=None):
        b = tmp_path / f"{tag}-beta.md"
        c = tmp_path / f"{tag}-canonical.md"
        b.write_text(beta if beta is not None else beta_text, encoding="utf-8")
        c.write_text(canonical if canonical is not None else canonical_text, encoding="utf-8")
        return b, c

    # (a) a tool name added to the v2 amendment without moving the count
    mutated = canonical_text.replace(
        "`tortoise_admin_tool`.", "`tortoise_admin_tool`, `tortoise_brand_new`.")
    assert mutated != canonical_text
    b, c = _docs("extra-name", canonical=mutated)
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "9" in str(exc.value) or "8" in str(exc.value), exc.value

    # (b) the two documents disagree about the stated count
    stated = mcp_target_count()
    moved = beta_text.replace(f"**MCP: {stated} tools**", f"**MCP: {stated + 1} tools**")
    assert moved != beta_text
    b, c = _docs("count-moved", beta=moved)
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "disagree" in str(exc.value), exc.value

    # (c) an unapproved record is not a target
    b, c = _docs("unapproved", canonical=canonical_text.replace(
        "approval_status: approved", "approval_status: pending"))
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "approval_status" in str(exc.value), exc.value
