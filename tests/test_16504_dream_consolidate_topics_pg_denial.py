"""#16504 — DreamEngine.consolidate_topics reads Postgres truth store and honors cache-fold denial.

Covers:
1. Postgres-armed SDK with an RLS-enforcing fake cursor (returns 0 rows when
   unscoped) and an empty/poisoned FalkorDB (zero FalkorDB read queries):
   Concepts, TAGGED usage/overlap, and persisted ``public.concept.embedding``
   vectors come from Postgres; higher-usage survivor wins; ConceptSuperseded is
   emitted and BROADER parents are suggested.
2. Active ``CacheFoldDenial`` across a multi-merge pass (2 duplicate pairs) with
   ``emit -> True``: BOTH merges emit ConceptSuperseded, skip
   ``_fold_concept_superseded``, and mark the skipped cache write (#13829).
3. Active ``CacheFoldDenial`` with ``emit -> None`` (unproven truth store):
   raises ``QuotaExceededError`` fail-closed with zero FalkorDB mutation.
4. ``governed`` mode under Postgres emits merge_proposals only with zero writes.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests._record_driver_doubles import Psycopg2ConnectionDouble  # noqa: E402
from tortoise import record_projection as rp  # noqa: E402
from tortoise.allowance_gate import (  # noqa: E402
    _CACHE_FOLD_DENIED,
    CacheFoldDenial,
    clear_cache_fold_denial,
)
from tortoise.concept_cache import (  # noqa: E402
    DEFAULT_TOPIC_SCHEME_ID,
    DEFAULT_TOPIC_SCHEME_SLUG,
)
from tortoise.quota import QuotaExceededError  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402


def _make_sdk(tmp_path: Path, name: str) -> tuple[TortoiseSDK, Path]:
    log_dir = tmp_path / f"{name}_events"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        namespace=f"test_16504_{name}_{os.urandom(6).hex()}",
        event_log_path=str(log_path),
    )
    return sdk, log_path


def _topic_scheme(governance_mode: str = "open") -> dict:
    return {
        "id": DEFAULT_TOPIC_SCHEME_ID,
        "slug": DEFAULT_TOPIC_SCHEME_SLUG,
        "role": "topic",
        "governance_mode": governance_mode,
        "title": "Topics",
        "description": "Default workspace topic taxonomy",
    }


def _concept(
    cid: str,
    slug: str,
    label: str,
    *,
    embedding,
    status: str = "live",
    origin: str = "runtime",
) -> dict:
    return {
        "id": cid,
        "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
        "slug": slug,
        "pref_label": label,
        "alt_labels": [],
        "definition": None,
        "status": status,
        "origin": origin,
        "pack_id": None,
        "behavior": {},
        "superseded_by": None,
        "props": {},
        "embedding": embedding,
    }


class _FakeStore:
    """In-memory Postgres record tables for the SKOS consolidation queries."""

    def __init__(
        self,
        *,
        schemes: list[dict],
        concepts: list[dict],
        tagged: list[tuple[str, str, str]] | None = None,
        relations: list[tuple[str, str, str]] | None = None,
    ) -> None:
        self.schemes = schemes
        self.concepts = concepts
        self.tagged = list(tagged or ())
        self.relations = list(relations or ())
        self.tenant_gucs: list[str | None] = []
        self.data_queries: list[tuple[str, tuple, str | None]] = []


class _FakePgCursor:
    def __init__(self, conn: _FakePgConn) -> None:
        self._conn = conn
        self._rows: list[tuple] = []
        # DB-API cursor contract: `_rows` (cache_projection) zips rows by the
        # column names the cursor exposes in `description`.
        self.description: list[tuple] = []

    def execute(self, sql: str, params=()) -> None:
        params = tuple(params or ())
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
            self._conn.tenant_org_id = params[0] if params else None
            self._conn.store.tenant_gucs.append(self._conn.tenant_org_id)
            self._rows = []
            return
        if sql == rp.TENANT_SCOPE_SQL:
            self._rows = [(self._conn.tenant_org_id, False)]
            return
        self._conn.store.data_queries.append(
            (sql, params, self._conn.tenant_org_id)
        )
        self._rows = []
        # Enforce RLS: an unscoped (or wrongly scoped) cursor sees zero rows.
        if not params or self._conn.tenant_org_id != params[0]:
            return

        flat = " ".join(sql.split())
        store = self._conn.store
        if "LEFT JOIN public.relation" in flat:
            self.description = [("id",), ("src_label",), ("src_key",)]
            _org, _graph, scheme_id = params
            for c in store.concepts:
                if c["scheme_id"] != scheme_id or c.get("status", "live") != "live":
                    continue
                tags = [t for t in store.tagged if t[0] == c["id"]]
                if not tags:
                    self._rows.append((c["id"], None, None))
                else:
                    for _cid, src_label, src_key in tags:
                        self._rows.append((c["id"], src_label, src_key))
            return
        if "SELECT id, embedding FROM public.concept" in flat:
            self.description = [("id",), ("embedding",)]
            _org, _graph, scheme_id = params
            self._rows = [
                (c["id"], c.get("embedding"))
                for c in store.concepts
                if c["scheme_id"] == scheme_id
                and c.get("status", "live") == "live"
                and c.get("embedding") is not None
            ]
            return
        if "FROM public.concept_scheme" in flat:
            self.description = [
                ("id",), ("slug",), ("role",), ("governance_mode",),
                ("title",), ("description",),
            ]
            self._rows = [
                (
                    s["id"], s["slug"], s["role"], s.get("governance_mode", "open"),
                    s.get("title", s["slug"]), s.get("description"),
                )
                for s in sorted(store.schemes, key=lambda s: s["id"])
            ]
            return
        if "SELECT src_key, rel_type, tgt_key FROM public.relation" in flat:
            self.description = [("src_key",), ("rel_type",), ("tgt_key",)]
            self._rows = list(store.relations)
            return
        if "FROM public.concept WHERE org_id" in flat:
            self.description = [
                ("id",), ("scheme_id",), ("slug",), ("pref_label",),
                ("alt_labels",), ("definition",), ("status",), ("origin",),
                ("pack_id",), ("behavior",), ("superseded_by",), ("props",),
            ]
            for c in sorted(store.concepts, key=lambda c: c["id"]):
                self._rows.append((
                    c["id"], c["scheme_id"], c["slug"], c["pref_label"],
                    json.dumps(c.get("alt_labels", [])), c.get("definition"),
                    c.get("status", "live"), c.get("origin", "runtime"),
                    c.get("pack_id"), json.dumps(c.get("behavior", {})),
                    c.get("superseded_by"), json.dumps(c.get("props", {})),
                ))

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakePgCursor:
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False


class _FakePgConn(Psycopg2ConnectionDouble):
    def __init__(self, store: _FakeStore) -> None:
        self.store = store
        self.tenant_org_id: str | None = None

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self)

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakePgConn:
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False


def _arm_fake_pg(monkeypatch, sdk: TortoiseSDK, store: _FakeStore) -> None:
    @contextlib.contextmanager
    def _fake_open_pg():
        yield _FakePgConn(store)

    monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
    monkeypatch.setattr(sdk, "_open_pg_record", _fake_open_pg)


def _denial() -> CacheFoldDenial:
    return CacheFoldDenial(
        dimension="graph_storage",
        used=200,
        limit=100,
        allowance=100,
        estimated=False,
        detail="storage cap reached",
    )


# ── 1. Postgres-armed read path with RLS + zero FalkorDB read queries ────────


def test_consolidate_topics_reads_postgres_truth_store_and_never_falkor_reads(
    tmp_path: Path, monkeypatch,
) -> None:
    sdk, _log_path = _make_sdk(tmp_path, "pg_reads")
    try:
        proj = sdk._get_proj()
        # Poison FalkorDB reads: any ro_query call fails the test.
        def _boom_read(*args, **kwargs):
            raise AssertionError("consolidate_topics must not read FalkorDB when Postgres is armed")

        graph_queries: list[str] = []
        graph_type = type(proj.g)
        real_query = graph_type.query

        def _recording_query(self, cypher, *args, **kwargs):
            graph_queries.append(cypher)
            return real_query(self, cypher, *args, **kwargs)

        monkeypatch.setattr(graph_type, "ro_query", _boom_read)
        monkeypatch.setattr(graph_type, "query", _recording_query)

        fold_calls: list[dict] = []
        real_fold = proj._fold_concept_superseded

        def _recording_fold(ev, **kwargs):
            fold_calls.append(ev)
            return real_fold(ev, **kwargs)

        monkeypatch.setattr(proj, "_fold_concept_superseded", _recording_fold)

        c_surv = "cpt_auth_survivor"
        c_vict = "cpt_authn_victim"
        c_child = "cpt_oauth_child"
        # cos(v_surv, v_vict) ~= 0.922 (near-dup band; shared TAGGED entity gives overlap 0.5)
        # cos(v_surv, v_child) ~= 0.819 (BROADER suggestion band)
        v_surv = [1.0, 0.0, 0.0]
        v_vict = [1.0, 0.42, 0.0]
        v_child = [1.0, 0.0, 0.7]
        store = _FakeStore(
            schemes=[_topic_scheme("open")],
            concepts=[
                _concept(c_surv, "authentication", "Authentication",
                         embedding=json.dumps(v_surv)),
                _concept(c_vict, "authn", "AuthN", embedding=v_vict),
                _concept(c_child, "oauth", "OAuth", embedding=json.dumps(v_child)),
            ],
            tagged=[
                (c_surv, "Point", "p1"),
                (c_surv, "Object", "o1"),
                (c_vict, "Point", "p1"),
            ],
        )
        _arm_fake_pg(monkeypatch, sdk, store)

        emitted_calls: list[tuple[str, dict]] = []
        orig_emit = sdk._emit_event

        def _capture_emit(etype, *args, **kwargs):
            emitted_calls.append((etype, kwargs))
            return orig_emit(etype, *args, **kwargs)

        monkeypatch.setattr(sdk, "_emit_event", _capture_emit)

        res = sdk._get_dreamer().consolidate_topics(allow_llm=False)

        # Survivor is the higher-usage Concept read from Postgres TAGGED relations.
        assert len(res["merged"]) == 1
        assert res["merged"][0]["source_id"] == c_vict
        assert res["merged"][0]["target_id"] == c_surv
        assert res["merged"][0]["overlap"] == pytest.approx(0.5)
        assert res["merged"][0]["similarity"] == pytest.approx(0.922, abs=0.01)

        assert any(
            s["child_id"] == c_child and s["parent_id"] == c_surv
            for s in res["broader_suggestions"]
        )
        assert [kw["id"] for etype, kw in emitted_calls if etype == "ConceptSuperseded"] == [c_vict]
        assert [ev["id"] for ev in fold_calls] == [c_vict]

        # RLS scope was installed and every data query ran under it.
        assert store.tenant_gucs == ["org-1"]
        assert store.data_queries, "expected Postgres data queries"
        assert all(tenant == "org-1" for _sql, _params, tenant in store.data_queries)
        # Zero FalkorDB read queries reached the graph.
        assert not any("OPTIONAL MATCH (e)-[:TAGGED]" in q for q in graph_queries)
        assert not any("Concept {schemeId" in q for q in graph_queries)
    finally:
        clear_cache_fold_denial()
        sdk.close()


# ── 2. CacheFoldDenial across a multi-merge pass (emitted -> True) ───────────


def test_consolidate_topics_honors_cache_fold_denial_across_multi_merge_pass(
    tmp_path: Path, monkeypatch,
) -> None:
    sdk, _log_path = _make_sdk(tmp_path, "denial_multi")
    try:
        proj = sdk._get_proj()
        fold_calls: list[dict] = []
        monkeypatch.setattr(
            proj,
            "_fold_concept_superseded",
            lambda ev, **kw: fold_calls.append(ev) or 0,
        )
        monkeypatch.setattr(
            sdk,
            "_get_proj",
            lambda: (_ for _ in ()).throw(
                AssertionError("denied consolidate_topics must not touch FalkorDB")
            ),
        )

        c_a1, c_a2 = "cpt_alpha_survivor", "cpt_alpha_victim"
        c_b1, c_b2 = "cpt_beta_survivor", "cpt_beta_victim"
        store = _FakeStore(
            schemes=[_topic_scheme("open")],
            concepts=[
                _concept(c_a1, "alpha-a", "Alpha A", embedding=[1.0, 0.0, 0.0]),
                _concept(c_a2, "alpha-b", "Alpha B", embedding=[1.0, 0.0, 0.0]),
                _concept(c_b1, "beta-a", "Beta A", embedding=[0.0, 1.0, 0.0]),
                _concept(c_b2, "beta-b", "Beta B", embedding=[0.0, 1.0, 0.0]),
            ],
            tagged=[
                (c_a1, "Point", "p1"), (c_a1, "Point", "p2"), (c_a2, "Point", "p1"),
                (c_b1, "Point", "p3"), (c_b1, "Point", "p4"), (c_b2, "Point", "p3"),
            ],
        )
        _arm_fake_pg(monkeypatch, sdk, store)

        emitted: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            sdk, "_emit_event",
            lambda etype, *a, **kw: emitted.append((etype, kw)) or True,
        )
        skipped_writes: list[bool] = []
        monkeypatch.setattr(
            sdk, "_mark_cache_skipped_write",
            lambda: skipped_writes.append(True),
        )

        clear_cache_fold_denial()
        _CACHE_FOLD_DENIED.set(_denial())
        res = sdk._get_dreamer().consolidate_topics(allow_llm=False)

        assert len(res["merged"]) == 2
        assert {m["source_id"] for m in res["merged"]} == {c_a2, c_b2}
        assert [kw["id"] for etype, kw in emitted if etype == "ConceptSuperseded"] == [
            c_a2, c_b2,
        ]
        assert fold_calls == []
        assert len(skipped_writes) == 2
        assert proj.g.ro_query("MATCH (c:Concept) RETURN count(c)").result_set[0][0] == 0
    finally:
        clear_cache_fold_denial()
        sdk.close()


# ── 3. CacheFoldDenial with unproven truth store (emit -> None) fails closed ─


def test_consolidate_topics_fails_closed_on_unproven_emit_under_cache_fold_denial(
    tmp_path: Path, monkeypatch,
) -> None:
    sdk, _log_path = _make_sdk(tmp_path, "denial_fail_closed")
    try:
        proj = sdk._get_proj()
        fold_calls: list[dict] = []
        monkeypatch.setattr(
            proj,
            "_fold_concept_superseded",
            lambda ev, **kw: fold_calls.append(ev) or 0,
        )
        c1, c2 = "cpt_fail_a", "cpt_fail_b"
        store = _FakeStore(
            schemes=[_topic_scheme("open")],
            concepts=[
                _concept(c1, "fail-a", "Fail A", embedding=[1.0, 0.0, 0.0]),
                _concept(c2, "fail-b", "Fail B", embedding=[1.0, 0.0, 0.0]),
            ],
            tagged=[(c1, "Point", "p1"), (c2, "Point", "p1")],
        )
        _arm_fake_pg(monkeypatch, sdk, store)

        emitted: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            sdk, "_emit_event",
            lambda etype, *a, **kw: emitted.append((etype, kw)) or None,
        )
        skipped_writes: list[bool] = []
        monkeypatch.setattr(
            sdk, "_mark_cache_skipped_write",
            lambda: skipped_writes.append(True),
        )

        denial = _denial()
        clear_cache_fold_denial()
        _CACHE_FOLD_DENIED.set(denial)
        with pytest.raises(QuotaExceededError) as caught:
            sdk._get_dreamer().consolidate_topics(allow_llm=False)

        assert caught.value.resource == denial.dimension
        assert emitted and emitted[0][0] == "ConceptSuperseded"
        assert fold_calls == []
        assert skipped_writes == []
        assert proj.g.ro_query("MATCH (c:Concept) RETURN count(c)").result_set[0][0] == 0
    finally:
        clear_cache_fold_denial()
        sdk.close()


# ── 4. Governed mode under Postgres: proposals only, zero writes ─────────────


def test_consolidate_topics_governed_mode_under_postgres_emits_proposals_only(
    tmp_path: Path, monkeypatch,
) -> None:
    sdk, _log_path = _make_sdk(tmp_path, "pg_governed")
    try:
        monkeypatch.setattr(
            sdk,
            "_get_proj",
            lambda: (_ for _ in ()).throw(
                AssertionError("governed consolidation must not touch FalkorDB")
            ),
        )
        c1, c2 = "cpt_gov_a", "cpt_gov_b"
        store = _FakeStore(
            schemes=[_topic_scheme("governed")],
            concepts=[
                _concept(c1, "gov-a", "Gov A", embedding=[1.0, 0.0, 0.0]),
                _concept(c2, "gov-b", "Gov B", embedding=[1.0, 0.0, 0.0]),
            ],
            tagged=[(c1, "Point", "p1"), (c2, "Point", "p1")],
        )
        _arm_fake_pg(monkeypatch, sdk, store)

        emitted: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            sdk,
            "_emit_event",
            lambda etype, *a, **kw: emitted.append((etype, kw)) or True,
        )

        res = sdk._get_dreamer().consolidate_topics(allow_llm=False)

        assert res["governance_mode"] == "governed"
        assert res["merged"] == []
        assert len(res["merge_proposals"]) == 1
        proposal = res["merge_proposals"][0]
        assert {proposal["source_id"], proposal["target_id"]} == {c1, c2}
        assert proposal["reason"] == "governed_mode"
        assert emitted == []
        # Only SELECT queries were issued against the truth store.
        assert store.data_queries
        assert all(
            sql.lstrip().upper().startswith("SELECT")
            for sql, _params, _tenant in store.data_queries
        )
    finally:
        clear_cache_fold_denial()
        sdk.close()
