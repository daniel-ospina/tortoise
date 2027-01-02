"""Exact cold Points must reach the scorer with their evidence (#17664)."""
from __future__ import annotations

import pytest

from tortoise import record_lexical, search_engine
from tortoise import s2_decision_seam as seam
from tortoise.embeddings import EmbeddingModel
from tortoise.ep_visibility import (
    VisibilityExtras,
    VisibilityFrame,
    bind_request_ep_visibility,
    ep_visibility_scope,
)

_QUERY = "ZirconAnchor"
_LONG = "ordinary\n   background " * 50


@pytest.fixture
def cold_search(sdk_factory, monkeypatch):
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.setenv(seam.PROVIDER_ENV, "typesafe")
    for name in (seam.SEARCH_RELEVANCE_POOL_ENV, seam.SEARCH_RELEVANCE_CUTOFF_ENV,
                 "TORTOISE_FUSION_WEIGHTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: None))
    sdk = sdk_factory()
    sdk._record_tenant = ("test_org", "test_graph")

    def configure(vector_count, lexical, *, expected_answer=None):
        vectors = [(f"v{i}", 1.0 - i / 100) for i in range(vector_count)]
        records = {pid: {"content": f"Unrelated {pid}"} for pid, _ in vectors}
        records.update(lexical)
        seen = []
        fts = [(pid, 1.0 - i / 10) for i, pid in enumerate(lexical)]

        def retrieve(*args, **kwargs):
            return {"vector": vectors, "fts": fts}

        def load(_kind, ids, **kwargs):
            rows = {}
            for pid in ids:
                point = {"pointKind": "statement", **records[pid]}
                # Decode only the fields that production record lookup actually selects.
                values = [point.get(key) for key in record_lexical._POINT_FIELDS]
                rows[pid] = record_lexical._hit_properties("point", values)
            return rows

        def score(payload, **kwargs):
            answer = expected_answer or "Answer: " + payload["state"][0]["text"]
            docs = [row["text"] for row in payload["state"][1:]]
            seen.extend(docs)
            return {"answers": {
                f"rel_{i}": {"type": "score", "score": 2.5 if answer in doc else 0.5}
                for i, doc in enumerate(docs)
            }}

        monkeypatch.setattr("tortoise.sdk._record_lexical_searcher", lambda *a, **kw: retrieve)
        monkeypatch.setattr(search_engine, "degradation_chain", retrieve)
        monkeypatch.setattr(record_lexical, "_read_hit_props", load)
        monkeypatch.setattr(seam, "_http_post", score)
        return sdk, seen

    try:
        yield configure
    finally:
        sdk.close()


@pytest.mark.parametrize(
    ("vector_count", "target"),
    [
        pytest.param(25, {"content": "Answer: ZirconAnchor"}, id="crowded"),
        pytest.param(1, {"content": _LONG + "Answer: ZirconAnchor"}, id="late"),
        pytest.param(1, {"content": "A note", "quote": _LONG + "Answer: ZirconAnchor"}, id="quote"),
        pytest.param(1, {"content": "A note", "_aliasText": "Answer: ZirconAnchor"}, id="alias"),
    ],
)
def test_cold_exact_relevance(cold_search, monkeypatch, vector_count, target):
    records = {
        "target": target,
        "partial": {"content": "LongerZirconAnchorName"},
        "excluded": {"content": "Excluded ZirconAnchor", "status": "retracted"},
        "trap": {"content": "ZirconAnchor is only mentioned here"},
        "extra": {"content": "Excess ZirconAnchor"},
    }
    sdk, seen = cold_search(vector_count, records)
    trace = []
    hits = sdk._tortoise_fts_query(_QUERY, limit=2, leg_trace=trace)
    assert any("Answer: ZirconAnchor" in doc for doc in seen), seen
    assert all(len(doc) <= 600 and "Excluded" not in doc for doc in seen)
    assert [(hit["id"], hit["content"]) for hit in hits] == [("target", target["content"])]
    if vector_count == 25:
        assert seen == [f"Unrelated v{i}" for i in range(23)] + [
            target["content"], records["trap"]["content"],
        ]
        assert hits[0]["scores"]["rrf"] == pytest.approx(1 / 61)
        stats = next(entry for entry in trace if entry["leg"] == "relevance_filter")
        assert (stats["pool_excluded"], stats["rejected"]) == (4, 24)

        monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, "2.6")
        assert sdk._tortoise_fts_query(_QUERY, limit=2) == []

        def outage(*args, **kwargs):
            raise seam.Unavailable("unavailable")

        monkeypatch.setattr(seam, "_http_post", outage)
        fallback = sdk._tortoise_fts_query(_QUERY, limit=25)
        assert [hit["id"] for hit in fallback] == [f"v{i}" for i in range(25)]
    if "_aliasText" in target:
        # Even if an upstream leg admits this ID, the scorer cannot see unowned aliases.
        monkeypatch.setattr("tortoise.sdk._filter_scoped_entity_search_ids",
                            lambda graph, label, ids, *args, **kwargs: ids)
        seen.clear()
        with ep_visibility_scope({"target", "v0"}):
            assert sdk._tortoise_fts_query(_QUERY, limit=2) == []
        assert "A note" in seen and all(_QUERY not in doc for doc in seen)


@pytest.mark.parametrize(
    ("allow_raw", "spaces", "space_id", "allowed"),
    [
        pytest.param(True, None, "here", True, id="allow"),
        pytest.param(False, None, "here", False, id="deny"),
        pytest.param(False, frozenset({"here"}), "here", True, id="same-space"),
        pytest.param(False, frozenset({"other"}), "here", False, id="other-space"),
        pytest.param(False, frozenset({"here"}), None, False, id="unknown-space"),
    ],
)
def test_raw_quote_policy(cold_search, monkeypatch, allow_raw, spaces, space_id, allowed):
    quote = "Answer: ZirconAnchor PRIVATE-SENTINEL"
    sdk, seen = cold_search(25, {"target": {"content": "A note", "quote": quote, "space_id": space_id}})
    frame = VisibilityFrame(allow_raw_sources=allow_raw, raw_source_allowed_spaces=spaces)
    vectors = [f"Unrelated v{i}" for i in range(25)]
    with ep_visibility_scope(frame):
        hits = sdk._tortoise_fts_query(_QUERY, limit=1)
        assert seen == ([*vectors[:-1], quote] if allowed else vectors)
        assert [hit["id"] for hit in hits] == (["target"] if allowed else [])

        # Also exercise passage selection when the Point needs no replacement slot.
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "26")
        seen.clear()
        hits = sdk._tortoise_fts_query(_QUERY, limit=1)
        # Scoped eligibility rejects a denied quote-only hit before scoring.
        assert seen == ([*vectors, quote] if allowed else vectors)
        assert [hit["id"] for hit in hits] == (["target"] if allowed else [])


@pytest.mark.parametrize(
    ("query", "partial"),
    [
        pytest.param("cafe", "cafe\u0301teria", id="accent-after"),
        pytest.param("किताब", "किताबें", id="devanagari"),
        pytest.param("win", "e\u0301win", id="accent-before"),
    ],
)
def test_combining_mark_boundary(cold_search, query, partial):
    answer = f"{partial} then Answer: {query}"
    sdk, seen = cold_search(25, {"partial": {"content": partial}, "target": {"content": answer}})
    hits = sdk._tortoise_fts_query(query, limit=1)
    assert seen == [f"Unrelated v{i}" for i in range(24)] + [answer]
    assert [hit["id"] for hit in hits] == ["target"]


@pytest.mark.parametrize("field", ["_aliasText", "search_keys"])
def test_visible_index_field_can_displace_vector(cold_search, field):
    evidence = "Answer: ZirconAnchor"
    target = {"content": "A note", field: evidence}
    if field == "_aliasText":
        target.update(aliases=[evidence], aliasSources={evidence: ["public"]})
    sdk, seen = cold_search(25, {"target": target})
    with ep_visibility_scope({"target", "public", *(f"v{i}" for i in range(25))}):
        hits = sdk._tortoise_fts_query(_QUERY, limit=1)
    assert seen == [f"Unrelated v{i}" for i in range(24)] + [evidence]
    assert [(hit["id"], hit["content"]) for hit in hits] == [("target", "A note")]


def test_private_alias_cannot_displace_vector(cold_search, monkeypatch):
    sdk, seen = cold_search(25, {"target": {"content": "A note", "_aliasText": "Answer: ZirconAnchor"}})
    # Isolate relevance from upstream scoped entity eligibility.
    monkeypatch.setattr("tortoise.sdk._filter_scoped_entity_search_ids",
                        lambda graph, label, ids, *args, **kwargs: ids)
    with ep_visibility_scope({"target", *(f"v{i}" for i in range(25))}):
        hits = sdk._tortoise_fts_query(_QUERY, limit=1)
    assert seen == [f"Unrelated v{i}" for i in range(25)]
    assert hits == []


@pytest.mark.parametrize(
    ("prefix", "resident"), [("", False), (_LONG, False), ("", True)], ids=["short", "late", "resident"],
)
@pytest.mark.parametrize(
    ("frame", "allowed"),
    [
        pytest.param(VisibilityFrame(allow_raw_sources=False), False, id="deny"),
        pytest.param(VisibilityFrame(raw_source_allowed_spaces=frozenset({"other"})), False, id="other-space"),
        pytest.param(VisibilityFrame(raw_source_allowed_spaces=frozenset({"here"})), True, id="same-space"),
    ],
)
def test_retained_point_quote(cold_search, prefix, resident, frame, allowed):
    content = prefix + "Answer: ZirconAnchor"
    quote = "PRIVATE-SENTINEL"
    target = {"content": content, "quote": quote, "space_id": "here"}
    sdk, seen = cold_search(24 if resident else 25, {"target": target})
    if resident:
        sdk._get_proj().g.query(
            "CREATE (:Point {id: 'target', pointKind: 'statement', content: $content, "
            "quote: $quote, space_id: $space_id})", params=target,
        )
    with ep_visibility_scope(frame):
        hits = sdk._tortoise_fts_query(_QUERY, limit=1)
    assert len(seen) == 25 and "Answer: ZirconAnchor" in seen[-1]
    assert all(quote not in doc for doc in seen)
    assert [(hit["id"], hit["content"]) for hit in hits] == [("target", content)]
    if allowed:
        assert hits[0].get("quote") == quote
    else:
        assert "quote" not in hits[0] and quote not in str(hits)


@pytest.mark.parametrize("content", ["", "   "], ids=["empty", "whitespace"])
def test_blank_resident_ignores_stale_record(cold_search, content):
    sdk, seen = cold_search(1, {"target": {"content": "Old note", "quote": "Answer: ZirconAnchor"}})
    sdk._get_proj().g.query(
        "CREATE (:Point {id: 'target', pointKind: 'statement', content: $content})",
        params={"content": content},
    )
    hits = sdk._tortoise_fts_query(_QUERY, limit=1)
    assert seen == ["Unrelated v0"]
    assert hits == []


def test_dense_backfill_with_lexical_tail(cold_search, monkeypatch):
    sdk, _ = cold_search(24, {"target": {"content": "Answer: ZirconAnchor"}, "tail": {"content": "Other"}})
    monkeypatch.setattr(search_engine, "score_fts_only_dense_similarity",
                        lambda graph, kind, ids, vec, **kw: {"target": 0.625})
    hits = sdk._tortoise_fts_query(
        _QUERY, limit=1, _score_fts_dense=True, _query_vec_cache={_QUERY: [1.0, 0.0]},
    )
    assert [hit["id"] for hit in hits] == ["target"]
    assert hits[0]["scores"]["vector"] == 0.625


@pytest.mark.parametrize("prefix", ["é", "e\u0301"], ids=["composed", "decomposed"])
def test_overlapping_literal(cold_search, prefix):
    passage = prefix + "go go go"
    sdk, seen = cold_search(25, {"target": {"content": passage}}, expected_answer=passage)
    hits = sdk._tortoise_fts_query("go go", limit=1)
    assert seen == [f"Unrelated v{i}" for i in range(24)] + [passage]
    assert [hit["id"] for hit in hits] == ["target"]
    assert seam.exact_relevance_passage("go go", [passage]) == passage


@pytest.mark.parametrize("space_id", ["other", None], ids=["different", "missing"])
@pytest.mark.parametrize("resident", [False, True], ids=["cold", "resident"])
def test_request_space_cannot_authorize_another_point(cold_search, space_id, resident):
    quote = "Answer: ZirconAnchor PRIVATE-SENTINEL"
    sdk, seen = cold_search(1, {
        "retained": {"content": "Answer: ZirconAnchor", "quote": quote, "space_id": space_id},
        "quote-only": {"content": "A note", "quote": quote, "space_id": space_id},
    })
    if resident:
        sdk._get_proj().g.query(
            "CREATE (:Point {id: 'retained', pointKind: 'statement', content: 'Answer: ZirconAnchor', "
            "quote: $quote, space_id: $space_id})", params={"quote": quote, "space_id": space_id},
        )
    frame = VisibilityFrame(raw_source_allowed_spaces=frozenset({"here"}))
    with bind_request_ep_visibility({"headers": {"x-tortoise-scope": "here"}}, pre_resolved=frame):
        hits = sdk._tortoise_fts_query(_QUERY, limit=2)
    assert seen == ["Unrelated v0", "Answer: ZirconAnchor"]
    assert [hit["id"] for hit in hits] == ["retained"]
    assert "quote" not in hits[0]


@pytest.mark.parametrize("failure", ["none", "text", "prefilter"])
def test_only_verified_cold_quotes_reach_scorer(cold_search, monkeypatch, failure):
    ids = ("hybrid", "retracted", "blank", "cold")
    sdk, seen = cold_search(0, {
        pid: {"content": "Old note", "quote": f"Answer: ZirconAnchor {pid}"} for pid in ids
    })
    graph = sdk._get_proj().g
    graph.query(
        "CREATE (:Point:Source {id: 'hybrid', pointKind: 'statement', content: 'Hidden'}), "
        "(:Point {id: 'retracted', pointKind: 'statement', status: 'retracted', content: 'Withdrawn'}), "
        "(:Point {id: 'blank', pointKind: 'statement', content: '   '})"
    )
    faults = []
    if failure != "none":
        method = "ro_query" if failure == "prefilter" else "query"
        needle = "RETURN collect([n.id, n.pointKind," if failure == "prefilter" else "coalesce(n.content, n.label"
        original = getattr(type(graph), method)

        def fail_lookup(self, query, *args, **kwargs):
            if needle in query:
                faults.append(query)
                raise TimeoutError("resident lookup timed out")
            return original(self, query, *args, **kwargs)

        monkeypatch.setattr(type(graph), method, fail_lookup)

    hits = sdk.search_knowledge(_QUERY, limit=2 if failure == "prefilter" else 10)
    assert bool(faults) == (failure != "none")
    if failure == "prefilter":
        assert seen == []
        assert all(hit["id"] not in {"hybrid", "retracted"} for hit in hits)
    else:
        assert seen == ["Answer: ZirconAnchor cold"]
        assert [hit["id"] for hit in hits] == ["cold"]


@pytest.mark.parametrize("resident", [False, True], ids=["cold", "resident"])
@pytest.mark.parametrize("known", [True, False], ids=["empty-first", "unknown"])
def test_nonempty_item_space_required(cold_search, resident, known):
    target = {"content": "Answer: ZirconAnchor", "quote": "PRIVATE", "scope_id": "",
              "space_id": "here" if known else ""}
    sdk, _ = cold_search(0, {"target": target})
    if resident:
        sdk._get_proj().g.query(
            "CREATE (:Point {id: 'target', pointKind: 'statement', content: $content, "
            "quote: $quote, scope_id: $scope_id, space_id: $space_id})", params=target,
        )
    frame = VisibilityFrame(raw_source_allowed_spaces=frozenset({"here" if known else ""}))
    with ep_visibility_scope(frame):
        hits = sdk.search_knowledge(_QUERY, limit=10)
    assert [hit["id"] for hit in hits] == ["target"]
    assert hits[0].get("quote") == ("PRIVATE" if known else None)


@pytest.mark.parametrize("policy", [VisibilityExtras, VisibilityFrame])
def test_malformed_space_cannot_grant_raw_access(policy):
    grants = policy(raw_source_allowed_spaces=frozenset({"here", "", "   ", "\t"}))
    assert grants.raw_allowed("here")
    assert not grants.raw_allowed("")
    assert not grants.raw_allowed("   ")
    assert not grants.raw_allowed("\t")
    assert not grants.raw_allowed(["here"])


@pytest.mark.parametrize("query", [_QUERY, None], ids=["text", "kind-only"])
def test_malformed_space_preserves_scoped_page(sdk_factory, monkeypatch, query):
    from contextlib import closing

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(lambda *a, **kw: None))
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "0")
    with closing(sdk_factory()) as sdk:
        malformed = sdk._create_point("statement", f"{_QUERY} first", space_id="here", quote="PRIVATE")["id"]
        neighbor = sdk._create_point("statement", f"{_QUERY} second", space_id="here", quote="Visible")["id"]
        sdk.update_knowledge(malformed, space_id=["here"])
        frame = VisibilityFrame(visible_ids=frozenset({malformed, neighbor}),
                                raw_source_allowed_spaces=frozenset({"here"}))
        with ep_visibility_scope(frame):
            hits = sdk.search_knowledge(query, kind="statement")
        assert {hit["id"]: hit.get("quote") for hit in hits} == {malformed: None, neighbor: "Visible"}
        assert "PRIVATE" not in repr(hits)


@pytest.fixture(scope="module")
def point_spaces_pg():
    """Seed the production record schema once for all three Point read paths."""
    import json
    import os
    from contextlib import closing

    from tests.test_9078_record_written_by_production_path import (
        RECORD_DB_ENV,
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _record_db,
        _seed_tenant,
    )

    org, graph = _new_tenant()
    props = {
        "snake_scope": {"scope_id": "a"},
        "snake_space": {"space_id": "b"},
        "camel_scope": {"scopeId": "c"},
        "camel_space": {"spaceId": "d"},
        "empty_first": {"scope_id": "", "space_id": "here"},
        "missing": {},
    }
    with closing(_record_db()) as conn, conn.cursor() as cur:
        _ensure_record_schema(conn)
        _seed_tenant(conn, (org, graph))
        try:
            for pid, fields in props.items():
                cur.execute(
                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                    "VALUES (%s, %s, 'Point', %s)", (org, graph, pid),
                )
                cur.execute(
                    "INSERT INTO public.point (org_id, graph_id, node_key, id, content, quote, "
                    "point_kind, status, created_at, updated_at, props) VALUES "
                    "(%s, %s, %s, %s, %s, 'PRIVATE', 'statement', 'live', now(), now(), %s::jsonb)",
                    (org, graph, pid, pid, _QUERY, json.dumps(fields)),
                )
            yield org, graph, _app_role_dsn(os.environ[RECORD_DB_ENV])
        finally:
            cur.execute("DELETE FROM public.point WHERE org_id = %s", (org,))
            cur.execute("DELETE FROM public.node_identity WHERE org_id = %s", (org,))
            cur.execute("DELETE FROM public.graphs WHERE id = %s", (graph,))
            cur.execute("DELETE FROM public.organizations WHERE id = %s", (org,))


@pytest.mark.record_postgres
@pytest.mark.parametrize("path", ["rpc", "direct", "bounded"])
def test_point_space_sql_projection(point_spaces_pg, monkeypatch, path):
    from contextlib import closing
    from functools import partial
    from types import SimpleNamespace

    from tortoise import record_projection, record_serve

    org, graph, dsn = point_spaces_pg
    expected = {"snake_scope": "a", "snake_space": "b", "camel_scope": "c", "camel_space": "d",
                "empty_first": "here", "missing": None}
    if path == "bounded":
        monkeypatch.setattr(record_serve, "open_record", partial(record_serve.open_record, record_dsn=dsn))
        hits = record_lexical._read_hit_props("point", list(expected), carried=(org, graph), timeout_ms=5000)
    else:
        scope = SimpleNamespace(org_id=org, graph_id=graph)
        statement = record_lexical.rpc_text_statement if path == "rpc" else record_lexical.text_statement
        sql, params = statement("point", scope, _QUERY, 10, include_hit_props=True)
        with closing(record_serve.open_record(dsn)) as conn:
            cur = record_projection.scope_connection(conn, org)
            cur.execute(sql, params)
            hits = {row[0]: record_lexical._hit_properties("point", row[2:]) for row in cur.fetchall()}
    assert {pid: hit.get("space_id") for pid, hit in hits.items()} == expected
