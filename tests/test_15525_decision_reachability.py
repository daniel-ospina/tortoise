"""#15525 — a decision Event is reachable from default search, and `decision`/`core:decision` are one kind.

Since #15147 a decision is an ``:Event {eventKind: decision}`` — not a
``:Point {pointKind: decision}`` — so the default ``search_knowledge(query=...)``
(``entity_type="point"``) answered from Points only and a committed decision
became unfindable. This module pins the shipped behaviour coarsely on a live
``FalkorProjection``:

1. Default search surfaces both ``decision`` and ``core:decision`` Events with
   untruncated content (including empty-``content`` -> ``name`` fallback),
   interleaves mixed Point + Decision hits, keeps ``_truncation_out`` exact,
   and respects ``order_by`` (``confidence`` vs ``graph``).
2. Graph FTS pushdown avoids starvation under >=125 matching distractor Events,
   incompatible filters disarm the supplemental decision leg, and terminal
   visibility respects ``scope="current"`` vs ``scope="all"``.
3. Full-scan (``query=None, entity_type="event"``) and ``_get_events`` treat
   ``decision``/``core:decision`` and ``goal``/``core:goal`` identically in both
   directions while keeping arbitrary namespaces exact and trimming whitespace.

  uv run python tools/test_lane.py run -- tests/test_15525_decision_reachability.py -v
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import _live_utils
from tortoise.search_engine import reset_circuit_breakers

# ── FalkorDB availability (the Event FTS index needs a server) ─────────────


def _probe(candidates: list[str | None]) -> tuple[bool, str | None]:
    """Probe candidates on an isolated temporary graph and drop it immediately."""
    from urllib.parse import urlsplit, urlunsplit

    env_uri = os.environ.get("TORTOISE_DB_URI")
    for uri in candidates:
        if not uri:
            continue
        proj = None
        probe_name = f"test_15525_probe_{uuid.uuid4().hex[:10]}"
        try:
            from tortoise.projection import FalkorProjection

            parsed = urlsplit(uri)
            base_uri = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            proj = FalkorProjection.from_uri(base_uri, graph_name=probe_name)
            proj.g.ro_query("RETURN 1")
            return True, uri
        except (AttributeError, NameError, TypeError, ImportError):
            raise
        except Exception:
            if uri == env_uri:
                break
            continue
        finally:
            if proj is not None:
                try:  # noqa: SIM105
                    _live_utils.drop_test_graph(proj, name=probe_name)
                except Exception:
                    pass
                try:  # noqa: SIM105
                    proj.close()
                except Exception:
                    pass
    return False, None


FALKORDB_AVAILABLE, _WORKING_URI = _probe([
    os.environ.get("TORTOISE_DB_URI"),
    _live_utils.docker_uri("tortoise_test_15525"),
    _live_utils.legacy_uri("tortoise_test_15525"),
])

_docker_only = pytest.mark.skipif(
    not FALKORDB_AVAILABLE,
    reason="live FalkorDB (with Event fulltext index) not available")


def _base_uri() -> str:
    """The working URI without its graph path, so a fresh minted graph can attach."""
    from urllib.parse import urlsplit, urlunsplit

    parsed = urlsplit(_WORKING_URI or _live_utils.docker_uri("x"))
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


@pytest.fixture()
def sdk(monkeypatch):
    """A fresh minted graph behind a real ``TortoiseSDK`` running production index setup."""
    reset_circuit_breakers()
    gname = f"test_15525_dec_{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("TORTOISE_DB_URI", _base_uri())
    from tortoise.sdk import TortoiseSDK

    client = TortoiseSDK(graph_name=gname, _skip_embed_warmup=True)
    try:
        yield client
    finally:
        try:
            proj = getattr(client, "_proj", None)
            if proj is not None:
                _live_utils.drop_test_graph(proj, name=gname)
        finally:
            client.close()
            reset_circuit_breakers()


def _no_query_embedder(monkeypatch):
    # Skipping warm-up still uses a model loaded by a write or an earlier test.
    from tortoise import embed_seam
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(embed_seam, "resolve_backing", lambda: embed_seam.BACKING_INPROCESS)
    monkeypatch.setattr(EmbeddingModel, "await_read_ready_reason", lambda budget: "no_embedder")


class TestDecisionReachabilityAndParity:
    """Coarse live-FalkorDB verification for decision reachability and spelling parity."""

    @_docker_only
    def test_default_search_surfaces_both_spellings_mixed_truncation_and_ordering(self, sdk, monkeypatch):
        """Both ``decision`` and ``core:decision`` surface with full text, mixed Point + Decision
        truncation counts remain exact, and ``order_by`` (``confidence`` / ``graph``) behaves cleanly.
        """
        long_choice = (
            "q3capstonetoken retrieval window ships in Q3 with full untruncated payload "
            "verification spanning multiple clauses and architectural milestones across more than "
            "two hundred and twenty characters so snippet truncation cannot hide the tail end"
        )
        assert len(long_choice) > 220
        dec_id = sdk._write_question(
            ["short option", long_choice, "alternate option"],
            ["unrelated supporting note"],
            choice=1,
        )["decision_id"]

        # Unqualified default search surfaces >220-char full decision text without truncation
        trunc_single: dict = {}
        direct_hits = sdk._tortoise_fts_query(
            query="q3capstonetoken", _include_decisions=True, _truncation_out=trunc_single,
        )
        hit = next((h for h in direct_hits if h.get("id") == dec_id), None)
        assert hit is not None, f"decision missing from default search: {direct_hits}"
        assert long_choice in (hit.get("content") or "")
        assert trunc_single.get("truncated") is False

        # Public search_knowledge(query=...) with bare & core: spellings and empty-content fallback
        core_dec = sdk.create_entity(
            "event", "q3fallbackalpha decision with empty content",
            eventKind="core:decision", content="",
        )["node"]
        core_dec_id = core_dec.get("eventId") or core_dec.get("id")
        for kind_arg in (None, "decision", "core:decision"):
            found_hits = sdk.search_knowledge(query="q3fallbackalpha", kind=kind_arg)
            found = next((h for h in found_hits if h.get("id") == core_dec_id), None)
            assert found is not None, (kind_arg, found_hits)
            assert "q3fallbackalpha decision with empty content" in (found.get("content") or "")

        # Mixed Point + Decision with exact truncation total_available and order_by axes
        sdk.create_entity("point", "mixbenchtoken primary point claim one", pointKind="statement")
        sdk.create_entity("point", "mixbenchtoken primary point claim two", pointKind="statement")
        mix_dec_id = sdk._write_question(["mixbenchtoken decision choice"], ["seed"], choice=0)["decision_id"]

        # Exact token membership and absence are lexical properties. A dense
        # nearest-neighbor search can legitimately return the earlier decision.
        _no_query_embedder(monkeypatch)
        all_mixed = sdk._tortoise_fts_query(query="mixbenchtoken", _include_decisions=True, limit=50)
        assert any(h.get("id") == mix_dec_id for h in all_mixed)
        assert dec_id not in {h.get("id") for h in all_mixed}
        assert any(h.get("point_kind") == "statement" for h in all_mixed)
        assert len(all_mixed) >= 3

        trunc_mixed: dict = {}
        mixed_hits = sdk._tortoise_fts_query(
            query="mixbenchtoken", _include_decisions=True, limit=2, _truncation_out=trunc_mixed,
        )
        assert len(mixed_hits) == 2
        assert trunc_mixed.get("truncated") is True
        assert trunc_mixed.get("total_available") == len(all_mixed)

        conf_hits = sdk.search_knowledge(
            query="mixbenchtoken", order_by="confidence", limit=10,
        )
        assert any(h.get("point_kind") in ("decision", "core:decision") for h in conf_hits)
        assert any(h.get("point_kind") == "statement" for h in conf_hits)
        first_dec_idx = next(
            i for i, h in enumerate(conf_hits) if h.get("point_kind") in ("decision", "core:decision")
        )
        assert all(
            h.get("point_kind") not in ("decision", "core:decision")
            for h in conf_hits[:first_dec_idx]
        )

        graph_mixed = sdk.search_knowledge(query="mixbenchtoken", order_by="graph", limit=10)
        assert not any(h.get("point_kind") in ("decision", "core:decision") for h in graph_mixed)
        graph_dec_only = sdk.search_knowledge(query="q3capstonetoken", order_by="graph", limit=10)
        assert not any(h.get("id") == dec_id for h in graph_dec_only)

        # Absent term returns zero decisions
        absent = sdk.search_knowledge(query="zzq_nonexistent_term_xyzzy")
        assert not any(h.get("point_kind") in ("decision", "core:decision") for h in absent)

    @_docker_only
    def test_no_starvation_or_leakage_under_125_distractors_filters_and_terminal_visibility(self, sdk):
        """Pre-LIMIT Event kind pushdown prevents >=125 matching non-decision Events from
        starving or leaking, incompatible filters disarm the leg, and scope controls terminal rows.
        """
        for i in range(125):
            ek = (
                "AgentSession",
                "sessionCaptured",
                "meeting",
                "goal",
                "zzz:decision",
            )[i % 5]
            sdk.create_entity("event", f"satbeacon telemetry distractor {i}", eventKind=ek)

        active_dec_id = sdk._write_question(
            ["satbeacon active architectural choice"], ["satbeacon note"], choice=0,
        )["decision_id"]
        term_dec = sdk.create_entity(
            "event", "satbeacon retired architectural choice",
            eventKind="decision", status="deprecated", endedAt="2026-01-01T00:00:00Z",
        )["node"]
        term_dec_id = term_dec.get("eventId") or term_dec.get("id")
        pt_id = sdk.create_entity(
            "point", "satbeacon supporting engineering point", pointKind="statement",
        )["node"].get("id")

        hits = sdk.search_knowledge(query="satbeacon", limit=20)
        ids = [h.get("id") for h in hits]
        kinds = {h.get("point_kind") for h in hits}
        assert active_dec_id in ids, f"decision starved under 125 distractors: {ids}"
        assert pt_id in ids
        assert term_dec_id not in ids
        assert kinds.isdisjoint({"AgentSession", "sessionCaptured", "meeting", "goal", "zzz:decision"})

        # Incompatible filters exclude the active decision
        for kwargs in (
            {"query": "satbeacon", "kind": "statement"},
            {"query": "satbeacon", "kind": "zzz:decision"},
            {"query": "satbeacon", "entity_type": "object"},
            {"query": "satbeacon", "min_confidence": 0.1},
            {"query": "satbeacon", "relationship_filter": "dependsOn:target-1"},
        ):
            filtered = sdk.search_knowledge(**kwargs)
            assert active_dec_id not in [h.get("id") for h in filtered], kwargs

        with pytest.raises(ValueError):
            sdk.search_knowledge(query="satbeacon", scope="history")
        history_hits = sdk.search_knowledge(scope="history", limit=50)
        assert active_dec_id not in [h.get("id") for h in history_hits]

        claim_filtered = sdk._tortoise_fts_query(
            query="satbeacon", claim_class="asserted", _include_decisions=True,
        )
        assert active_dec_id not in [h.get("id") for h in claim_filtered]

        # Terminal decision excluded in current scope, surfaced under scope="all" / include_retracted
        assert term_dec_id not in [h.get("id") for h in sdk.search_knowledge(query="satbeacon", scope="current")]
        all_ids = [h.get("id") for h in sdk.search_knowledge(query="satbeacon", scope="all", limit=20)]
        assert term_dec_id in all_ids
        retracted_ids = [
            h.get("id") for h in sdk.search_knowledge(query="satbeacon", include_retracted=True, limit=20)
        ]
        assert term_dec_id in retracted_ids

    @_docker_only
    def test_full_scan_and_get_events_bidirectional_spelling_parity(self, sdk):
        """Full-scan event search and ``_get_events`` return identical sets for bare and ``core:``
        spellings (with distractors present), trim whitespace, and keep arbitrary namespaces exact.
        """
        bare_dec_id = sdk._write_question(["bare decision"], ["seed"], choice=0)["decision_id"]
        core_dec = sdk.create_entity("event", "explicit core decision", eventKind="core:decision")["node"]
        core_dec_id = core_dec.get("eventId") or core_dec.get("id")

        bare_goal = sdk.create_entity("event", "bare goal event", eventKind="goal")["node"]
        bare_goal_id = bare_goal.get("eventId") or bare_goal.get("id")
        core_goal = sdk.create_entity("event", "core goal event", eventKind="core:goal")["node"]
        core_goal_id = core_goal.get("eventId") or core_goal.get("id")

        custom_goal = sdk.create_entity("event", "custom ns goal", eventKind="zzz:goal")["node"]
        custom_goal_id = custom_goal.get("eventId") or custom_goal.get("id")
        sdk.create_entity("event", "distractor meeting", eventKind="meeting")
        sdk.create_entity("event", "distractor session", eventKind="AgentSession")

        # Full-scan (query=None, entity_type="event") must bridge bare <-> core: spellings
        fs_bare = {
            h.get("id") for h in sdk.search_knowledge(
                query=None, entity_type="event", kind="decision", limit=100,
            )
        }
        fs_core = {
            h.get("id") for h in sdk.search_knowledge(
                query=None, entity_type="event", kind="core:decision", limit=100,
            )
        }
        assert fs_bare == {bare_dec_id, core_dec_id}
        assert fs_core == {bare_dec_id, core_dec_id}

        # _get_events bidirectional parity + whitespace trim + custom namespace isolation
        ev_bare = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="decision", limit=100)}
        ev_core = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="core:decision", limit=100)}
        ev_ws = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="  decision  ", limit=100)}
        assert ev_bare == ev_core == ev_ws == {bare_dec_id, core_dec_id}

        goal_bare = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="goal", limit=100)}
        goal_core = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="core:goal", limit=100)}
        assert goal_bare == goal_core == {bare_goal_id, core_goal_id}

        zzz_goals = {r.get("eventId") or r.get("id") for r in sdk._get_events(eventKind="zzz:goal", limit=100)}
        assert zzz_goals == {custom_goal_id}


def test_hermetic_opt_in_rank_merge_degradation_fallback_and_fts_pushdown(monkeypatch):
    """Hermetic coverage (runs everywhere without Docker):
    - `_tortoise_fts_query` defaults `_include_decisions=False` (internal callers stay Point-only),
      while `search_knowledge(mode='hybrid')` opts in `_include_decisions=True` and strips `kind`;
    - Rank-preserving cross-family merge beats vector-only Points on lexical Decisions at limit=1,
      ignores incompatible BM25 vs RediSearch fts scales, and places Decisions after Points on `confidence`;
    - Empty-row Event degradation surfaces in `_truncation_out`, `read_status_out`, and `leg_trace`,
      and failed Point retrieval (`_lost_legs`) runs TF-IDF fallback before merging decisions;
    - `run_fts_query` pushes both `kinds` and `kind_concept_ids` pre-LIMIT into Event Cypher.
    """
    from unittest.mock import MagicMock

    import tortoise.sdk as sdk_mod
    from tortoise import search_engine as se
    from tortoise.sdk import TortoiseSDK

    # 1. `run_fts_query` pre-LIMIT kinds + kind_concept_ids Cypher pushdown
    seen_queries: list[tuple[str, dict]] = []

    class _FakeGraph:
        def query(self, cypher, params=None, timeout=None):
            seen_queries.append((cypher, dict(params or {})))
            return MagicMock(result_set=[["ev-1", 1.5]])

    fake_graph = _FakeGraph()
    res = se.run_fts_query(
        fake_graph,
        "capstone",
        entity_type="event",
        limit=7,
        kinds=("decision", "core:decision"),
        kind_concept_ids=("concept-dec-1",),
    )
    assert res == [("ev-1", 1.5)]
    cypher, params = seen_queries[0]
    assert "node.eventKind IN $kinds" in cypher
    assert "node.kindConceptId IN $kind_concept_ids" in cypher
    assert cypher.index("WHERE") < cypher.index("LIMIT $limit")
    assert params["kinds"] == ["decision", "core:decision"]
    assert params["kind_concept_ids"] == ["concept-dec-1"]

    seen_queries.clear()
    se.degradation_chain(
        fake_graph, "capstone", None, None,
        {"fts": True, "vector": False, "structural": False},
        entity_type="event", limit=7,
        expanded_kinds=("decision", "core:decision"),
        kind_concept_ids=("concept-dec-1",),
    )
    dc_cypher, dc_params = seen_queries[0]
    assert "node.eventKind IN $kinds" in dc_cypher
    assert "node.kindConceptId IN $kind_concept_ids" in dc_cypher
    assert dc_params["kinds"] == ["decision", "core:decision"]
    assert dc_params["kind_concept_ids"] == ["concept-dec-1"]

    # 2. Fake SDK harnesses for search_knowledge opt-in, rank merge, empty-row degradation & fallback
    import tortoise.fallback_snapshot as fb_snap_mod
    import tortoise.ranking as ranking_mod
    import tortoise.residency as residency_mod

    sdk_inst = object.__new__(TortoiseSDK)
    sdk_inst._namespace = None
    sdk_inst._read_filter_kinds = lambda k: (
        ["decision", "core:decision"] if str(k).strip().lower() in ("decision", "core:decision")
        else [str(k).strip()]
    )
    sdk_inst._resolve_filter_kind_concept_ids = lambda *a, **kw: []

    fake_proj = MagicMock()
    fake_proj.g = MagicMock()
    fake_proj._is_embedded = True
    fake_proj._vector_index_api = None
    fake_proj._vector_indexed_labels_for_reads = None
    sdk_inst._get_proj = lambda *a, **kw: fake_proj
    sdk_inst._check_graph_reachable = lambda *a, **kw: True
    monkeypatch.setattr(residency_mod, "residency_enabled", lambda: False)
    monkeypatch.setattr(sdk_mod, "is_truthy", lambda *a: False)
    monkeypatch.setattr(fb_snap_mod, "get_or_build", lambda *a, **kw: None)

    pt_state = {
        "p_vec": {"content": "weak semantic point", "point_kind": "statement", "confidence": 0.9, "status": "live"},
        "p_bm25": {"content": "exact BM25 point", "point_kind": "statement", "confidence": 0.7, "status": "live"},
        "p_fb": {"content": "exact lexical fallback match", "point_kind": "statement", "confidence": 0.6, "status": "live"},
    }
    monkeypatch.setattr(ranking_mod, "annotate_belief_order", lambda rows, **kw: rows)
    monkeypatch.setattr(ranking_mod, "_superseded_below_successor", lambda rows: rows)
    monkeypatch.setattr(
        ranking_mod.GraphRanker,
        "_fetch_signals",
        lambda self, batch, et="point": {
            pid: {"confidence": pt_state[pid]["confidence"]}
            for pid in batch if pid in pt_state
        },
    )
    monkeypatch.setattr(se, "classify_query", lambda q, *a, **kw: {"fts": True, "vector": True, "structural": False})
    monkeypatch.setattr(se, "annotate_ep_batch", lambda g, ids, **kw: {pid: se.EpBreakdown(evidence=se.EpEvidence()) for pid in ids})
    monkeypatch.setattr(se, "get_relationships_bounded", lambda g, ids, **kw: {})
    monkeypatch.setattr(se, "fetch_point_epistemic_state", lambda g, ids, **kw: {pid: {"status": "live"} for pid in ids})
    monkeypatch.setattr(se, "subject_binding_available", lambda g: True)
    monkeypatch.setattr(se, "search_provenance_enabled", lambda: False)

    def _fake_query(cypher_q, params=None, timeout=None):
        p = dict(params or {})
        pids = p.get("ids") or []
        if "RETURN n.id, labels(n)" in cypher_q:
            return MagicMock(result_set=[
                [pid, ["Point"]] for pid in pids if pid in pt_state
            ])
        if "n:Point" in cypher_q:
            rows = [
                [pid, pt_state[pid]["content"], pt_state[pid]["point_kind"],
                 False, "", "", "", "", None, None, None,
                 [0, "live", False, False, None, None], ["Point"]]
                for pid in pids if pid in pt_state
            ]
            return MagicMock(result_set=rows)
        if "n:Event" in cypher_q:
            return MagicMock(result_set=[
                ["d1", "ev-node-1", "Decision: exact decision", "decision", "live", None, False, None, False]
            ])
        return MagicMock(result_set=[])

    class _FakeProjGraph:
        def query(self, cypher_q, params=None, timeout=None):
            return _fake_query(cypher_q, params=params, timeout=timeout)

        def ro_query(self, cypher_q, params=None, timeout=None):
            return _fake_query(cypher_q, params=params, timeout=timeout)

    fake_proj.g = _FakeProjGraph()
    calls_degrade: list[tuple[str, tuple | None]] = []
    monkeypatch.setattr(sdk_mod._embed_seam, "resolve_backing", lambda: "worker")
    monkeypatch.setattr(sdk_mod._embed_seam, "encode_query", lambda q: [0.1, 0.2])

    def _vec_only_chain(g, q, k, qv, strats, entity_type="point", limit=20, expanded_kinds=None, leg_trace=None, **kw):
        calls_degrade.append((entity_type, tuple(expanded_kinds) if expanded_kinds else None))
        if entity_type == "event":
            if leg_trace is not None:
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            return {"fts": [("d1", 2.0)]}
        if leg_trace is not None:
            leg_trace.append({"leg": "vector", "ran": True, "degraded": False, "reason": "ok", "count": 1})
        return {"vector": [("p_vec", 0.15)]}

    # 2a/2b. Real search_knowledge opts in Decisions and strips kind, while default _tortoise_fts_query stays Point-only
    monkeypatch.setattr(se, "degradation_chain", _vec_only_chain)
    calls_degrade.clear()
    default_rows = sdk_inst._tortoise_fts_query(query="architecture", limit=1)
    assert [e for e, _ in calls_degrade] == ["point"]
    assert [r["id"] for r in default_rows] == ["p_vec"]

    calls_degrade.clear()
    sk_default_rows = sdk_inst.search_knowledge(query="architecture", limit=1)
    assert [r["id"] for r in sk_default_rows] == ["d1"]
    assert ("event", ("decision", "core:decision")) in calls_degrade

    calls_degrade.clear()
    sk_padded = sdk_inst.search_knowledge(query="architecture", entity_type="event", kind="  decision  ")
    assert [r["id"] for r in sk_padded] == ["d1"]
    assert calls_degrade == [("event", ("decision", "core:decision"))]

    calls_degrade.clear()
    sk_blank = sdk_inst.search_knowledge(query="architecture", kind="   ", limit=1)
    assert [r["id"] for r in sk_blank] == ["d1"]
    assert ("event", ("decision", "core:decision")) in calls_degrade

    # 2d. Point rank order is preserved even when BM25 fts=0.2 < Decision 2.0, while interleaving d1;
    #     order_by="confidence" orders belief-scored Points ahead of unmeasured Decisions;
    #     benign vector/no_embedder + 0-hit fallback on Event keeps Point read exact/untruncated
    def _bm25_scale_chain(g, q, k, qv, strats, entity_type="point", limit=20, expanded_kinds=None, leg_trace=None, **kw):
        if entity_type == "event":
            if leg_trace is not None:
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            return {"fts": [("d1", 2.0)]}
        if leg_trace is not None:
            leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 2})
        return {"fts": [("p_vec", 0.9), ("p_bm25", 0.2)]}

    monkeypatch.setattr(se, "degradation_chain", _bm25_scale_chain)
    merged_rows = sdk_inst._tortoise_fts_query(query="architecture", _include_decisions=True, limit=3)
    merged_ids = [r["id"] for r in merged_rows]
    assert merged_ids == ["p_vec", "d1", "p_bm25"], merged_ids

    conf_rows = sdk_inst._tortoise_fts_query(
        query="architecture", _include_decisions=True, limit=3, order_by="confidence",
    )
    assert [r["id"] for r in conf_rows] == ["p_vec", "p_bm25", "d1"]

    def _clean_zero_dec_chain(g, q, k, qv, strats, entity_type="point", limit=20, expanded_kinds=None, leg_trace=None, **kw):
        assert qv is None
        if entity_type == "event":
            if leg_trace is not None:
                leg_trace.append({"leg": "vector", "ran": False, "degraded": True, "reason": "no_embedder", "count": 0})
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "empty_results", "count": 0})
            return {}
        if leg_trace is not None:
            leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
        return {"fts": [("p_vec", 0.9)]}

    clean_trunc: dict = {}
    with monkeypatch.context() as mp:
        _no_query_embedder(mp)
        mp.setattr(se, "degradation_chain", _clean_zero_dec_chain)
        clean_rows = sdk_inst._tortoise_fts_query(
            query="architecture", _include_decisions=True, limit=5, _truncation_out=clean_trunc,
        )
    assert [r["id"] for r in clean_rows] == ["p_vec"]
    assert clean_trunc.get("truncated") is False and clean_trunc.get("_exact") is True

    # Benign Event vector/no_embeddings under warm embedder also keeps hybrid healthy and exact
    def _no_embeddings_event_chain(g, q, k, qv, strats, entity_type="point", limit=20, expanded_kinds=None, leg_trace=None, **kw):
        assert qv == [0.1, 0.2]
        if entity_type == "event":
            if leg_trace is not None:
                leg_trace.append({"leg": "vector", "ran": True, "degraded": True, "reason": "no_embeddings", "count": 0})
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            return {"fts": [("d1", 2.0)]}
        if leg_trace is not None:
            leg_trace.append({"leg": "vector", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
        return {"vector": [("p_vec", 0.9)], "fts": [("p_vec", 0.8)]}

    with monkeypatch.context() as mp:
        mp.setattr(se, "degradation_chain", _no_embeddings_event_chain)
        noemb_stat: dict = {}
        noemb_trunc: dict = {}
        noemb_rows = sdk_inst._tortoise_fts_query(
            query="architecture", _include_decisions=True, limit=5,
            read_status_out=noemb_stat, _truncation_out=noemb_trunc,
        )
        assert [r["id"] for r in noemb_rows] == ["p_vec", "d1"]
        assert noemb_trunc.get("truncated") is False and noemb_trunc.get("_exact") is True
        assert noemb_stat["status"] != "degraded"

        # 2e. Broken Event leg preserves decision_event degradation even when Point legs succeed cleanly
        def _broken_event_chain(g, q, k, qv, strats, entity_type="point", limit=20, leg_trace=None, **kw):
            if entity_type == "event":
                if leg_trace is not None:
                    leg_trace.append({"leg": "fts", "ran": True, "degraded": True, "reason": "index_missing", "count": 0})
                return {}
            if leg_trace is not None:
                leg_trace.append({"leg": "vector", "ran": True, "degraded": False, "reason": "ok", "count": 1})
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            return {"vector": [("p_vec", 0.9)], "fts": [("p_vec", 0.8)]}

        mp.setattr(se, "degradation_chain", _broken_event_chain)
        rstat: dict = {}
        trunc: dict = {}
        trace: list = []
        partial_dec_out = sdk_inst._tortoise_fts_query(
            query="architecture", _include_decisions=True, limit=5,
            read_status_out=rstat, _truncation_out=trunc, leg_trace=trace,
        )
        assert [r["id"] for r in partial_dec_out] == ["p_vec"]
        assert trunc.get("truncated") is True and trunc.get("_exact") is False
        assert rstat["status"] == "degraded"
        assert any(
            e.get("leg") == "decision_event" and e.get("degraded") and e.get("reason") == "index_missing"
            for e in trace
        )

    # 2f. Lost Point legs still trigger TF-IDF fallback even when supplemental Event leg finds Decision
    def _lost_legs_chain(g, q, k, qv, strats, entity_type="point", limit=20, leg_trace=None, **kw):
        if entity_type == "event":
            if leg_trace is not None:
                leg_trace.append({"leg": "fts", "ran": True, "degraded": False, "reason": "ok", "count": 1})
            return {"fts": [("d1", 2.0)]}
        if leg_trace is not None:
            leg_trace.append({"leg": "fts", "ran": True, "degraded": True, "reason": "index_missing", "count": 0})
            leg_trace.append({"leg": "vector", "ran": True, "degraded": True, "reason": "index_missing", "count": 0})
        return {}

    monkeypatch.setattr(se, "degradation_chain", _lost_legs_chain)
    monkeypatch.setattr(sdk_inst, "_query", lambda **kw: [
        {"id": "p_fb", "content": "exact lexical fallback match", "pointKind": "statement", "status": "live"}
    ])
    fb_trunc: dict = {}
    fb_rows = sdk_inst._tortoise_fts_query(
        query="exact lexical", _include_decisions=True, limit=5, _truncation_out=fb_trunc,
    )
    fb_ids = [r["id"] for r in fb_rows]
    assert "p_fb" in fb_ids and "d1" in fb_ids
    assert fb_trunc.get("truncated") is True
