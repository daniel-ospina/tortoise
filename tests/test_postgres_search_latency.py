"""Guards for Postgres vector coverage indexes, two-phase lexical RPCs, and
volunteer pool_size bounding."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from tortoise import record_lexical as rl
from tortoise import record_projection as rp

REPO_ROOT = Path(__file__).resolve().parent.parent
COV_MIGRATION = "20261223010000_record_vector_coverage_indexes.sql"
LEX_MIGRATION = "20261223020000_record_lexical_twophase_point_rpc.sql"
TSV_MIGRATION = "20261223030000_record_point_search_tsv_and_autovacuum.sql"


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def test_vector_coverage_migration_registered_and_covers_all_served_tables() -> None:
    """Partial btree coverage indexes cover every vector-bearing record table
    with strictly LEAKPROOF predicates and are registered in RECORD_MIGRATIONS."""
    assert COV_MIGRATION in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(
        (REPO_ROOT / "supabase" / "migrations" / COV_MIGRATION).read_text(encoding="utf-8")
    )
    norm = _norm_ws(sql)
    # Transactional build (no CONCURRENTLY inside supabase db push) and
    # explicit pgvector extension dependency for PGlite schema-drill skip.
    assert "concurrently" not in norm
    assert "create extension if not exists vector" in norm
    for expected in (
        "idx_point_vector_coverage on public.point (org_id, graph_id) where embedding_vec is not null",
        "idx_point_operator_vector_coverage on public.point (org_id, graph_id) where embedding_vec is not null and (is_operator is true or op_type is not null)",
        "idx_object_vector_coverage on public.object (org_id, graph_id) where embedding_vec is not null",
        "idx_event_vector_coverage on public.event (org_id, graph_id) where embedding_vec is not null",
        "idx_source_vector_coverage on public.source (org_id, graph_id, document_kind) where embedding_vec is not null",
        "idx_subject_vector_coverage on public.subject (org_id, graph_id) where embedding_vec is not null",
    ):
        assert expected in norm, f"Missing expected partial coverage index: {expected}"


def test_twophase_lexical_rpc_migration_preserves_16614_invariants_and_parity() -> None:
    """Two-phase pairwise-AND lexical RPCs keep all five #16614 security
    invariants, GIN index expression parity, single-LATERAL scoring, and
    bounded Phase 2 OR fallback."""
    assert LEX_MIGRATION in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(
        (REPO_ROOT / "supabase" / "migrations" / LEX_MIGRATION).read_text(encoding="utf-8")
    )
    assert "pg_temp" not in sql.lower()

    fn_blocks = re.findall(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.(\w+)\s*\(([^)]*)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    found_names = [name for name, *_ in fn_blocks]
    assert found_names == ["record_lexical_search_point", "record_lexical_search_object"]

    body_by_name = {}
    for fn_name, param_list, returns_cols, attrs, body in fn_blocks:
        attrs_norm = _norm_ws(attrs)
        assert "security definer" in attrs_norm
        assert "stable" in attrs_norm
        assert "set search_path = pg_catalog, public" in attrs_norm
        assert "set plan_cache_mode = force_custom_plan" in attrs_norm
        assert "org_id" not in param_list.lower()
        assert "node_key text, hit_key text, score double precision" in _norm_ws(returns_cols)

        body_norm = _norm_ws(body)
        body_by_name[fn_name] = body_norm
        assert "nullif(pg_catalog.current_setting('app.current_org_id', true), '')" in body_norm
        assert "if v_org_id is null then raise exception" in body_norm
        assert "errcode = '42501'" in body_norm
        assert not re.search(r"\bexecute\b", body, re.I)
        assert "t.org_id = v_org_id" in body_norm
        # Two-phase pairwise-AND + single-LATERAL + bounded Phase 2 backfill
        # whenever Phase 1 returns fewer than p_limit rows (never drops rare
        # single-term matches when Phase 1 only finds a partial pair hit).
        assert "v_valid_qs[v_i] && v_valid_qs[v_j]" in body_norm
        assert "pg_catalog.numnode(v_term_q) > 0" in body_norm
        assert "cross join lateral" in body_norm
        assert "if v_rows >= p_limit or v_or_q is null or v_n_valid < 2 then return" in body_norm
        assert "not (t.node_key = any(v_seen_keys))" in body_norm
        assert "with cand as materialized" in body_norm
        assert "limit 1500" in body_norm
        assert "limit (p_limit - v_rows)" in body_norm

        assert re.search(
            rf"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
            r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
            sql,
            re.I | re.S,
        )
        assert re.search(
            rf"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
            r"TO\s+tortoise_record_app\s*;",
            sql,
            re.I | re.S,
        )

    scope = SimpleNamespace(org_id="org", graph_id="g")
    for entity_type, fn_name in (
        ("point", "record_lexical_search_point"),
        ("object", "record_lexical_search_object"),
    ):
        text_expr = rl.LABEL_SERVED[entity_type][2]
        expected_tsv = _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_match_q")
        assert expected_tsv in body_by_name[fn_name]
        direct_sql, _ = rl.text_statement(entity_type, scope, "dhow", 10)
        direct_order = direct_sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
        expected_tail = _norm_ws(direct_order).replace("score desc", "3 desc", 1)
        rpc_tails = re.findall(
            r"order by (.*?) limit (?:p_limit|\(p_limit - v_rows\))",
            body_by_name[fn_name],
        )
        assert len(rpc_tails) == 2, f"{fn_name}: expected Phase 1 + Phase 2 ORDER BY tails"
        for tail in rpc_tails:
            assert tail == expected_tail


def test_volunteer_context_passes_bounded_pool_size(monkeypatch) -> None:
    """TortoiseSDK._volunteer_context overrides the 120-item LongMemEval pool
    floor with `max(max_pointers * 10, 30)` so pgvector HNSW stays inside
    ef_search=40."""
    from tortoise import volunteer as vol_mod
    from tortoise.sdk import TortoiseSDK

    captured: dict = {}

    def _fake_pipeline(_proj, _window, **kwargs):
        captured.update(kwargs)
        return {"pointers": [], "block": "", "degraded_reason": None}

    monkeypatch.setattr(vol_mod, "run_volunteer_pipeline", _fake_pipeline)
    fake_sdk = SimpleNamespace(
        _get_proj=lambda: SimpleNamespace(g=None),
        _tortoise_fts_query=lambda *a, **k: [],
        _skip_embed_warmup=True,
    )
    TortoiseSDK._volunteer_context(
        fake_sdk,
        [{"role": "user", "content": "What is our ZDR policy?"}],
        max_pointers=3,
    )
    assert captured["_search_kwargs"]["pool_size"] == 30

    TortoiseSDK._volunteer_context(
        fake_sdk,
        [{"role": "user", "content": "What is our ZDR policy?"}],
        max_pointers=5,
    )
    assert captured["_search_kwargs"]["pool_size"] == 50


def test_point_search_tsv_migration_is_metadata_only_and_preserves_16614_invariants() -> None:
    """20261223030000 adds `public.point.search_tsv` without rewriting the table,
    installs the write-time maintenance trigger, tunes autovacuum visibility-map
    thresholds, and updates `record_lexical_search_point` to read
    `coalesce(t.search_tsv, to_tsvector(...))` while keeping all five #16614
    security invariants and GIN expression parity."""
    assert TSV_MIGRATION in rp.RECORD_MIGRATIONS
    assert "search_tsv" in rp.GENERATED_COLUMNS
    assert "tsvector" in rp._DECLARED_TYPE_ALTERNATION

    sql = _strip_sql_comments(
        (REPO_ROOT / "supabase" / "migrations" / TSV_MIGRATION).read_text(encoding="utf-8")
    )
    norm = _norm_ws(sql)
    assert "pg_temp" not in norm
    # Must NOT rewrite the 3.17 GB table with GENERATED ALWAYS ... STORED
    assert "generated always" not in norm
    assert "concurrently" not in norm
    assert "alter table public.point set ( autovacuum_vacuum_scale_factor = 0.02, autovacuum_analyze_scale_factor = 0.01 )" in norm
    assert "alter table public.point add column if not exists search_tsv tsvector" in norm
    assert "create trigger trg_point_maintain_search_tsv before insert or update of content, search_keys, quote, props on public.point" in norm

    fn_blocks = re.findall(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.(\w+)\s*\(([^)]*)\)\s*"
        r"RETURNS\s+TABLE\((.*?)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.S | re.I,
    )
    assert [name for name, *_ in fn_blocks] == ["record_lexical_search_point"]
    fn_name, param_list, returns_cols, attrs, body = fn_blocks[0]
    attrs_norm = _norm_ws(attrs)
    assert "security definer" in attrs_norm
    assert "stable" in attrs_norm
    assert "set search_path = pg_catalog, public" in attrs_norm
    assert "set plan_cache_mode = force_custom_plan" in attrs_norm
    assert "org_id" not in param_list.lower()
    assert "node_key text, hit_key text, score double precision" in _norm_ws(returns_cols)

    body_norm = _norm_ws(body)
    assert "nullif(pg_catalog.current_setting('app.current_org_id', true), '')" in body_norm
    assert "errcode = '42501'" in body_norm
    assert not re.search(r"\bexecute\b", body, re.I)
    assert "t.org_id = v_org_id" in body_norm
    # Both Phase 1 and Phase 2 read precomputed search_tsv via coalesce(...)
    assert body_norm.count("select coalesce( t.search_tsv, to_tsvector('simple'") == 2
    assert "t.search_tsv," in body_norm  # projected in Phase 2 cand CTE

    scope = SimpleNamespace(org_id="org", graph_id="g")
    text_expr = rl.LABEL_SERVED["point"][2]
    assert _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_match_q") in body_norm
    direct_sql, _ = rl.text_statement("point", scope, "dhow", 10)
    direct_order = direct_sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
    expected_tail = _norm_ws(direct_order).replace("score desc", "3 desc", 1)
    rpc_tails = re.findall(
        r"order by (.*?) limit (?:p_limit|\(p_limit - v_rows\))",
        body_norm,
    )
    assert len(rpc_tails) == 2
    for tail in rpc_tails:
        assert tail == expected_tail

    assert re.search(
        rf"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
        r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
        sql,
        re.I | re.S,
    )
    assert re.search(
        rf"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.{fn_name}\s*\([^)]+\)\s*"
        r"TO\s+tortoise_record_app\s*;",
        sql,
        re.I | re.S,
    )


def test_backfill_point_search_tsv_script_is_importable_and_batched() -> None:
    """Online backfill helper uses bounded key-batched UPDATEs matching
    point_text_fts_15708."""
    import importlib.util

    script_path = REPO_ROOT / "tools" / "backfill_point_search_tsv.py"
    spec = importlib.util.spec_from_file_location("backfill_point_search_tsv", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    norm_sql = _norm_ws(mod.BACKFILL_BATCH_SQL)
    assert "where search_tsv is null limit %s" in norm_sql
    assert "update public.point as p set search_tsv = pg_catalog.to_tsvector" in norm_sql
    assert "coalesce(p.props->>'_aliastext', '')" in norm_sql
