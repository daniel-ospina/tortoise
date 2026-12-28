"""A cache miss can use the record. An unreadable cache cannot (#17671)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tortoise import ep_visibility, record_lexical, record_projection, record_serve, sdk
from tortoise.entity_visibility import encode_alias_sources


@pytest.fixture
def cold_sdk(monkeypatch, sdk_factory):
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv("TORTOISE_RESIDENCY", "0")
    monkeypatch.setattr(record_lexical, "armed", lambda *a: True)
    monkeypatch.setattr(record_lexical, "lexical_engine", lambda: record_lexical.ENGINE_TSVECTOR)
    monkeypatch.setattr(record_lexical, "_resolve_scope",
                        lambda _: SimpleNamespace(org_id="org", graph_id="graph"))
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(record_projection, "scope_connection", lambda *a: object())
    instance = sdk_factory()
    instance._bind_record_tenant("org", instance._cache_graph_name())
    try:
        instance._get_proj()
        yield instance
    finally:
        instance.close()


def _aliases(alias, source):
    return {
        "aliases": [alias], "_aliasText": alias,
        "aliasSources": encode_alias_sources([{"alias": alias, "sources": [source]}]),
    }


def _point(pid, content, **extra):
    props = {"pointKind": "statement", "status": "active", "content": content, **extra}
    return (pid, 0.75, *(props.get(key) for key in record_lexical._POINT_FIELDS))


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["hosted", "mcp"])
async def test_scoped_search_doors_only_score_visible_cold_points(monkeypatch, cold_sdk, door):
    from tortoise import hosted_api, mcp_server, s2_decision_seam

    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset({"allowed", "wrong-space", "private-alias", "public-alias", "public"}),
        allowed_space_ids=frozenset({"space-a"}), all_spaces=False,
    )
    scopes, scored = [], []

    def rows(cursor, sql, params):
        if "public.record_lexical_search_point" not in sql:
            return []
        spaces, graph = params[9:11]
        scopes.append((spaces, graph))
        points = [
            ("space-b", _point("wrong-space", "Harbor restricted")),
            ("space-a", _point("hidden-id", "Harbor confidential")),
            ("space-a", _point("private-alias", "Private wording", **_aliases("Harbor", "private"))),
            ("space-a", _point("public-alias", "Port charter", **_aliases("Harbor", "public"))),
            ("space-a", _point("allowed", "Harbor charter")),
        ]
        return [row for space, row in points if spaces is None or space in spaces]

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    async def open_sdk(org, *, attach_projection):
        return cold_sdk

    monkeypatch.setattr(record_lexical, "_search_rows", rows)
    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", open_sdk)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: cold_sdk)
    with ep_visibility.bind_request_ep_visibility(
        {"surface": door, "graph_namespace": "request-graph"}, pre_resolved=frame,
    ):
        if door == "hosted":
            reply = await hosted_api.search("harbor", limit=5, org={"org_id": "org"})
            hits = reply["results"]
        else:
            token = mcp_server._transport_mode.set("http")
            try:
                reply = mcp_server.tortoise_search_knowledge("harbor", limit=5)
            finally:
                mcp_server._transport_mode.reset(token)
            assert not isinstance(reply, mcp_server._SafeError), reply
            hits = reply.structured_content["result"]
    assert sorted(scored) == ["Harbor charter", "Port charter"], scopes
    assert sorted(hit["id"] for hit in hits) == ["allowed", "public-alias"]
    assert scopes and all(scope == (["space-a"], "request-graph") for scope in scopes)
    for hidden in ("wrong-space", "hidden-id", "private-alias", "Private wording", "aliasSources"):
        assert hidden not in repr(reply)


@pytest.mark.parametrize("error", [None, TimeoutError(), TypeError("invalid timeout value")])
def test_point_eligibility_budget_and_failure(monkeypatch, cold_sdk, error):
    from tortoise.projection import _GuardedGraph

    monkeypatch.setattr(record_lexical, "_search_rows", lambda *a: [_point("cold", "Harbor")])
    read = _GuardedGraph.ro_query
    budgets = []

    def observe(self, cypher, *args, **kwargs):
        if "properties(n)" in cypher and "n:Point" in cypher:
            budgets.append(kwargs.get("timeout"))
            if error is not None:
                raise error
        return read(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "ro_query", observe)
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"cold"}):
        hits = cold_sdk._tortoise_fts_query(
            "harbor", leg_trace=trace, _truncation_out=trunc, _elevated_timeout_ms=817,
        )
    assert budgets == [817], trace
    if error is None:
        assert [hit["id"] for hit in hits] == ["cold"], trace
    else:
        assert hits == [] and trunc["truncated"] and not trunc["_exact"]
        assert {"leg": "point_eligibility", "ran": False, "degraded": True,
                "reason": "query_failed", "count": 0} in trace


@pytest.mark.parametrize(("label", "broken_prefix"), [("Object", "crm-17495"), ("Subject", "port")])
def test_scoped_alias_provenance_and_resident_precedence(label, broken_prefix, monkeypatch):
    from tortoise import sparse

    resident = {"name": "Public", **_aliases("CRM17495", "hidden-source")}
    requested = []

    # Legacy graphs do not take a timeout keyword.
    def read(statement, params):
        return SimpleNamespace(result_set=[[[["resident", resident]]]])

    def load(ids):
        requested.append(ids)
        return {
            "resident": {"name": "CRM17495"},  # stale, must not override the graph
            "visible": {"name": "Port", **_aliases("CRM17495", "public")},
            "hidden": {"name": "Port", **_aliases("CRM17495", "hidden-source")},
            "legacy": {"name": "Port", "_aliasText": "CRM17495"},
        }

    ids = ["resident", "visible", "hidden", "legacy", "absent", "invisible"]
    visible = frozenset({*ids[:-1], "public"})
    trace, trunc = [], {}

    def search():
        return sdk._filter_scoped_entity_search_ids(
            SimpleNamespace(ro_query=read), label, ids, "CRM-17495", visible,
            timeout_ms=700, load_cold_props=load, trunc=trunc, status_trace=trace,
        )

    assert search() == ["visible"]
    assert requested == [["visible", "hidden", "legacy", "absent"]]
    assert not trace and not trunc

    tokenize = sparse.or_query_terms

    def broken_tokenizer(text, **kwargs):
        if text.startswith(broken_prefix):
            raise RuntimeError("unavailable")
        return tokenize(text, **kwargs)

    monkeypatch.setattr(sparse, "or_query_terms", broken_tokenizer)
    assert search() == []
    assert trunc["incomplete"]
    assert len(trace) == 1 and trace[0]["leg"] == "entity_eligibility" and trace[0]["degraded"]


def test_scoped_entity_read_failure_never_uses_record():
    trace, trunc = [], {}

    def read(statement, params, timeout):
        raise OSError("graph unavailable")

    hits = sdk._filter_scoped_entity_search_ids(
        SimpleNamespace(ro_query=read), "Object", ["obj"], "harbor", {"obj"},
        load_cold_props=lambda ids: pytest.fail("failed graph read treated as a miss"),
        trunc=trunc, status_trace=trace,
    )
    assert hits == [] and trunc["incomplete"]
    assert trace == [{"leg": "entity_eligibility", "ran": False, "degraded": True,
                      "reason": "query_failed", "count": 0}]


def test_cold_seed_cannot_restore_hidden_aliases_in_coverage_expansion(monkeypatch, cold_sdk):
    from tortoise import coverage_loop, search_engine, sparse

    graph = cold_sdk._get_proj().g
    for pid, content, alias, source in (
        ("private", "Regional note", "Harbor", "secret"),
        ("expanded-private", "Regional note", "CRM17495", "secret"),
        ("prose", "Sprint 2024 planning", "Sprint2024", "secret"),
        ("shared", "Regional note", "AB11", "public"),
        ("unrelated", "AB11", "AB18", "secret"),
    ):
        graph._query(
            "CREATE (:Point {id: $id, content: $content, pointKind: 'statement', "
            "aliases: $aliases, _aliasText: $alias, aliasSources: $sources})",
            params={"id": pid, "content": content, "aliases": [alias], "alias": alias,
                    "sources": _aliases(alias, source)["aliasSources"]},
        )
    monkeypatch.setattr(record_lexical, "_search_rows", lambda *a: [_point("cold", "Harbor", sessionId="s1")])
    # Per-alias expansion keeps the long final identifier, while a single
    # concatenated string would keep AB18 instead.
    aliases = ("Harbor", *(f"AB-{i}" for i in range(11, 19)), "CRM-17495", "Sprint2024")
    facet = coverage_loop.LoopFacet("entity", "entity:Harbor", "Harbor", frozenset({"s1", "s2"}), aliases)
    monkeypatch.setattr(coverage_loop, "facet_census", lambda *a, **kw: [facet])
    expanded = ["private", "expanded-private", "prose", "shared", "unrelated"]
    search = search_engine.run_fts_query

    def expand(*args, **kwargs):
        if kwargs.get("expansion_terms"):
            terms, _ = sparse.or_query_terms(args[1], expansion_terms=kwargs["expansion_terms"])
            assert {"harbor", "crm17495", "ab11", "sprint2024"} <= set(terms) and "ab18" not in terms
            return [(pid, 1.0) for pid in expanded]
        return search(*args, **kwargs)

    monkeypatch.setattr(search_engine, "run_fts_query", expand)
    with ep_visibility.ep_visibility_scope({"cold", "public", *expanded}):
        hits = cold_sdk._tortoise_fts_query("harbor docks", coverage_loop=True, limit=5)
    assert {hit["id"] for hit in hits} == {"cold", "shared", "unrelated"}


def test_cold_lookup_batches_only_visible_ids_with_the_request_scope(monkeypatch, cold_sdk):
    # A nomination with no snapshot must use the same Space and ID restrictions.
    ids = ["allowed", "alias", "operator", "missing", "invisible"]
    monkeypatch.setattr(record_lexical, "text_search", lambda *a, **kw: [(k, 1.0) for k in ids])
    lookups = []

    def rows(cursor, sql, params):
        lookups.append((sql, params))
        return [
            (pid, *values) for pid, _, *values in (
                _point("allowed", "Harbor"),
                _point("alias", "Port", **_aliases("Harbor", "private")),
                _point("operator", "Harbor", is_operator=True),
            )
        ]

    monkeypatch.setattr(record_lexical, "_search_rows", rows)
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset(ids[:-1]), allowed_space_ids=frozenset({"space-a"}), all_spaces=False,
    )
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        hits = cold_sdk._tortoise_fts_query("harbor", limit=5)
    assert [hit["id"] for hit in hits] == ["allowed"]
    [(sql, params)] = lookups
    assert "record_item_allowed_by_space" in sql
    assert set(params[2]) == set(ids[:-1])
    assert params[-3:] == ("org", ["space-a"], "ns")


def test_cold_object_fold_never_returns_a_sibling_outside_the_space(monkeypatch, cold_sdk):
    from tortoise import cache_projection

    allowed = ("allowed", "allowed", "Port", {})
    sibling = ("other", "other", "Port", {})
    reads = []

    class Cursor:
        description = tuple((key,) for key in ("node_key", "id", "name", "props"))

        def execute(self, sql, params):
            reads.append((sql, params))

        def fetchall(self):
            # Only the initial query restricts Spaces. Both siblings are
            # needed to disambiguate a legacy, name-only lifecycle event.
            return [allowed] if "record_item_allowed_by_space" in reads[-1][0] else [allowed, sibling]

    monkeypatch.setattr(record_projection, "scope_connection", lambda *a: Cursor())
    event = cache_projection.LifecycleEvent(1, "issue_closed", object_name="Port")
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", lambda *a, **kw: [event])
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset({"allowed", "other"}), allowed_space_ids=frozenset({"space-a"}), all_spaces=False,
    )
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        props = record_lexical._read_hit_props("object", ["allowed", "other"], carried=None, timeout_ms=2000)
    assert reads[0][1][-3:] == ("org", ["space-a"], "ns")
    assert len(reads) == 2
    assert set(props) == {"allowed"}
