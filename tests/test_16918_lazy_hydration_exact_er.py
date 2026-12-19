"""#16918 — lazy payload hydration (`AS MATERIALIZED` CTE) + exact-first ER.

Two retrieval-path costs, one shape each:

* **Postgres lexical search** ranked wide rows inline (or wrapped a wide CTE in
  a read-twice `wanted`), so content/quote/props travelled through the sort and
  the planner could inline the narrowing. `record_lexical.text_statement`
  now ranks on a narrow `(key, score, node_key)` CTE fenced `AS MATERIALIZED`,
  and joins the wide payload columns only for the surviving top-K IDs.
* **S3 entity resolution** ran the fuzzy/vector hybrid leg for every mention.
  An exact normalized-name holder resolves first (`_exact_entity_prior_rows`),
  and the fuzzy leg is skipped when it answers.
"""
from __future__ import annotations

from types import SimpleNamespace

from tortoise import extractor_v2 as v2
from tortoise import record_lexical as rl
from tortoise import record_projection, record_serve

# ── 1. narrow MATERIALIZED CTE + late payload join ─────────────────────────


def test_text_statement_ranks_narrow_in_materialized_cte_then_hydrates_top_k():
    scope = SimpleNamespace(org_id="org-test", graph_id="graph-test")
    for entity_type in ("point", "object", "subject", "event", "document", "source"):
        sql, params = rl.text_statement(
            entity_type, scope, "dhow charter", 7, include_hit_props=True)

        assert sql.startswith("WITH ranked AS MATERIALIZED ("), entity_type
        assert sql.count("%s") == len(params), (entity_type, sql.count("%s"), len(params))

        # Ranking + LIMIT live INSIDE the narrow CTE; the wide detail columns
        # are projected only by the outer join.
        cte, outer = sql.split(") SELECT ", 1)
        assert "ORDER BY score DESC," in cte, entity_type
        assert "LIMIT %s" in cte, entity_type
        assert "FROM public." in cte and " AS t" in cte
        assert outer.startswith("ranked.key AS key, ranked.score AS score"), entity_type
        outer = ", " + outer

        table = rl.LABEL_SERVED[entity_type][0]
        assert (
            f"FROM ranked JOIN public.{table} AS t "
            "ON t.org_id = %s AND t.graph_id = %s "
            "AND t.node_key = ranked._node_key"
        ) in outer, entity_type

        # Hydration-only columns must not be carried inside the ranking CTE.
        cte_select = cte.split("FROM public.", 1)[0]
        if entity_type == "point":
            assert "t.point_kind" not in cte_select
            assert "t.props->'isClosed'" not in cte_select
        elif entity_type == "object":
            assert "t.created_at" not in cte_select
        elif entity_type == "document":
            assert "t.summary" not in cte_select
            assert "t.topics" not in cte_select
        elif entity_type == "source":
            assert "t.title" not in cte_select

        # The outer join's scope binds after the CTE LIMIT, in clause order.
        limit_idx = sql.index("LIMIT %s)")
        join_idx = sql.index("JOIN public.")
        assert limit_idx < join_idx
        assert params[-2:] == (scope.org_id, scope.graph_id)


def test_text_statement_without_hit_props_stays_the_narrow_select():
    scope = SimpleNamespace(org_id="org-test", graph_id="graph-test")
    sql, params = rl.text_statement("point", scope, "dhow", 5)
    assert not sql.startswith("WITH ranked AS MATERIALIZED (")
    assert sql.startswith("SELECT coalesce(t.id, t.node_key) AS key,")
    assert sql.count("%s") == len(params)


def test_nominate_combine_fences_wanted_materialized(monkeypatch):
    scope = SimpleNamespace(org_id="org-test", graph_id="graph-test")
    executed: list[tuple[str, tuple]] = []

    class _Cursor:
        def execute(self, sql, params=()):
            executed.append((sql, tuple(params)))
            self._rows = [(
                "s1", 0.9, "s1", "Title", "T0", None,
                "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z",
            )]

        def fetchall(self):
            return list(self._rows)

    class _Conn:
        def cursor(self):
            return _Cursor()

        def close(self):
            pass

    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: _Conn())
    monkeypatch.setattr(record_projection, "scope_connection",
                        lambda conn, org_id: conn.cursor())

    hit_props: dict[str, dict] = {}
    rows = rl.text_search(
        scope, "source", "dhow", 5, record_dsn="postgresql://test",
        kinds=["T0"], hit_props=hit_props, nominate_resident_tiers=True)

    assert [r[0] for r in rows] == ["s1"]
    assert hit_props["s1"]["title"] == "Title"
    sql = executed[0][0]
    assert sql.startswith("WITH wanted AS MATERIALIZED ("), sql
    assert "ORDER BY score DESC" in sql


# ── 2. exact-before-fuzzy entity resolution short-circuit ──────────────────


class _Result:
    def __init__(self, rows):
        self.result_set = rows


class _ExactGraph:
    """Graph stub: answers the exact normalized-name lookup and ``_entity_facts``.

    The exact lookup only matches when the folded spelling is among the bound
    parameters (showing the query carries the normalized key), so an exact hit
    cannot be an unconditional stub artefact.
    """

    def __init__(self, exact_row=None):
        self.exact_row = exact_row
        self.exact_calls = 0

    def _result(self, sql, params=None):
        text = str(sql)
        if "MATCH (n:Object)" in text and "canonical_name" in text:
            self.exact_calls += 1
            params = params or {}
            folded = str(params.get("n1") or "")
            if self.exact_row and folded == "acme" and "acme" in params.values():
                return _Result([self.exact_row])
            return _Result([])
        if "MATCH (n:Object) WHERE n.id IN $ids" in text and "resolved_from" in text:
            if self.exact_row and self.exact_row[0] in (params or {}).get("ids", []):
                eid, name, kind = self.exact_row
                return _Result([[eid, None, name, kind, None]])
            return _Result([])
        return _Result([])

    def ro_query(self, sql, params=None):
        return self._result(sql, params)

    def query(self, sql, params=None):
        return self._result(sql, params)

    def _query(self, sql, params=None):
        return self._result(sql, params)


class _Projection:
    def __init__(self, graph):
        self.g = graph
        self._is_embedded = False


class _SDK:
    def __init__(self, proj, fuzzy_rows=None, forbid_fuzzy=False):
        self._proj = proj
        self.fuzzy_rows = list(fuzzy_rows or [])
        self.forbid_fuzzy = forbid_fuzzy
        self.fuzzy_calls: list[tuple] = []

    def _get_proj(self):
        return self._proj

    def _tortoise_fts_query(self, query, *, entity_type="point", **_kw):
        if self.forbid_fuzzy:
            raise AssertionError(
                "fuzzy/vector S3 leg must not run for an exact match")
        self.fuzzy_calls.append((entity_type, query))
        return list(self.fuzzy_rows)


def test_exact_normalized_entity_match_skips_fuzzy_vector_lookup(monkeypatch):
    proj = _Projection(_ExactGraph(exact_row=(
        "obj-acme", "Acme", "core:organization")))
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
    sdk = _SDK(proj, forbid_fuzzy=True)

    search = v2.search_graph(sdk, {"entities": [{"name": "The ACME"}]}, "")

    assert search["degraded"] is False
    assert [(e["id"], e["name"], e["kind"]) for e in search["entities"]] == [
        ("obj-acme", "Acme", "core:organization")]
    assert sdk.fuzzy_calls == []


def test_no_exact_entity_holder_falls_through_to_the_fuzzy_leg(monkeypatch):
    proj = _Projection(_ExactGraph(exact_row=None))
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
    sdk = _SDK(proj, fuzzy_rows=[{
        "id": "obj-fuzzy", "content": "Acme Holdings",
        "point_kind": "core:organization"}])

    search = v2.search_graph(sdk, {"entities": [{"name": "Acme Holdings"}]}, "")

    assert sdk.fuzzy_calls == [("object", "Acme Holdings")]
    assert [e["id"] for e in search["entities"]] == ["obj-fuzzy"]
