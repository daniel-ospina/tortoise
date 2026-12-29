"""Tests for #16914 Option A explicit-search relevance filtering wiring."""
from __future__ import annotations

import logging
import os
import re
import time

from fastapi.testclient import TestClient

from tortoise import read_stages
from tortoise import s2_decision_seam as seam
from tortoise.embeddings import EmbeddingModel
from tortoise.hosted_api import app, get_current_org_gated
from tortoise.sdk import TortoiseSDK


def test_relevance_defaults_and_env_helpers(monkeypatch):
    assert seam.DEFAULT_RELEVANCE_CUTOFF == 2.0
    assert seam.DEFAULT_SEARCH_RELEVANCE_POOL == 25
    assert seam.SEARCH_RELEVANCE_TIMEOUT == 2.5

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_FILTER_ENV, raising=False)
    assert seam.search_relevance_filter_enabled() is False
    assert seam.search_relevance_filter_enabled(True) is True

    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    assert seam.search_relevance_filter_enabled() is True
    assert seam.search_relevance_filter_enabled(False) is False

    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "0")
    assert seam.search_relevance_filter_enabled() is False

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    assert seam.search_relevance_pool_width(10) == 25
    assert seam.search_relevance_pool_width(40) == 40
    assert seam.search_relevance_pool_width(10, pool=True) == 25
    assert seam.search_relevance_pool_width(10, pool=False) == 25
    assert seam.search_relevance_pool_width(True) == 25
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "15")
    assert seam.search_relevance_pool_width(10) == 15
    assert seam.search_relevance_pool_width(20) == 20
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "bad")
    assert seam.search_relevance_pool_width(10) == 25
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "0")
    assert seam.search_relevance_pool_width(10) == 25
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "500")
    assert seam.search_relevance_pool_width(10) == seam.SEARCH_RELEVANCE_MAX_POOL

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)
    assert seam.search_relevance_cutoff() == 2.0
    assert seam.search_relevance_cutoff(True) == 2.0
    assert seam.search_relevance_cutoff(False) == 2.0
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, "2.25")
    assert seam.search_relevance_cutoff() == 2.25
    for bad in ("nan", "inf", "-1", "4.5", "not-a-float"):
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, bad)
        assert seam.search_relevance_cutoff() == 2.0


def test_search_knowledge_filters_only_for_non_blank_hybrid_queries(tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

    sdk = TortoiseSDK(
        str(tmp_path / "sk_rel.db"),
        namespace=f"skrel_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    try:
        sdk._create_point("statement", "storage target note alpha")
        sdk._create_point("statement", "storage distractor note beta")
        calls: list[tuple[str, list[str]]] = []

        def fake_filter(query, docs, *, threshold=seam.DEFAULT_RELEVANCE_CUTOFF, **_kw):
            calls.append((query, list(docs)))
            scores = [2.8 if "alpha" in d else 0.4 for d in docs]
            kept = [idx for idx, s in enumerate(scores) if s >= threshold]
            return kept, scores, {"degraded_reason": None, "calls": 1}

        monkeypatch.setattr(seam, "filter_off_topic_docs", fake_filter)

        hits = sdk.search_knowledge("storage", mode="hybrid", limit=5)
        assert len(calls) == 1
        assert len(hits) == 1
        assert "alpha" in (hits[0]["content"] if isinstance(hits[0], dict) else hits[0].content)

        sdk.search_knowledge(None, mode="hybrid", kind="fact", limit=5)
        sdk.search_knowledge("   ", mode="hybrid", limit=5)
        sdk.search_knowledge(None, mode="hybrid", scope="history", limit=5)
        sdk.search_knowledge(None, mode="full_text", limit=5)
        sdk.search_knowledge(None, mode="tag", tag="infra", limit=5)

        assert len(calls) == 1
    finally:
        sdk.close()


def _relevance_log_messages(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "tortoise.sdk"
        and record.levelno == logging.INFO
        and record.getMessage().startswith("relevance_filter ")
    ]


def test_relevance_filter_widens_pool_promotes_hit_rejects_offtopic_and_fails_open(
    tmp_path, monkeypatch, caplog
):
    """Direct seam test on _tortoise_fts_query's 5d2 wiring via monkeypatched helpers."""
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = TortoiseSDK(
        str(tmp_path / "rel.db"),
        namespace=f"rel_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    try:
        # Seed 25 Points: p01..p24 distractors sharing "storage" and p25 as the true target,
        # plus 1 Decision Event sharing "storage".
        point_ids = []
        for i in range(1, 25):
            point = sdk._create_point(
                "statement", f"storage distractor note {i:02d} about system architecture"
            )
            point_ids.append(point["id"] if isinstance(point, dict) else point)
        target = sdk._create_point("statement", "storage target note unique_needle_answer_42")
        target_id = target["id"] if isinstance(target, dict) else target
        point_ids.append(target_id)
        sdk.create_entity("event", "storage decision candidate", eventKind="decision")

        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
        monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
        monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

        # 1. Disabled via explicit opt-out, _record_reads=False (capture/internal pool),
        #    and _rerank_candidates=False (reflex/resolution).
        seen_calls: list[tuple[str, list[str], float]] = []

        def fake_filter(query, docs, *, threshold=seam.DEFAULT_RELEVANCE_CUTOFF, **_kw):
            seen_calls.append((query, list(docs), threshold))
            scores = [2.9 if "unique_needle_answer_42" in d else 0.4 for d in docs]
            kept = [idx for idx, s in enumerate(scores) if s >= threshold]
            return kept, scores, {
                "degraded_reason": None, "calls": 1, "cost_usd": 0.000123,
                "model": "requested-model", "model_served": "served-model",
            }

        monkeypatch.setattr(seam, "filter_off_topic_docs", fake_filter)
        sdk._tortoise_fts_query("storage", limit=5, _relevance_filter=False)
        sdk._tortoise_fts_query("storage", limit=5, _record_reads=False)
        sdk._tortoise_fts_query("storage", limit=5, _rerank_candidates=False)
        assert seen_calls == []

        # 2. Default explicit search (_relevance_filter=None, _record_reads=True,
        #    _rerank_candidates=True): widens to 25 and promotes target.
        trace: list[dict] = []
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="tortoise.sdk"):
            hits = sdk._tortoise_fts_query("storage", limit=5, leg_trace=trace)
        [message] = _relevance_log_messages(caplog)
        assert all(secret not in message for secret in [
            "storage", "unique_needle_answer_42", *seen_calls[0][1], *point_ids,
        ])
        assert re.fullmatch(
            r"relevance_filter ran=True reason=ok candidates=25 scored=25 kept=1 "
            r"dropped=24 elapsed_ms=\d+ calls=1 cost_usd=0\.000123 model=served-model",
            message,
        )
        assert len(seen_calls) == 1
        assert seen_calls[0][2] == 2.0
        assert len(seen_calls[0][1]) == 25
        hit_ids = [h["id"] if isinstance(h, dict) else h.id for h in hits]
        assert hit_ids == [target_id]
        rel_entries = [e for e in trace if e.get("leg") == "relevance_filter"]
        assert rel_entries and rel_entries[0]["ran"] is True and rel_entries[0]["count"] == 1

        # 3. All scores below cutoff -> honest empty list, not falsely truncated,
        #    and Decision Event leg is filtered too when _include_decisions=True
        #    (parent forwards _relevance_filter=True despite child _record_reads=False).
        reject_calls: list[list[str]] = []

        def reject_all(_q, docs, *, threshold=2.0, **_kw):
            reject_calls.append(list(docs))
            return [], [0.2] * len(docs), {"degraded_reason": None, "calls": 1}

        monkeypatch.setattr(seam, "filter_off_topic_docs", reject_all)
        trunc_out: dict = {}
        empty_hits = sdk._tortoise_fts_query(
            "storage",
            limit=5,
            _include_decisions=True,
            _truncation_out=trunc_out,
        )
        assert empty_hits == []
        assert trunc_out.get("truncated") is not True
        assert any("storage decision candidate" in d for call in reject_calls for d in call)

        # 4. Outage / missing key -> fail open with full RRF page intact.
        def degraded_filter(_q, docs, *, threshold=2.0, **_kw):
            return list(range(len(docs))), None, {"degraded_reason": seam.RULE_UNAVAILABLE}

        monkeypatch.setattr(seam, "filter_off_topic_docs", degraded_filter)
        trace_deg: list[dict] = []
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="tortoise.sdk"):
            fallback_hits = sdk._tortoise_fts_query("storage", limit=5, leg_trace=trace_deg)
        [message] = _relevance_log_messages(caplog)
        assert all(secret not in message for secret in [
            "storage", "unique_needle_answer_42", *seen_calls[0][1], *point_ids,
        ])
        assert re.fullmatch(
            r"relevance_filter ran=False reason=seam\.unavailable candidates=25 scored=25 "
            r"kept=25 dropped=0 elapsed_ms=\d+ calls=0 cost_usd=0\.000000 model=unknown",
            message,
        )
        assert len(fallback_hits) == 5
        rel_deg = [e for e in trace_deg if e.get("leg") == "relevance_filter"]
        assert rel_deg and rel_deg[0]["ran"] is False and rel_deg[0]["degraded"] is False

        # 5. Env flag OFF -> zero calls even with _relevance_filter=True.
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "0")
        called_off = False

        def fail_if_called(*_a, **_kw):
            nonlocal called_off
            called_off = True
            return [], [], {}

        monkeypatch.setattr(seam, "filter_off_topic_docs", fail_if_called)
        off_hits = sdk._tortoise_fts_query("storage", limit=5, _relevance_filter=True)
        assert len(off_hits) == 5
        assert called_off is False

        # 6. Contract test: _volunteer_context and ask_lane.run_ask_lane never
        #    trigger relevance filtering even when armed.
        from tortoise import ask_lane

        class _NoopAskReader:
            model = "stub"
            provider = "stub"
            route = "stub"
            last_route = "stub"
            last_prompt_tokens = 0
            last_completion_tokens = 0
            last_finish_reason = "stop"

            def complete(self, *, system, user, max_tokens=None):
                return "NO EVIDENCE."

            def close(self):
                pass

        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
        vol_calls = 0
        orig_fts = sdk._tortoise_fts_query

        def spy_fts(*args, **kwargs):
            nonlocal vol_calls
            vol_calls += 1
            return orig_fts(*args, **kwargs)

        spy_fts.__name__ = "_tortoise_fts_query"
        monkeypatch.setattr(sdk, "_tortoise_fts_query", spy_fts)
        sdk._volunteer_context(
            [{"role": "user", "content": "what did we decide about storage architecture?"}]
        )
        assert vol_calls >= 1
        assert called_off is False
        monkeypatch.setattr(ask_lane, "_default_ask_reader_factory", _NoopAskReader)
        ask_lane._reset_ask_reader_cache_for_tests()
        try:
            ask_lane.run_ask_lane(sdk, "storage", question_date="2026-12-27")
        finally:
            ask_lane._reset_ask_reader_cache_for_tests()
        assert called_off is False
    finally:
        sdk.close()


def test_rest_v1_search_filters_without_widening_door_args(tmp_path, monkeypatch):
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

    sdk = TortoiseSDK(
        str(tmp_path / "rest_rel.db"),
        namespace=f"restrel_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    kept_pt = sdk._create_point("statement", "storage keep_me_token")
    kept_id = kept_pt["id"] if isinstance(kept_pt, dict) else kept_pt
    sdk._create_point("statement", "storage drop_me_noise")
    seen_filter_calls: list[list[str]] = []

    def fake_filter(_q, docs, *, threshold=2.0, **_kw):
        seen_filter_calls.append(list(docs))
        scores = [2.9 if "keep_me_token" in d else 0.3 for d in docs]
        kept = [idx for idx, s in enumerate(scores) if s >= threshold]
        return kept, scores, {"degraded_reason": None, "calls": 1}

    monkeypatch.setattr(seam, "filter_off_topic_docs", fake_filter)

    app.dependency_overrides[get_current_org_gated] = lambda: {
        "org_id": "org_test",
        "graph_id": "g_test",
        "scopes": ["graphs:read"],
    }
    try:
        import tortoise.hosted_api as api_mod

        async def fake_offload(_org, attach_projection=False):
            return sdk

        monkeypatch.setattr(api_mod, "_data_sdk_offloaded", fake_offload)
        client = TestClient(app)
        resp = client.get("/v1/search", params={"q": "storage", "limit": 5})
        assert resp.status_code == 200, resp.text
        assert len(seen_filter_calls) == 1
        body = resp.json()
        assert [row["id"] for row in body["results"]] == [kept_id]
    finally:
        app.dependency_overrides.pop(get_current_org_gated, None)
        sdk.close()


def test_score_relevance_enforces_chunk_deadline(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_KEY", "cf-key")
    monkeypatch.setenv("CLOUDFLARE_AI_BASE_URL", "https://cf.example/ai/run")
    docs = [f"note {i}" for i in range(70)]  # 2 batches on cloudflare (cap=64)

    # Zero remaining budget -> fails open immediately with 0 calls.
    calls = 0

    def cf_transport(payload):
        nonlocal calls
        calls += 1
        qs = payload.get("questions") or {}
        return {
            "result": {
                "model": "clef-flash",
                "answers": {k: {"type": "score", "score": 2.5} for k in qs},
                "usage": {"input_tokens": 10},
            },
        }

    scores, stats = seam.score_relevance(
        "q", docs, transport=cf_transport, timeout=0.0, provider="cloudflare",
    )
    assert scores is None
    assert stats["degraded_reason"] == seam.RULE_UNAVAILABLE
    assert calls == 0

    # Advancing past deadline during chunk 1 aborts before sending chunk 2.
    fake_now = [100.0]
    monkeypatch.setattr(seam.time, "monotonic", lambda: fake_now[0])
    seen_timeouts: list[float] = []

    def slow_transport(payload):
        nonlocal calls
        calls += 1
        fake_now[0] += 1.5  # exceeds timeout=1.0 before chunk 2
        qs = payload.get("questions") or {}
        return {
            "result": {
                "model": "clef-flash",
                "answers": {k: {"type": "score", "score": 2.5} for k in qs},
                "usage": {"input_tokens": 10},
            },
        }

    orig_within = seam._within_window

    def spy_within(*args, timeout=None, **kwargs):
        seen_timeouts.append(timeout)
        return orig_within(*args, timeout=timeout, **kwargs)

    monkeypatch.setattr(seam, "_within_window", spy_within)
    scores2, stats2 = seam.score_relevance(
        "q", docs, transport=slow_transport, timeout=1.0, provider="cloudflare",
    )
    assert scores2 is None
    assert stats2["degraded_reason"] == seam.RULE_UNAVAILABLE
    assert calls == 1
    assert seen_timeouts == [1.0]


def test_relevance_filter_tail_truncation_order_by_and_budget_exhausted(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

    sdk = TortoiseSDK(
        str(tmp_path / "rel_edge.db"),
        namespace=f"reledge_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    try:
        for i in range(28):
            sdk._create_point("statement", f"storage tail note {i:02d}")

        # 1. len(result_ids) == 28 > pool (25): dropping tail must mark truncated=True.
        def keep_two(_q, docs, *, threshold=2.0, **_kw):
            scores = [2.8 if idx < 2 else 0.3 for idx in range(len(docs))]
            return [0, 1], scores, {"degraded_reason": None, "calls": 1}

        monkeypatch.setattr(seam, "filter_off_topic_docs", keep_two)
        trunc_out: dict = {}
        hits = sdk._tortoise_fts_query(
            "storage", limit=5, _truncation_out=trunc_out, _relevance_filter=True,
        )
        assert len(hits) == 2
        assert trunc_out.get("truncated") is True

        # 2. order_by != "relevance" skips step 5d2 completely.
        called = False

        def fail_if_called(*_a, **_kw):
            nonlocal called
            called = True
            return [], [], {}

        monkeypatch.setattr(seam, "filter_off_topic_docs", fail_if_called)
        sdk._tortoise_fts_query(
            "storage", limit=5, order_by="confidence", _relevance_filter=True,
        )
        assert called is False

        # 3. Exhausted read_stages budget skips filtering (fail-open, 0 calls).
        trace_budget: list[dict] = []
        expired = read_stages.ReadStages(started_at=time.monotonic() - 7.6)
        monkeypatch.setattr(read_stages, "current_stages", lambda: expired)
        with caplog.at_level(logging.INFO, logger="tortoise.sdk"):
            budget_hits = sdk._tortoise_fts_query(
                "storage", limit=5, leg_trace=trace_budget, _relevance_filter=True,
            )
        assert len(budget_hits) == 5
        assert called is False
        rel_budget = [e for e in trace_budget if e.get("leg") == "relevance_filter"]
        assert rel_budget and rel_budget[0]["reason"] == "budget_exhausted"
        assert _relevance_log_messages(caplog) == [
            "relevance_filter ran=False reason=budget_exhausted candidates=28 scored=0 "
            "kept=28 dropped=0 elapsed_ms=0 calls=0 cost_usd=0.000000 model=none"
        ]
    finally:
        sdk.close()


def test_relevance_filter_loads_cold_non_point_entity_texts(tmp_path, monkeypatch):
    """P1 regression: cold event, source, document, and object rows are scored, not dropped."""
    import tortoise.record_lexical as rec_lex
    import tortoise.sdk as sdk_mod
    import tortoise.search_engine as se

    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

    sdk = TortoiseSDK(
        str(tmp_path / "rel_cold.db"),
        namespace=f"relcold_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    try:
        cases = [
            ("event", "cold-evt-1", {"name": "EU residency decision", "eventKind": "decision"}, "EU residency decision"),
            ("event", "cold-evt-2", {"name": "", "subject": "Fallback event subject", "eventKind": "decision"}, "Fallback event subject"),
            ("event", "cold-evt-3", {"name": "   ", "subject": "Whitespace fallback subject", "eventKind": "decision"}, "Whitespace fallback subject"),
            ("source", "cold-src-1", {"title": "Compliance source doc", "sourceKind": "spec"}, "Compliance source doc"),
            ("document", "cold-doc-1", {"title": "Architecture doc title", "documentKind": "memo"}, "Architecture doc title"),
            ("object", "cold-obj-1", {"name": "Cold Object Name", "objectKind": "component", "status": "live"}, "Cold Object Name"),
        ]
        for entity_type, cid, props, expected_text in cases:
            seen_docs: list[str] = []

            def fake_pg_text(_q, **_kw):
                return None

            monkeypatch.setattr(sdk_mod, "_record_lexical_searcher", lambda *_a, **_kw: fake_pg_text)
            monkeypatch.setattr(se, "degradation_chain", lambda *_a, _cid=cid, **_kw: {"fts": [(_cid, 1.0)]})
            monkeypatch.setattr(sdk_mod, "_fetch_rerank_pool_texts", lambda *_a, **_kw: {})
            monkeypatch.setattr(
                rec_lex, "_read_hit_props",
                lambda _et, ids, _cid=cid, _props=props, **_kw: {_cid: _props} if _cid in ids else {},
            )
            monkeypatch.setattr(
                sdk_mod, "_fault_in_missing",
                lambda _sdk, _et, missing, hit_props=None, _cid=cid, _txt=expected_text: {
                    pid: {"id": pid, "content": _txt, "kind": ""}
                    for pid in missing
                    if pid == _cid
                },
            )

            def fake_filter(_q, docs, *, threshold=2.0, _seen=seen_docs, **_kw):
                _seen.extend(docs)
                return list(range(len(docs))), [2.8] * len(docs), {"degraded_reason": None, "calls": 1}

            monkeypatch.setattr(seam, "filter_off_topic_docs", fake_filter)
            trace: list[dict] = []
            hits = sdk._tortoise_fts_query(
                "query",
                entity_type=entity_type,
                limit=5,
                leg_trace=trace,
                _relevance_filter=True,
            )
            assert seen_docs == [expected_text], f"{entity_type}/{cid} got {seen_docs!r}"
            rel_entries = [e for e in trace if e.get("leg") == "relevance_filter"]
            assert rel_entries and rel_entries[0]["ran"] is True and rel_entries[0]["count"] == 1
            assert any((h.get("id") if isinstance(h, dict) else h.id) == cid for h in hits)

        # P3 regression: a resident named_entity row (pid in entity_data) with blank
        # name must NOT trigger _read_hit_props / load_cold_props.
        res_id = "res-blank-obj-1"
        sdk._get_proj().g.query(
            "CREATE (:Object {id: $id, name: '   ', objectKind: 'component', status: 'live'})",
            params={"id": res_id},
        )
        read_prop_calls: list[list[str]] = []
        monkeypatch.setattr(
            rec_lex, "_read_hit_props",
            lambda _et, ids, **_kw: (read_prop_calls.append(list(ids)) or {}),
        )
        monkeypatch.setattr(sdk_mod, "_fetch_rerank_pool_texts", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            se, "degradation_chain",
            lambda *_a, _rid=res_id, **_kw: {"fts": [(_rid, 1.0)]},
        )
        monkeypatch.setattr(
            seam, "filter_off_topic_docs",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("blank resident row should not be scored")),
        )
        sdk._tortoise_fts_query("query", entity_type="object", limit=5, _relevance_filter=True)
        assert read_prop_calls == []
    finally:
        sdk.close()
