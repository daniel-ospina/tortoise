"""A cache miss can use the record. An unreadable cache cannot (#17671)."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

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


@pytest.mark.parametrize(("fail_at", "error"), [
    (None, None), ("operators", TimeoutError()), ("properties", TimeoutError()),
    ("properties", TypeError("invalid timeout value")),
])
def test_point_eligibility_budget_and_failure(monkeypatch, cold_sdk, fail_at, error):
    from tortoise.projection import _GuardedGraph

    monkeypatch.setattr(record_lexical, "_search_rows", lambda *a: [_point("cold", "Harbor")])
    read = _GuardedGraph.ro_query
    budgets = []

    def observe(self, cypher, *args, **kwargs):
        if "n:Point" in cypher and ("properties(n)" in cypher or "n.is_operator = true OR n.op_type" in cypher):
            step = "properties" if "properties(n)" in cypher else "operators"
            budgets.append((step, kwargs.get("timeout")))
            if step == fail_at:
                raise error
        return read(self, cypher, *args, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "ro_query", observe)
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"cold"}):
        hits = cold_sdk._tortoise_fts_query(
            "harbor", leg_trace=trace, _truncation_out=trunc, _elevated_timeout_ms=817,
        )
    expected = [("operators", 817)]
    if fail_at != "operators":
        expected.append(("properties", 817))
    assert budgets == expected, trace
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
        }

    ids = ["resident", "visible", "hidden", "invisible"]
    visible = frozenset({*ids[:-1], "public"})
    trace, trunc = [], {}

    def search():
        return sdk._filter_scoped_entity_search_ids(
            SimpleNamespace(ro_query=read), label, ids, "CRM-17495", visible,
            timeout_ms=700, load_cold_props=load, trunc=trunc, status_trace=trace,
        )

    assert search() == ["visible"]
    assert requested == [["visible", "hidden"]]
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


def _alias_record(**changes):
    return {"content": "Port", "name": "Port", **_aliases("Harbor", "public"), **changes}


def test_empty_point_body_can_match_a_visible_alias(monkeypatch, cold_sdk):
    rows = [_point("allowed", "", **_aliases("Harbor", "public"))]
    monkeypatch.setattr(record_lexical, "_search_rows", lambda *a: rows)
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"allowed", "public"}):
        hits = cold_sdk._tortoise_fts_query("harbor", leg_trace=trace, _truncation_out=trunc)
    assert [(hit["id"], hit["content"]) for hit in hits] == [("allowed", "")]
    assert not trunc["truncated"] and not any(e["leg"] == "point_eligibility" for e in trace)


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
def test_sparse_merge_provenance_only_withholds_unattributed_alias(label):
    # A merge stamps the candidate wording but may inherit an older alias
    # without a source. Both spellings remain indexed (#17495).
    field = "content" if label == "Point" else "name"
    props = {
        field: "Public target", **_aliases("Public candidate", "public"),
        "aliases": ["Public candidate", "Hidden spelling"],
        "_aliasText": "Public candidate Hidden spelling",
    }
    graph = SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[["resident", props]]]]))
    ids = ["resident", "cold"]
    for query, expected in (("target", ids), ("candidate", ids), ("hidden", [])):
        trace, trunc = [], {}
        hits = sdk._filter_scoped_entity_search_ids(
            graph, label, ids, query, {*ids, "public"}, load_cold_props=lambda keys: {"cold": props},
            trunc=trunc, status_trace=trace,
        )
        assert hits == expected
        assert not trace and not trunc


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
@pytest.mark.parametrize("bad", [
    None, {}, 42, {"unrelated": True}, {"name": "Port", "content": "Port", "_aliasText": "Harbor"},
    _alias_record(aliasSources="unreadable"),
    _alias_record(aliasSources=[{"alias": "Harbor", "sources": ["public", 42]}]),
    _alias_record(aliasSources=None), _alias_record(aliases=[42]), _alias_record(title=42),
    _alias_record(aliasSources=[{"alias": "Harbor", "sources": []}]),
    _alias_record(content="Harbor", name="Harbor", aliasSources={"Harbor": []}),
], ids=["null", "empty", "scalar", "no-text", "mirror-only", "bad-json", "bad-source", "no-sources",
        "bad-alias", "bad-title", "empty-sources", "empty-sources-body"])
def test_unreadable_cold_record_preserves_verified_hits(label, bad):
    field = "content" if label == "Point" else "name"
    records = {
        "good": {field: "Harbor"},
        "legacy": _alias_record(aliasSources={"Harbor": ["public"]}),
        "private": _alias_record(aliasSources=[{"alias": "Harbor", "scope_ids": ["secret"]}]),
        "broken": bad,
    }
    trace, trunc = [], {}
    hits = sdk._filter_scoped_entity_search_ids(
        SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[]]])),
        label, list(records), "harbor", {*records, "public"},
        load_cold_props=lambda ids: records, trunc=trunc, status_trace=trace,
    )
    assert hits == ["good", "legacy"]
    assert trunc["incomplete"]
    leg = "point_eligibility" if label == "Point" else "entity_eligibility"
    assert trace == [{"leg": leg, "ran": False, "degraded": True, "reason": "query_failed", "count": 0}]


@pytest.mark.parametrize("entity_type", ["point", "object", "subject"])
@pytest.mark.parametrize("bad", [None, 42])
def test_bad_lexical_snapshot_does_not_discard_verified_peer(monkeypatch, cold_sdk, entity_type, bad):
    def nominate(*args, hit_props, **kwargs):
        hit_props.update(allowed=_alias_record(), broken=bad, private=_alias_record(**_aliases("Harbor", "secret")))
        return [(key, 1.0) for key in hit_props]

    monkeypatch.setattr(record_lexical, "text_search", nominate)
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"allowed", "broken", "private", "public"}):
        hits = cold_sdk._tortoise_fts_query(
            "harbor", entity_type=entity_type, leg_trace=trace, _truncation_out=trunc)
    assert [hit["id"] for hit in hits] == ["allowed"]
    assert trunc["truncated"] and not trunc["_exact"]
    leg = "point_eligibility" if entity_type == "point" else "entity_eligibility"
    assert any(e["leg"] == leg and e["degraded"] for e in trace)
    # A bad snapshot outside the caller's scope must not change the response.
    trace, trunc = [], {}
    with ep_visibility.ep_visibility_scope({"allowed", "private", "public"}):
        hits = cold_sdk._tortoise_fts_query(
            "harbor", entity_type=entity_type, leg_trace=trace, _truncation_out=trunc)
    assert [hit["id"] for hit in hits] == ["allowed"]
    assert not trunc["truncated"] and not any(e["leg"] == leg for e in trace)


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
    trace, trunc = [], {}
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        hits = cold_sdk._tortoise_fts_query("harbor", limit=5, leg_trace=trace, _truncation_out=trunc)
    assert [hit["id"] for hit in hits] == ["allowed"]
    assert trunc["truncated"] and not trunc["_exact"]
    assert any(entry["leg"] == "point_eligibility" and entry["degraded"] for entry in trace)
    assert any(entry["leg"] == "point_content" and entry["degraded"] for entry in trace)
    [(sql, params)] = lookups
    assert "record_item_allowed_by_space" in sql
    assert set(params[2]) == set(ids[:-1])
    assert params[-3:] == ("org", ["space-a"], "ns")


@pytest.mark.parametrize(("target", "closed"), [(None, False), ("other", False), ("allowed", True)])
def test_cold_object_fold_never_returns_a_sibling_outside_the_space(monkeypatch, cold_sdk, target, closed):
    from tortoise import cache_projection

    allowed = ("allowed", "allowed", "Port", {"isClosed": False})
    sibling = ("other", "other", "Port", {"isClosed": False})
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
    event = cache_projection.LifecycleEvent(
        1, "github.issue.closed", object_name="Port", target_object_id=target)
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", lambda *a, **kw: [event])
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset({"allowed", "other"}), allowed_space_ids=frozenset({"space-a"}), all_spaces=False,
    )
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        props = record_lexical._read_hit_props("object", ["allowed", "other"], carried=None, timeout_ms=2000)
    assert reads[0][1][-3:] == ("org", ["space-a"], "ns")
    assert set(props) == {"allowed"}
    assert props["allowed"]["isClosed"] is closed


def test_dense_worker_keeps_and_releases_space_scope(monkeypatch):
    from tortoise import record_vector

    def scope():
        return ep_visibility.current_allowed_space_ids(), ep_visibility.current_graph_namespace()

    monkeypatch.setattr(record_vector, "cutover_armed", lambda: True)
    monkeypatch.setattr(record_vector, "journal_ready", lambda *a, **kw: True)
    monkeypatch.setattr(record_vector, "coverage", lambda *a, **kw: SimpleNamespace(verified=True, trivial=False))
    monkeypatch.setattr(record_vector, "vector_search", lambda *a, **kw: scope())
    frame = ep_visibility.VisibilityFrame(
        visible_ids=frozenset({"allowed"}), allowed_space_ids=frozenset({"space-a"}), all_spaces=False,
    )
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        read = record_vector.searcher(record_dsn="postgresql://localhost/test", carried=("org", "graph"))
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(read, "point", [1.0], 5).result() == ({"space-a"}, "ns")
        assert pool.submit(scope).result() == (None, None)


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
def test_postgres_alias_projection_through_scoring_and_hydration(monkeypatch, sdk_factory, label):
    """Use the app-role SQL projection, including the named-entity lifecycle fold."""
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _record_db,
        _seed_tenant,
    )
    from tortoise import s2_decision_seam
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv("TORTOISE_RESIDENCY", "0")
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    scored = []

    def score(query, docs, **kwargs):
        scored.extend(docs)
        return [2.5] * len(docs), {}

    monkeypatch.setattr(s2_decision_seam, "score_relevance", score)
    with closing(_record_db()) as db, closing(sdk_factory(namespace=f"test_suite_{uuid4().hex}")) as instance:
        from psycopg2.extras import Json

        tenant = (f"org-{uuid4().hex}", instance._cache_graph_name())
        _ensure_record_schema(db)
        _seed_tenant(db, tenant)
        field = "content" if label == "Point" else "name"
        records = {
            "allowed": _aliases("Harbor", "public"),
            "private": _aliases("Harbor", "secret"),
            "broken": {**_aliases("Quayside", "public"), "aliasSources": "unreadable"},
        }
        if label == "Point":
            records["bad-title"] = {**_aliases("Breakwater", "secret"), "title": {"label": "Breakwater"}}
        with db.cursor() as cur:
            for key, props in records.items():
                cur.execute("INSERT INTO public.node_identity (org_id, graph_id, node_key, node_label) "
                            "VALUES (%s, %s, %s, %s)", (*tenant, key, label))
                cur.execute(f"INSERT INTO public.{label.lower()} (org_id, graph_id, node_key, id, {field}, props) "
                            "VALUES (%s, %s, %s, %s, %s, %s)", (*tenant, key, key, f"Port {key}", Json(props)))
        monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
        instance._bind_record_tenant(*tenant)
        instance._get_proj()
        leg = "point_eligibility" if label == "Point" else "entity_eligibility"
        with ep_visibility.ep_visibility_scope({*records, "public"}):
            trace, trunc = [], {}
            hits = instance._tortoise_fts_query(
                "harbor", entity_type=label.lower(), leg_trace=trace, _truncation_out=trunc)
            assert any(e["reason"] == "record_text" and e["count"] == 2 for e in trace), trace
            assert scored == ["Port allowed"]
            assert [(hit["id"], hit["content"]) for hit in hits] == [("allowed", "Port allowed")]
            assert not trunc["truncated"] and not any(e["leg"] == leg for e in trace)

            for query in (["quayside", "breakwater"] if label == "Point" else ["quayside"]):
                trace, trunc = [], {}
                hits = instance._tortoise_fts_query(
                    query, entity_type=label.lower(), leg_trace=trace, _truncation_out=trunc)
                assert hits == [] and scored == ["Port allowed"]
                assert trunc["truncated"] and not trunc["_exact"]
                assert any(e["leg"] == leg and e["degraded"] for e in trace)
