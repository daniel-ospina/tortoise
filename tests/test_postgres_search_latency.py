"""Guards for Postgres vector coverage indexes, two-phase lexical RPCs, and
volunteer pool_size bounding."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import record_lexical as rl
from tortoise import record_projection as rp

REPO_ROOT = Path(__file__).resolve().parent.parent
COV_MIGRATION = "20261223010000_record_vector_coverage_indexes.sql"
LEX_MIGRATION = "20261223020000_record_lexical_twophase_point_rpc.sql"
TSV_MIGRATION = "20261223030000_record_point_search_tsv_and_autovacuum.sql"
BOUNDED_PHASE1_MIGRATION = "20261224000000_record_lexical_point_bounded_phase1.sql"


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
    floor with `max(max_pointers * 6, 18)` so pgvector HNSW stays bounded to
    the volunteer resolve pool."""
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
    assert captured["_search_kwargs"]["pool_size"] == 18

    TortoiseSDK._volunteer_context(
        fake_sdk,
        [{"role": "user", "content": "What is our ZDR policy?"}],
        max_pointers=5,
    )
    assert captured["_search_kwargs"]["pool_size"] == 30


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


@pytest.mark.parametrize("cancel_at,second_exact", [
    (None, True), ("backfill", True), ("backfill", False), ("refill", False),
])
def test_record_lexical_object_uses_candidate_postfold_never_whole_table_prefetch(
    monkeypatch, cancel_at, second_exact,
) -> None:
    """`record_lexical.text_search('object', ...)` must NEVER call whole-table
    `_folded_terminal_keys` (which overflows on live-v4's 43k+ objects); instead
    it runs `record_lexical_search_object` first, folds ONLY returned candidate
    IDs via `_folded_candidate_terminal_keys`, drops terminal objects, paginates
    round 2 excluding `seen_keys`, and populates `hit_props`."""
    from tortoise import record_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")

    def _forbid_whole_table(*_a, **_kw):
        raise AssertionError("object lexical search must NEVER call whole-table _folded_terminal_keys")

    monkeypatch.setattr(record_vector, "_folded_terminal_keys", _forbid_whole_table)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 2)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)

    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(rl, "time", clock)
    monkeypatch.setattr(record_vector, "time", clock)
    rpc_calls: list[tuple] = []
    fold_batches: list[list[str]] = []
    transaction: list[str] = []

    def _fake_candidate_fold(_conn, _cur, _scope, _et, candidate_ids, _excl, *, folded_props=None, arm):
        arm.guard()
        fold_batches.append(list(candidate_ids))
        if folded_props is not None:
            for cid in candidate_ids:
                folded_props[cid] = {"id": cid, "status": "archived" if cid.startswith("dead") else "live"}
        return {cid for cid in candidate_ids if cid.startswith("dead")}

    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", _fake_candidate_fold)

    class _FakeCur:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            nonlocal elapsed
            if "SAVEPOINT" in sql:
                transaction.append(sql)
                return
            assert "record_lexical_search_object" in sql
            rpc_calls.append(tuple(params))
            ex = set(params[4] or ())
            if not ex:
                # Leave room for expansion even if both pages have a live exact hit.
                self._rows = [("dead-1", 0.9, "2026-12-23"), ("live-1", 0.8, "2026-12-23"),
                              ("dead-2", 0.75, "2026-12-23")]
            else:
                assert ex == {"dead-1", "live-1", "dead-2"}
                if cancel_at == "refill" or (params[2] and cancel_at == "backfill"):
                    bound = re.search(r"SET LOCAL statement_timeout = (\d+)", sql)
                    elapsed += int(bound[1]) / 1000 if bound else 1.5
                    cancelled = TimeoutError("second round cancelled")
                    cancelled.pgcode = "57014"
                    raise cancelled
                self._rows = [("live-2", 0.7, "2026-12-23")] if second_exact else []

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _FakeConn:
        def __init__(self):
            self.cur = _FakeCur()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _FakeConn())
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    hit_props: dict[str, dict] = {}
    trace = []
    out = rl.text_search(
        scope, "object", "permissions architecture", 3,
        record_dsn="postgresql://test", hit_props=hit_props, timeout_ms=1500, status_trace=trace,
    )
    assert out == [("live-1", 0.8)] + ([("live-2", 0.7)] if second_exact else [])
    assert [entry["reason"] for entry in trace] == (
        ["record_text_expansion_incomplete"] if cancel_at else [])
    if cancel_at:
        assert 0 < elapsed <= 0.8  # 600 ms for arm.guard() plus 100 ms to clean up
    if cancel_at == "refill":
        assert len(rpc_calls) == 2 and rpc_calls[1][2] is None
        assert set(hit_props) == {"live-1"}
        assert not transaction
        return
    first, refill, backfill = rpc_calls
    assert first[2] is None and refill[2] is None
    assert set(backfill[2]) == {"permissions", "architecture"}
    assert refill[4] == backfill[4] == ["dead-1", "live-1", "dead-2"]
    assert transaction == [
        "SAVEPOINT lexical_backfill",
        "ROLLBACK TO SAVEPOINT lexical_backfill; RELEASE SAVEPOINT lexical_backfill",
    ]
    assert fold_batches == [["dead-1", "live-1", "dead-2"]] + ([["live-2"]] if second_exact else [])
    assert hit_props["live-1"]["status"] == "live"
    if second_exact:
        assert hit_props["live-2"]["status"] == "live"


def test_record_lexical_event_uses_candidate_pk_postfilter_never_whole_table_scan(monkeypatch) -> None:
    """`record_lexical.text_search('event', ...)` must NEVER call whole-table
    `_props_terminal_keys` (498ms Seq Scan on live-v4); it runs
    `record_lexical_search_event` first with `r.node_key` and checks ONLY
    candidate PKs via `_props_candidate_terminal_keys`."""
    from tortoise import record_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")

    def _forbid_full_scan(*_a, **_kw):
        raise AssertionError("event lexical search must NEVER call whole-table _props_terminal_keys")

    monkeypatch.setattr(record_vector, "_props_terminal_keys", _forbid_full_scan)

    seen_sql: list[tuple[str, tuple]] = []

    class _FakeCur:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            seen_sql.append((sql, tuple(params)))
            if "record_lexical_search_event" in sql:
                assert "r.node_key AS _node_key" in sql
                self._rows = [
                    ("ev-term-alias", 0.95, "nk-term"),
                    ("ev-live-alias", 0.85, "nk-live"),
                ]
            elif "FROM public.event AS t" in sql:
                assert "t.node_key = ANY(%s)" in sql
                assert list(params[2]) == ["nk-term", "nk-live"]
                self._rows = [("ev-term-alias", "nk-term")]

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _FakeConn:
        def cursor(self):
            return _FakeCur()

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _FakeConn())
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    out = rl.text_search(
        scope, "event", "permissions decision", 5,
        record_dsn="postgresql://test",
    )
    assert out == [("ev-live-alias", 0.85)]
    exact, status, savepoint, expanded, rollback = seen_sql
    assert savepoint[0].startswith("SAVEPOINT ")
    assert rollback[0].startswith("ROLLBACK TO SAVEPOINT ")
    assert exact[1][2] is None
    assert set(expanded[1][2]) == {"permissions", "decision"}
    assert "t.node_key = ANY(%s)" in status[0]


def test_record_vector_count_gives_single_aggregate_half_budget_reserve(monkeypatch) -> None:
    """`_record_vector_count` runs ONE aggregate statement, so it uses
    `record_statement_ms(timeout_ms, statements=2)` (250ms on a 500ms read)
    instead of dividing by 3 (167ms), preserving a full 50% graph reserve."""
    from tortoise import record_projection, record_serve, record_vector

    captured_timeout: list[int | None] = []

    class _FakeCur:
        def execute(self, _sql, _params=()):
            pass

        def fetchone(self):
            return (2150,)

        def close(self):
            pass

    class _FakeConn:
        def cursor(self):
            return _FakeCur()

        def close(self):
            pass

    def _fake_open(_dsn=None, *, statement_timeout_ms=None, **_kw):
        captured_timeout.append(statement_timeout_ms)
        return _FakeConn()

    monkeypatch.setattr(record_serve, "open_record", _fake_open)
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    cnt = record_vector._record_vector_count(
        "point", scope, record_dsn="postgresql://test", timeout_ms=500, at_least=2150,
    )
    assert cnt == 2150
    assert captured_timeout == [250]


def test_folded_candidate_terminal_keys_populates_real_folded_props(monkeypatch) -> None:
    """Exercises the REAL `_folded_candidate_terminal_keys` (unstubbed) so
    reverting `folded_props[node.key] = node.props` in `record_vector.py` reddens."""
    from tortoise import cache_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    node_live = SimpleNamespace(key="obj-live", props={"id": "obj-live", "name": "Live", "status": "live"})
    node_dead = SimpleNamespace(key="obj-dead", props={"id": "obj-dead", "name": "Dead", "status": "archived"})

    monkeypatch.setattr(record_vector, "_fold_prefetch_select", lambda _t: "t.id, t.name")
    monkeypatch.setattr(
        cache_projection, "node_from_row",
        lambda _lbl, row: node_live if row["id"] == "obj-live" else node_dead,
    )
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", lambda *a, **k: [])
    monkeypatch.setattr(record_serve, "carrier_population_nodes", lambda *a, **k: [node_live, node_dead])
    monkeypatch.setattr(cache_projection, "apply_event_stream_folds", lambda nodes, _ev: nodes)

    class _Cur:
        description = (("id",), ("name",))

        def execute(self, _sql, _params=()):
            pass

        def fetchall(self):
            return [("obj-live", "Live"), ("obj-dead", "Dead")]

    folded_props: dict[str, dict] = {}
    terminal = record_vector._folded_candidate_terminal_keys(
        object(), _Cur(), scope, "object", ["obj-live", "obj-dead"], None,
        folded_props=folded_props,
    )
    assert terminal == {"obj-dead"}
    assert folded_props["obj-live"] == {"id": "obj-live", "name": "Live", "status": "live"}
    assert folded_props["obj-dead"]["status"] == "archived"


def test_event_direct_fallback_round2_projects_node_key_when_event_id_differs(monkeypatch) -> None:
    """P1 regression: on 42883 direct_stmt fallback, `text_statement` projects
    `t.node_key AS _node_key` on round 2+ so `_props_candidate_terminal_keys`
    always cages terminal events even when `event_id != node_key`."""
    from tortoise import record_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 1)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)

    class _Pg42883(Exception):
        pgcode = "42883"

    direct_round = [0]
    props_node_keys_checked: list[list[str]] = []

    class _Cur:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            if "record_lexical_search_event" in sql:
                raise _Pg42883("function public.record_lexical_search_event(...) does not exist")
            if "t.node_key = ANY(%s)" in sql and "FROM public.event AS t" in sql:
                props_node_keys_checked.append(list(params[2]))
                self._rows = [("ev-alias-1", "nk-real-1"), ("ev-alias-2", "nk-real-2")]
            elif "FROM public.event AS t" in sql:
                assert "t.node_key AS _node_key" in sql
                direct_round[0] += 1
                if direct_round[0] == 1:
                    self._rows = [("ev-alias-1", 0.9, "nk-real-1")]
                else:
                    self._rows = [
                        ("ev-alias-2", 0.8, "nk-real-2"),
                        ("ev-alias-live", 0.7, "nk-real-live"),
                    ]

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _Conn:
        def __init__(self):
            self.cur = _Cur()

        def cursor(self):
            return self.cur

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _Conn())
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    out = rl.text_search(scope, "event", "release", 1, record_dsn="postgresql://test")
    assert out == [("ev-alias-live", 0.7)]
    assert props_node_keys_checked == [["nk-real-1"], ["nk-real-2", "nk-real-live"]]


def test_nominate_resident_tiers_does_not_starve_primary_and_declines_over_bind_budget(monkeypatch) -> None:
    """P1 + P3 regressions:
    1. With `nominate_resident_tiers=True`, live `secondary` rows must NEVER
       starve `primary` recovery when round 1's primary candidates are terminal.
    2. `excluded_statuses=()` with `hit_props` and `limit > _FOLDED_TERMINAL_KEY_BUDGET`
       must raise `RecordTextDeclined` rather than exceeding the bind budget."""
    import pytest

    from tortoise import record_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 1)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)

    def _fake_fold(_conn, _cur, _scope, _et, cids, _excl, *, folded_props=None, **_kw):
        if folded_props is not None:
            for c in cids:
                folded_props[c] = {"id": c, "status": "archived" if c.startswith("dead") else "live"}
        return {c for c in cids if c.startswith("dead")}

    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", _fake_fold)

    primary_rounds = [0]

    class _Cur:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            assert "record_lexical_search_object" in sql
            # params: (graph_id, query, terms, limit, ex_keys, kinds, kcids, ex_kinds, ex_kcids)
            is_secondary = params[7] is not None
            if is_secondary:
                self._rows = [("sec-live-1", 0.95, "2026-12-23")]
            else:
                primary_rounds[0] += 1
                if primary_rounds[0] == 1:
                    self._rows = [("dead-prim-1", 0.9, "2026-12-23")]
                else:
                    self._rows = [("live-prim-2", 0.8, "2026-12-23")]

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _Conn:
        def __init__(self):
            self.cur = _Cur()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _Conn())
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    hp: dict[str, dict] = {}
    out = rl.text_search(
        scope, "object", "permissions", 1,
        record_dsn="postgresql://test",
        kinds=["core:decision"],
        hit_props=hp,
        nominate_resident_tiers=True,
    )
    # Both secondary (0.95) AND recovered round-2 primary (0.8) are returned!
    assert out == [("sec-live-1", 0.95), ("live-prim-2", 0.8)]
    assert primary_rounds[0] == 2

    # P3: excluded_statuses=() + hit_props + limit > bind budget -> RecordTextDeclined
    with pytest.raises(rl.RecordTextDeclined):
        rl.text_search(
            scope, "object", "permissions",
            record_vector._FOLDED_TERMINAL_KEY_BUDGET + 1,
            record_dsn="postgresql://test",
            excluded_statuses=(),
            hit_props={},
        )


def test_lexical_candidate_postfold_declines_when_fold_spends_the_read_budget(monkeypatch) -> None:
    """The multi-round candidate post-filter must share one `_FoldedArmBudget`
    across rounds and streams (#11691): a fold statement that spends the read's
    budget declines (`RecordTextDeclined`) so the graph branch keeps its reserve,
    instead of another full-budget round running on the request thread."""
    import time

    import pytest

    from tortoise import cache_projection, record_projection, record_serve, record_vector

    scope = record_vector._Scope(org_id="org-1", graph_id="g-1")
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_MIN_WINDOW", 1)
    monkeypatch.setattr(record_vector, "_FOLDED_CANDIDATE_OVERFETCH", 1)
    monkeypatch.setattr(record_vector, "_fold_prefetch_select", lambda _t: "t.id, t.name")
    node = SimpleNamespace(
        key="obj-1", props={"id": "obj-1", "name": "One", "status": "live"})
    monkeypatch.setattr(cache_projection, "node_from_row", lambda _lbl, _row: node)
    monkeypatch.setattr(cache_projection, "read_lifecycle_events", lambda *a, **k: [])
    monkeypatch.setattr(record_serve, "carrier_population_nodes", lambda *a, **k: [node])
    monkeypatch.setattr(cache_projection, "apply_event_stream_folds", lambda nodes, _ev: nodes)

    class _Cur:
        description = (("id",), ("name",))

        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            if "record_lexical_search_object" in sql:
                self._rows = [("obj-1", 0.9, "2026-12-23")]
            elif "FROM public.object AS t" in sql:
                time.sleep(0.025)  # exceeds a 20 ms read's graph reserve
                self._rows = [("obj-1", "One")]
            else:
                raise AssertionError(f"statement issued after budget exhausted: {sql}")

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _Conn:
        def __init__(self):
            self.cur = _Cur()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _Conn())
    monkeypatch.setattr(record_projection, "scope_connection", lambda conn, _org: conn.cursor())

    with pytest.raises(rl.RecordTextDeclined):
        rl.text_search(
            scope, "object", "permissions", 1,
            record_dsn="postgresql://test", timeout_ms=20, hit_props={},
        )


def test_bounded_phase1_point_rpc_migration_preserves_16614_and_caps_pairwise_and() -> None:
    """20261224000000 (#17222) splits record_lexical_search_point into Phase 1A
    exact-AND (uncapped for #16614 parity), Phase 1B bounded pairwise-AND
    (MATERIALIZED LIMIT 1500), and Phase 2 bounded single-term OR (MATERIALIZED
    LIMIT 1500), while preserving every #16614 security & ORDER BY invariant."""
    assert BOUNDED_PHASE1_MIGRATION in rp.RECORD_MIGRATIONS
    sql = _strip_sql_comments(
        (REPO_ROOT / "supabase" / "migrations" / BOUNDED_PHASE1_MIGRATION).read_text()
    )

    m = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+public\.record_lexical_search_point\s*"
        r"\(([^)]+)\)\s*RETURNS\s+TABLE\s*\(([^)]+)\)(.*?)AS\s*\$\$(.*?)\$\$\s*;",
        sql,
        re.I | re.S,
    )
    assert m, "record_lexical_search_point missing in 20261224000000"
    param_list, returns_cols, attrs, body = m.groups()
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
    # All 3 phases (1A exact, 1B pairwise, 2 OR) read precomputed search_tsv via coalesce
    assert body_norm.count("select coalesce( t.search_tsv, to_tsvector('simple'") == 3
    # Both Phase 1B (pairwise-AND) and Phase 2 (single-term OR) materialize a capped 1500 pool
    assert body_norm.count("with cand as materialized (") == 2
    assert body_norm.count("limit 1500 )") == 2

    scope = SimpleNamespace(org_id="org", graph_id="g")
    text_expr = rl.LABEL_SERVED["point"][2]
    assert _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_exact_q") in body_norm
    assert _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_pair_q") in body_norm
    assert _norm_ws(f"to_tsvector('simple', {text_expr}) @@ v_or_q") in body_norm

    direct_sql, _ = rl.text_statement("point", scope, "dhow", 10)
    direct_order = direct_sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
    expected_tail = _norm_ws(direct_order).replace("score desc", "3 desc", 1)
    rpc_tails = re.findall(
        r"order by (.*?) limit (?:p_limit|\(p_limit - v_rows\))",
        body_norm,
    )
    assert len(rpc_tails) == 3
    for tail in rpc_tails:
        assert tail == expected_tail

    assert re.search(
        r"REVOKE\s+ALL\s+ON\s+FUNCTION\s+public\.record_lexical_search_point\s*\([^)]+\)\s*"
        r"FROM\s+PUBLIC\s*,\s*anon\s*,\s*authenticated\s*;",
        sql,
        re.I | re.S,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+public\.record_lexical_search_point\s*\([^)]+\)\s*"
        r"TO\s+tortoise_record_app\s*;",
        sql,
        re.I | re.S,
    )


def test_search_snapshot_filters_visible_ids_before_ranking_and_truncation() -> None:
    """tortoise-hosted#32: fallback snapshot must filter by visible_ids
    pre-ranking / pre-truncation so hidden high-scoring points neither leak nor
    crowd out lower-scoring visible points."""
    from sklearn.feature_extraction.text import TfidfVectorizer

    from tortoise.fallback_snapshot import search_snapshot

    corpus = [
        "permissions architecture secret exact permissions architecture",
        "permissions architecture visible team decision",
        "unrelated gardening note about tomatoes",
    ]
    vec = TfidfVectorizer()
    doc_vecs = vec.fit_transform(corpus)
    snap = {
        "points": [
            {"id": "pt_hidden", "pointKind": "decision", "status": "live", "content": corpus[0]},
            {"id": "pt_visible", "pointKind": "decision", "status": "live", "content": corpus[1]},
            {"id": "pt_other", "pointKind": "fact", "status": "live", "content": corpus[2]},
        ],
        "vectorizer": vec,
        "doc_vecs": doc_vecs,
        "model_id": None,
    }

    # With limit=1 and pt_hidden excluded, pt_visible must fill the slot (never leaked or starved)
    hits = search_snapshot(
        "permissions architecture",
        snap,
        limit=1,
        visible_ids=frozenset({"pt_visible", "pt_other"}),
    )
    assert [h["id"] for h in hits] == ["pt_visible"]

    # Empty visible_ids fails closed to zero hits
    assert search_snapshot("permissions architecture", snap, limit=5, visible_ids=frozenset()) == []


def test_session_context_wide_vis_avoids_large_cypher_in_list_and_falls_back_chunked() -> None:
    """tortoise-hosted#32: when len(visible_ids) > 500, _session_context must
    NOT ship a 500+ element `$vis_ids` list into Cypher; it overfetches without
    `$vis_ids` and filters in Python, falling back to chunked <=500 `IN $vis_ids`
    only when overfetch saturates with < limit visible rows."""
    from tortoise.sdk import TortoiseSDK

    wide_vis = frozenset(f"pt_{i:04d}" for i in range(600)) | {"ev_vis_1", "dec_vis_1", "pt_disp_target", "pt_disp_peer"}
    seen_calls: list[tuple[str, dict]] = []

    class _FakeGraph:
        def query(self, cypher, params=None, **_kw):
            p = dict(params or {})
            seen_calls.append((cypher, p))
            if "vis_ids" in p:
                assert len(p["vis_ids"]) <= 500, f"unbounded vis_ids sent to Cypher: {len(p['vis_ids'])}"
            # Simulate diary overfetch saturating with 200 hidden rows -> triggers chunked fallback
            if "pointKind:'diary'" in cypher and "vis_ids" not in p:
                return SimpleNamespace(
                    result_set=[[{"id": f"hidden_diary_{i}", "content": "x", "createdAt": "2026-12-23"}] for i in range(200)]
                )
            if "pointKind:'diary'" in cypher and "vis_ids" in p:
                if "pt_0001" in p["vis_ids"]:
                    return SimpleNamespace(
                        result_set=[[{"id": "pt_0001", "content": "Visible diary", "createdAt": "2026-12-23"}]]
                    )
                return SimpleNamespace(result_set=[])
            if "MATCH (n:Point) WHERE n.is_operator = false" in cypher:
                return SimpleNamespace(
                    result_set=[
                        [{"id": "hidden_pt", "content": "Secret", "createdAt": "2026-12-24"}],
                        [{"id": "pt_0002", "content": "Visible recent", "createdAt": "2026-12-23"}],
                    ]
                )
            if "MATCH (c)-[r:NAND]->(n:Point)" in cypher:
                return SimpleNamespace(
                    result_set=[
                        ["pt_disp_target", "Disputed claim", 0.5, False, None, "pt_disp_peer"],
                        ["pt_disp_target", "Disputed claim", 0.5, False, None, "hidden_peer"],
                    ]
                )
            if "e.eventKind IN $kinds" in cypher:
                return SimpleNamespace(
                    result_set=[
                        ["dec_vis_1", "Visible Decision", "decision", "live", "2026-12-23", "2026-12-23"],
                        ["dec_hidden", "Hidden Decision", "decision", "live", "2026-12-24", "2026-12-24"],
                    ]
                )
            if "MATCH (e:Event)" in cypher:
                return SimpleNamespace(
                    result_set=[[{"id": "ev_vis_1", "name": "Visible Event", "startedAt": "2026-12-23"}]]
                )
            return SimpleNamespace(result_set=[])

    sdk = object.__new__(TortoiseSDK)
    sdk._get_proj = lambda: SimpleNamespace(g=_FakeGraph())
    sdk._read_filter_kinds = lambda k: [k]

    res = sdk._session_context(visible_ids=wide_vis)
    assert [d["id"] for d in res["diary_entries"]] == ["pt_0001"]
    assert [p["id"] for p in res["recent_points"]] == ["pt_0002"]
    assert [d["id"] for d in res["recent_decisions"]] == ["dec_vis_1"]
    # Hidden peer is excluded so nand_count == 1 (only pt_disp_peer visible)
    assert len(res["active_disputes"]) == 1
    assert res["active_disputes"][0]["id"] == "pt_disp_target"
    assert res["active_disputes"][0]["nand_count"] == 1
    # Confirm wide-vis NAND query did NOT ship vis_ids
    nand_calls = [(q, p) for q, p in seen_calls if "NAND" in q]
    assert nand_calls and all("vis_ids" not in p for _, p in nand_calls)


def test_rest_create_object_and_subject_invoke_ep_write_hook(monkeypatch) -> None:
    """tortoise-hosted#32: REST /v1/objects and /v1/subjects must run
    check_ep_write before creation and notify_ep_write('item_written') after so
    newly created Objects/Subjects receive space scopes in enforce mode."""
    import asyncio

    from tortoise import ep_visibility as _ep
    from tortoise import hosted_api as ha

    calls: list[tuple[str, dict]] = []

    def _fake_hook(payload: dict):
        event = payload.get("event")
        calls.append((str(event), dict(payload)))
        if event == "pre_write":
            if "DENY_ME" in str(payload.get("content", "")):
                raise _ep.EPWriteDeniedError("denied by policy")
            return {"target_scope_id": "team_workspace"}
        return None

    class _FakeSDK:
        def _create_object(self, name, **props):
            return {"id": "obj_created_1", "name": name, **props}

        def _create_subject(self, name, **props):
            return {"id": "subj_created_1", "name": name, **props}

    async def _fake_data_sdk(_org):
        return _FakeSDK()

    async def _fake_limit(*_a, **_k):
        return None

    async def _fake_approved(*_a, **_k):
        return None

    async def _fake_offload(fn, **_k):
        return fn()

    async def _fake_audit(*_a, **_k):
        return None

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_data_sdk)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _fake_limit)
    monkeypatch.setattr(ha, "_require_approved_kind", _fake_approved)
    monkeypatch.setattr(ha, "_write_offload", _fake_offload)
    monkeypatch.setattr(ha, "_record_write_op", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_async_audit", _fake_audit)
    monkeypatch.setattr(ha, "_require_scope", lambda *_a, **_k: None)

    prev_hook = _ep.get_ep_write_hook()
    _ep.set_ep_write_hook(_fake_hook)
    try:
        org = {"org_id": "org-1", "scopes": ["graphs:write"]}
        req = SimpleNamespace()
        out_obj = asyncio.run(
            ha.create_object(ha.CreateObjectRequest(name="Company Goal", objectKind="goal"), req, org)
        )
        assert out_obj["id"] == "obj_created_1"

        out_subj = asyncio.run(
            ha.create_subject(ha.CreateSubjectRequest(name="Alice", subjectKind="person"), req, org)
        )
        assert out_subj["id"] == "subj_created_1"

        denied = asyncio.run(
            ha.create_object(ha.CreateObjectRequest(name="DENY_ME"), req, org)
        )
        assert denied.status_code == 403
    finally:
        _ep.set_ep_write_hook(prev_hook)

    item_written = [p for ev, p in calls if ev == "item_written"]
    assert any(p.get("item_id") == "obj_created_1" and p.get("target_scope_id") == "team_workspace" for p in item_written)
    assert any(p.get("item_id") == "subj_created_1" and p.get("target_scope_id") == "team_workspace" for p in item_written)
