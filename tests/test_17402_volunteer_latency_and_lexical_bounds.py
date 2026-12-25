"""Tests for #17402 / #17224 volunteer latency & bounded lexical search RPCs."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tortoise import embed_seam, record_writer, volunteer


def test_lexical_bounded_all_migration_security_and_bounds():
    root = Path(__file__).resolve().parent.parent
    sql = (root / "supabase" / "migrations"
           / "20261225090000_record_lexical_bounded_all.sql").read_text()

    # All three RPCs present with SECURITY DEFINER + 5 security invariants.
    for fn in (
        "public.record_lexical_search_point",
        "public.record_lexical_search_object",
        "public.record_lexical_search_event",
    ):
        assert f"CREATE OR REPLACE FUNCTION {fn}" in sql
        assert f"REVOKE ALL ON FUNCTION {fn}" in sql
        assert f"GRANT EXECUTE ON FUNCTION {fn}" in sql

    # Strip SQL line comments so assertions test executable DDL clauses only.
    ddl = "\n".join(ln for ln in sql.splitlines() if not ln.lstrip().startswith("--"))
    assert ddl.count("\nSECURITY DEFINER\n") == 3
    assert ddl.count("\nSET search_path = pg_catalog, public\n") == 3
    assert ddl.count("\nSET plan_cache_mode = force_custom_plan\n") == 3
    assert ddl.count("USING ERRCODE = '42501'") == 3
    assert ddl.count("TO tortoise_record_app;") == 3
    assert "p_org_id" not in ddl

    # Phase 1A in point is bounded (300 single-term / 500 multi-term) and all
    # 3 functions use MATERIALIZED bounded candidate pools (300) instead of 1500.
    assert "WHEN pg_catalog.numnode(v_exact_q) <= 1 THEN GREATEST(p_limit, 300)" in ddl
    assert "ELSE GREATEST(p_limit, 500)" in ddl
    assert ddl.count("WITH cand AS MATERIALIZED") == 9
    assert "LIMIT 1500" not in ddl


def test_external_backing_reuses_keepalive_httpx_client_and_maps_errors(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed.example.test/v1")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "default")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "bge-small")

    calls: list[dict] = []
    responses = [
        httpx.Response(200, json={"vectors": [[0.1, 0.2]]}),
        httpx.Response(200, json={"vectors": [[0.3, 0.4]]}),
        httpx.Response(503, text="overloaded"),
        httpx.Response(200, json={"vectors": [[0.5, 0.6]]}),
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return responses.pop(0)

    backing = embed_seam.ExternalBacking()
    backing._http_client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        v1 = backing.encode(["first"], timeout_s=2.0)
        client_ref = backing._http_client
        v2 = backing.encode(["second"], timeout_s=2.0)
        assert backing._http_client is client_ref
        assert v1 == [[0.1, 0.2]]
        assert v2 == [[0.3, 0.4]]
        # 503 triggers bounded single retry when remaining > 0.25s and succeeds.
        v3 = backing.encode(["retry-ok"], timeout_s=2.0)
        assert v3 == [[0.5, 0.6]]
        assert len(calls) == 4
    finally:
        backing.close()
    assert backing._http_client is None


def test_external_backing_httpx_timeout_maps_to_timeout_error(monkeypatch):
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed.example.test/v1")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "default")

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    backing = embed_seam.ExternalBacking()
    backing._http_client = httpx.Client(transport=httpx.MockTransport(_timeout_handler))
    try:
        with pytest.raises(TimeoutError):
            backing.encode(["slow"], timeout_s=0.1)
    finally:
        backing.close()


def test_volunteer_query_vec_cache_clamps_budget_reuses_and_honors_refusal(monkeypatch):
    volunteer.clear_volunteer_query_vec_cache()
    monkeypatch.setattr(embed_seam, "resolve_backing", lambda: embed_seam.BACKING_EXTERNAL)
    monkeypatch.setattr(embed_seam, "resolve_query_embed_budget_s", lambda: 2.5)
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_MODEL, "cf-bge-small")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed-a.example.test/v1")
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "cls")

    observed_budgets: list[float] = []
    encode_calls: list[str] = []

    def _fake_encode(q: str):
        encode_calls.append(q)
        observed_budgets.append(embed_seam._QUERY_ENCODE_MAX_WAIT_S.get())
        return [0.25, 0.75]

    monkeypatch.setattr(embed_seam, "encode_query", _fake_encode)

    # First call encodes with budget clamped to <= VOLUNTEER_QUERY_EMBED_BUDGET_S.
    per_req_1: dict = {}
    volunteer._preencode_shared_query_vec_once("volunteer latency check", per_req_1)
    assert encode_calls == ["volunteer latency check"]
    assert observed_budgets[0] <= volunteer.VOLUNTEER_QUERY_EMBED_BUDGET_S
    assert per_req_1["volunteer latency check"] == [0.25, 0.75]
    # Mutating caller copy must not corrupt cached vector.
    per_req_1["volunteer latency check"][0] = 999.0

    # Second call hits LRU cache (0 calls to encode_query) with uncorrupted vector.
    per_req_2: dict = {}
    volunteer._preencode_shared_query_vec_once("volunteer latency check", per_req_2)
    assert len(encode_calls) == 1
    assert per_req_2["volunteer latency check"] == [0.25, 0.75]

    # Changing external embed URL or pooling must miss the cache (no stale vec).
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_URL, "https://embed-b.example.test/v1")
    volunteer._preencode_shared_query_vec_once("volunteer latency check", {})
    assert len(encode_calls) == 2

    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_POOLING, "mean")
    volunteer._preencode_shared_query_vec_once("volunteer latency check", {})
    assert len(encode_calls) == 3

    # Changing the external embed format must also miss the cache (cloudflare
    # truncates input text, so the vector is not interchangeable).
    monkeypatch.setenv(embed_seam.ENV_EXTERNAL_FORMAT, "openai")
    volunteer._preencode_shared_query_vec_once("volunteer latency check", {})
    assert len(encode_calls) == 4

    # Active refusal signal (#16154) must still raise QueryOmitted even on warm cache.
    class _RefusedSignal:
        def refused(self) -> bool:
            return True

    monkeypatch.setattr(embed_seam, "_current_read_signal", lambda: _RefusedSignal())
    with pytest.raises(embed_seam.QueryOmitted):
        volunteer._preencode_shared_query_vec_once("volunteer latency check", {})
    volunteer.clear_volunteer_query_vec_cache()


def test_volunteer_skips_superseded_arm_when_stage3_exceeds_budget(monkeypatch):
    search_calls: list[dict] = []
    clock = iter([0.0, 2.0, 2.0, 2.0, 2.0, 2.0])
    monkeypatch.setattr(volunteer.time, "monotonic", lambda: next(clock, 2.0))

    def _stub_search(query, *, entity_type="point", include_terminal=False, **kw):
        search_calls.append({"entity_type": entity_type, "include_terminal": include_terminal})
        return []

    res = volunteer.run_volunteer_pipeline(
        proj=None,
        window=[{"role": "user", "content": "Investigate volunteer latency timeouts on hosted API"}],
        _search_fn=_stub_search,
    )
    assert res["pointers"] == []
    # Superseded arm (`include_terminal=True`) must be skipped once elapsed >= 1200ms.
    assert not any(c["include_terminal"] for c in search_calls)


def test_record_pool_max_connections_raised_for_concurrent_volunteer():
    assert record_writer.RECORD_POOL_MAX_CONNECTIONS >= 16
