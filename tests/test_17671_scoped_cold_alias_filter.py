"""A cache miss can use the record. An unreadable cache cannot (#17671)."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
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
            ("space-a", _point("allowed", "Harbor charter", quote="Restricted verbatim text")),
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
    # The scorer sees the visible matching passage, hydration keeps the body.
    assert sorted(scored) == ["Harbor", "Harbor charter"], scopes
    assert sorted(hit["id"] for hit in hits) == ["allowed", "public-alias"]
    assert {hit["content"] for hit in hits} == {"Harbor charter", "Port charter"}
    assert scopes and all(scope == (["space-a"], "request-graph") for scope in scopes)
    for hidden in ("wrong-space", "hidden-id", "private-alias", "Private wording", "aliasSources",
                   "Restricted verbatim text"):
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


@pytest.mark.parametrize(("query", "other"), [
    ("+1.25e-3", "1.25e-3"),
    ("1.2.3", "1.2.3.org"),
    ("err4032", "dir/err4032"),
    ("-42", "42"),
])
def test_scoped_search_requires_exact_numeric_spelling(query, other):
    # A long unrelated identifier must not hide a later visible match.
    prefix = "part" + "7" * 4096
    records = {
        "exact": {"content": f"{prefix} {query}", **_aliases(query, "secret")},
        "other": {"content": f"{prefix} {other}", **_aliases(query, "secret")},
        "shared": {"content": prefix, **_aliases(query, "public")},
    }
    hits = sdk._filter_scoped_entity_search_ids(
        SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[]]])),
        "Point", list(records), query, {*records, "public"}, load_cold_props=lambda keys: records,
    )
    assert hits == ["exact", "shared"]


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


_INVALID_SOURCES = [[], None, 0, False, "", {}]


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
@pytest.mark.parametrize("sources", _INVALID_SOURCES)
def test_canonical_sources_cannot_fall_back_to_legacy_scope(label, sources):
    from tortoise.entity_visibility import filter_scoped_entity_payload

    entry = {"alias": "Harbor", "scope_ids": ["public"]}
    records = {
        "legacy": _alias_record(aliasSources=[entry]),
        "invalid": _alias_record(aliasSources=[{**entry, "sources": sources}]),
    }
    visible = frozenset({*records, "public"})
    trace, trunc = [], {}
    hits = sdk._filter_scoped_entity_search_ids(
        SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[]]])),
        label, list(records), "harbor", visible, load_cold_props=lambda keys: records,
        trunc=trunc, status_trace=trace,
    )
    assert hits == ["legacy"]
    assert trunc["incomplete"] and len(trace) == 1 and trace[0]["degraded"]
    assert trace[0]["leg"] == ("point_eligibility" if label == "Point" else "entity_eligibility")
    assert not filter_scoped_entity_payload(records["invalid"], visible_ids=visible, entity=True)["aliases"]


@pytest.fixture(scope="module")
def pg_schema():
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema, _record_db

    with closing(_record_db()) as db:
        _ensure_record_schema(db)
        # The record-only migration harness omits the permission tables.
        migration = Path(__file__).parents[1] / "supabase/migrations/20261223000000_org_permission_tables.sql"
        ddl = migration.read_text()
        with db.cursor() as cur:
            for table in ("org_permission_spaces", "org_item_scopes"):
                start = ddl.index(f"CREATE TABLE IF NOT EXISTS public.{table} (")
                cur.execute(ddl[start:ddl.index(";", start) + 1])
        yield db


@pytest.fixture
def pg_search(monkeypatch, sdk_factory, pg_schema):
    """Seed one Space and query the actual record projection as the app role."""
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _seed_tenant,
    )
    from tortoise import s2_decision_seam
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_LEG", "1")
    monkeypatch.delenv("TORTOISE_RECORD_JOURNAL", raising=False)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv("TORTOISE_RESIDENCY", "0")
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "1")
    monkeypatch.setenv(s2_decision_seam.PROVIDER_ENV, "typesafe")
    scored = []

    def score(payload, **kwargs):
        # Inspect the actual provider request after passage selection and formatting.
        scored.extend(row["text"] for row in payload["state"][1:])
        return {"answers": {key: {"type": "score", "score": 2.5} for key in payload["questions"]}}

    monkeypatch.setattr(s2_decision_seam, "_http_post", score)
    db = pg_schema
    with closing(sdk_factory(namespace=f"test_suite_{uuid4().hex}")) as instance:
        from psycopg2.extras import Json

        tenant = (f"org-{uuid4().hex}", instance._cache_graph_name())
        _seed_tenant(db, tenant)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
        instance._bind_record_tenant(*tenant)
        instance._get_proj()
        with db.cursor() as cur:
            cur.execute("INSERT INTO public.org_permission_spaces (org_id, scope_id, preset) "
                        "VALUES (%s, 'team', 'team_scoped')", (tenant[0],))

        def seed(label, records):
            field = "content" if label == "Point" else "name"
            with db.cursor() as cur:
                for key, (text, props) in records.items():
                    cur.execute("INSERT INTO public.node_identity (org_id, graph_id, node_key, node_label) "
                                "VALUES (%s, %s, %s, %s)", (*tenant, key, label))
                    cur.execute(f"INSERT INTO public.{label.lower()} (org_id, graph_id, node_key, id, {field}, props) "
                                "VALUES (%s, %s, %s, %s, %s, %s)", (*tenant, key, key, text, Json(props)))
                    cur.execute("INSERT INTO public.org_item_scopes (org_id, graph_namespace, item_id, scope_id) "
                                "VALUES (%s, 'ns', %s, 'team')", (tenant[0], key))

        def search(label, query, ids, *, allow_raw=False, vector=None, raw_spaces=None, spaces=("team", "other")):
            scored.clear()
            trace, trunc = [], {}
            frame = ep_visibility.VisibilityFrame(
                visible_ids=frozenset({*ids, "public"}) if ids is not None else None,
                allowed_space_ids=frozenset(spaces), all_spaces=ids is None,
                allow_raw_sources=allow_raw, raw_source_allowed_spaces=raw_spaces,
            )
            with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
                hits = instance._tortoise_fts_query(
                    query, entity_type=label.lower(), leg_trace=trace, _truncation_out=trunc,
                    _elevated_timeout_ms=3000, _query_vec_cache={query: vector} if vector else None)
            return hits, list(scored), trace, trunc

        yield SimpleNamespace(seed=seed, search=search, tenant=tenant, db=db)


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
def test_postgres_alias_projection_through_scoring_and_hydration(pg_search, label):
    records = {
        "allowed": ("Port allowed", _aliases("Harbor", "public")),
        "private": ("Port private", _aliases("Harbor", "secret")),
        "broken": ("Port broken", {**_aliases("Quayside", "public"), "aliasSources": "unreadable"}),
    }
    if label == "Point":
        records["bad-title"] = ("Port bad-title", {**_aliases("Breakwater", "secret"), "title": {"label": "Breakwater"}})
    pg_search.seed(label, records)
    leg = "point_eligibility" if label == "Point" else "entity_eligibility"
    hits, scored, trace, trunc = pg_search.search(label, "harbor", records)
    assert any(e["reason"] == "record_text" and e["count"] == 2 for e in trace), trace
    assert scored == ["Harbor" if label == "Point" else "Port allowed"]
    assert [(hit["id"], hit["content"]) for hit in hits] == [("allowed", "Port allowed")]
    assert not trunc["truncated"] and not any(e["leg"] == leg for e in trace)

    for query in (["quayside", "breakwater"] if label == "Point" else ["quayside"]):
        hits, scored, trace, trunc = pg_search.search(label, query, records)
        assert hits == [] and not scored
        assert trunc["truncated"] and not trunc["_exact"]
        assert any(e["leg"] == leg and e["degraded"] for e in trace)


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
def test_postgres_only_absent_sources_use_legacy_provenance(pg_search, label):
    entry = {"alias": "Harbor", "scope_ids": ["public"]}
    props = {"aliases": ["Harbor"], "_aliasText": "Harbor"}
    records = {"legacy": ("Port", {**props, "aliasSources": [entry]})}
    for i, value in enumerate(_INVALID_SOURCES):
        records[f"bad-{i}"] = ("Other", {**props, "aliasSources": [{**entry, "sources": value}]})
    pg_search.seed(label, records)
    hits, scored, trace, trunc = pg_search.search(label, "harbor", records)
    assert scored == ["Harbor" if label == "Point" else "Port"]
    assert [(hit["id"], hit["content"]) for hit in hits] == [("legacy", "Port")]
    leg = "point_eligibility" if label == "Point" else "entity_eligibility"
    assert trunc["truncated"] and any(e["leg"] == leg and e["degraded"] for e in trace)


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
def test_postgres_numeric_alias_requires_indexed_literal(pg_search, label):
    prose = "Box 1 item 23"
    records = {
        "none": (prose, {}),
        "private": (prose, _aliases("1.23", "secret")),
        "path": ("Box x/1.23", _aliases("1.23", "secret")),
        "signed": ("Box -1.23", _aliases("1.23", "secret")),
        "host": ("Box 1.23.org", _aliases("1.23", "secret")),
        "partial": (prose, {**_aliases("Harbor", "public"), "aliases": ["Harbor", "1.23"],
                            "_aliasText": "Harbor 1.23"}),
        "literal": ("Box 1.23", _aliases("1.23", "secret")),
        "authorized": ("Authorized", _aliases("1.23", "public")),
    }
    pg_search.seed(label, records)
    hits, scored, trace, trunc = pg_search.search(label, "1.23", records)
    assert any(e["reason"] == "record_text" and e["count"] == len(records) - 1 for e in trace), str(trace)
    assert sorted(scored) == ["1.23" if label == "Point" else "Authorized", "Box 1.23"]
    assert {hit["id"] for hit in hits} == {"literal", "authorized"}
    assert not trunc["truncated"]


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
@pytest.mark.parametrize("bad", [42, None, []], ids=["scalar", "null", "array"])
def test_postgres_invalid_container_preserves_peer(pg_search, label, bad):
    records = {"verified": ("Harbor charter", {}), "broken": ("Harbor other", bad)}
    pg_search.seed(label, records)
    hits, scored, trace, trunc = pg_search.search(label, "harbor", records)
    assert scored == ["Harbor charter"], trace
    assert [hit["id"] for hit in hits] == ["verified"]
    assert trunc["truncated"] and not trunc["_exact"]
    leg = "point_eligibility" if label == "Point" else "entity_eligibility"
    assert any(e["leg"] == leg and e["degraded"] for e in trace), trace

    # A vector-only nomination takes the bounded lookup instead of the lexical snapshot.
    props = record_lexical._read_hit_props(label.lower(), list(records), carried=pg_search.tenant, timeout_ms=2000)
    assert sdk._filter_scoped_entity_search_ids(
        SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[]]])),
        label, list(records), "harbor", set(records), load_cold_props=lambda keys: props,
    ) == ["verified"]


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("bad", [42, None, []], ids=["scalar", "null", "array"])
@pytest.mark.parametrize("dense", [False, True], ids=["lexical", "dense"])
def test_postgres_named_invalid_container_disclosed(pg_search, label, bad, dense):
    from psycopg2.extras import Json

    records = {"verified": ("Harbor", {}), "broken": ("Harbor other", bad)}
    pg_search.seed(label, records)
    vector = None
    if dense:
        vector = [1.0] + [0.0] * 383
        with pg_search.db.cursor() as cur:
            cur.execute(f"UPDATE public.{label.lower()} SET embedding = %s WHERE org_id = %s AND graph_id = %s",
                        (Json(vector), *pg_search.tenant))

    def check(ids, expected_degradation):
        query = "anchorage" if dense else "harbor"
        hits, scored, trace, trunc = pg_search.search(label, query, ids, vector=vector)
        if dense:
            assert any(e.get("mechanism") == "pgvector" and e["count"] for e in trace), trace
        else:
            assert any(e["reason"] == "record_text" and e["count"] for e in trace), trace
        assert scored == ["Harbor"] and [hit["id"] for hit in hits] == ["verified"], str(trace)
        degraded = any(e["leg"] == "entity_eligibility" and e["degraded"] for e in trace)
        assert degraded == expected_degradation, str(trace)
        assert trunc["truncated"] == expected_degradation

    check({"verified"}, False)
    check(set(records), True)
    check(None, True)
    # The SQL Space filter still wins even if both IDs pass the ID filter.
    with pg_search.db.cursor() as cur:
        cur.execute("INSERT INTO public.org_permission_spaces (org_id, scope_id, preset) "
                    "VALUES (%s, 'outside', 'team_scoped')", (pg_search.tenant[0],))
        cur.execute("UPDATE public.org_item_scopes SET scope_id = 'outside' WHERE org_id = %s AND item_id = 'broken'",
                    (pg_search.tenant[0],))
    check(set(records), False)


def test_postgres_malformed_sibling_only_contributes_identity(monkeypatch, pg_search):
    from tortoise import cache_projection

    event = cache_projection.LifecycleEvent(1, "github.issue.closed", object_name="Harbor")
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", lambda *a, **kw: [event])
    records = {"verified": ("Harbor", {"isClosed": False}), "broken": ("Harbor", 42)}
    pg_search.seed("Object", records)
    hits, scored, trace, trunc = pg_search.search("Object", "harbor", records)
    assert scored == ["Harbor"] and [hit["id"] for hit in hits] == ["verified"]
    assert trunc["truncated"] and any(e["leg"] == "entity_eligibility" and e["degraded"] for e in trace)


@pytest.mark.parametrize("allow_raw", [True, False])
def test_postgres_quote_requires_raw_visibility(pg_search, allow_raw):
    records = {
        "control": ("Public description", {}),
        "alias": ("Public description", _aliases("Quayside", "secret")),
    }
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("UPDATE public.point SET quote = 'Quayside' WHERE org_id = %s AND graph_id = %s", pg_search.tenant)
    hits, scored, trace, trunc = pg_search.search("Point", "quayside", records, allow_raw=allow_raw)
    assert any(e["reason"] == "record_text" and e["count"] == 2 for e in trace), trace
    assert scored == (["Quayside"] * 2 if allow_raw else [])
    assert {hit["id"] for hit in hits} == (set(records) if allow_raw else set())
    assert all(hit["content"] == "Public description" for hit in hits)
    assert not trunc["truncated"]

    hits, scored, _, _ = pg_search.search("Point", "description", records, allow_raw=allow_raw)
    assert len(scored) == len(hits) == 2
    assert all(hit.get("quote") == ("Quayside" if allow_raw else None) for hit in hits)


@pytest.mark.parametrize("all_items", [False, True])
def test_postgres_quote_visibility_follows_each_item_space(pg_search, all_items):
    records = {"a": ("Port A", _aliases("Quayside", "secret")), "b": ("Port B", {})}
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("INSERT INTO public.org_permission_spaces (org_id, scope_id, preset) "
                    "VALUES (%s, 'other', 'team_scoped')", (pg_search.tenant[0],))
        cur.execute("UPDATE public.org_item_scopes SET scope_id = 'other' WHERE org_id = %s AND item_id = 'b'",
                    (pg_search.tenant[0],))
        cur.execute("UPDATE public.point SET quote = 'Quayside' WHERE org_id = %s AND graph_id = %s", pg_search.tenant)
    spaces = frozenset({"team"})
    ids = None if all_items else records
    hits, scored, _, trunc = pg_search.search("Point", "quayside", ids, raw_spaces=spaces)
    assert scored == ["Quayside"]
    assert [(hit["id"], hit["content"], hit.get("quote")) for hit in hits] == [("a", "Port A", "Quayside")]
    assert not trunc["truncated"]
    hits, _, _, _ = pg_search.search("Point", "port", ids, raw_spaces=spaces)
    assert {h["id"]: h.get("quote") for h in hits} == {"a": "Quayside", "b": None}

    # A supplemental read can have broad item access and narrower raw grants.
    frame = ep_visibility.VisibilityFrame(visible_ids=frozenset(records), raw_source_allowed_spaces=spaces)
    with ep_visibility.bind_request_ep_visibility({"graph_namespace": "ns"}, pre_resolved=frame):
        props = record_lexical._read_hit_props("point", list(records), carried=pg_search.tenant, timeout_ms=2000)
        assert sdk._filter_scoped_entity_search_ids(
            SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[[]]])),
            "Point", list(records), "quayside", frame.visible_ids, load_cold_props=lambda ids: props,
        ) == ["a"]


@pytest.mark.parametrize("blank", ["", "   ", "\t"], ids=["empty", "spaces", "tab"])
def test_postgres_blank_space_never_grants_quote(pg_search, blank):
    # Public text contains both words, but only the quotes contain the exact phrase.
    records = {"bad": ("Harbor north", {"space_id": blank}), "good": ("Harbor north", {})}
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("INSERT INTO public.org_permission_spaces (org_id, scope_id, preset) "
                    "VALUES (%s, %s, 'team_scoped')", (pg_search.tenant[0], blank))
        cur.execute("UPDATE public.org_item_scopes SET scope_id = %s WHERE org_id = %s AND item_id = 'bad'",
                    (blank, pg_search.tenant[0]))
        cur.execute("UPDATE public.point SET quote = CASE WHEN id = 'bad' THEN 'North Harbor PRIVATE' "
                    "ELSE 'North Harbor allowed' END WHERE org_id = %s AND graph_id = %s", pg_search.tenant)
    spaces = frozenset({blank, "team"})
    hits, scored, _, _ = pg_search.search("Point", "north harbor", records, spaces=spaces, raw_spaces=spaces)
    assert sorted(scored) == ["Harbor north", "North Harbor allowed"]
    assert {h["id"]: h.get("quote") for h in hits} == {"bad": None, "good": "North Harbor allowed"}


def test_postgres_denied_quote_cannot_supply_matching_passage(pg_search):
    # Both words are public, but only the denied quote has the exact phrase.
    # The stored property is stale. The record's Space binding is authoritative.
    records = {"p": ("Harbor north", {"space_id": "other"})}
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("UPDATE public.point SET quote = 'North Harbor PRIVATE' WHERE org_id = %s AND graph_id = %s",
                    pg_search.tenant)
    hits, scored, _, _ = pg_search.search("Point", "north harbor", records, raw_spaces=frozenset({"other"}))
    assert scored == ["Harbor north"]
    assert [hit["id"] for hit in hits] == ["p"] and "quote" not in hits[0]


def test_resident_quote_visibility_follows_each_item_space():
    rows = [[key, {"content": "Port", "quote": "Quayside", "space_id": key}] for key in ("team", "other")]
    graph = SimpleNamespace(ro_query=lambda *a, **kw: SimpleNamespace(result_set=[[rows]]))
    frame = ep_visibility.VisibilityFrame(visible_ids=frozenset({"team", "other"}),
                                         raw_source_allowed_spaces=frozenset({"team"}))
    with ep_visibility.ep_visibility_scope(frame):
        assert sdk._filter_scoped_entity_search_ids(
            graph, "Point", ["team", "other"], "quayside", frame.visible_ids) == ["team"]


@pytest.mark.parametrize("all_items", [False, True])
def test_kind_only_search_verifies_resident_quotes(monkeypatch, sdk_factory, all_items):
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "0")
    with closing(sdk_factory()) as instance:
        ids = {space: instance._create_point(
            "statement", f"Harbor chart {space}", space_id=space, quote="Pier 14")["id"]
            for space in ("team", "other")}
        frame = ep_visibility.VisibilityFrame(
            visible_ids=None if all_items else frozenset(ids.values()),
            raw_source_allowed_spaces=frozenset({"team"}),
        )
        with ep_visibility.ep_visibility_scope(frame):
            for query in ("Harbor", None):
                hits = instance._tortoise_fts_query(query, kind="statement")
                assert {h["id"]: h.get("quote") for h in hits} == {ids["team"]: "Pier 14", ids["other"]: None}

            # A quote changed between eligibility and hydration is unverified.
            verify = sdk._filter_scoped_entity_search_ids

            def revise_after_verification(*args, **kwargs):
                result = verify(*args, **kwargs)
                instance._get_proj().g._query(
                    "MATCH (p:Point {id: $id}) SET p.quote = 'Pier 15'", params={"id": ids["team"]})
                return result

            monkeypatch.setattr(sdk, "_filter_scoped_entity_search_ids", revise_after_verification)
            hits = instance._tortoise_fts_query(None, kind="statement")
            assert {h["id"]: h.get("quote") for h in hits} == {ids["team"]: None, ids["other"]: None}


@pytest.mark.parametrize("query", ["Harbor", None], ids=["text", "kind-only"])
def test_resident_space_change_withholds_unchanged_quote(monkeypatch, sdk_factory, query):
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv("TORTOISE_SEARCH_RELEVANCE_FILTER", "0")
    with closing(sdk_factory()) as instance:
        pid = instance._create_point("statement", "Harbor chart", space_id="team", quote="Pier 14")["id"]
        frame = ep_visibility.VisibilityFrame(visible_ids=frozenset({pid}),
                                             raw_source_allowed_spaces=frozenset({"team"}))
        verify = sdk._filter_scoped_entity_search_ids
        verified = {}

        def move_after_verification(*args, **kwargs):
            result = verify(*args, **kwargs)
            verified.update(kwargs["visible_quotes"])
            instance._get_proj().g._query(
                "MATCH (p:Point {id: $id}) SET p.space_id = 'other'", params={"id": pid})
            return result

        monkeypatch.setattr(sdk, "_filter_scoped_entity_search_ids", move_after_verification)
        with ep_visibility.ep_visibility_scope(frame):
            hits = instance.search_knowledge(query, kind="statement")
        assert verified == {pid: "Pier 14"}
        assert [hit["id"] for hit in hits] == [pid] and "quote" not in hits[0]


def test_postgres_authorized_search_key_survives_denied_quote(pg_search):
    records = {"key": ("Port", _aliases("Quayside", "secret")), "control": ("Port", {})}
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("UPDATE public.point SET quote = 'Quayside', "
                    "search_keys = CASE WHEN id = 'key' THEN 'Quayside' END "
                    "WHERE org_id = %s AND graph_id = %s", pg_search.tenant)
    hits, scored, _, _ = pg_search.search("Point", "quayside", records)
    assert scored == ["Quayside"]
    assert [(hit["id"], hit["content"]) for hit in hits] == [("key", "Port")]
    assert "quote" not in hits[0]


@pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
@pytest.mark.parametrize(("query", "visible"), [
    ("-123", "Box 123"), ("+123", "Box 123"), ("1e-3", "Box 1e 3"),
    ("123", "Box -123"), ("err4032", "Ticket err-4032"), ("2024-01-31", "Box 2024 item 01 of 31"),
    ("123", "Box x/123"), ("123", "Box 123.org"),
])
def test_postgres_signed_alias_requires_indexed_literal(pg_search, label, query, visible):
    records = {"none": (visible, {}), "private": (visible, _aliases(query, "secret")),
               "literal": (f"Box {query}", _aliases(query, "secret"))}
    pg_search.seed(label, records)
    hits, scored, _, trunc = pg_search.search(label, query, records)
    assert scored == [f"Box {query}"] and [hit["id"] for hit in hits] == ["literal"]
    assert not trunc["truncated"]


def test_postgres_manual_alias_needs_provenance_only_with_restricted_ids(pg_search):
    manual = {"aliases": ["Marina"], "_aliasText": "Marina"}
    records = {"p": ("Harbor charter", manual)}
    pg_search.seed("Point", records)
    with pg_search.db.cursor() as cur:
        cur.execute("UPDATE public.point SET quote = 'Restricted' WHERE org_id = %s AND graph_id = %s", pg_search.tenant)
    hits, scored, _, trunc = pg_search.search("Point", "harbor", None)
    assert scored == ["Harbor charter"] and [hit["id"] for hit in hits] == ["p"]
    assert "quote" not in hits[0] and not trunc["truncated"]
    hits, scored, _, _ = pg_search.search("Point", "restricted", None)
    assert not hits and not scored
    hits, scored, trace, trunc = pg_search.search("Point", "marina", records)
    assert not hits and not scored and trunc["truncated"]
    assert any(e["leg"] == "point_eligibility" and e["degraded"] for e in trace)


def test_postgres_search_key_path_does_not_prove_private_identifier(pg_search):
    keys = {"path": "dir/err4032.py", "host": "err4032.org", "literal": "err4032"}
    pg_search.seed("Point", {key: (key, _aliases("err4032", "secret")) for key in keys})
    with pg_search.db.cursor() as cur:
        for key, value in keys.items():
            cur.execute("UPDATE public.point SET search_keys = %s WHERE org_id = %s AND graph_id = %s AND id = %s",
                        (value, *pg_search.tenant, key))
    hits, scored, _, trunc = pg_search.search("Point", "err4032", keys)
    assert scored == ["err4032"]
    assert [(hit["id"], hit["content"]) for hit in hits] == [("literal", "literal")]
    assert not trunc["truncated"]
