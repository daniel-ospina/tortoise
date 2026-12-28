"""Exact cold Points must reach the scorer with their evidence (#17664)."""
from __future__ import annotations

import pytest

from tortoise import record_lexical, search_engine
from tortoise import s2_decision_seam as seam
from tortoise.embeddings import EmbeddingModel
from tortoise.ep_visibility import VisibilityFrame, bind_request_ep_visibility, ep_visibility_scope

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
                if "_aliasText" in point:
                    rows[pid]["_aliasText"] = point["_aliasText"]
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
        assert seen == [*vectors, quote if allowed else "A note"]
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
    assert seen == ["Unrelated v0", "Answer: ZirconAnchor", "A note"]
    assert [hit["id"] for hit in hits] == ["retained"]
    assert "quote" not in hits[0]
