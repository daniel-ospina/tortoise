"""#16586 — regression suite for hosted `tortoise_rank_options` v3.47 perf fixes.

Coarse-grained behavioral + invariant checks (no flaky wall-clock pins):
  1. `_rank_options` on a multi-decision graph with draft choice-set members
     emits zero `All Node Scan` / `Node By Label Scan` id-filtered queries,
     keeps total FalkorDB round-trips bounded, reuses cached Gauss-Jacobi
     quadrature rules (`tilted_beta_mean` == `tilted_beta_moments[0]`), and
     preserves ONTOLOGY v3.47 Property 15 (draft mutual-exclusion competition).
  2. Under Postgres record-reading mode (`reads_from_record() == True`),
     `_rank_options` reuses the single tenant-scoped Postgres connection owned
     by `_truth_snapshot_scope()` for `choice_sets.read_journal` instead of
     opening a second connection via `event_record.open_record_for_read()`.
"""
from __future__ import annotations

import pytest

from tortoise import choice_sets, event_record, record_serve, record_writer
from tortoise.quadrature import (
    _gauss_jacobi_01_cached,
    tilted_beta_mean,
    tilted_beta_moments,
)
from tortoise.sdk import TortoiseSDK


def test_rank_options_index_anchored_cached_quadrature_and_draft_parity(tmp_path):
    """All id-filtered _rank_options queries use index scans, quadrature caches,
    and draft mutuallyExclusive competition remains exact."""
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "perf_16586.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        # Background noise so any unlabelled MATCH (n) / label scan is obvious
        bg = [{"id": f"bg-{i}", "text": f"bg {i}"} for i in range(100)]
        proj.g._query(
            "UNWIND $rows AS r CREATE (n:Point {id: r.id, text: r.text, "
            "status: 'live', is_operator: false, ep_alpha: 1.0, ep_beta: 1.0, "
            "confidence: 0.5})",
            params={"rows": bg},
        )

        dec = sdk._create_event("Protocol choice", "decision")
        dec_id = dec["id"]
        opt_live = sdk._create_point("statement", "Live option", dedup=False)["id"]
        opt_draft_win = sdk._create_point(
            "statement", "Draft winner", status="draft", dedup=False
        )["id"]
        opt_draft_lose = sdk._create_point(
            "statement", "Draft rival", status="draft", dedup=False
        )["id"]
        for oid in (opt_live, opt_draft_win, opt_draft_lose):
            sdk.link_entities("consideredIn", oid, dec_id)

        ev_pro = sdk._create_point("statement", "Strong support", dedup=False)["id"]
        sdk._set_point_baseline(ev_pro, 12.0, 1.0)
        sdk._create_operator("IMPL", ev_pro, [opt_draft_win], direction="->")

        ev_con = sdk._create_point("statement", "Mild counter", dedup=False)["id"]
        sdk._set_point_baseline(ev_con, 8.0, 2.0)
        sdk._create_operator("NAND", ev_con, [opt_live], direction="->")

        assert sdk._choice_set_write(
            word="mutuallyExclusive",
            source=dec_id,
            members=[opt_live, opt_draft_win, opt_draft_lose],
        ).get("ok")

        # Capture every FalkorDB ro_query emitted during _rank_options
        captured: list[tuple[str, dict]] = []
        g_cls = type(proj.g)
        orig_ro = g_cls.ro_query

        def _recording_ro(self, q, params=None, *args, **kwargs):
            captured.append((q, dict(params or {})))
            return orig_ro(self, q, params, *args, **kwargs)

        _gauss_jacobi_01_cached.cache_clear()
        g_cls.ro_query = _recording_ro
        try:
            ranked = sdk._rank_options(dec_id)
        finally:
            g_cls.ro_query = orig_ro

        # 1. Behavioral parity: converges and draft winner outranks rivals
        assert ranked["basis"]["converged"] is True
        by_opt = {row["option_id"]: row["confidence"] for row in ranked["options"]}
        assert by_opt[opt_draft_win] > 0.55 > 0.50 > by_opt[opt_draft_lose]
        assert by_opt[opt_live] < by_opt[opt_draft_win]

        # 2. Every id-filtered query must plan as Node By Index Scan (zero All Node / Label Scans)
        raw_graph = proj.g._g
        offenders: list[tuple[str, str]] = []
        id_queries = [(q, p) for q, p in captured if "$ids" in q]
        assert id_queries, "expected id-filtered queries to be captured"
        for q, p in id_queries:
            plan_lines = raw_graph.explain(q, params=p)
            plan_txt = " | ".join(
                plan_lines.plan if hasattr(plan_lines, "plan") else plan_lines
            )
            if (
                "All Node Scan" in plan_txt
                or "Node By Label Scan" in plan_txt
                or "Node By Index Scan" not in plan_txt
            ):
                offenders.append((q, plan_txt))
        assert not offenders, (
            "Unanchored scan in _rank_options (#16586):\n"
            + "\n".join(f"  Q: {q}\n  PLAN: {pl}" for q, pl in offenders)
        )

        # 3. Query count stays well below pre-fix 62-query baseline
        assert len(captured) <= 40, (
            f"Expected <=40 FalkorDB queries in _rank_options, got {len(captured)}"
        )

        # 4. Quadrature cache reused and mean matches moments[0]
        info = _gauss_jacobi_01_cached.cache_info()
        assert info.hits > 0, f"Expected Gauss-Jacobi LRU hits, got {info}"
        for a0, b0, lam in ((1.0, 1.0, 3.5), (8.0, 2.0, -4.0), (1.0, 1.0, 35.0)):
            m1_moments, _ = tilted_beta_moments(a0, b0, lam)
            m1_fast = tilted_beta_mean(a0, b0, lam)
            assert m1_fast == pytest.approx(m1_moments, abs=1e-12)
    finally:
        sdk.close()


def test_rank_options_reuses_scoped_pg_connection_for_choice_set_journal(
    tmp_path, monkeypatch
):
    """Under Postgres record_read/record_only mode, choice_sets.read_journal
    inside _rank_options reuses _scoped_pg_record instead of opening an extra
    Postgres connection."""
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "pg_scope_16586.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        org_id = "org-16586"
        graph_id = "g-16586"
        dec_id = "evt-dec-16586"
        opt_a = "pt-opt-a-16586"
        opt_b = "pt-opt-b-16586"
        ev_pro = "pt-ev-pro-16586"
        op_sup = "op-sup-16586"

        executed_sql: list[str] = []

        class _FakeCur:
            def __init__(self):
                self._rows: list = []
                self._one = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                norm = " ".join(sql.split())
                executed_sql.append(norm)
                if "set_config" in norm or "pg_roles" in norm:
                    self._one = (org_id, False)
                    self._rows = []
                elif "FROM public.event" in norm:
                    self._one = (dec_id, "decision", "2026-12-17T00:00:00Z")
                    self._rows = []
                elif "FROM public.graph_event" in norm:
                    # Choice-set journal rows: one mutuallyExclusive set over draft opt_a, opt_b
                    self._rows = [
                        (
                            1,
                            "ev-cs-1",
                            choice_sets.SET_CREATED,
                            {
                                "setId": "cs-16586",
                                "source": dec_id,
                                "word": "mutuallyExclusive",
                                "charge": "NAND",
                            },
                        ),
                        (
                            2,
                            "ev-cs-2",
                            choice_sets.MEMBER_ADDED,
                            {"setId": "cs-16586", "member": opt_a},
                        ),
                        (
                            3,
                            "ev-cs-3",
                            choice_sets.MEMBER_ADDED,
                            {"setId": "cs-16586", "member": opt_b},
                        ),
                    ]
                    self._one = None
                elif "consideredIn" in norm and "FROM public.relation" in norm:
                    self._rows = [
                        (opt_a, "consideredIn"),
                        (opt_b, "consideredIn"),
                    ]
                    self._one = None
                elif "rel_type IN ('IMPL', 'NAND')" in norm:
                    if "SELECT rel_type," in norm:
                        self._rows = [
                            ("IMPL", "Point", op_sup, "Point", ev_pro, 0, None, None, None, None),
                            ("IMPL", "Point", op_sup, "Point", opt_a, 1, None, None, None, None),
                        ]
                    elif "tgt_key = ANY(%s)" in norm:
                        self._rows = [(op_sup,)]
                    elif "src_key = ANY(%s)" in norm:
                        self._rows = [("Point", ev_pro), ("Point", opt_a)]
                    else:
                        self._rows = []
                    self._one = None
                elif "FROM public.point" in norm and "is_operator = true" in norm:
                    self._rows = [(op_sup,)]
                    self._one = None
                else:
                    self._rows = []
                    self._one = None

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._one

            def close(self):
                return None

        class _FakeConn:
            autocommit = False

            def __init__(self):
                self.closed = False

            def cursor(self):
                return _FakeCur()

            def close(self):
                self.closed = True

        opened_conns: list[_FakeConn] = []
        extra_record_opens: list[int] = []

        def _open_scoped():
            c = _FakeConn()
            opened_conns.append(c)
            return c

        def _forbid_extra_open(*args, **kwargs):
            extra_record_opens.append(1)
            raise AssertionError(
                "choice_sets.read_journal opened a second Postgres connection "
                "instead of reusing _scoped_pg_record (#16586)"
            )

        def _read_nodes_batch(conn, *, org_id, graph_id, label, keys,
                              cur=None, lifecycle_events=None):
            if label != "Point":
                return {}
            catalog = {
                opt_a: {"id": opt_a, "content": "Draft A", "status": "draft",
                        "ep_alpha": 1.0, "ep_beta": 1.0},
                opt_b: {"id": opt_b, "content": "Draft B", "status": "draft",
                        "ep_alpha": 1.0, "ep_beta": 1.0},
                ev_pro: {"id": ev_pro, "content": "Evidence for A", "status": "live",
                         "ep_alpha": 10.0, "ep_beta": 1.0, "baseline_set": True},
                op_sup: {"id": op_sup, "is_operator": True, "op_type": "IMPL",
                         "direction": "->", "status": "live"},
            }
            return {k: dict(catalog[k]) for k in keys if k in catalog}

        monkeypatch.setattr(sdk, "_record_tenant", (org_id, graph_id))
        monkeypatch.setattr(record_writer, "record_dsn", lambda: "postgresql://fake")
        monkeypatch.setattr(record_serve, "open_record", _open_scoped)
        monkeypatch.setattr(record_serve, "read_nodes_batch", _read_nodes_batch)
        monkeypatch.setattr(event_record, "reads_from_record", lambda: True)
        monkeypatch.setattr(
            event_record, "resolve_tenant_for_proj", lambda _proj: (org_id, graph_id)
        )
        monkeypatch.setattr(
            event_record, "require_record_coverage", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            event_record, "open_record_for_read", _forbid_extra_open
        )

        ranked = sdk._rank_options(dec_id)

        assert len(opened_conns) == 1, (
            f"Expected exactly 1 shared scoped PG connection, opened {len(opened_conns)}"
        )
        assert opened_conns[0].closed is True
        assert not extra_record_opens
        assert any("FROM public.graph_event" in s for s in executed_sql)
        by_opt = {row["option_id"]: row["confidence"] for row in ranked["options"]}
        assert by_opt[opt_a] > 0.60 > 0.50 > by_opt[opt_b], (
            f"Expected draft choice-set competition from PG journal: {by_opt}"
        )
    finally:
        sdk.close()
