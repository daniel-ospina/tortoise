"""Regression tests for #16596: EP caller-visibility side-channels across all
6 read surfaces, closed-form variance->(alpha,beta) inversion, P14 restricted
mitigated_by modifier suppression, and internal EP pressure stripping.

Runs against real embedded FalkorDB + real v3.47 Tilted-Beta EP (zero formula
mocks). Verifies that unfiltered (visible_ids=None) behavior is preserved while
an active caller-visibility filter closes every side-channel.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict

import pytest

from tortoise.ep import TortoiseEP
from tortoise.ep_visibility import ep_visibility_scope
from tortoise.export_formats import serialize_jsonld, serialize_turtle_star
from tortoise.ranking import W4_CONTESTED_BOOST, resolve_contested_relevance
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import SearchResult, annotate_ep_batch
from tortoise.volunteer import run_volunteer_pipeline
from tortoise.why import assemble_why_blocks, enrich_items


def _claim(sdk: TortoiseSDK, text: str, *, alpha: float | None = None,
           beta: float | None = None) -> str:
    pid = sdk._create_point("statement", text, dedup=False)["id"]
    if alpha is not None and beta is not None:
        sdk._set_point_baseline(pid, alpha, beta)
    return pid


def _run_v347_ep(sdk: TortoiseSDK) -> None:
    proj = sdk._get_proj()
    op_ids = [
        r[0]
        for r in proj.g.ro_query(
            "MATCH (o:Point) WHERE o.is_operator = true "
            "AND (o.status IS NULL OR o.status = 'live') RETURN o.id"
        ).result_set
    ]
    claim_ids = [
        r[0]
        for r in proj.g.ro_query(
            "MATCH (n:Point) WHERE (n.is_operator IS NULL OR n.is_operator = false) "
            "AND (n.status IS NULL OR n.status = 'live') RETURN n.id"
        ).result_set
    ]
    ev = {
        r[0]: (float(r[1]), float(r[2]))
        for r in proj.g.ro_query(
            "MATCH (n:Point) WHERE n.baseline_set = true "
            "AND n.ep_alpha IS NOT NULL AND n.ep_beta IS NOT NULL "
            "RETURN n.id, n.ep_alpha, n.ep_beta"
        ).result_set
    }
    ep = TortoiseEP(proj, damping=0.5, n_quad=8, max_iter=50, tol=1e-4, evidence=ev)
    _iters, converged = ep.run(op_ids + claim_ids, max_hops=None)
    assert converged, "v3.47 EP failed to converge on #16596 fixture graph"


def _assert_no_pressure_keys(payload: object) -> None:
    dumped = json.dumps(payload, default=str)
    assert "ep_support_pressure" not in dumped
    assert "ep_attack_pressure" not in dumped


def _assert_no_ep_accumulator_keys(payload: object) -> None:
    """#16596 F1: raw-property surfaces must not leak the P16 conflict oracle
    or the posterior/prior (alpha, beta) operands under an active visibility
    scope (the shared ``confidence`` mean is retained)."""
    dumped = json.dumps(payload, default=str)
    for key in (
        "ep_conflict", "epConflict",
        "posterior_alpha", "posteriorAlpha",
        "posterior_beta", "posteriorBeta",
        "ep_alpha", "epAlpha",
        "ep_beta", "epBeta",
    ):
        assert key not in dumped, f"leaked {key} in {type(payload).__name__}"


def test_16596_six_surfaces_visibility_gating_and_pressure_stripping(
    tmp_path, monkeypatch,
):
    """Coarse-grained end-to-end verification across all 6 audited read surfaces,
    closed-form variance inversion suppression, P14 restricted mitigated_by, and
    internal pressure exclusion — both filtered and unfiltered (visible_ids=None)."""
    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # ── Build realistic subgraph with public + restricted claims ──────
        s_pub = _claim(
            sdk,
            "Public consensus audit verifies quantumledger cluster finality",
            alpha=10.0, beta=1.0,
        )
        # C_both: supported by public S, contradicted by BOTH 2-hop R_op and 1-hop R_dir
        c_both = _claim(
            sdk,
            "Quantumledger settlement finality holds across regional clusters",
            alpha=4.0, beta=1.0,
        )
        # C_op: supported by public S, contradicted ONLY by 2-hop operator R_op
        c_op = _claim(
            sdk,
            "Quantumledger epoch checkpoints complete without rollbacks",
            alpha=4.0, beta=1.0,
        )
        # C_dir: supported by public S, contradicted ONLY by direct 1-hop R_dir
        c_dir = _claim(
            sdk,
            "Quantumledger failover preserves strict quorum consistency",
            alpha=4.0, beta=1.0,
        )
        # C_mixed: has BOTH a public visible NAND (p_vis) AND a hidden NAND (r_op)
        c_mixed = _claim(
            sdk,
            "Quantumledger cross-zone replication latency stays under 50ms",
            alpha=4.0, beta=1.0,
        )
        p_vis = _claim(
            sdk,
            "Public benchmark shows quantumledger cross-zone spikes over 90ms",
            alpha=10.0, beta=1.0,
        )
        # C_mod: supported by public S via an operator with a RESTRICTED P14 modifier
        c_mod = _claim(
            sdk,
            "Quantumledger storage tier achieves zero-copy durability",
            alpha=4.0, beta=1.0,
        )

        # Restricted attackers (excluded from caller_visible)
        r_op = _claim(
            sdk,
            "Classified incident reveals Byzantine deadlock splitbrain vulnerability",
            alpha=10.0, beta=1.0,
        )
        r_dir = _claim(
            sdk,
            "Restricted postmortem documents catastrophic quorumdiverge crash",
            alpha=10.0, beta=1.0,
        )

        # Wire public 2-hop IMPL supports from S
        sdk._create_operator("IMPL", s_pub, [c_both], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_op], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_dir], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_mixed], direction="->")
        op_mod = sdk._create_operator("IMPL", s_pub, [c_mod], direction="->")["id"]

        # Attach restricted P14 relevance modifier onto public operator op_mod
        mod_res = sdk._mitigate_operator(
            op_mod,
            "Classified hardware erratum lowers durability relevance",
            charge="decrease",
            magnitude="strong",
        )
        m_restricted = mod_res["id"]
        sdk._set_point_baseline(m_restricted, 10.0, 1.0)

        # Wire restricted 2-hop NANDs and direct 1-hop NANDs + one visible NAND
        sdk._create_operator("NAND", r_op, [c_both], direction="->")
        sdk._create_direct_edge("NAND", r_dir, c_both, direction="->")
        sdk._create_operator("NAND", r_op, [c_op], direction="->")
        sdk._create_direct_edge("NAND", r_dir, c_dir, direction="->")
        sdk._create_operator("NAND", p_vis, [c_mixed], direction="->")
        sdk._create_operator("NAND", r_op, [c_mixed], direction="->")

        _run_v347_ep(sdk)

        proj = sdk._get_proj()
        g = proj.g

        # Confirm preconditions: EP persisted ep_conflict >= 0.5 and non-zero pressures
        for cid in (c_both, c_op, c_dir, c_mixed):
            row = g.ro_query(
                "MATCH (n:Point {id:$id}) "
                "RETURN n.ep_conflict, n.ep_support_pressure, n.ep_attack_pressure",
                params={"id": cid},
            ).result_set[0]
            assert float(row[0]) >= 0.5, f"expected ep_conflict >= 0.5 on {cid}, got {row}"
            assert float(row[1]) > 0.0 and float(row[2]) > 0.0

        # Caller can see all public claims, CANNOT see r_op, r_dir, or m_restricted
        caller_visible = frozenset({s_pub, c_both, c_op, c_dir, c_mixed, p_vis, c_mod})
        hidden_only_targets = (c_both, c_op, c_dir)

        # ── Surface 1: tortoise/why.py ────────────────────────────────────
        unfiltered_blocks = assemble_why_blocks(proj, [*hidden_only_targets, c_mod, s_pub])
        for cid in hidden_only_targets:
            blk = unfiltered_blocks[cid]
            assert blk["ep"]["contested"] is True
            assert blk["ep"]["conflict"] >= 0.5
            assert "variance" in blk["ep"]
            assert blk["conflicts"]["contested"] is True
            assert len(blk["conflicts"]["nands"]) >= 1

        filtered_blocks = assemble_why_blocks(
            proj,
            [*hidden_only_targets, c_mod, s_pub],
            visible_ids=caller_visible,
        )
        for cid in hidden_only_targets:
            blk = filtered_blocks[cid]
            ep_blk = blk["ep"]
            assert ep_blk["confidence_mean"] == unfiltered_blocks[cid]["ep"]["confidence_mean"]
            assert ep_blk["contested"] is False
            assert "conflict" not in ep_blk
            assert "variance" not in ep_blk
            assert "alpha" not in ep_blk
            assert "beta" not in ep_blk
            assert "conflicts" not in blk
            # Public supporter S remains visible
            assert [s["point_id"] for s in blk["support_chain"]] == [s_pub]
            # NOTE (#16596 F6): the old `_assert_no_pressure_keys(blk)` here was
            # a dead assertion — the why-block ep dict is built from a fixed
            # key set that never carried pressure props pre-fix either.
            # Raw-payload pressure stripping is asserted on the real raw-property
            # surfaces below.

        # P14 restricted mitigated_by: modifier text redacted & variance suppressed on c_mod
        c_mod_blk = filtered_blocks[c_mod]
        assert "variance" not in c_mod_blk["ep"]
        assert c_mod_blk["support_chain"][0]["mitigation"] is None
        # Fully visible node S retains its variance
        assert "variance" in filtered_blocks[s_pub]["ep"]

        # enrich_items / project_item: warnings:["contested"] & item["ep"] suppression
        unfiltered_ann = annotate_ep_batch(g, list(hidden_only_targets))
        raw_items = [
            {"id": cid, "content": "claim", "ep": asdict(unfiltered_ann[cid])}
            for cid in hidden_only_targets
        ]
        enriched_unfiltered = enrich_items(proj, raw_items)
        for item in enriched_unfiltered:
            assert item.get("warnings") == ["contested"]
            assert item["conflicts"]["contested"] is True

        enriched_filtered = enrich_items(proj, raw_items, visible_ids=caller_visible)
        for item in enriched_filtered:
            assert "warnings" not in item
            assert "conflicts" not in item
            assert item["ep"]["contested"] is False
            assert "variance" not in item["ep"]
            assert "conflict" not in item["ep"]
            # NOTE (#16596 F6): old `_assert_no_pressure_keys(item)` removed —
            # enrich_items projects from a fixed ep key set that never carried
            # the pressure props; no mutant could redden it.

        # ── Surface 2a: search_engine.annotate_ep_batch ───────────────────
        for cid in hidden_only_targets:
            bd_u = unfiltered_ann[cid]
            assert bd_u.contested is True
            assert bd_u.evidence.nand_count >= 1
            assert bd_u.contention > 0.0
            assert bd_u.variance is not None and bd_u.variance >= 0.0

        filtered_ann = annotate_ep_batch(
            g, [*hidden_only_targets, c_mod, s_pub], visible_ids=caller_visible,
        )
        for cid in hidden_only_targets:
            bd_f = filtered_ann[cid]
            assert bd_f.confidence_mean == unfiltered_ann[cid].confidence_mean
            assert bd_f.contested is False
            assert bd_f.evidence.impl_count == 1  # 2-hop public S IMPL recognized!
            assert bd_f.evidence.nand_count == 0  # both 1-hop & 2-hop hidden NANDs excluded!
            assert bd_f.contention == 0.0
            assert bd_f.variance is None
            # SearchResult wire dict omits suppressed variance
            wire_ep = SearchResult(
                id=cid, content="x", point_kind="statement", ep=bd_f,
            ).to_dict()["ep"]
            assert "variance" not in wire_ep
            assert wire_ep["contested"] is False
            # NOTE (#16596 F6): old `_assert_no_pressure_keys(wire_ep)` removed
            # — EpBreakdown has no pressure fields, so no mutant could reach it.
        assert filtered_ann[c_mod].variance is None
        assert filtered_ann[s_pub].variance is not None

        # ── Surface 2b: volunteer.py finalist admission ───────────────────
        # Set min_confidence above c_op's mean so c_op can ONLY be admitted via is_cont/dispute
        c_op_mean = unfiltered_ann[c_op].confidence_mean
        high_floor = min(0.99, (c_op_mean or 0.5) + 0.15)
        stub_hit = {
            "id": c_op,
            "content": "Quantumledger epoch checkpoints complete without rollbacks",
            "point_kind": "statement",
            "status": "live",
            "similarity": 0.9,
            "ep": asdict(unfiltered_ann[c_op]),
        }

        def _stub_search(_query, entity_type="point", **_kw):
            return [dict(stub_hit)] if entity_type == "point" else []

        window = [{
            "role": "user",
            "content": "Should we rely on quantumledger epoch checkpoints without rollbacks?",
        }]
        vol_unfiltered = run_volunteer_pipeline(
            proj, window, min_confidence=high_floor, _search_fn=_stub_search,
        )
        assert any(p["id"] == c_op for p in vol_unfiltered["pointers"])

        vol_filtered = run_volunteer_pipeline(
            proj, window, min_confidence=high_floor,
            visible_ids=caller_visible, _search_fn=_stub_search,
        )
        assert vol_filtered["pointers"] == []

        # ── Surface 3: ranking.resolve_contested_relevance ────────────────
        op_probe_query = "Byzantine deadlock splitbrain vulnerability"
        dir_probe_query = "catastrophic quorumdiverge crash"
        assert resolve_contested_relevance(
            proj, [c_op], op_probe_query,
        ).get(c_op) == pytest.approx(W4_CONTESTED_BOOST)
        assert resolve_contested_relevance(
            proj, [c_dir], dir_probe_query,
        ).get(c_dir) == pytest.approx(W4_CONTESTED_BOOST)

        assert resolve_contested_relevance(
            proj, [c_op, c_both], op_probe_query, visible_ids=caller_visible,
        ) == {}
        assert resolve_contested_relevance(
            proj, [c_dir, c_both], dir_probe_query, visible_ids=caller_visible,
        ) == {}

        # ── Surface 4: ep.get_contested_claims ────────────────────────────
        ep_engine = sdk._get_ep()
        unfiltered_contested = {r["id"]: r for r in ep_engine.get_contested_claims()}
        for cid in (*hidden_only_targets, c_mixed):
            assert cid in unfiltered_contested
            assert {"alpha", "beta", "variance"} <= set(unfiltered_contested[cid])

        filtered_contested = {
            r["id"]: r for r in ep_engine.get_contested_claims(visible_ids=caller_visible)
        }
        # Claims with ONLY hidden NANDs must NOT surface
        for cid in hidden_only_targets:
            assert cid not in filtered_contested
        # Claim with a visible NAND + hidden NAND surfaces WITHOUT raw alpha/beta/variance
        assert c_mixed in filtered_contested
        for secret_k in ("alpha", "beta", "variance"):
            assert secret_k not in filtered_contested[c_mixed]

        # ── Surface 5: sdk._get_confidence & mcp tortoise_get_confidence ──
        conf_unfiltered = sdk._get_confidence(c_both, require_calibration=False)
        assert {"mean", "variance", "alpha", "beta", "effective_n"} <= set(conf_unfiltered)

        conf_filtered = sdk._get_confidence(
            c_both, require_calibration=False, visible_ids=caller_visible,
        )
        assert conf_filtered == {"mean": conf_unfiltered["mean"]}
        assert "alpha" not in conf_filtered
        assert "beta" not in conf_filtered
        assert "variance" not in conf_filtered
        assert "effective_n" not in conf_filtered

        # Also verify P14 hidden modifier suppresses alpha/beta/variance/effective_n
        conf_mod_filtered = sdk._get_confidence(
            c_mod, require_calibration=False, visible_ids=caller_visible,
        )
        assert set(conf_mod_filtered.keys()) == {"mean"}

        # Fully visible claim S retains full distribution
        conf_s_filtered = sdk._get_confidence(
            s_pub, require_calibration=False, visible_ids=caller_visible,
        )
        assert {"mean", "variance", "alpha", "beta", "effective_n"} <= set(conf_s_filtered)

        # #16596 F2: a hidden target claim id itself must never return a
        # distribution just because its peers are visible (r_op has visible
        # outgoing edges to visible claims and no hidden incident peers).
        conf_hidden_target = sdk._get_confidence(
            r_op, require_calibration=False, visible_ids=caller_visible,
        )
        assert set(conf_hidden_target.keys()) == {"mean"}

        # Ambient ep_visibility_scope works through MCP tools without signature changes
        from tortoise import mcp_server

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        _mode_tok = mcp_server._transport_mode.set("stdio")
        try:
            with ep_visibility_scope(caller_visible):
                mcp_conf = mcp_server.tortoise_get_confidence(
                    c_both, require_calibration=False,
                )
                mcp_hidden_conf = mcp_server.tortoise_get_confidence(
                    r_op, require_calibration=False,
                )
            assert mcp_conf == {"mean": conf_unfiltered["mean"]}
            assert set(mcp_hidden_conf.keys()) == {"mean"}

            # ── Surface 6: topic_summarize / tortoise_topic_summarize ─────
            ts_unfiltered = sdk._topic_summarize("quantumledger")
            unfiltered_ts_contested = {c["id"] for c in ts_unfiltered["contested"]}
            assert c_both in unfiltered_ts_contested or c_op in unfiltered_ts_contested

            ts_filtered = sdk._topic_summarize("quantumledger", visible_ids=caller_visible)
            for cid in hidden_only_targets:
                assert cid not in {c["id"] for c in ts_filtered["contested"]}
                assert all(
                    cid not in (dp["point_a"], dp["point_b"])
                    for dp in ts_filtered["disputed_pairs"]
                )
            # Restricted nodes never appear anywhere in topic summary
            ts_dumped = json.dumps(ts_filtered)
            assert r_op not in ts_dumped
            assert r_dir not in ts_dumped
            for bucket in (ts_filtered["significant"], ts_filtered["contested"]):
                for entry in bucket:
                    if entry["id"] in (*hidden_only_targets, c_mixed, c_mod):
                        assert "variance" not in entry

            with ep_visibility_scope(caller_visible):
                mcp_ts = mcp_server.tortoise_topic_summarize("quantumledger")
            for cid in hidden_only_targets:
                assert cid not in {c["id"] for c in mcp_ts["contested"]}
            assert r_op not in json.dumps(mcp_ts)
            assert r_dir not in json.dumps(mcp_ts)

            # ── Internal pressure fields never exposed on read/export APIs ─
            # Unfiltered callers still never see the internal pressure props.
            _assert_no_pressure_keys(sdk.get_entity(c_both))
            served_sink: dict = {}
            _assert_no_pressure_keys(sdk._get_point(c_both, served_out=served_sink))
            _assert_no_pressure_keys(mcp_server.tortoise_get_point(c_both))
            _assert_no_pressure_keys(sdk._paginated_query(limit=20))

            # #16596 F1: under an active visibility scope, every raw-property
            # read surface must also strip ep_conflict and the posterior/prior
            # (alpha, beta) operands — not only the pressure accumulators.
            with ep_visibility_scope(caller_visible):
                ent_props = sdk.get_entity(c_both)
                _assert_no_pressure_keys(ent_props)
                _assert_no_ep_accumulator_keys(ent_props)
                assert "confidence" in ent_props  # shared mean retained
                served_sink = {}
                pt_props = sdk._get_point(c_both, served_out=served_sink)
                _assert_no_pressure_keys(pt_props)
                _assert_no_ep_accumulator_keys(pt_props)
                mcp_props = mcp_server.tortoise_get_point(c_both)
                _assert_no_pressure_keys(mcp_props)
                _assert_no_ep_accumulator_keys(mcp_props)
                page = sdk._paginated_query(limit=20)
                _assert_no_pressure_keys(page)
                _assert_no_ep_accumulator_keys(page)
                page_ids = {r.get("id") for r in page["results"]}
                assert page_ids <= caller_visible
                assert r_op not in page_ids
                assert page["total"] == len(page["results"])
                assert page["hasMore"] is False
        finally:
            mcp_server._transport_mode.reset(_mode_tok)

        # Portable exports (JSON-LD & Turtle-star) strip pressure fields
        raw_props = dict(
            g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": c_both},
            ).result_set[0][0]
        )
        assert "ep_support_pressure" in raw_props and "ep_attack_pressure" in raw_props
        snapshot = {
            "nodes": [{"id": 1, "labels": ["Point"], "props": raw_props}],
            "edges": [],
        }
        jsonld_out = serialize_jsonld(snapshot)
        _assert_no_pressure_keys(jsonld_out)
        ttl_out = serialize_turtle_star(snapshot)
        assert "ep_support_pressure" not in ttl_out
        assert "ep_attack_pressure" not in ttl_out
        assert "epSupportPressure" not in ttl_out
        assert "epAttackPressure" not in ttl_out
        # #16596 F1: exports under an active visibility scope also omit the
        # conflict oracle and posterior/prior operands. The JSON-LD `@context`
        # is a static vocabulary map (it names every predicate regardless of
        # data), so grade the @graph documents only.
        assert "ep_conflict" in raw_props
        assert "posterior_alpha" in raw_props and "posterior_beta" in raw_props
        jsonld_unfiltered = json.dumps({
            k: v for k, v in json.loads(jsonld_out).items() if k != "@context"
        })
        assert "ep_conflict" in jsonld_unfiltered
        assert (
            "posteriorAlpha" in jsonld_unfiltered
            or "posterior_alpha" in jsonld_unfiltered
        )
        with ep_visibility_scope(caller_visible):
            jsonld_vis = serialize_jsonld(snapshot)
            ttl_vis = serialize_turtle_star(snapshot)
        _assert_no_pressure_keys(jsonld_vis)
        _assert_no_ep_accumulator_keys({
            k: v for k, v in json.loads(jsonld_vis).items() if k != "@context"
        })
        _assert_no_pressure_keys(ttl_vis)
        _assert_no_ep_accumulator_keys(ttl_vis)
    finally:
        sdk.close()


def test_16596_f3_outgoing_visible_nand_does_not_admit_hidden_conflict(tmp_path, monkeypatch):
    """#16596 F3/F4: a visible claim whose ONLY incoming NANDs are hidden must
    not become 'contested' merely because it has an outgoing visible NAND to a
    visible target; and GapsRanker must gate contested/variance/incoming counts
    on caller-visible edges."""
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_f3.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        att = _claim(
            sdk, "Visible target contradicted only by a hidden claim",
        )
        other = _claim(
            sdk, "Another visible claim attacked by the visible target",
        )
        supp = _claim(sdk, "Visible supporter of the target")
        neutral = _claim(sdk, "Visible wide-posterior claim with no NANDs")
        hidden_att = _claim(sdk, "Hidden restricted attacker")
        # Visible IMPL support so the target carries both positive and negative
        # tilt (a conflict is min(pos_tilt, neg_tilt)), and a hidden INCOMING
        # NAND is the only counter-evidence into att.
        sdk._create_operator("IMPL", supp, [att], direction="->")
        sdk._create_operator("NAND", hidden_att, [att], direction="->")
        # att's own OUTGOING visible NAND into other (the old undirected match
        # wrongly counted this as att having a visible conflict).
        sdk._create_direct_edge("NAND", att, other, direction="->")
        proj = sdk._get_proj()
        # Deterministically persist posteriors so the test exercises the read
        # surfaces (not EP convergence): att/other have variance .05 > .04 and
        # ep_conflict .6 >= .5; hidden_att is restricted.
        for pid, ep_conf in (
            (att, 0.6), (other, 0.6), (supp, 0.0), (neutral, 0.0),
            (hidden_att, 0.6),
        ):
            sdk._set_point_baseline(pid, 2.0, 2.0)
            sdk._update_entity_any(
                pid,
                posterior_alpha=2.0,
                posterior_beta=2.0,
                confidence=0.5,
                ep_conflict=ep_conf,
                ep_support_pressure=0.7,
                ep_attack_pressure=0.4,
            )

        vis = frozenset({att, other, supp, neutral})
        ep_engine = sdk._get_ep()

        unfiltered = {r["id"] for r in ep_engine.get_contested_claims()}
        assert att in unfiltered, "fixture precondition: att globally contested"
        filtered = {r["id"] for r in ep_engine.get_contested_claims(visible_ids=vis)}
        assert att not in filtered, (
            "outgoing visible NAND must not admit a claim whose incoming NAND is hidden"
        )

        from tortoise.ranking import GapsRanker

        unfiltered_gap = {
            r["id"]: r["gaps_ranking"]
            for r in GapsRanker(proj).rerank(
                [{"id": att}, {"id": other}, {"id": neutral}]
            )
        }
        assert "variance" in unfiltered_gap[att]
        assert unfiltered_gap[att]["contested"] is True
        assert unfiltered_gap[att]["incoming_nand"] >= 1
        assert unfiltered_gap[neutral]["contested"] is True

        filtered_gap = {
            r["id"]: r["gaps_ranking"]
            for r in GapsRanker(proj).rerank(
                [{"id": att}, {"id": other}, {"id": neutral}],
                visible_ids=vis,
            )
        }
        assert filtered_gap[att]["incoming_nand"] == 0
        assert filtered_gap[att]["incoming_impl"] == 1  # visible supporter kept
        assert "variance" not in filtered_gap[att]
        assert filtered_gap[att].get("contested") is not True
        # other has a visible incoming NAND from att: contested with variance
        assert filtered_gap[other]["incoming_nand"] == 1
        assert filtered_gap[other]["contested"] is True
        assert "variance" in filtered_gap[other]
        # neutral has a wide posterior and NO visible NAND: contested is gated
        # off by the visible-NAND predicate while variance is still emitted.
        assert filtered_gap[neutral]["contested"] is False
        assert "variance" in filtered_gap[neutral]

        # Ambient ep_visibility_scope reaches GapsRanker / recall_gaps.
        with ep_visibility_scope(vis):
            ambient_gap = {
                r["id"]: r["gaps_ranking"]
                for r in GapsRanker(proj).rerank([{"id": att}])
            }
            recall_rows = {
                r["id"]: r["gaps_ranking"]
                for r in sdk._recall_gaps(
                    kind="statement", limit=50, min_load=0, max_support=10,
                )
            }
        assert "variance" not in ambient_gap[att]
        assert ambient_gap[att]["incoming_nand"] == 0
        assert "variance" not in recall_rows[att]
        assert recall_rows[att]["incoming_nand"] == 0
    finally:
        sdk.close()


def test_16596_f5_visibility_fails_closed_on_query_error(tmp_path, monkeypatch):
    """#16596 F5: an unreadable visibility probe must suppress statistics, not
    treat the failure as 'no hidden evidence'."""
    from tortoise import ep_visibility

    class _NoRoQuery:
        pass

    bad = _NoRoQuery()
    vis = frozenset({"a"})
    assert ep_visibility.claims_with_hidden_incident_edges(bad, ["a"], vis) == {"a"}
    impl, nand, hidden = ep_visibility.visible_point_evidence_counts(bad, ["a"], vis)
    assert hidden == {"a"}
    assert impl == {"a": 0} and nand == {"a": 0}
    # claims_with_visible_nands is not asserted here: it returned set() on an
    # unreadable graph before this PR too, so no revert-only mutant of the
    # fail-closed change can redden it (F7). The two rows above carry F5.

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_f5.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        target = _claim(
            sdk, "Visible claim contradicted by hidden claim",
            alpha=4.0, beta=1.0,
        )
        attacker = _claim(sdk, "Hidden attacker", alpha=10.0, beta=1.0)
        sdk._create_operator("NAND", attacker, [target], direction="->")
        _run_v347_ep(sdk)
        proj = sdk._get_proj()
        scope_ids = frozenset({target})

        full_conf = sdk._get_confidence(target, require_calibration=False)
        assert {"mean", "variance", "alpha", "beta", "effective_n"} <= set(full_conf)

        def _boom(*_a, **_kw):
            raise RuntimeError("simulated visibility read failure")

        monkeypatch.setattr(ep_visibility, "_graph_ro_query", _boom)

        # compute_confidence fails closed: distribution suppressed.
        conf_failed = sdk._get_confidence(
            target, require_calibration=False, visible_ids=scope_ids,
        )
        assert set(conf_failed.keys()) == {"mean"}

        # annotate_ep_batch fails closed: variance suppressed.
        ann = annotate_ep_batch(proj.g, [target], visible_ids=scope_ids)
        assert ann[target].variance is None
    finally:
        sdk.close()


def test_16596_p1_tradeoff_hidden_mitigation_redacted_and_variance_suppressed(
    tmp_path, monkeypatch,
):
    """#16596 P1: a restricted P14 `mitigated_by` modifier on a tradeoff
    operator must be redacted (`tradeoffs[].mitigation is None`) under
    `visible_ids` while present when unfiltered, and must suppress variance
    on the decision point via `claims_with_hidden_incident_edges`."""
    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_p1.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        dec = sdk._create_point("decision", "Choose storage engine for ledger", dedup=False)["id"]
        opt1 = sdk._create_point("option", "Option Alpha custom WAL", dedup=False)["id"]
        opt2 = sdk._create_point("option", "Option Beta standard B-tree", dedup=False)["id"]
        for pid, a, b in ((dec, 4.0, 2.0), (opt1, 5.0, 2.0), (opt2, 3.0, 2.0)):
            sdk._set_point_baseline(pid, a, b)
            sdk._update_entity_any(
                pid, posterior_alpha=a, posterior_beta=b, confidence=a / (a + b),
            )

        op1 = sdk._create_operator("IMPL", dec, [opt1])["id"]
        op2 = sdk._create_operator("IMPL", dec, [opt2])["id"]
        m_secret = sdk._mitigate_operator(
            op1, "Classified vendor embargo blocks option alpha",
        )["id"]
        m_pub = sdk._mitigate_operator(
            op2, "Public staged rollout guardrail",
        )["id"]

        proj = sdk._get_proj()
        vis = frozenset({dec, opt1, opt2, m_pub})

        # Unfiltered: both mitigations and decision variance are surfaced.
        unfiltered = assemble_why_blocks(proj, [dec])[dec]
        unfiltered_by_opt = {t["point_id"]: t for t in unfiltered["tradeoffs"]}
        assert unfiltered_by_opt[opt1]["mitigation"] == "Classified vendor embargo blocks option alpha"
        assert unfiltered_by_opt[opt2]["mitigation"] == "Public staged rollout guardrail"
        assert "variance" in unfiltered["ep"]

        # Filtered: hidden modifier is redacted on opt1 while public modifier survives on opt2.
        filtered = assemble_why_blocks(proj, [dec], visible_ids=vis)[dec]
        filtered_by_opt = {t["point_id"]: t for t in filtered["tradeoffs"]}
        assert filtered_by_opt[opt1]["mitigation"] is None
        assert filtered_by_opt[opt2]["mitigation"] == "Public staged rollout guardrail"
        assert "Classified vendor embargo" not in json.dumps(filtered)
        assert "variance" not in filtered["ep"]

        # Enriched recall projection also redacts the restricted tradeoff mitigation.
        enriched = enrich_items(
            proj, [{"id": dec, "content": "Choose storage engine for ledger"}],
            visible_ids=vis,
        )[0]
        enriched_by_opt = {t["point_id"]: t for t in enriched["tradeoffs"]}
        assert enriched_by_opt[opt1]["mitigation"] is None
        assert enriched_by_opt[opt2]["mitigation"] == "Public staged rollout guardrail"
        assert "Classified vendor embargo" not in json.dumps(enriched)
        assert m_secret not in json.dumps(enriched)
    finally:
        sdk.close()


def test_16596_p2_ranker_degree_and_load_do_not_leak_hidden_edges(
    tmp_path, monkeypatch,
):
    """#16596 P2: hidden IMPL/NAND edges must not inflate StateRanker
    degree/centrality_norm/final_score, GraphRanker graph_boost/final_score,
    or GapsRanker outgoing_impl/outgoing_nand/load/score under `visible_ids`."""
    from tortoise.ranking import GapsRanker, GraphRanker, StateRanker

    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_p2.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # Twin visible claims with identical posteriors, similarities, and visible edges.
        a_clean = _claim(sdk, "Twin claim alpha with only visible edges")
        b_hidden = _claim(sdk, "Twin claim beta with extra hidden edges")
        s_vis = _claim(sdk, "Visible supporter shared by both twins")
        t_vis = _claim(sdk, "Visible downstream claim shared by both twins")

        # Hidden peers excluded from caller visibility.
        h_nand_in = _claim(sdk, "Hidden incoming NAND attacker on beta")
        h_impl_op = _claim(sdk, "Hidden outgoing operator IMPL target of beta")
        h_impl_dir = _claim(sdk, "Hidden outgoing direct IMPL target of beta")
        h_nand_dir = _claim(sdk, "Hidden outgoing direct NAND target of beta")

        # Identical visible topology on both twins: 1 visible incoming op IMPL + 1 visible outgoing op IMPL.
        sdk._create_operator("IMPL", s_vis, [a_clean], direction="->")
        sdk._create_operator("IMPL", a_clean, [t_vis], direction="->")
        sdk._create_operator("IMPL", s_vis, [b_hidden], direction="->")
        sdk._create_operator("IMPL", b_hidden, [t_vis], direction="->")

        # Extra hidden edges ONLY on b_hidden (both operator and direct, incoming and outgoing).
        sdk._create_operator("NAND", h_nand_in, [b_hidden], direction="->")
        sdk._create_operator("IMPL", b_hidden, [h_impl_op], direction="->")
        sdk._create_direct_edge("IMPL", b_hidden, h_impl_dir, direction="->")
        sdk._create_direct_edge("NAND", b_hidden, h_nand_dir, direction="->")

        for pid in (a_clean, b_hidden, s_vis, t_vis, h_nand_in, h_impl_op, h_impl_dir, h_nand_dir):
            sdk._set_point_baseline(pid, 4.0, 1.0)
            sdk._update_entity_any(
                pid, posterior_alpha=4.0, posterior_beta=1.0, confidence=0.8,
            )

        proj = sdk._get_proj()
        vis = frozenset({a_clean, b_hidden, s_vis, t_vis})
        items = [
            {"id": a_clean, "similarity": 0.8, "entity_type": "point"},
            {"id": b_hidden, "similarity": 0.8, "entity_type": "point"},
        ]

        # ── StateRanker ───────────────────────────────────────────────────
        sr = StateRanker(proj)
        sr_unfiltered = {r["id"]: r["recall_ranking"] for r in sr.rerank(items)}
        assert sr_unfiltered[b_hidden]["degree"] > sr_unfiltered[a_clean]["degree"]
        assert sr_unfiltered[b_hidden]["final_score"] > sr_unfiltered[a_clean]["final_score"]

        sr_filtered = {r["id"]: r["recall_ranking"] for r in sr.rerank(items, visible_ids=vis)}
        assert sr_filtered[b_hidden]["degree"] == sr_filtered[a_clean]["degree"] == 2
        assert sr_filtered[b_hidden]["centrality_norm"] == sr_filtered[a_clean]["centrality_norm"] == 0.0
        assert sr_filtered[b_hidden]["final_score"] == sr_filtered[a_clean]["final_score"]

        with ep_visibility_scope(vis):
            sr_ambient = {r["id"]: r["recall_ranking"] for r in sr.rerank(items)}
            sr_sigs = sr._fetch_point_signals([a_clean, b_hidden])
        assert sr_ambient[b_hidden]["degree"] == sr_ambient[a_clean]["degree"] == 2
        assert sr_sigs[b_hidden]["degree"] == sr_sigs[a_clean]["degree"] == 2

        # ── GraphRanker ───────────────────────────────────────────────────
        gr = GraphRanker(proj)
        gr_unfiltered = {r["id"]: r["graph_ranking"] for r in gr.rerank(items)}
        assert gr_unfiltered[b_hidden]["graph_boost"] > gr_unfiltered[a_clean]["graph_boost"]
        assert gr_unfiltered[b_hidden]["final_score"] > gr_unfiltered[a_clean]["final_score"]

        gr_filtered = {r["id"]: r["graph_ranking"] for r in gr.rerank(items, visible_ids=vis)}
        assert gr_filtered[b_hidden]["graph_boost"] == gr_filtered[a_clean]["graph_boost"]
        assert gr_filtered[b_hidden]["final_score"] == gr_filtered[a_clean]["final_score"]

        with ep_visibility_scope(vis):
            gr_ambient = {r["id"]: r["graph_ranking"] for r in gr.rerank(items)}
            gr_sigs = gr._fetch_point_signals([a_clean, b_hidden])
        assert gr_ambient[b_hidden]["graph_boost"] == gr_ambient[a_clean]["graph_boost"]
        assert gr_sigs[b_hidden]["degree"] == gr_sigs[a_clean]["degree"] == 2

        # ── GapsRanker ────────────────────────────────────────────────────
        gap = GapsRanker(proj)
        gap_unfiltered = {r["id"]: r["gaps_ranking"] for r in gap.rerank(items)}
        assert gap_unfiltered[b_hidden]["outgoing_impl"] > gap_unfiltered[a_clean]["outgoing_impl"]
        assert gap_unfiltered[b_hidden]["outgoing_nand"] > gap_unfiltered[a_clean]["outgoing_nand"]
        assert gap_unfiltered[b_hidden]["load"] > gap_unfiltered[a_clean]["load"]
        assert gap_unfiltered[b_hidden]["score"] > gap_unfiltered[a_clean]["score"]

        gap_filtered = {r["id"]: r["gaps_ranking"] for r in gap.rerank(items, visible_ids=vis)}
        assert gap_filtered[b_hidden]["outgoing_impl"] == gap_filtered[a_clean]["outgoing_impl"] == 1
        assert gap_filtered[b_hidden]["outgoing_nand"] == gap_filtered[a_clean]["outgoing_nand"] == 0
        assert gap_filtered[b_hidden]["load"] == gap_filtered[a_clean]["load"] == 1
        assert gap_filtered[b_hidden]["score"] == gap_filtered[a_clean]["score"]

        with ep_visibility_scope(vis):
            gap_ambient = {r["id"]: r["gaps_ranking"] for r in gap.rerank(items)}
            gap_load = gap._fetch_load_signals([a_clean, b_hidden])
        assert gap_ambient[b_hidden]["load"] == gap_ambient[a_clean]["load"] == 1
        assert gap_ambient[b_hidden]["score"] == gap_ambient[a_clean]["score"]
        assert gap_load[b_hidden] == gap_load[a_clean] == {"outgoing_impl": 1, "outgoing_nand": 0}
    finally:
        sdk.close()


def test_16596_p3_legacy_operator_without_input_edges_triggers_suppression(
    tmp_path, monkeypatch,
):
    """#16596 P3: a legacy/raw-written operator lacking `:INPUT` mirrors that
    connects an invisible peer via `(op)-[:IMPL|NAND]->(peer)` must still
    trigger hidden-edge suppression (and never pass as a visible NAND), while
    a legacy operator connecting a visible peer stays counted."""
    from tortoise import ep_visibility

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_p3.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        t_hidden_peer = _claim(
            sdk, "Visible target linked to hidden peer via legacy operator",
            alpha=4.0, beta=1.0,
        )
        t_vis_peer = _claim(
            sdk, "Visible target linked to visible peer via legacy operator",
            alpha=4.0, beta=1.0,
        )
        hidden_peer = _claim(
            sdk, "Hidden peer attached via legacy operator without INPUT",
            alpha=10.0, beta=1.0,
        )
        vis_peer = _claim(
            sdk, "Visible peer attached via legacy operator without INPUT",
            alpha=10.0, beta=1.0,
        )

        proj = sdk._get_proj()
        g = proj.g

        # Raw/legacy operators: ONLY outgoing `(op)-[:IMPL|NAND]->(claim)` edges,
        # ZERO `:INPUT` mirror edges — exactly the shape EP factor extraction reads.
        g._query(
            "MATCH (src:Point {id:$src}), (tgt:Point {id:$tgt}) "
            "CREATE (op:Point {id:'op_legacy_hidden_nand', is_operator:true, "
            "  op_type:'NAND', status:'live', direction:'bidirectional'}) "
            "CREATE (op)-[:NAND {idx:0}]->(src) "
            "CREATE (op)-[:NAND {idx:1}]->(tgt)",
            params={"src": hidden_peer, "tgt": t_hidden_peer},
        )
        g._query(
            "MATCH (src:Point {id:$src}), (tgt:Point {id:$tgt}) "
            "CREATE (op:Point {id:'op_legacy_vis_impl', is_operator:true, "
            "  op_type:'IMPL', status:'live', direction:'bidirectional'}) "
            "CREATE (op)-[:IMPL {idx:0}]->(src) "
            "CREATE (op)-[:IMPL {idx:1}]->(tgt)",
            params={"src": vis_peer, "tgt": t_vis_peer},
        )
        # Verify precondition: zero :INPUT edges on these legacy operators.
        input_cnt = g.ro_query(
            "MATCH ()-[r:INPUT]->(op:Point) "
            "WHERE op.id IN ['op_legacy_hidden_nand', 'op_legacy_vis_impl'] "
            "RETURN count(r)"
        ).result_set[0][0]
        assert input_cnt == 0

        _run_v347_ep(sdk)

        vis = frozenset({t_hidden_peer, t_vis_peer, vis_peer})

        assert ep_visibility.claims_with_hidden_incident_edges(
            g, [t_hidden_peer, t_vis_peer], vis,
        ) == {t_hidden_peer}
        assert ep_visibility.claims_with_visible_nands(
            g, [t_hidden_peer], vis,
        ) == set()

        impl_c, nand_c, hidden_c = ep_visibility.visible_point_evidence_counts(
            g, [t_hidden_peer, t_vis_peer], vis,
        )
        assert impl_c[t_vis_peer] == 1
        assert nand_c[t_hidden_peer] == 0
        assert t_hidden_peer in hidden_c
        assert t_vis_peer not in hidden_c

        # End-to-end read surfaces suppress hidden distribution & conflict.
        ann = annotate_ep_batch(g, [t_hidden_peer, t_vis_peer], visible_ids=vis)
        assert ann[t_hidden_peer].variance is None
        assert ann[t_hidden_peer].contested is False
        assert ann[t_hidden_peer].evidence.nand_count == 0
        assert ann[t_vis_peer].variance is not None
        assert ann[t_vis_peer].evidence.impl_count == 1

        conf_hidden = sdk._get_confidence(
            t_hidden_peer, require_calibration=False, visible_ids=vis,
        )
        assert set(conf_hidden.keys()) == {"mean"}
        conf_vis = sdk._get_confidence(
            t_vis_peer, require_calibration=False, visible_ids=vis,
        )
        assert {"mean", "variance", "alpha", "beta", "effective_n"} <= set(conf_vis)
    finally:
        sdk.close()


def test_16596_review_f1_f2_f3_write_doors_why_dims_and_multitarget_nand(
    tmp_path, monkeypatch,
):
    """#16596 12:31Z review regressions (F1, F2, F3):
      - F1: write-return / retract doors (_get_point, _update_point,
        _retract_point, _update_entity_any including cache-fold-declined path)
        strip internal EP pressure always and strip ep_conflict / alpha / beta
        accumulators under an active ep_visibility_scope.
      - F2: assemble_why_blocks redacts hidden assessment judgement / reading /
        target and hidden supersession successor / superseded pointers, and
        enrich_items drops hidden items fail-closed instead of passing them
        through unchanged.
      - F3: a multi-target NAND operator from a hidden attacker over >=2
        visible sibling targets [t1, t2] must not treat visible sibling t2 as
        a visible counterargument to t1.
    """
    from types import SimpleNamespace

    from tortoise import ep_visibility

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_review_f123.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g

        # ── F1: write-return / retract doors ─────────────────────────────
        p_write = _claim(sdk, "Point exercised on update write-return doors", alpha=4.0, beta=2.0)
        p_ret_unfiltered = _claim(sdk, "Point retracted unfiltered", alpha=4.0, beta=2.0)
        p_ret_scoped = _claim(sdk, "Point retracted under visibility scope", alpha=4.0, beta=2.0)
        for pid in (p_write, p_ret_unfiltered, p_ret_scoped):
            g._query(
                "MATCH (n:Point {id:$id}) "
                "SET n.confidence = 0.62, n.posterior_alpha = 6.2, "
                "    n.posterior_beta = 3.8, n.ep_alpha = 4.0, n.ep_beta = 2.0, "
                "    n.ep_conflict = 0.72, n.ep_support_pressure = 0.81, "
                "    n.ep_attack_pressure = 0.54",
                params={"id": pid},
            )
        # Precondition: raw graph node holds all internal EP keys.
        raw_write_props = dict(
            g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": p_write},
            ).result_set[0][0]
        )
        assert {
            "ep_support_pressure", "ep_attack_pressure", "ep_conflict",
            "posterior_alpha", "posterior_beta", "ep_alpha", "ep_beta",
        } <= set(raw_write_props)

        # Unfiltered: pressure keys always stripped on every write/retract door.
        _assert_no_pressure_keys(sdk._get_point(p_write))
        _assert_no_pressure_keys(sdk._update_point(p_write, content="Updated unfiltered 1"))
        _assert_no_pressure_keys(sdk._update_entity_any(p_write, content="Updated unfiltered 2"))
        _assert_no_pressure_keys(sdk._retract_point(p_ret_unfiltered))

        # Active visibility scope: both pressure AND accumulator/conflict keys stripped.
        scope_f1 = frozenset({p_write, p_ret_scoped})
        with ep_visibility_scope(scope_f1):
            gp = sdk._get_point(p_write)
            _assert_no_pressure_keys(gp)
            _assert_no_ep_accumulator_keys(gp)
            assert "confidence" in gp

            up = sdk._update_point(p_write, content="Updated scoped 1")
            _assert_no_pressure_keys(up)
            _assert_no_ep_accumulator_keys(up)

            ue = sdk._update_entity_any(p_write, content="Updated scoped 2")
            _assert_no_pressure_keys(ue)
            _assert_no_ep_accumulator_keys(ue)

            ret = sdk._retract_point(p_ret_scoped)
            _assert_no_pressure_keys(ret)
            _assert_no_ep_accumulator_keys(ret)

        # Cache-fold-declined return path in _update_entity (_merged_e):
        # ensure even the record-merged return strips internal EP props.
        with monkeypatch.context() as mp:
            mp.setattr(
                "tortoise.sdk._published_cache_fold_denial",
                lambda: SimpleNamespace(detail="test-cache-fold-denial"),
            )
            declined_unfiltered = sdk._update_entity_any(
                p_write, content="Updated declined unfiltered",
            )
            _assert_no_pressure_keys(declined_unfiltered)
            with ep_visibility_scope(scope_f1):
                declined_scoped = sdk._update_entity_any(
                    p_write, content="Updated declined scoped",
                )
                _assert_no_pressure_keys(declined_scoped)
                _assert_no_ep_accumulator_keys(declined_scoped)

        # ── F2: assessment / supersession redaction + enrich_items drop ──
        goal_vis = _claim(sdk, "Visible goal with derived judgements", alpha=4.0, beta=2.0)
        j_vis = _claim(sdk, "Visible judgement claim", alpha=5.0, beta=1.0)
        j_hidden = _claim(sdk, "Hidden judgement claim", alpha=5.0, beta=1.0)
        rd_hidden = sdk._create_event(
            "metric_reading",
            "SECRET_READING_EVENT_TEXT",
            value=99.5,
            unit="ms",
        )["id"]
        tg_hidden = sdk._create_object("SECRET_TARGET_OBJECT_NAME")["id"]
        g._query(
            "MATCH (gv:Point {id:$gv}), (jv:Point {id:$jv}), (jh:Point {id:$jh}) "
            "SET gv.claimClass = 'derived', "
            "    jv.claimClass = 'derived', jv.judgementState = 'on_track', "
            "    jv.judgementReason = 'PUBLIC_JUDGEMENT_REASON', "
            "    jv.comparator = '<=', jv.threshold = 100.0, "
            "    jv.readingId = $rd, jv.targetId = $tg, "
            "    jv.evaluatedAt = '2026-12-17T10:00:00Z', "
            "    jh.claimClass = 'derived', jh.judgementState = 'off_track', "
            "    jh.judgementReason = 'SECRET_JUDGEMENT_REASON', "
            "    jh.comparator = '<=', jh.threshold = 50.0, "
            "    jh.readingId = $rd, jh.targetId = $tg, "
            "    jh.evaluatedAt = '2026-12-17T11:00:00Z'",
            params={
                "gv": goal_vis, "jv": j_vis, "jh": j_hidden,
                "rd": rd_hidden, "tg": tg_hidden,
            },
        )
        sdk._create_operator("IMPL", j_vis, [goal_vis], direction="->")
        sdk._create_operator("IMPL", j_hidden, [goal_vis], direction="->")

        # Supersession chain: p_old -> p_new_hidden (hidden successor)
        # and p_pred_hidden -> p_curr_vis (hidden predecessor).
        p_old = _claim(sdk, "Visible superseded claim", alpha=4.0, beta=2.0)
        p_new_hidden = _claim(sdk, "SECRET_SUCCESSOR_CONTENT", alpha=5.0, beta=1.0)
        sdk._supersede_point(p_old, p_new_hidden)

        p_pred_hidden = _claim(sdk, "SECRET_PREDECESSOR_CONTENT", alpha=4.0, beta=2.0)
        p_curr_vis = _claim(sdk, "Visible current successor", alpha=5.0, beta=1.0)
        sdk._supersede_point(p_pred_hidden, p_curr_vis)

        # Unfiltered preconditions: full assessment & supersession are present.
        unfiltered_blocks = assemble_why_blocks(proj, [goal_vis, p_old, p_curr_vis])
        assert {a["judgement_id"] for a in unfiltered_blocks[goal_vis]["assessment"]} == {
            j_vis, j_hidden,
        }
        vis_assess_unfiltered = next(
            a for a in unfiltered_blocks[goal_vis]["assessment"]
            if a["judgement_id"] == j_vis
        )
        assert vis_assess_unfiltered["reading"]["point_id"] == rd_hidden
        assert vis_assess_unfiltered["target"]["point_id"] == tg_hidden
        assert unfiltered_blocks[p_old]["supersession"]["superseded_by"]["point_id"] == p_new_hidden
        assert unfiltered_blocks[p_curr_vis]["supersession"]["supersedes"][0]["point_id"] == p_pred_hidden

        # Filtered: hidden judgement dropped; visible judgement redacts hidden
        # reading & target; hidden successor/predecessor redacted.
        vis_f2 = frozenset({goal_vis, j_vis, p_old, p_curr_vis})
        filtered_blocks = assemble_why_blocks(
            proj, [goal_vis, p_old, p_curr_vis], visible_ids=vis_f2,
        )
        assert [a["judgement_id"] for a in filtered_blocks[goal_vis]["assessment"]] == [j_vis]
        assert filtered_blocks[goal_vis]["assessment"][0]["reading"] is None
        assert filtered_blocks[goal_vis]["assessment"][0]["target"] is None
        goal_dumped = json.dumps(filtered_blocks[goal_vis], default=str)
        assert j_hidden not in goal_dumped
        assert "SECRET_JUDGEMENT_REASON" not in goal_dumped
        assert rd_hidden not in goal_dumped
        assert "SECRET_READING_EVENT_TEXT" not in goal_dumped
        assert tg_hidden not in goal_dumped
        assert "SECRET_TARGET_OBJECT_NAME" not in goal_dumped

        # When ALL judgements are hidden, the assessment key is omitted.
        only_goal_blocks = assemble_why_blocks(
            proj, [goal_vis], visible_ids=frozenset({goal_vis}),
        )
        assert "assessment" not in only_goal_blocks[goal_vis]

        # Supersession redaction (both superseded_by and supersedes + dig_deeper).
        assert filtered_blocks[p_old]["supersession"]["superseded_by"] is None
        assert filtered_blocks[p_old]["supersession"]["successor_label"] is None
        old_dumped = json.dumps(filtered_blocks[p_old], default=str)
        assert p_new_hidden not in old_dumped
        assert "SECRET_SUCCESSOR_CONTENT" not in old_dumped

        assert filtered_blocks[p_curr_vis]["supersession"]["supersedes"] == []
        curr_dumped = json.dumps(filtered_blocks[p_curr_vis], default=str)
        assert p_pred_hidden not in curr_dumped
        assert "SECRET_PREDECESSOR_CONTENT" not in curr_dumped

        # enrich_items: hidden items are DROPPED fail-closed (never passed through).
        enriched = enrich_items(
            proj,
            [
                {
                    "id": p_old,
                    "content": "Visible superseded claim",
                    "superseded_by": {
                        "id": p_new_hidden,
                        "content_snippet": "SECRET_SUCCESSOR_CONTENT",
                    },
                },
                {
                    "id": p_new_hidden,
                    "content": "SECRET_SUCCESSOR_CONTENT",
                    "ep": {"has_ep": True, "contested": True, "variance": 0.08},
                },
            ],
            visible_ids=vis_f2,
        )
        assert [i["id"] for i in enriched] == [p_old]
        assert enriched[0]["supersession"]["successor_label"] is None
        enriched_dumped = json.dumps(enriched, default=str)
        assert "SECRET_SUCCESSOR_CONTENT" not in enriched_dumped
        assert p_new_hidden not in enriched_dumped

        # ── F3: multi-target NAND operator with hidden attacker & >=2 visible targets ─
        s_pub = _claim(sdk, "Public strong supporter", alpha=12.0, beta=1.0)
        t1 = _claim(sdk, "Visible sibling target 1", alpha=2.0, beta=2.0)
        t2 = _claim(sdk, "Visible sibling target 2", alpha=2.0, beta=2.0)
        r_hidden_dir = _claim(sdk, "Hidden directed multi-target attacker", alpha=12.0, beta=1.0)

        t3 = _claim(sdk, "Visible bidirectional sibling target 3", alpha=2.0, beta=2.0)
        t4 = _claim(sdk, "Visible bidirectional sibling target 4", alpha=2.0, beta=2.0)
        r_hidden_bi = _claim(sdk, "Hidden bidirectional multi-target attacker", alpha=12.0, beta=1.0)

        sdk._create_operator("IMPL", s_pub, [t1], direction="->")
        sdk._create_operator("IMPL", s_pub, [t2], direction="->")
        sdk._create_operator("IMPL", s_pub, [t3], direction="->")
        sdk._create_operator("IMPL", s_pub, [t4], direction="->")
        # Single multi-target NAND operator from hidden source over BOTH visible targets.
        sdk._create_operator("NAND", r_hidden_dir, [t1, t2], direction="->")
        sdk._create_operator("NAND", r_hidden_bi, [t3, t4], direction="bidirectional")

        _run_v347_ep(sdk)

        ep_engine = sdk._get_ep()
        # Preconditions: globally contested before visibility filtering.
        global_contested = {r["id"] for r in ep_engine.get_contested_claims()}
        assert t1 in global_contested and t2 in global_contested
        assert t3 in global_contested and t4 in global_contested
        unfiltered_ann = annotate_ep_batch(g, [t1, t2, t3, t4])
        assert unfiltered_ann[t1].contested is True
        assert unfiltered_ann[t1].evidence.nand_count >= 1

        vis_f3 = frozenset({s_pub, t1, t2, t3, t4})
        assert ep_visibility.claims_with_visible_nands(g, [t1, t2, t3, t4], vis_f3) == set()
        assert ep_engine.get_contested_claims(visible_ids=vis_f3) == []

        filtered_ann = annotate_ep_batch(g, [t1, t2, t3, t4], visible_ids=vis_f3)
        for tid in (t1, t2, t3, t4):
            assert filtered_ann[tid].evidence.nand_count == 0
            assert filtered_ann[tid].contested is False
            assert filtered_ann[tid].variance is None
    finally:
        sdk.close()


def test_16596_session_context_why_fallback_and_volunteer_fail_closed(
    tmp_path, monkeypatch,
):
    """Covers the three review-gate findings on #16596:
    1. `_session_context` / `check_confidence(session=True)`: strips internal EP
       props on `diary_entries` and `recent_points`, filters hidden rows under
       `ep_visibility_scope`, and gates `active_disputes` + `nand_count` strictly
       to visible endpoints.
    2. `why.enrich_items`: fails closed on caller-supplied unfiltered `ep` under
       an active `visible_ids` scope both when W4 enrichment is disabled and on
       missing-block / assembly-error fallbacks (preserving unfiltered behavior).
    3. `volunteer.run_volunteer_pipeline`: Stage 3.5 fails closed when
       `annotate_ep_batch` returns `{}` on error under an active `visible_ids`
       scope, neutralizing unfiltered `hit["ep"]` without slipping into
       `unannotated_points`.
    """
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_review3.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g

        # ── Finding 1: `_session_context` stripping + visibility-gated disputes ──
        pub_diary = sdk._create_point(
            "diary", "Public session recap on telemetry migration", dedup=False,
        )["id"]
        sdk._set_point_baseline(pub_diary, 4.0, 2.0)
        hid_diary = sdk._create_point(
            "diary", "SECRET_DIARY_INTERNAL_POSTMORTEM", dedup=False,
        )["id"]
        sdk._set_point_baseline(hid_diary, 4.0, 2.0)

        s_pub = _claim(sdk, "Public telemetry rollout benchmark passed", alpha=10.0, beta=1.0)
        p_hidden_dispute = _claim(
            sdk, "Telemetry shards rebalance cleanly under peak load", alpha=3.0, beta=1.0,
        )
        p_mixed_dispute = _claim(
            sdk, "Telemetry ingestion latency stays under fifty milliseconds", alpha=3.0, beta=1.0,
        )
        v_attacker = _claim(
            sdk, "Public load test recorded telemetry latency spikes", alpha=10.0, beta=1.0,
        )
        h_attacker_dir = _claim(
            sdk, "SECRET_DIRECT_SHARD_CORRUPTION_REPORT", alpha=10.0, beta=1.0,
        )
        h_attacker_op = _claim(
            sdk, "SECRET_OPERATOR_SHARD_FAILOVER_BREACH", alpha=10.0, beta=1.0,
        )
        p_hidden_target = _claim(
            sdk, "SECRET_HIDDEN_DISPUTED_POINT", alpha=3.0, beta=1.0,
        )

        # Support + opposing NANDs so v3.47 EP populates pressure & conflict props.
        sdk._create_operator("IMPL", s_pub, [pub_diary], direction="->")
        sdk._create_operator("IMPL", s_pub, [p_hidden_dispute], direction="->")
        sdk._create_operator("IMPL", s_pub, [p_mixed_dispute], direction="->")
        sdk._create_direct_edge("NAND", h_attacker_dir, p_hidden_dispute, direction="->")
        sdk._create_operator("NAND", h_attacker_op, [p_hidden_dispute], direction="->")
        sdk._create_operator("NAND", v_attacker, [p_mixed_dispute], direction="->")
        sdk._create_direct_edge("NAND", h_attacker_dir, p_mixed_dispute, direction="->")
        sdk._create_direct_edge("NAND", v_attacker, p_hidden_target, direction="->")

        _run_v347_ep(sdk)

        # Non-vacuous precondition: persisted raw node properties carry the
        # internal EP pressure & accumulator keys that `_session_context` must strip.
        raw_props = g.ro_query(
            "MATCH (n:Point {id: $id}) RETURN properties(n)",
            params={"id": p_hidden_dispute},
        ).result_set[0][0]
        assert "ep_support_pressure" in raw_props
        assert "ep_attack_pressure" in raw_props
        assert "ep_conflict" in raw_props
        assert "posterior_alpha" in raw_props
        assert "posterior_beta" in raw_props

        # Unfiltered `check_confidence(session=True)`: never leaks internal pressure
        # accumulators, while still surfacing global disputes.
        ctx_unfiltered = sdk._check_confidence(session=True)
        _assert_no_pressure_keys(ctx_unfiltered)
        unfiltered_disputes = {d["id"]: d for d in ctx_unfiltered["active_disputes"]}
        assert p_hidden_dispute in unfiltered_disputes
        assert unfiltered_disputes[p_hidden_dispute]["nand_count"] == 2
        assert p_mixed_dispute in unfiltered_disputes
        assert unfiltered_disputes[p_mixed_dispute]["nand_count"] == 2

        # Visibility-scoped `check_confidence(session=True)`:
        caller_vis = frozenset({
            pub_diary, s_pub, p_hidden_dispute, p_mixed_dispute, v_attacker,
        })
        with ep_visibility_scope(caller_vis):
            ctx_filtered = sdk._check_confidence(session=True)
        _assert_no_pressure_keys(ctx_filtered)
        _assert_no_ep_accumulator_keys(ctx_filtered)
        assert {d["id"] for d in ctx_filtered["diary_entries"]} == {pub_diary}
        assert hid_diary not in {d["id"] for d in ctx_filtered["diary_entries"]}
        recent_ids = {p["id"] for p in ctx_filtered["recent_points"]}
        assert p_hidden_target not in recent_ids
        assert h_attacker_dir not in recent_ids
        assert h_attacker_op not in recent_ids
        assert pub_diary in recent_ids
        assert p_hidden_dispute in recent_ids
        filtered_dumped = json.dumps(ctx_filtered, default=str)
        assert "SECRET_DIARY_INTERNAL_POSTMORTEM" not in filtered_dumped
        assert "SECRET_DIRECT_SHARD_CORRUPTION_REPORT" not in filtered_dumped
        assert "SECRET_OPERATOR_SHARD_FAILOVER_BREACH" not in filtered_dumped
        assert "SECRET_HIDDEN_DISPUTED_POINT" not in filtered_dumped

        filtered_disputes = {d["id"]: d for d in ctx_filtered["active_disputes"]}
        assert p_hidden_dispute not in filtered_disputes, (
            "hidden NANDs must never surface a public claim in active_disputes"
        )
        assert p_hidden_target not in filtered_disputes
        assert set(filtered_disputes) == {p_mixed_dispute}
        assert filtered_disputes[p_mixed_dispute]["nand_count"] == 1, (
            "hidden NAND must not inflate visible nand_count"
        )

        # Empty visibility scope fails closed to an empty session context.
        with ep_visibility_scope(frozenset()):
            ctx_empty = sdk._check_confidence(session=True)
        assert ctx_empty["no_prior_sessions"] is True
        assert ctx_empty["diary_entries"] == []
        assert ctx_empty["recent_points"] == []
        assert ctx_empty["active_disputes"] == []

        # ── Finding 2: `why.enrich_items` fail-closed on W4=0 & missing block ──
        unfiltered_ann = annotate_ep_batch(g, [p_hidden_dispute])
        assert unfiltered_ann[p_hidden_dispute].contested is True
        assert unfiltered_ann[p_hidden_dispute].variance is not None

        contaminated_ep = {
            **asdict(unfiltered_ann[p_hidden_dispute]),
            "conflict": 0.81,
            "ep_conflict": 0.81,
            "posterior_alpha": 4.2,
            "posterior_beta": 3.8,
            "ep_support_pressure": 2.4,
            "ep_attack_pressure": 2.1,
        }
        vis_item = {
            "id": p_hidden_dispute,
            "content": "Telemetry shards rebalance cleanly under peak load",
            "ep": dict(contaminated_ep),
            "warnings": ["contested"],
            "conflicts": {"contested": True, "nands": [{"point_id": h_attacker_dir}]},
            "ep_conflict": 0.81,
            "posterior_alpha": 4.2,
        }
        hid_item = {
            "id": p_hidden_target,
            "content": "SECRET_HIDDEN_DISPUTED_POINT",
            "ep": dict(contaminated_ep),
        }

        # 2a. W4 disabled (default): unfiltered returns untouched; visible_ids
        # drops hidden items and redacts unfiltered ep side-channels fail-closed.
        monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "0")
        out_w4_off_unfiltered = enrich_items(proj, [vis_item, hid_item])
        assert out_w4_off_unfiltered == [vis_item, hid_item]

        out_w4_off_filtered = enrich_items(
            proj, [vis_item, hid_item], visible_ids=caller_vis,
        )
        assert [i["id"] for i in out_w4_off_filtered] == [p_hidden_dispute]
        redacted_w4_off = out_w4_off_filtered[0]
        assert redacted_w4_off["ep"]["confidence_mean"] == contaminated_ep["confidence_mean"]
        assert redacted_w4_off["ep"]["contested"] is False
        for leaked_key in (
            "variance", "conflict", "ep_conflict", "evidence", "contention",
            "alpha", "beta", "effective_n",
        ):
            assert leaked_key not in redacted_w4_off["ep"]
        assert "warnings" not in redacted_w4_off
        assert "conflicts" not in redacted_w4_off
        _assert_no_pressure_keys(redacted_w4_off)
        _assert_no_ep_accumulator_keys(redacted_w4_off)

        # 2b. W4 enabled, missing block (non-existent visible ID) AND assembly error:
        monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
        missing_id = "pt_missing_block_visible_16596"
        missing_item = {
            "id": missing_id,
            "content": "Synthetic visible item with missing block",
            "ep": dict(contaminated_ep),
            "warnings": ["contested"],
        }
        assert enrich_items(proj, [missing_item]) == [missing_item]

        out_missing_filtered = enrich_items(
            proj,
            [missing_item],
            visible_ids=caller_vis | {missing_id},
        )
        assert len(out_missing_filtered) == 1
        redacted_missing = out_missing_filtered[0]
        assert redacted_missing["ep"]["confidence_mean"] == contaminated_ep["confidence_mean"]
        assert redacted_missing["ep"]["contested"] is False
        assert "variance" not in redacted_missing["ep"]
        assert "conflict" not in redacted_missing["ep"]
        assert "evidence" not in redacted_missing["ep"]
        assert "warnings" not in redacted_missing
        _assert_no_pressure_keys(redacted_missing)
        _assert_no_ep_accumulator_keys(redacted_missing)

        import tortoise.why as _why_mod
        with monkeypatch.context() as mp:
            mp.setattr(
                _why_mod,
                "assemble_why_blocks",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("forced boom")),
            )
            out_err_filtered = enrich_items(
                proj, [vis_item], visible_ids=caller_vis,
            )
        assert len(out_err_filtered) == 1
        assert out_err_filtered[0]["ep"]["contested"] is False
        assert "variance" not in out_err_filtered[0]["ep"]
        assert "conflict" not in out_err_filtered[0]["ep"]
        _assert_no_pressure_keys(out_err_filtered[0])
        _assert_no_ep_accumulator_keys(out_err_filtered[0])

        # ── Finding 3: volunteer Stage 3.5 fails closed when annotate_ep_batch -> {} ──
        # Ensure `p_hidden_dispute` has confidence_mean < min_confidence (0.70) so
        # ONLY unfiltered `contested` / `evidence.nand_count` could admit it in Stage 3.5.
        unfiltered_hit_ep = {
            **asdict(unfiltered_ann[p_hidden_dispute]),
            "confidence_mean": 0.50,
            "contested": True,
            "evidence": {"impl_count": 1, "nand_count": 2, "total": 3},
            "contention": 0.67,
        }
        fake_hit = {
            "id": p_hidden_dispute,
            "entity_type": "point",
            "content": "Telemetry shards rebalance cleanly under peak load",
            "score": 0.95,
            "ep": dict(unfiltered_hit_ep),
        }

        def _fake_search(query_text, *, entity_type="point", include_terminal=False, **kwargs):
            if entity_type == "point" and not include_terminal:
                return [dict(fake_hit)]
            return []

        import tortoise.search_engine as _se_mod
        import tortoise.volunteer as _vol_mod

        # Precondition (unfiltered): Stage 3.5 admits the hit via unfiltered `ep`
        # and reaches `assemble_why_blocks`.
        admitted_unfiltered: list[list[str]] = []
        real_assemble = _why_mod.assemble_why_blocks

        def _spy_assemble(p, ids, **kw):
            admitted_unfiltered.append(list(ids))
            return real_assemble(p, ids, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(_vol_mod, "assemble_why_blocks", _spy_assemble)
            run_volunteer_pipeline(
                proj,
                [{"role": "user", "content": "Do telemetry shards rebalance cleanly under peak load?"}],
                _search_fn=_fake_search,
                min_confidence=0.70,
            )
        assert any(p_hidden_dispute in batch for batch in admitted_unfiltered), (
            "precondition failed: unfiltered Stage 3.5 should admit contested hit"
        )

        # Under active visibility scope, simulate `annotate_ep_batch` failure returning `{}`:
        # Stage 3.5 MUST neutralize unfiltered `ep` (NOT leave it intact and NOT
        # route it through `unannotated_points`), so `p_hidden_dispute` is rejected.
        admitted_filtered: list[list[str]] = []

        def _spy_assemble_filtered(p, ids, **kw):
            admitted_filtered.append(list(ids))
            return real_assemble(p, ids, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(_se_mod, "annotate_ep_batch", lambda *a, **kw: {})
            mp.setattr(_vol_mod, "assemble_why_blocks", _spy_assemble_filtered)
            res_vol_fail_closed = run_volunteer_pipeline(
                proj,
                [{"role": "user", "content": "Do telemetry shards rebalance cleanly under peak load?"}],
                _search_fn=_fake_search,
                min_confidence=0.70,
                visible_ids=caller_vis,
            )
        assert res_vol_fail_closed["pointers"] == []
        assert admitted_filtered == [], (
            "Stage 3.5 must fail closed on annotate_ep_batch={} without admitting "
            "the claim via unfiltered hit['ep'] or unannotated_points"
        )
    finally:
        sdk.close()


def test_16596_tortoise_export_recall_state_and_relationships_bounded(
    tmp_path, monkeypatch,
):
    """PR #16617 fresh-context review P2 regressions:
    1. `format=tortoise` export paths (`serialize_export(fmt="tortoise")`,
       `_filter_tortoise_export_snapshot`, `_tortoise_export_from_record_snapshot`)
       always strip `ep_support_pressure`/`ep_attack_pressure` and strip
       visibility-scoped EP accumulators under `ep_visibility_scope` while
       preserving credential redaction and non-EP fields.
    2. `_recall_state` (and `check_confidence(recall=True)`) under
       `ep_visibility_scope` / explicit `visible_ids` omits hidden primary rows,
       hidden counter_evidence, hidden arguments/nands, hidden mitigations, and
       hidden related_objects/related_points.
    3. `get_relationships_bounded` under `ep_visibility_scope` / explicit
       `visible_ids` drops hidden peers (including operators with hidden
       participating endpoints, hidden mitigations, and hidden CORRECTS links)
       and neutralizes `contested`/`variance` on surviving visible peers while
       keeping shared `confidence`.
    """
    import json

    from tortoise.export import serialize_export
    from tortoise.hosted_api import (
        _filter_tortoise_export_snapshot,
        _tortoise_export_from_record_snapshot,
    )
    from tortoise.hosted_backup import dump_graph
    from tortoise.search_engine import (
        CONTESTED_VARIANCE_THRESHOLD,
        get_relationships_bounded,
    )

    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_p2_fixes.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # ── Build graph covering all 3 P2 surfaces ────────────────────────
        s_pub = _claim(
            sdk,
            "Public verification confirms hypermesh ledger sync stability",
            alpha=10.0, beta=1.0,
        )
        c_target = _claim(
            sdk,
            "Hypermesh ledger checkpoint recovery remains deterministic",
            alpha=3.0, beta=1.0,
        )
        c_sibling = _claim(
            sdk,
            "Hypermesh snapshot compaction finishes inside SLA window",
            alpha=4.0, beta=1.0,
        )
        c_mixed = _claim(
            sdk,
            "Hypermesh gossip fanout stays bounded during failover",
            alpha=3.0, beta=1.0,
        )
        p_vis = _claim(
            sdk,
            "Public load test observed hypermesh gossip bursts on failover",
            alpha=10.0, beta=1.0,
        )
        # Hidden attackers & hidden superseded predecessor
        r_op = _claim(
            sdk,
            "Restricted postmortem found hypermesh checkpoint corruption bug",
            alpha=10.0, beta=1.0,
        )
        r_dir = _claim(
            sdk,
            "Classified incident logged hypermesh recovery divergence",
            alpha=10.0, beta=1.0,
        )
        r_old = _claim(
            sdk,
            "Classified predecessor claim on hypermesh checkpoint recovery",
            alpha=4.0, beta=1.0,
        )

        # Visible support operator + both a visible and a hidden mitigation
        op_sup = sdk._create_operator(
            "IMPL", s_pub, [c_target], direction="->", label="public support op",
        )["id"]
        m_vis = sdk._mitigate_operator(
            op_sup,
            "Public caveat on hypermesh load profile",
            charge="decrease",
            magnitude="slight",
        )["id"]
        m_hidden = sdk._mitigate_operator(
            op_sup,
            "Classified hardware erratum invalidating hypermesh assumption",
            charge="decrease",
            magnitude="strong",
        )["id"]
        sdk._set_point_baseline(m_vis, 8.0, 1.0)
        sdk._set_point_baseline(m_hidden, 10.0, 1.0)

        # Hidden 2-hop NAND operator (multi-target: hits both c_target and c_sibling)
        op_nand_hidden = sdk._create_operator(
            "NAND", r_op, [c_target, c_sibling], direction="->",
            label="classified contradiction op",
        )["id"]
        # Hidden 1-hop direct NAND on c_target and c_mixed
        sdk._create_direct_edge("NAND", r_dir, c_target, direction="->")
        sdk._create_direct_edge("NAND", r_dir, c_mixed, direction="->")
        # Visible 2-hop NAND on c_mixed
        op_nand_vis = sdk._create_operator(
            "NAND", p_vis, [c_mixed], direction="->", label="public contradiction op",
        )["id"]
        # Visible support on c_mixed so s_pub also links to c_mixed
        sdk._create_operator("IMPL", s_pub, [c_mixed], direction="->")

        # Visible and hidden Objects linked via aboutObject
        obj_vis = sdk.create_entity("object", name="HypermeshCluster")["node"]["id"]
        obj_hidden = sdk.create_entity("object", name="SecretHypermeshVault")["node"]["id"]

        proj = sdk._get_proj()
        g = proj.g
        # Wire aboutObject edges + hidden CORRECTS edge
        g._query(
            "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
            "CREATE (p)-[:aboutObject]->(o)",
            params={"pid": c_target, "oid": obj_vis},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
            "CREATE (p)-[:aboutObject]->(o)",
            params={"pid": c_target, "oid": obj_hidden},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
            "CREATE (p)-[:aboutObject]->(o)",
            params={"pid": r_dir, "oid": obj_vis},
        )
        g._query(
            "MATCH (n:Point {id:$nid}), (old:Point {id:$old_id}) "
            "CREATE (n)-[:CORRECTS]->(old)",
            params={"nid": c_target, "old_id": r_old},
        )

        _run_v347_ep(sdk)

        # Ensure c_target has posterior variance > CONTESTED_VARIANCE_THRESHOLD
        # (Beta(2.0, 2.0) -> mean=0.5, var=0.05 > 0.03) AND non-zero pressures +
        # ep_conflict so unfiltered `get_relationships_bounded` reports
        # `contested=True` and `variance=0.05` on c_target as a peer of s_pub.
        g._query(
            "MATCH (n:Point {id:$id}) "
            "SET n.posterior_alpha = 2.0, n.posterior_beta = 2.0, "
            "    n.confidence = 0.5, n.ep_conflict = 0.85, "
            "    n.ep_support_pressure = 1.4, n.ep_attack_pressure = 1.2",
            params={"id": c_target},
        )

        caller_vis = frozenset({
            s_pub, c_target, c_sibling, c_mixed, p_vis, m_vis, obj_vis,
        })

        # ── 1. Finding 1: format=tortoise export paths ────────────────────
        snap = dump_graph(g, graph_name="ep_vis_16596_p2")
        # Inject a credential-shaped string on a visible node to verify redaction
        # stays intact while internal EP props are stripped.
        secret_token = "ghp_1234567890abcdefghijklmnopqrstuvwxyz1234"
        for node in snap["nodes"]:
            if (node.get("props") or {}).get("id") == c_target:
                node["props"]["note"] = f"token={secret_token}"
                break

        # 1a. serialize_export(fmt="tortoise") unfiltered (both redact=True and redact=False)
        for redact_flag in (True, False):
            raw_bytes, stats = serialize_export(
                snap, fmt="tortoise", redact=redact_flag,
            )
            payload = json.loads(raw_bytes.decode("utf-8"))
            _assert_no_pressure_keys(payload)
            target_nodes = [
                n["props"] for n in payload["nodes"]
                if (n.get("props") or {}).get("id") == c_target
            ]
            assert len(target_nodes) == 1
            tprops = target_nodes[0]
            assert tprops["confidence"] == 0.5
            if redact_flag:
                assert secret_token not in tprops["note"]
                assert stats["redaction_total"] >= 1
            else:
                assert secret_token in tprops["note"]

        # 1b. serialize_export(fmt="tortoise") under visibility scope
        for redact_flag in (True, False):
            with ep_visibility_scope(caller_vis):
                raw_bytes_vis, _ = serialize_export(
                    snap, fmt="tortoise", redact=redact_flag,
                )
            payload_vis = json.loads(raw_bytes_vis.decode("utf-8"))
            _assert_no_pressure_keys(payload_vis)
            _assert_no_ep_accumulator_keys(payload_vis)
            tprops_vis = next(
                n["props"] for n in payload_vis["nodes"]
                if (n.get("props") or {}).get("id") == c_target
            )
            assert tprops_vis["confidence"] == 0.5
            assert tprops_vis["content"]

        # 1c. _filter_tortoise_export_snapshot & _tortoise_export_from_record_snapshot
        _rec_sum, rec_pts, rec_ents, _rec_edges = _tortoise_export_from_record_snapshot(snap)
        _assert_no_pressure_keys(rec_pts)
        _assert_no_pressure_keys(rec_ents)
        with ep_visibility_scope(caller_vis):
            _, rec_pts_vis, rec_ents_vis, _ = _tortoise_export_from_record_snapshot(snap)
        _assert_no_pressure_keys(rec_pts_vis)
        _assert_no_ep_accumulator_keys(rec_pts_vis)
        _assert_no_pressure_keys(rec_ents_vis)
        _assert_no_ep_accumulator_keys(rec_ents_vis)

        raw_points = [{
            "id": c_target,
            "content": f"Hypermesh note {secret_token}",
            "confidence": 0.5,
            "ep_support_pressure": 1.4,
            "ep_attack_pressure": 1.2,
            "ep_conflict": 0.85,
            "posterior_alpha": 2.0,
            "posterior_beta": 2.0,
            "ep_alpha": 3.0,
            "ep_beta": 1.0,
        }]
        raw_entities = [{
            "labels": ["Object"],
            "id": obj_vis,
            "name": "HypermeshCluster",
            "ep_support_pressure": 0.4,
            "ep_attack_pressure": 0.3,
            "ep_conflict": 0.6,
            "posterior_alpha": 2.0,
            "posterior_beta": 2.0,
        }]
        raw_events = [{
            "type": "PointUpdated",
            "payload": {
                "id": c_target,
                "ep_support_pressure": 1.4,
                "ep_attack_pressure": 1.2,
                "ep_conflict": 0.85,
                "posterior_alpha": 2.0,
                "posterior_beta": 2.0,
            },
        }]
        f_pts, f_ents, f_evts, _f_edges, f_sum = _filter_tortoise_export_snapshot(
            raw_points, raw_entities, raw_events, [],
        )
        _assert_no_pressure_keys({"points": f_pts, "entities": f_ents, "events": f_evts})
        assert secret_token not in f_pts[0]["content"]
        assert f_sum["redaction_total"] >= 1
        assert f_pts[0]["confidence"] == 0.5
        assert f_ents[0]["name"] == "HypermeshCluster"

        with ep_visibility_scope(caller_vis):
            fv_pts, fv_ents, fv_evts, _fv_edges, fv_sum = _filter_tortoise_export_snapshot(
                raw_points, raw_entities, raw_events, [],
            )
        _assert_no_pressure_keys({"points": fv_pts, "entities": fv_ents, "events": fv_evts})
        _assert_no_ep_accumulator_keys({"points": fv_pts, "entities": fv_ents, "events": fv_evts})
        assert secret_token not in fv_pts[0]["content"]
        assert fv_sum["redaction_total"] >= 1
        assert fv_pts[0]["confidence"] == 0.5
        assert fv_ents[0]["name"] == "HypermeshCluster"

        # ── 2. Finding 2: _recall_state visibility gating ─────────────────
        unfiltered_state = sdk._recall_state("hypermesh", limit=20)
        unfiltered_by_id = {r["id"]: r for r in unfiltered_state}
        assert c_target in unfiltered_by_id, "precondition: c_target recalled"
        unfilt_target = unfiltered_by_id[c_target]
        assert unfilt_target["contested"] is True
        unfilt_ce_ids = {ce["id"] for ce in unfilt_target.get("counter_evidence", [])}
        assert r_dir in unfilt_ce_ids
        assert op_nand_hidden in unfilt_ce_ids
        assert op_nand_hidden in {n["id"] for n in unfilt_target.get("nands", [])}
        assert m_hidden in {m["id"] for m in unfilt_target.get("mitigations", [])}
        assert obj_hidden in {o["id"] for o in unfilt_target.get("related_objects", [])}

        # Filtered via ambient ep_visibility_scope (same path as MCP check_confidence(recall=True))
        with ep_visibility_scope(caller_vis):
            filtered_state = sdk._check_confidence(recall=True, query="hypermesh", limit=20)
        filtered_by_id = {r["id"]: r for r in filtered_state}
        assert set(filtered_by_id).issubset(caller_vis)
        assert r_dir not in filtered_by_id
        assert r_op not in filtered_by_id
        assert obj_hidden not in filtered_by_id
        assert c_target in filtered_by_id
        filt_target = filtered_by_id[c_target]
        assert filt_target["contested"] is False
        assert filt_target.get("counter_evidence", []) == []
        assert filt_target.get("nands", []) == []
        assert op_sup in {a["id"] for a in filt_target.get("arguments", [])}
        mit_ids = {m["id"] for m in filt_target.get("mitigations", [])}
        assert m_vis in mit_ids
        assert m_hidden not in mit_ids
        rel_obj_ids = {o["id"] for o in filt_target.get("related_objects", [])}
        assert obj_vis in rel_obj_ids
        assert obj_hidden not in rel_obj_ids

        # Mixed target retains visible NANDer while dropping hidden direct NANDer
        assert c_mixed in filtered_by_id
        filt_mixed = filtered_by_id[c_mixed]
        mixed_ce_ids = {ce["id"] for ce in filt_mixed.get("counter_evidence", [])}
        assert op_nand_vis in mixed_ce_ids
        assert r_dir not in mixed_ce_ids
        assert op_nand_vis in {n["id"] for n in filt_mixed.get("nands", [])}

        # Related points on visible Object drop hidden r_dir
        rel_pts_unfiltered = sdk._state_related_points([obj_vis])
        assert r_dir in {p["id"] for p in rel_pts_unfiltered.get(obj_vis, [])}
        with ep_visibility_scope(caller_vis):
            rel_pts_filtered = sdk._state_related_points([obj_vis])
        assert c_target in {p["id"] for p in rel_pts_filtered.get(obj_vis, [])}
        assert r_dir not in {p["id"] for p in rel_pts_filtered.get(obj_vis, [])}

        # Empty visibility scope short-circuits cleanly
        with ep_visibility_scope(frozenset()):
            assert sdk._recall_state("hypermesh", limit=20) == []
            assert sdk._state_counter_evidence([c_target]) == {}
            assert sdk._state_arguments([c_target]) == ({}, {})
            assert sdk._state_mitigations({c_target: [{"id": op_sup}]}) == {}
            assert sdk._state_related_objects([c_target]) == {}
            assert sdk._state_related_points([obj_vis]) == {}

        # ── 3. Finding 3: get_relationships_bounded visibility gating ─────
        unfilt_rels = get_relationships_bounded(g, [s_pub, c_target])
        unfilt_s_peers = {e["related_id"]: e for e in unfilt_rels[s_pub]}
        assert c_target in unfilt_s_peers
        assert unfilt_s_peers[c_target]["peer"]["contested"] is True
        assert unfilt_s_peers[c_target]["peer"]["variance"] > CONTESTED_VARIANCE_THRESHOLD
        unfilt_target_related = {e["related_id"] for e in unfilt_rels[c_target]}
        assert r_op in unfilt_target_related
        assert m_hidden in unfilt_target_related
        assert r_old in unfilt_target_related
        assert c_sibling in unfilt_target_related

        with ep_visibility_scope(caller_vis):
            filt_rels = get_relationships_bounded(g, [s_pub, c_target])

        # Hidden peers, hidden mitigations, hidden CORRECTS, and hidden-endpoint
        # operator siblings are all dropped from c_target's relationships.
        filt_target_entries = filt_rels[c_target]
        filt_target_related = {e["related_id"] for e in filt_target_entries}
        assert s_pub in filt_target_related
        assert m_vis in filt_target_related
        assert r_op not in filt_target_related
        assert m_hidden not in filt_target_related
        assert r_old not in filt_target_related
        assert c_sibling not in filt_target_related
        # Fully visible peer s_pub keeps its variance
        s_pub_entry = next(e for e in filt_target_entries if e["related_id"] == s_pub)
        assert "variance" in s_pub_entry["peer"]
        assert s_pub_entry["peer"]["variance"] is not None

        # On s_pub, surviving visible peer c_target retains shared confidence,
        # neutralizes contested to False, and strips global-edge-derived variance.
        filt_s_peers = {e["related_id"]: e for e in filt_rels[s_pub]}
        assert c_target in filt_s_peers
        c_target_peer = filt_s_peers[c_target]["peer"]
        assert c_target_peer["confidence"] == unfilt_s_peers[c_target]["peer"]["confidence"]
        assert c_target_peer["contested"] is False
        assert "variance" not in c_target_peer

        # Explicit visible_ids=frozenset() returns empty lists cleanly
        empty_rels = get_relationships_bounded(g, [s_pub, c_target], visible_ids=frozenset())
        assert empty_rels[s_pub] == []
        assert empty_rels[c_target] == []
    finally:
        sdk.close()


def test_16596_project_item_w4_on_and_fts_epistemic_state_w4_off(
    tmp_path, monkeypatch,
):
    """PR #16617 final P2 regressions (review comment 7812811970):
    1. `why.project_item(..., visibility_filtered=True)` and `why.enrich_items`
       under `TORTOISE_W4_ENRICHMENT=1` with a visible block scrub caller-supplied
       unfiltered `warnings: ["contested"]`, `conflicts`, EP accumulators, and
       hidden supersession pointers when the filtered block has no visible
       conflicts — while preserving non-contested warnings, visible conflicts on
       mixed claims, and visible variance on fully-visible claims.
    2. `fetch_point_epistemic_state` and `_tortoise_fts_query` / `search_knowledge`
       / `_recall_state` under `TORTOISE_W4_ENRICHMENT=0` (default OFF) gate
       `superseded_by`, `supersedes`, and `subject` against `resolve_visible_ids()`
       so hidden successor/predecessor IDs and `content_snippet` values never leak.
    """
    from tortoise.search_engine import fetch_point_epistemic_state
    from tortoise.why import project_item

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_final_p2.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # ── Graph for Finding 1 (project_item / enrich_items under W4=1) ──
        s_pub = _claim(
            sdk,
            "Public verification confirms veloxgrid shard integrity",
            alpha=10.0, beta=1.0,
        )
        c_hidden_only = _claim(
            sdk,
            "Veloxgrid replication completes inside 20ms budget",
            alpha=3.0, beta=1.0,
        )
        c_mixed = _claim(
            sdk,
            "Veloxgrid memory compaction stays below 2GB ceiling",
            alpha=3.0, beta=1.0,
        )
        p_vis_nand = _claim(
            sdk,
            "Public benchmark saw veloxgrid compaction spike to 3GB",
            alpha=10.0, beta=1.0,
        )
        h_nand = _claim(
            sdk,
            "SECRET_VELOXGRID_POSTMORTEM latency regression over 400ms",
            alpha=10.0, beta=1.0,
        )

        sdk._create_operator("IMPL", s_pub, [c_hidden_only], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_mixed], direction="->")
        sdk._create_direct_edge("NAND", h_nand, c_hidden_only, direction="->")
        sdk._create_direct_edge("NAND", h_nand, c_mixed, direction="->")
        sdk._create_operator("NAND", p_vis_nand, [c_mixed], direction="->")

        # ── Graph for Finding 2 (fetch_point_epistemic_state / search W4=0) ──
        p_superseded = _claim(
            sdk,
            "Veloxgrid archival tier uses legacy snapvault format",
            alpha=4.0, beta=1.0,
        )
        h_successor = _claim(
            sdk,
            "SECRET_CLASSIFIED_SUCCESSOR veloxgrid migrated to vaultv3",
            alpha=8.0, beta=1.0,
        )
        p_superseder = _claim(
            sdk,
            "Veloxgrid archival policy enforces checksum verification",
            alpha=6.0, beta=1.0,
        )
        v_predecessor = _claim(
            sdk,
            "Public older veloxgrid archival draft without checksums",
            alpha=4.0, beta=1.0,
        )
        h_predecessor = _claim(
            sdk,
            "SECRET_CLASSIFIED_PREDECESSOR veloxgrid internal draft",
            alpha=4.0, beta=1.0,
        )
        p_multi_succ = _claim(
            sdk,
            "Veloxgrid retention window defaults to 30 days",
            alpha=4.0, beta=1.0,
        )
        v_older_succ = _claim(
            sdk,
            "Public update sets veloxgrid retention window to 60 days",
            alpha=6.0, beta=1.0,
        )
        h_newer_succ = _claim(
            sdk,
            "SECRET_NEWER_SUCCESSOR veloxgrid retention window to 90 days",
            alpha=8.0, beta=1.0,
        )

        proj = sdk._get_proj()
        g = proj.g

        # Wire supersession edges + hidden Subject
        g._query(
            "MATCH (old:Point {id:$old_id}), (new:Point {id:$new_id}) "
            "SET old.status = 'superseded', new.createdAt = '2026-12-01T10:00:00Z' "
            "CREATE (new)-[:CORRECTS]->(old)",
            params={"old_id": p_superseded, "new_id": h_successor},
        )
        g._query(
            "MATCH (cur:Point {id:$cur_id}), (v_old:Point {id:$v_old}), (h_old:Point {id:$h_old}) "
            "CREATE (cur)-[:CORRECTS]->(v_old), (cur)-[:CORRECTS]->(h_old)",
            params={
                "cur_id": p_superseder,
                "v_old": v_predecessor,
                "h_old": h_predecessor,
            },
        )
        g._query(
            "MATCH (old:Point {id:$old_id}), (v_new:Point {id:$v_new}), (h_new:Point {id:$h_new}) "
            "SET old.status = 'superseded', "
            "    v_new.createdAt = '2026-11-01T10:00:00Z', "
            "    h_new.createdAt = '2026-12-10T10:00:00Z' "
            "CREATE (v_new)-[:CORRECTS]->(old), (h_new)-[:CORRECTS]->(old)",
            params={
                "old_id": p_multi_succ,
                "v_new": v_older_succ,
                "h_new": h_newer_succ,
            },
        )
        h_subj = sdk.create_entity("subject", name="SecretVeloxgridTeam")["node"]["id"]
        g._query(
            "MATCH (p:Point {id:$pid}), (s:Subject {id:$sid}) "
            "CREATE (p)-[:aboutSubject]->(s)",
            params={"pid": p_superseded, "sid": h_subj},
        )

        _run_v347_ep(sdk)

        caller_vis = frozenset({
            s_pub,
            c_hidden_only,
            c_mixed,
            p_vis_nand,
            p_superseded,
            p_superseder,
            v_predecessor,
            p_multi_succ,
            v_older_succ,
        })

        # ── Finding 1: project_item / enrich_items with TORTOISE_W4_ENRICHMENT=1 ─
        monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
        unfiltered_ann = annotate_ep_batch(g, [s_pub, c_hidden_only, c_mixed])
        assert unfiltered_ann[c_hidden_only].contested is True

        contaminated_ep = {
            **asdict(unfiltered_ann[c_hidden_only]),
            "conflict": 0.84,
            "ep_conflict": 0.84,
            "posterior_alpha": 4.2,
            "posterior_beta": 3.8,
            "ep_support_pressure": 2.4,
            "ep_attack_pressure": 2.1,
        }
        vis_item = {
            "id": c_hidden_only,
            "content": "Veloxgrid replication completes inside 20ms budget",
            "ep": dict(contaminated_ep),
            "warnings": ["contested"],
            "conflicts": {
                "contested": True,
                "nands": [{"point_id": h_nand, "content_snippet": "SECRET_VELOXGRID_POSTMORTEM"}],
            },
            "ep_conflict": 0.84,
            "posterior_alpha": 4.2,
            "ep_support_pressure": 2.4,
            "superseded_by": {"id": h_successor, "content_snippet": "SECRET_CLASSIFIED_SUCCESSOR"},
            "supersedes": [
                {"id": v_predecessor, "content_snippet": "Public older draft"},
                {"id": h_predecessor, "content_snippet": "SECRET_CLASSIFIED_PREDECESSOR"},
            ],
        }
        vis_item_with_other_warning = {
            **vis_item,
            "warnings": ["contested", "low_sample_size"],
        }
        mixed_item = {
            "id": c_mixed,
            "content": "Veloxgrid memory compaction stays below 2GB ceiling",
            "ep": {
                **asdict(unfiltered_ann[c_mixed]),
                "conflict": 0.82,
                "ep_conflict": 0.82,
                "posterior_alpha": 4.0,
                "posterior_beta": 3.5,
            },
            "warnings": ["contested"],
            "conflicts": {
                "contested": True,
                "nands": [
                    {"point_id": h_nand, "content_snippet": "SECRET_VELOXGRID_POSTMORTEM"},
                    {"point_id": p_vis_nand, "content_snippet": "Public benchmark"},
                ],
            },
        }
        pub_item = {
            "id": s_pub,
            "content": "Public verification confirms veloxgrid shard integrity",
            "ep": asdict(unfiltered_ann[s_pub]),
        }

        # 1a. Via enrich_items(proj, ..., visible_ids=caller_vis) under W4=1
        enriched = enrich_items(
            proj, [vis_item, mixed_item, pub_item], visible_ids=caller_vis,
        )
        by_id = {i["id"]: i for i in enriched}

        clean_hidden = by_id[c_hidden_only]
        assert "warnings" not in clean_hidden
        assert "conflicts" not in clean_hidden
        assert clean_hidden["ep"]["contested"] is False
        assert clean_hidden["ep"]["confidence_mean"] == contaminated_ep["confidence_mean"]
        for secret_ep_k in (
            "variance", "conflict", "ep_conflict", "alpha", "beta",
            "effective_n", "evidence", "contention",
        ):
            assert secret_ep_k not in clean_hidden["ep"]
        assert "superseded_by" not in clean_hidden
        assert h_nand not in json.dumps(clean_hidden)
        assert "SECRET_VELOXGRID_POSTMORTEM" not in json.dumps(clean_hidden)
        assert "SECRET_CLASSIFIED_SUCCESSOR" not in json.dumps(clean_hidden)
        assert "SECRET_CLASSIFIED_PREDECESSOR" not in json.dumps(clean_hidden)
        _assert_no_pressure_keys(clean_hidden)
        _assert_no_ep_accumulator_keys(clean_hidden)

        # Mixed claim keeps contested warning + ONLY visible NAND (never hidden h_nand)
        clean_mixed = by_id[c_mixed]
        assert clean_mixed.get("warnings") == ["contested"]
        assert clean_mixed["conflicts"]["contested"] is True
        mixed_nand_ids = [n["point_id"] for n in clean_mixed["conflicts"]["nands"]]
        assert p_vis_nand in mixed_nand_ids
        assert h_nand not in mixed_nand_ids
        assert "SECRET_VELOXGRID_POSTMORTEM" not in json.dumps(clean_mixed)
        assert "variance" not in clean_mixed["ep"]
        _assert_no_ep_accumulator_keys(clean_mixed)

        # Fully visible claim retains its visible variance from the filtered block
        clean_pub = by_id[s_pub]
        assert "variance" in clean_pub["ep"]
        assert clean_pub["ep"]["variance"] is not None

        # 1b. Direct project_item(item, filtered_block, visibility_filtered=True)
        #     without an ambient scope also scrubs stale warnings/conflicts/EP props
        #     while preserving unrelated non-contested warnings.
        filtered_blocks = assemble_why_blocks(
            proj, [c_hidden_only], visible_ids=caller_vis,
        )
        direct_proj = project_item(
            vis_item_with_other_warning,
            filtered_blocks[c_hidden_only],
            visibility_filtered=True,
        )
        assert direct_proj.get("warnings") == ["low_sample_size"]
        assert "conflicts" not in direct_proj
        assert direct_proj["ep"]["contested"] is False
        assert "variance" not in direct_proj["ep"]
        assert "conflict" not in direct_proj["ep"]
        assert "superseded_by" not in direct_proj
        assert direct_proj.get("supersedes", []) == []
        _assert_no_pressure_keys(direct_proj)
        _assert_no_ep_accumulator_keys(direct_proj)

        # ── Finding 2: fetch_point_epistemic_state & search/recall under W4=0 ─
        monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "0")

        # 2a. fetch_point_epistemic_state preconditions (unfiltered)
        st_unfilt = fetch_point_epistemic_state(
            g, [p_superseded, p_superseder, p_multi_succ, h_successor],
        )
        assert st_unfilt[p_superseded]["superseded_by"]["id"] == h_successor
        assert "SECRET_CLASSIFIED_SUCCESSOR" in st_unfilt[p_superseded]["superseded_by"]["content_snippet"]
        assert st_unfilt[p_superseded]["subject"]["id"] == h_subj
        assert {s["id"] for s in st_unfilt[p_superseder]["supersedes"]} == {
            v_predecessor, h_predecessor,
        }
        assert st_unfilt[p_multi_succ]["superseded_by"]["id"] == h_newer_succ

        # Filtered via explicit visible_ids and via ambient ep_visibility_scope
        for mode in ("explicit", "ambient"):
            if mode == "explicit":
                st_filt = fetch_point_epistemic_state(
                    g,
                    [p_superseded, p_superseder, p_multi_succ, h_successor],
                    visible_ids=caller_vis,
                )
            else:
                with ep_visibility_scope(caller_vis):
                    st_filt = fetch_point_epistemic_state(
                        g, [p_superseded, p_superseder, p_multi_succ, h_successor],
                    )
            assert h_successor not in st_filt
            assert st_filt[p_superseded]["superseded_by"] is None
            assert st_filt[p_superseded]["subject"] is None
            assert [s["id"] for s in st_filt[p_superseder]["supersedes"]] == [v_predecessor]
            # Newer hidden successor skipped so older visible successor surfaces cleanly
            assert st_filt[p_multi_succ]["superseded_by"]["id"] == v_older_succ
            dumped_st = json.dumps(st_filt)
            assert h_successor not in dumped_st
            assert h_predecessor not in dumped_st
            assert h_newer_succ not in dumped_st
            assert h_subj not in dumped_st
            assert "SECRET_CLASSIFIED_SUCCESSOR" not in dumped_st
            assert "SECRET_CLASSIFIED_PREDECESSOR" not in dumped_st
            assert "SECRET_NEWER_SUCCESSOR" not in dumped_st
            assert "SecretVeloxgridTeam" not in dumped_st

        assert fetch_point_epistemic_state(
            g, [p_superseded], visible_ids=frozenset(),
        ) == {}

        # Explicit visible_ids on assemble_why_blocks (with NO ambient scope)
        # must forward visible_ids to fetch_point_epistemic_state so the visible
        # older successor surfaces when the newest successor is hidden.
        unfilt_why_multi = assemble_why_blocks(proj, [p_multi_succ])[p_multi_succ]
        assert unfilt_why_multi["supersession"]["superseded_by"]["point_id"] == h_newer_succ
        filt_why_multi = assemble_why_blocks(
            proj, [p_multi_succ], visible_ids=caller_vis,
        )[p_multi_succ]
        assert filt_why_multi["supersession"]["superseded_by"]["point_id"] == v_older_succ
        assert "60 days" in (filt_why_multi["supersession"]["successor_label"] or "")
        dumped_why_multi = json.dumps(filt_why_multi)
        assert h_newer_succ not in dumped_why_multi
        assert "SECRET_NEWER_SUCCESSOR" not in dumped_why_multi

        # 2b. search_knowledge / _tortoise_fts_query under W4=0 (default OFF)
        # Precondition: unfiltered search surfaces hidden superseded_by/supersedes
        unfilt_search = sdk.search_knowledge(
            "veloxgrid archival", limit=20, scope="all",
        )
        unfilt_search_by_id = {r["id"]: r for r in unfilt_search}
        assert p_superseded in unfilt_search_by_id
        assert unfilt_search_by_id[p_superseded]["superseded_by"]["id"] == h_successor
        assert h_predecessor in {
            s["id"] for s in unfilt_search_by_id[p_superseder].get("supersedes", [])
        }

        with ep_visibility_scope(caller_vis):
            filt_search = sdk.search_knowledge(
                "veloxgrid archival", limit=20, scope="all",
            )
            filt_fts = sdk._tortoise_fts_query(
                "veloxgrid archival", limit=20, include_terminal=True,
            )
        for surface_rows in (filt_search, filt_fts):
            filt_search_by_id = {r["id"]: r for r in surface_rows}
            assert set(filt_search_by_id).issubset(caller_vis)
            assert p_superseded in filt_search_by_id
            assert p_superseder in filt_search_by_id
            assert "superseded_by" not in filt_search_by_id[p_superseded]
            assert filt_search_by_id[p_superseded].get("subject") is None
            assert [
                s["id"] for s in filt_search_by_id[p_superseder].get("supersedes", [])
            ] == [v_predecessor]
            dumped_search = json.dumps(surface_rows)
            for secret_tok in (
                h_successor, h_predecessor, h_newer_succ, h_subj,
                "SECRET_CLASSIFIED_SUCCESSOR",
                "SECRET_CLASSIFIED_PREDECESSOR",
                "SECRET_NEWER_SUCCESSOR",
                "SecretVeloxgridTeam",
            ):
                assert secret_tok not in dumped_search

        # 2c. _recall_state(visible_ids=caller_vis) under W4=0 (default OFF)
        filt_recall = sdk._recall_state(
            "veloxgrid archival",
            limit=20,
            include_superseded=True,
            visible_ids=caller_vis,
        )
        filt_recall_by_id = {r["id"]: r for r in filt_recall}
        assert set(filt_recall_by_id).issubset(caller_vis)
        assert p_superseded in filt_recall_by_id
        assert p_superseder in filt_recall_by_id
        assert "superseded_by" not in filt_recall_by_id[p_superseded]
        assert [
            s["id"] for s in filt_recall_by_id[p_superseder].get("supersedes", [])
        ] == [v_predecessor]
        dumped_recall = json.dumps(filt_recall)
        for secret_tok in (
            h_successor, h_predecessor, h_newer_succ, h_subj,
            "SECRET_CLASSIFIED_SUCCESSOR",
            "SECRET_CLASSIFIED_PREDECESSOR",
            "SECRET_NEWER_SUCCESSOR",
            "SecretVeloxgridTeam",
        ):
            assert secret_tok not in dumped_recall
    finally:
        sdk.close()


def test_16596_non_point_gaps_variance_and_assessment_indicator_visibility(
    tmp_path, monkeypatch,
):
    """PR #16617 review comment 7814796512 regressions:
    1. `GapsRanker.rerank(..., visible_ids=vis)` sweeps non-Point epistemic
       labels (`:Object`) in `visible_point_evidence_counts` so a visible
       `:Object` with a hidden incident edge scrubs global `variance` (and
       retains visible incoming IMPL counts), while a fully visible `:Object`
       keeps its `variance`.
    2. `_assemble_assessments` / `assemble_why_blocks` redacts hidden
       `indicator_id` to `None` under an active `visible_ids` scope while
       preserving visible and unfiltered `indicator_id` values.
    """
    from tortoise.ranking import GapsRanker

    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_obj_ind.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # ── 1. Non-Point (:Object) GapsRanker variance & incoming counts ──
        obj_hidden_edge = sdk.create_entity("object", name="GoalHiddenNand")["node"]["id"]
        obj_clean = sdk.create_entity("object", name="GoalFullyVisible")["node"]["id"]
        s_pub = _claim(sdk, "Public supporter for goal objects")
        h_att = _claim(sdk, "SECRET_HIDDEN_OBJECT_ATTACKER")

        proj = sdk._get_proj()
        g = proj.g

        # Give both Objects persisted posteriors with wide variance (>0.04)
        for oid in (obj_hidden_edge, obj_clean):
            g._query(
                "MATCH (o:Object {id:$id}) "
                "SET o.ep_alpha = 2.0, o.ep_beta = 2.0, o.baseline_set = true, "
                "    o.posterior_alpha = 2.0, o.posterior_beta = 2.0, "
                "    o.confidence = 0.5, o.ep_conflict = 0.7",
                params={"id": oid},
            )

        # Public direct IMPL into both objects, plus a HIDDEN direct NAND into obj_hidden_edge
        g._query(
            "MATCH (s:Point {id:$sid}), (o1:Object {id:$o1}), (o2:Object {id:$o2}), "
            "      (h:Point {id:$hid}) "
            "CREATE (s)-[:IMPL {direction:'->'}]->(o1), "
            "       (s)-[:IMPL {direction:'->'}]->(o2), "
            "       (h)-[:NAND {direction:'->'}]->(o1)",
            params={"sid": s_pub, "o1": obj_hidden_edge, "o2": obj_clean, "hid": h_att},
        )

        # ── 2. Derived judgements on obj_clean with hidden vs visible indicatorId ─
        j_hidden_ind = _claim(sdk, "Goal judgement referencing hidden indicator")
        j_vis_ind = _claim(sdk, "Goal judgement referencing visible indicator")
        ind_hidden = sdk.create_entity("object", name="SecretIndicatorMetric")["node"]["id"]
        ind_vis = sdk.create_entity("object", name="PublicIndicatorMetric")["node"]["id"]
        op_j1 = sdk._create_point("statement", "op_j1", dedup=False)["id"]
        op_j2 = sdk._create_point("statement", "op_j2", dedup=False)["id"]

        g._query(
            "MATCH (j1:Point {id:$j1}), (j2:Point {id:$j2}), "
            "      (op1:Point {id:$op1}), (op2:Point {id:$op2}), "
            "      (g_obj:Object {id:$gid}) "
            "SET j1.claimClass = 'derived', j1.judgementState = 'amber', "
            "    j1.judgementReason = 'threshold crossed', j1.comparator = '<=', "
            "    j1.threshold = 50.0, j1.indicatorId = $ind_h, "
            "    j1.evaluatedAt = '2026-12-10T10:00:00Z', "
            "    j2.claimClass = 'derived', j2.judgementState = 'green', "
            "    j2.judgementReason = 'within target', j2.comparator = '<=', "
            "    j2.threshold = 50.0, j2.indicatorId = $ind_v, "
            "    j2.evaluatedAt = '2026-12-09T10:00:00Z', "
            "    op1.is_operator = true, op1.op_type = 'IMPL', "
            "    op2.is_operator = true, op2.op_type = 'IMPL' "
            "CREATE (j1)-[:INPUT {idx:0}]->(op1)-[:IMPL {idx:1}]->(g_obj), "
            "       (j2)-[:INPUT {idx:0}]->(op2)-[:IMPL {idx:1}]->(g_obj)",
            params={
                "j1": j_hidden_ind,
                "j2": j_vis_ind,
                "op1": op_j1,
                "op2": op_j2,
                "gid": obj_clean,
                "ind_h": ind_hidden,
                "ind_v": ind_vis,
            },
        )

        caller_vis = frozenset({
            obj_hidden_edge, obj_clean, s_pub, j_hidden_ind, j_vis_ind, ind_vis,
        })

        # Unfiltered GapsRanker preconditions: both Objects carry variance and
        # obj_hidden_edge carries incoming_nand >= 1.
        unfilt_gaps = {
            r["id"]: r["gaps_ranking"]
            for r in GapsRanker(proj).rerank([{"id": obj_hidden_edge}, {"id": obj_clean}])
        }
        assert "variance" in unfilt_gaps[obj_hidden_edge]
        assert unfilt_gaps[obj_hidden_edge]["incoming_nand"] >= 1
        assert "variance" in unfilt_gaps[obj_clean]

        # Filtered GapsRanker: hidden NAND on :Object scrubs variance & incoming_nand
        # while keeping visible incoming_impl=1; fully visible :Object retains variance.
        filt_gaps = {
            r["id"]: r["gaps_ranking"]
            for r in GapsRanker(proj).rerank(
                [{"id": obj_hidden_edge}, {"id": obj_clean}],
                visible_ids=caller_vis,
            )
        }
        assert "variance" not in filt_gaps[obj_hidden_edge]
        assert filt_gaps[obj_hidden_edge]["incoming_nand"] == 0
        assert filt_gaps[obj_hidden_edge]["incoming_impl"] == 1
        assert filt_gaps[obj_hidden_edge].get("contested") is not True
        assert "variance" in filt_gaps[obj_clean]
        # 1 direct IMPL (s_pub) + 2 visible operator IMPLs (j_hidden_ind, j_vis_ind)
        assert filt_gaps[obj_clean]["incoming_impl"] == 3

        # Unfiltered assessments surface both indicator_ids.
        unfilt_why = assemble_why_blocks(proj, [obj_clean])[obj_clean]
        unfilt_assess = {a["judgement_id"]: a for a in unfilt_why["assessment"]}
        assert unfilt_assess[j_hidden_ind]["indicator_id"] == ind_hidden
        assert unfilt_assess[j_vis_ind]["indicator_id"] == ind_vis

        # Filtered assessments redact hidden indicator_id to None while keeping
        # visible indicator_id intact.
        filt_why = assemble_why_blocks(
            proj, [obj_clean], visible_ids=caller_vis,
        )[obj_clean]
        filt_assess = {a["judgement_id"]: a for a in filt_why["assessment"]}
        assert filt_assess[j_hidden_ind]["indicator_id"] is None
        assert filt_assess[j_vis_ind]["indicator_id"] == ind_vis
        assert ind_hidden not in json.dumps(filt_why)
    finally:
        sdk.close()


def test_16596_navigation_ep_stripping_and_visibility_scope(tmp_path, monkeypatch):
    """PR #16617 review comment 7815620648 [P1] regression:
    `walk` / `_parse_node_with_identity` / `entityProfile` (reached via
    `sdk.explore_connections(include_content=False)` and `include_content=True`)
    and `tortoise_traverse` must:
    1. Strip `ep_support_pressure`, `ep_attack_pressure`, and stored embedding
       vectors on root and ALL neighbour/traversed nodes unconditionally.
    2. Under `ep_visibility_scope`, also strip `ep_conflict`, `posterior_alpha`,
       `posterior_beta`, `ep_alpha`, `ep_beta` on root and ALL neighbours,
       omit hidden neighbours (and operators with hidden endpoints, and nodes
       reachable only through hidden bridges), and refuse hidden roots.
    """
    from tortoise.navigation import entityProfile, tortoise_traverse

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_nav.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        p_root = _claim(sdk, "Public root claim for navigation visibility test")
        p_vis = _claim(sdk, "Public visible neighbour claim")
        p_post_only = _claim(sdk, "Public posterior-only claim for confidenceMin")
        p_hidden = _claim(sdk, "SECRET_NAV_HIDDEN_NEIGHBOUR_CLAIM")
        p_behind_hidden = _claim(sdk, "Public claim reachable only via hidden bridge")
        obj_vis = sdk.create_entity("object", name="VisibleNavObject")["node"]["id"]

        # Visible operator between p_root and p_vis, hidden operator between p_root and p_hidden
        op_vis_res = sdk._create_operator("IMPL", p_root, [p_vis])
        op_vis = op_vis_res.get("operator_id") or op_vis_res.get("id")
        op_hid_res = sdk._create_operator("NAND", p_root, [p_hidden])
        op_hid = op_hid_res.get("operator_id") or op_hid_res.get("id")
        sdk._create_edge("aboutObject", p_root, obj_vis)

        proj = sdk._get_proj()
        g = proj.g

        # Direct edges: p_root -> p_post_only, p_root -> p_hidden -> p_behind_hidden
        g._query(
            "MATCH (r:Point {id:$r}), (po:Point {id:$po}), "
            "      (h:Point {id:$h}), (bh:Point {id:$bh}) "
            "CREATE (r)-[:IMPL]->(po), "
            "       (r)-[:IMPL]->(h), "
            "       (h)-[:IMPL]->(bh)",
            params={"r": p_root, "po": p_post_only, "h": p_hidden, "bh": p_behind_hidden},
        )

        # Populate internal EP props + embedding vectors on root and visible neighbour
        for pid, conf in ((p_root, 0.65), (p_vis, 0.72)):
            g._query(
                "MATCH (n:Point {id:$id}) "
                "SET n.confidence = $conf, "
                "    n.posterior_alpha = 6.5, n.posterior_beta = 3.5, "
                "    n.ep_alpha = 4.0, n.ep_beta = 2.0, "
                "    n.ep_conflict = 0.81, "
                "    n.ep_support_pressure = 1.7, n.ep_attack_pressure = 0.9, "
                "    n.embedding = [0.1, 0.2, 0.3], n.embeddingText = 'vec-text'",
                params={"id": pid, "conf": conf},
            )
        # Posterior-only claim (no confidence mirror) for confidenceMin parity
        g._query(
            "MATCH (n:Point {id:$id}) "
            "REMOVE n.confidence "
            "SET n.posterior_alpha = 9.0, n.posterior_beta = 1.0, "
            "    n.ep_conflict = 0.66, "
            "    n.ep_support_pressure = 2.1, n.ep_attack_pressure = 0.2, "
            "    n.embedding = [0.4, 0.5, 0.6]",
            params={"id": p_post_only},
        )

        # Precondition: raw graph stores all internal EP props and embedding on p_vis
        raw_vis_props = dict(
            g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": p_vis},
            ).result_set[0][0]
        )
        assert {
            "ep_support_pressure", "ep_attack_pressure", "ep_conflict",
            "posterior_alpha", "posterior_beta", "ep_alpha", "ep_beta",
            "embedding", "embeddingText",
        } <= set(raw_vis_props)

        # 1. Unfiltered reads: strip pressure props & embedding vectors on root + ALL neighbours,
        #    while confirming hidden neighbour IS reachable unfiltered (precondition).
        unfilt_profile = sdk.explore_connections(p_root, hops=2, include_content=False)
        unfilt_traverse = tortoise_traverse(proj.db, proj.graph_name, p_root, max_hops=2)
        unfilt_expand = sdk.explore_connections(p_root, hops=2, include_content=True)

        for payload in (unfilt_profile, unfilt_traverse):
            _assert_no_pressure_keys(payload)
            dumped = json.dumps(payload)
            assert '"embedding"' not in dumped
            assert '"embeddingText"' not in dumped

        unfilt_point_ids = {p["id"] for p in unfilt_profile["connected"]["points"]}
        assert {p_vis, p_post_only, p_hidden, p_behind_hidden} <= unfilt_point_ids
        assert p_hidden in {e["related_id"] for e in unfilt_expand}

        # 2. Scoped reads under ep_visibility_scope: strip ALL internal EP props +
        #    embeddings on root & neighbours AND drop hidden nodes/operators/bridges.
        caller_vis = frozenset({p_root, p_vis, p_post_only, p_behind_hidden, obj_vis})
        with ep_visibility_scope(caller_vis):
            scoped_profile = sdk.explore_connections(p_root, hops=2, include_content=False)
            scoped_traverse = tortoise_traverse(proj.db, proj.graph_name, p_root, max_hops=2)
            scoped_expand = sdk.explore_connections(p_root, hops=2, include_content=True)
            scoped_floor = entityProfile(
                proj.db, proj.graph_name, p_root, hops=2, confidenceMin=0.5,
            )
            hidden_root_profile = sdk.explore_connections(p_hidden, hops=1, include_content=False)
            hidden_root_traverse = tortoise_traverse(proj.db, proj.graph_name, p_hidden, max_hops=1)
            hidden_root_expand = sdk.explore_connections(p_hidden, hops=1, include_content=True)

        for payload in (scoped_profile, scoped_traverse, scoped_floor):
            _assert_no_pressure_keys(payload)
            _assert_no_ep_accumulator_keys(payload)
            dumped = json.dumps(payload)
            assert '"embedding"' not in dumped
            assert '"embeddingText"' not in dumped
            assert p_hidden not in dumped
            assert op_hid not in dumped
            assert p_behind_hidden not in dumped
            assert "SECRET_NAV_HIDDEN_NEIGHBOUR_CLAIM" not in dumped

        # Shared mean confidence retained on visible nodes
        assert scoped_profile["entity"]["confidence"] == pytest.approx(0.65)
        scoped_pts_by_id = {p["id"]: p for p in scoped_profile["connected"]["points"]}
        assert set(scoped_pts_by_id) == {p_vis, p_post_only}
        assert scoped_pts_by_id[p_vis]["confidence"] == pytest.approx(0.72)
        assert {o["id"] for o in scoped_profile["connected"]["objects"]} == {obj_vis}
        assert {op["id"] for op in scoped_profile["connected"]["operators"]} == {op_vis}

        # Traverse agrees on visible nodes and drops hidden nodes/operators/bridges
        trav_ids = {n["node"]["id"] for n in scoped_traverse["nodes"]}
        assert trav_ids == {p_vis, p_post_only, obj_vis, op_vis}

        # Expand arm (include_content=True) drops hidden peer & hidden operator
        expand_dumped = json.dumps(scoped_expand)
        assert p_hidden not in expand_dumped
        assert op_hid not in expand_dumped
        assert p_behind_hidden not in expand_dumped
        assert "SECRET_NAV_HIDDEN_NEIGHBOUR_CLAIM" not in expand_dumped
        expand_related_ids = {e["related_id"] for e in scoped_expand}
        assert {p_vis, p_post_only, obj_vis} <= expand_related_ids

        # confidenceMin still admits visible posterior-only claim (mean 0.9 >= 0.5)
        # even though posterior_alpha/posterior_beta are stripped from wire payload
        floor_pt_ids = {p["id"] for p in scoped_floor["connected"]["points"]}
        assert {p_vis, p_post_only} <= floor_pt_ids

        # Hidden root returns empty on all three doors
        assert hidden_root_profile["entity"] == {}
        assert all(not v for v in hidden_root_profile["connected"].values())
        assert hidden_root_traverse == {"entity": {}, "nodes": []}
        assert hidden_root_expand == []
    finally:
        sdk.close()


def test_16596_entity_ranking_visibility_invariance(tmp_path, monkeypatch):
    """PR #16617 review comment 7815620648 [P2] regression:
    Under an active visibility scope (explicit `visible_ids` OR ambient
    `ep_visibility_scope`), `fetch_entity_signals`, `GraphRanker`, and
    `StateRanker` must compute a visible entity's `claim_degree`, mean
    `confidence`, `ep_state`, and ranking score strictly from visible `about*`
    claims — adding hidden `about*` claims about a visible entity must produce
    zero change in any of those outputs. Also verifies `GraphRanker` event
    signals ignore hidden `aboutObject` / `PRODUCES` targets.
    """
    from tortoise.ranking import GraphRanker, StateRanker, fetch_entity_signals

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_entity_rank.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        obj_a = sdk.create_entity("object", name="VisibleEntityWithClaim")["node"]["id"]
        obj_b = sdk.create_entity("object", name="VisibleEntityNoVisibleClaims")["node"]["id"]
        c_vis = _claim(sdk, "Public claim about entity A")

        proj = sdk._get_proj()
        g = proj.g

        # Wire visible claim to obj_a with measured confidence = 0.6
        sdk._create_edge("aboutObject", c_vis, obj_a)
        g._query(
            "MATCH (p:Point {id:$id}) "
            "SET p.confidence = 0.6, p.posterior_alpha = 6.0, "
            "    p.posterior_beta = 4.0, p.ep_alpha = 2.0, p.ep_beta = 2.0, "
            "    p.baseline_set = true",
            params={"id": c_vis},
        )

        # Also create an Event with 1 visible aboutObject (separate Object) and 1 visible PRODUCES Point
        obj_evt = sdk.create_entity("object", name="VisibleEventObject")["node"]["id"]
        evt_id = "evt-16596-vis"
        g._query(
            "CREATE (e:Event {eventId:$eid, id:$eid, startedAt:'2026-12-10T00:00:00Z'}) "
            "WITH e MATCH (o:Object {id:$oid}), (p:Point {id:$pid}) "
            "CREATE (e)-[:aboutObject]->(o), (e)-[:PRODUCES]->(p)",
            params={"eid": evt_id, "oid": obj_evt, "pid": c_vis},
        )

        caller_vis = frozenset({obj_a, obj_b, obj_evt, c_vis, evt_id})
        entity_rows = [
            {"id": obj_a, "entity_type": "object", "similarity": 0.7},
            {"id": obj_b, "entity_type": "object", "similarity": 0.7},
        ]
        event_rows = [{"id": evt_id, "similarity": 0.7}]

        # ── Baseline snapshot BEFORE any hidden claims exist ──
        base_sigs = fetch_entity_signals(
            proj, [obj_a, obj_b], entity_type="object",
            point_signals=StateRanker(proj)._fetch_point_signals,
            visible_ids=caller_vis,
        )
        base_graph_explicit = GraphRanker(proj).rerank(
            entity_rows, entity_type="object", visible_ids=caller_vis,
        )
        base_state_explicit = StateRanker(proj).rerank(
            entity_rows, visible_ids=caller_vis,
        )
        base_event_explicit = GraphRanker(proj).rerank(
            event_rows, entity_type="event", visible_ids=caller_vis,
        )

        assert base_sigs[obj_a]["degree"] == 1
        assert base_sigs[obj_a]["confidence"] == pytest.approx(0.6)
        assert base_sigs[obj_a]["ep_state"] == "measured"
        assert base_sigs[obj_b]["degree"] == 0
        assert base_sigs[obj_b]["confidence"] is None
        assert base_sigs[obj_b]["ep_state"] == "absent"

        # ── Add HIDDEN claims about BOTH obj_a and obj_b + hidden event targets ──
        obj_hidden = sdk.create_entity("object", name="SecretHiddenObject")["node"]["id"]
        hidden_claims = [
            _claim(sdk, f"SECRET_HIDDEN_ABOUT_CLAIM_{i}")
            for i in range(3)
        ]
        for hcid in hidden_claims:
            sdk._create_edge("aboutObject", hcid, obj_a)
            sdk._create_edge("aboutObject", hcid, obj_b)
            g._query(
                "MATCH (p:Point {id:$id}) "
                "SET p.confidence = 0.98, p.posterior_alpha = 49.0, "
                "    p.posterior_beta = 1.0, p.ep_alpha = 2.0, p.ep_beta = 2.0, "
                "    p.baseline_set = true",
                params={"id": hcid},
            )
        g._query(
            "MATCH (e:Event {eventId:$eid}), (oh:Object {id:$oh}), (hp:Point {id:$hp}) "
            "CREATE (e)-[:aboutObject]->(oh), (e)-[:PRODUCES]->(hp)",
            params={"eid": evt_id, "oh": obj_hidden, "hp": hidden_claims[0]},
        )

        # Precondition: unfiltered reads DO see the hidden claims & change rank/metrics
        unfilt_sigs = fetch_entity_signals(
            proj, [obj_a, obj_b], entity_type="object",
            point_signals=StateRanker(proj)._fetch_point_signals,
        )
        assert unfilt_sigs[obj_a]["degree"] == 4
        assert unfilt_sigs[obj_a]["confidence"] > 0.85
        assert unfilt_sigs[obj_b]["degree"] == 3
        assert unfilt_sigs[obj_b]["confidence"] == pytest.approx(0.98)
        assert unfilt_sigs[obj_b]["ep_state"] == "measured"

        unfilt_graph = GraphRanker(proj).rerank(entity_rows, entity_type="object")
        unfilt_state = StateRanker(proj).rerank(entity_rows)
        # Unfiltered obj_b has mean 0.98 vs obj_a's 0.885 → obj_b outranks obj_a
        assert unfilt_graph[0]["id"] == obj_b
        assert unfilt_state[0]["id"] == obj_b

        # ── Filtered reads: ZERO change from baseline (explicit AND ambient scope) ──
        after_sigs_explicit = fetch_entity_signals(
            proj, [obj_a, obj_b], entity_type="object",
            point_signals=StateRanker(proj)._fetch_point_signals,
            visible_ids=caller_vis,
        )
        after_graph_explicit = GraphRanker(proj).rerank(
            entity_rows, entity_type="object", visible_ids=caller_vis,
        )
        after_state_explicit = StateRanker(proj).rerank(
            entity_rows, visible_ids=caller_vis,
        )
        after_event_explicit = GraphRanker(proj).rerank(
            event_rows, entity_type="event", visible_ids=caller_vis,
        )

        with ep_visibility_scope(caller_vis):
            after_sigs_ambient = fetch_entity_signals(
                proj, [obj_a, obj_b], entity_type="object",
                point_signals=StateRanker(proj)._fetch_point_signals,
            )
            after_graph_ambient = GraphRanker(proj).rerank(
                entity_rows, entity_type="object",
            )
            after_state_ambient = StateRanker(proj).rerank(entity_rows)
            after_event_ambient = GraphRanker(proj).rerank(
                event_rows, entity_type="event",
            )

        for sigs in (after_sigs_explicit, after_sigs_ambient):
            assert sigs == base_sigs

        for ranked in (after_graph_explicit, after_graph_ambient):
            assert [r["id"] for r in ranked] == [obj_a, obj_b]
            assert [r["graph_ranking"] for r in ranked] == [
                r["graph_ranking"] for r in base_graph_explicit
            ]

        for ranked in (after_state_explicit, after_state_ambient):
            assert [r["id"] for r in ranked] == [obj_a, obj_b]
            assert [r["recall_ranking"] for r in ranked] == [
                r["recall_ranking"] for r in base_state_explicit
            ]

        for ranked in (after_event_explicit, after_event_ambient):
            assert ranked[0]["graph_ranking"] == base_event_explicit[0]["graph_ranking"]

        # Entity with ONLY hidden claims must report signals_informative=False
        only_hidden_ranker = GraphRanker(proj)
        only_hidden_ranker.rerank(
            [{"id": obj_b, "similarity": 0.7}],
            entity_type="object",
            visible_ids=caller_vis,
        )
        assert only_hidden_ranker.signals_informative is False
    finally:
        sdk.close()


def test_16596_topic_summarize_explicit_visible_ids_blocks_hidden_multitarget_operators(
    tmp_path, monkeypatch,
):
    """PR #16617 review comment 7816758607 [P2]/[P3] regression:
    Calling `topic_summarize` / `sdk._topic_summarize` with an explicit
    `visible_ids` (no ambient `ep_visibility_scope`) when a hidden multi-target
    NAND/IMPL operator links a hidden source to visible sibling points must:
      1. Drop the hidden operator from `argument_structure.nand_conflicts`,
         `impl_chains`, `relationships`, and `disputed_pairs` (zero leaked
         `operator_id`).
      2. Never pull a visible sibling target into the topic neighborhood via
         hop expansion through a hidden-endpoint operator (or via a hidden
         Subject/Object entity).
      3. Still surface fully-visible operators and fully-visible hop neighbours
         cleanly.
    Also verifies `_READ_WAVE_WIDTH` is sized for all 6 concurrent members of
    `get_relationships_bounded` when visibility is active (`[P3]`).
    """
    from tortoise.search_engine import _READ_WAVE_WIDTH, get_relationships_bounded
    from tortoise.topic_summarization import topic_summarize

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    assert _READ_WAVE_WIDTH == 6

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16596_topic_multitarget.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        # Visible seeds matching topic "zephyrgrid"
        seed_t1 = _claim(
            sdk, "Zephyrgrid primary consensus protocol guarantees liveness",
            alpha=8.0, beta=2.0,
        )
        sibling_seeded = _claim(
            sdk, "Zephyrgrid secondary checkpoint sync preserves ordering",
            alpha=8.0, beta=2.0,
        )

        # Visible non-seed siblings (do NOT mention "zephyrgrid"):
        # reachable ONLY via hidden-source multi-target operators
        sibling_nand = _claim(
            sdk, "Regional quorum handoff avoids write stalls",
            alpha=8.0, beta=2.0,
        )
        sibling_impl = _claim(
            sdk, "Snapshot compaction finishes within maintenance window",
            alpha=8.0, beta=2.0,
        )

        # Visible non-seed claim linked ONLY via a hidden Object matching "zephyrgrid"
        vis_via_hidden_obj = _claim(
            sdk, "Background scrubber verifies checksums nightly",
            alpha=10.0, beta=1.0,
        )
        hidden_obj = sdk.create_entity("object", name="zephyrgrid-classified-cluster")["node"]["id"]
        sdk._create_edge("aboutObject", vis_via_hidden_obj, hidden_obj)

        # Visible non-seed neighbours connected via FULLY-VISIBLE operators
        vis_hop_impl = _claim(
            sdk, "Deterministic leader election bounds failover latency",
            alpha=12.0, beta=1.0,
        )
        vis_hop_nand = _claim(
            sdk, "Observed partition test triggered leader churn under load",
            alpha=6.0, beta=4.0,
        )

        # Hidden attacker / supporter sources excluded from caller_vis
        hidden_src = _claim(
            sdk, "SECRET_ZEPHYRGRID_INCIDENT_SOURCE_CLAIM",
            alpha=12.0, beta=1.0,
        )
        hidden_src_impl = _claim(
            sdk, "SECRET_ZEPHYRGRID_SUPPORT_SOURCE_CLAIM",
            alpha=12.0, beta=1.0,
        )

        # Hidden multi-target NAND/IMPL operators (hidden source + 2 visible targets)
        op_hidden_nand_seeded = sdk._create_operator(
            "NAND", hidden_src, [seed_t1, sibling_seeded], direction="->",
        )["id"]
        op_hidden_nand_hop = sdk._create_operator(
            "NAND", hidden_src, [seed_t1, sibling_nand], direction="->",
        )["id"]
        op_hidden_impl_hop = sdk._create_operator(
            "IMPL", hidden_src_impl, [seed_t1, sibling_impl], direction="->",
        )["id"]

        # Fully-visible operators connecting seed_t1 to visible hop neighbours
        op_vis_impl = sdk._create_operator(
            "IMPL", seed_t1, [vis_hop_impl], direction="->",
        )["id"]
        op_vis_nand = sdk._create_operator(
            "NAND", vis_hop_nand, [seed_t1], direction="bidirectional",
        )["id"]

        _run_v347_ep(sdk)

        g = sdk._get_proj().g
        # Caller sees all public claims (NOT hidden_src, NOT hidden_obj)
        caller_vis = frozenset({
            seed_t1,
            sibling_seeded,
            sibling_nand,
            sibling_impl,
            vis_via_hidden_obj,
            vis_hop_impl,
            vis_hop_nand,
        })

        # Precondition (unfiltered): hidden-source operators and hidden-bridged
        # siblings DO appear in unfiltered topic_summarize.
        unfilt = topic_summarize(g, "zephyrgrid", max_hops=1)
        unfilt_rel_ids = set(unfilt.argument_structure.relationships)
        assert {
            seed_t1, sibling_seeded, sibling_nand, sibling_impl,
            vis_via_hidden_obj, vis_hop_impl, vis_hop_nand,
        } <= unfilt_rel_ids
        unfilt_dumped = json.dumps(unfilt.to_dict())
        assert op_hidden_nand_seeded in unfilt_dumped
        assert op_hidden_nand_hop in unfilt_dumped
        assert op_hidden_impl_hop in unfilt_dumped

        # Filtered with EXPLICIT visible_ids (NO ambient ep_visibility_scope):
        filtered_ts = topic_summarize(
            g, "zephyrgrid", max_hops=1, visible_ids=caller_vis,
        )
        filtered_sdk = sdk._topic_summarize(
            "zephyrgrid", max_hops=1, visible_ids=caller_vis,
        )

        # 1. Hidden operators and hidden source must NOT appear anywhere in
        #    argument_structure.nand_conflicts, impl_chains, relationships, or to_dict().
        for payload in (
            filtered_ts.to_dict(),
            filtered_sdk,
            filtered_ts.argument_structure.relationships,
        ):
            dumped = json.dumps(payload, default=str)
            for forbidden in (
                op_hidden_nand_seeded,
                op_hidden_nand_hop,
                op_hidden_impl_hop,
                hidden_src,
                hidden_src_impl,
                hidden_obj,
                sibling_nand,
                sibling_impl,
                vis_via_hidden_obj,
            ):
                assert forbidden not in dumped, (
                    f"leaked hidden/hidden-bridged id {forbidden} in topic summary"
                )

        # 2. Topic neighborhood contains ONLY the visible seeds + visible-operator
        #    hop neighbours (never hidden-operator siblings or hidden-object seeds).
        expected_neighborhood = {seed_t1, sibling_seeded, vis_hop_impl, vis_hop_nand}
        assert filtered_ts.total_points == len(expected_neighborhood)
        assert filtered_sdk["total_points"] == len(expected_neighborhood)
        assert set(filtered_ts.argument_structure.relationships) == expected_neighborhood

        # 3. Fully-visible operators and fully-visible hop neighbours ARE surfaced.
        impl_op_ids = {
            e["operator_id"] for e in filtered_ts.argument_structure.impl_chains
        }
        nand_op_ids = {
            e["operator_id"] for e in filtered_ts.argument_structure.nand_conflicts
        }
        assert op_vis_impl in impl_op_ids
        assert op_vis_nand in nand_op_ids
        assert op_vis_impl in {
            e["operator_id"] for e in filtered_sdk["argument_structure"]["impl_chains"]
        }
        assert op_vis_nand in {
            e["operator_id"] for e in filtered_sdk["argument_structure"]["nand_conflicts"]
        }

        # Bonus check: get_relationships_bounded under explicit visible_ids drops
        # hidden-endpoint multi-target operators while preserving visible ones.
        bounded = get_relationships_bounded(g, [seed_t1], visible_ids=caller_vis)
        bounded_op_ids = {r.get("operator_id") for r in bounded[seed_t1]}
        assert {op_vis_impl, op_vis_nand} <= bounded_op_ids
        assert op_hidden_nand_seeded not in bounded_op_ids
        assert op_hidden_nand_hop not in bounded_op_ids
        assert op_hidden_impl_hop not in bounded_op_ids
    finally:
        sdk.close()


def test_16596_production_resolver_binding_http_and_mcp_end_to_end(
    tmp_path, monkeypatch,
):
    """End-to-end production request-boundary binding (#16596 review P1):
    registering a policy-agnostic visibility resolver causes live HTTP routes
    (hosted_api.py) and live MCP tool dispatch (mcp_server.py) to run inside
    ep_visibility_scope(visible_ids) automatically — redacting ep_conflict,
    posterior_alpha/beta, ep_alpha/beta, variance, contested, conflicts, and
    restricted P14 mitigated_by text, preserving non-widening under an outer
    scope, and failing closed (frozenset()) whenever a resolver raises.
    """
    import asyncio

    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.mcp_server as mcp_server
    from tortoise.ep_visibility import (
        bind_request_ep_visibility,
        current_ep_visibility_scope,
        get_ep_visibility_resolver,
        resolve_request_visible_ids,
        set_ep_visibility_resolver,
    )
    from tortoise.mcp_auth import _current_org_id, _transport_mode

    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    db_path = str(tmp_path / "ep_vis_binding.db")
    events = tmp_path / "events"
    events.mkdir()
    test_org_id = "org_vis_16596"
    sdk = TortoiseSDK(
        db_path=db_path,
        namespace=test_org_id,
        event_log_path=str(events / "events.jsonl"),
    )

    def _extract_mcp_payload(tool_result) -> dict:
        sc = getattr(tool_result, "structured_content", None)
        if isinstance(sc, dict):
            return sc
        content = getattr(tool_result, "content", None) or ()
        if content and isinstance(getattr(content[0], "text", None), str):
            return json.loads(content[0].text)
        return tool_result if isinstance(tool_result, dict) else {}

    class _NonClosingSDKProxy:
        """Forward SDK methods to the seeded test SDK while keeping it open across HTTP calls."""

        def __init__(self, inner: TortoiseSDK):
            self._inner = inner

        def close(self) -> None:
            pass

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(hosted_api.app.dependency_overrides)
    try:
        s_pub = _claim(
            sdk,
            "Public stellarcore ledger verification confirms finality",
            alpha=10.0, beta=1.0,
        )
        c_hidden_attack = _claim(
            sdk,
            "Stellarcore regional consensus holds under partition",
            alpha=4.0, beta=1.0,
        )
        c_mod = _claim(
            sdk,
            "Stellarcore storage layer guarantees atomic commit",
            alpha=4.0, beta=1.0,
        )
        r_op = _claim(
            sdk,
            "Classified stellarcore postmortem reveals quorum split",
            alpha=10.0, beta=1.0,
        )

        sdk._create_operator("IMPL", s_pub, [c_hidden_attack], direction="->")
        sdk._create_operator("NAND", r_op, [c_hidden_attack], direction="->")
        op_mod = sdk._create_operator("IMPL", s_pub, [c_mod], direction="->")["id"]
        mod_res = sdk._mitigate_operator(
            op_mod,
            "Classified stellarcore erratum degrades atomic commit",
            charge="decrease",
            magnitude="strong",
        )
        m_restricted = mod_res["id"]
        sdk._set_point_baseline(m_restricted, 10.0, 1.0)
        _run_v347_ep(sdk)

        # Wire hosted_api + mcp_server to the seeded test SDK without touching global auth DBs
        test_org = {
            "org_id": test_org_id,
            "key_id": "key_vis_1",
            "tier": "pro",
            "legacy_full_access": True,
            "scopes": ["graphs:read", "graphs:write"],
            "graph_id": None,
            "graph_namespace": f"org_{test_org_id}",
            "actor_user_id": "user_vis_42",
        }
        hosted_api.app.dependency_overrides[hosted_api.get_current_org] = (
            lambda: dict(test_org)
        )
        monkeypatch.setattr(
            hosted_api, "_data_sdk", lambda _org: _NonClosingSDKProxy(sdk),
        )
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)

        caller_visible = frozenset({s_pub, c_hidden_attack, c_mod})
        client = TestClient(hosted_api.app)

        # ── 1. Default single-tenant mode (no resolver registered) ────────
        assert get_ep_visibility_resolver() is None
        pt_unfilt = client.get(f"/v1/points/{c_hidden_attack}")
        assert pt_unfilt.status_code == 200
        pt_unfilt_body = pt_unfilt.json()
        # Internal tilt pressures are ALWAYS stripped even when vis is None
        _assert_no_pressure_keys(pt_unfilt_body)
        # Unfiltered default mode retains ep_conflict / posterior operands
        assert "ep_conflict" in pt_unfilt_body or "posterior_alpha" in pt_unfilt_body

        belief_unfilt = client.get(f"/v1/entities/{c_hidden_attack}/belief")
        assert belief_unfilt.status_code == 200
        assert "variance" in belief_unfilt.json()["current"]

        # ── 2. Register a fail-closed policy-agnostic visibility resolver ─
        seen_contexts: list[dict] = []

        def _resolver(ctx):
            seen_contexts.append(dict(ctx))
            if ctx.get("org_id") == test_org_id:
                return caller_visible
            # Fail-closed when org_id is unknown (e.g. pre-auth HTTP phase)
            return frozenset()

        old = set_ep_visibility_resolver(_resolver)
        assert old is prev_resolver
        assert get_ep_visibility_resolver() is _resolver

        # Live HTTP: GET /v1/points/{visible_id} redacts ep_conflict + posterior/prior operands
        pt_filt = client.get(f"/v1/points/{c_hidden_attack}")
        assert pt_filt.status_code == 200
        pt_filt_body = pt_filt.json()
        _assert_no_pressure_keys(pt_filt_body)
        _assert_no_ep_accumulator_keys(pt_filt_body)
        assert "confidence" in pt_filt_body
        # No ContextVar leakage after HTTP request completes
        assert current_ep_visibility_scope() is None

        # Live HTTP: GET /v1/points/{hidden_id} returns 404
        pt_hidden = client.get(f"/v1/points/{r_op}")
        assert pt_hidden.status_code == 404

        # Live HTTP: GET /v1/entities/{visible_id}/belief omits variance/alpha/beta/effective_n
        belief_filt = client.get(f"/v1/entities/{c_hidden_attack}/belief")
        assert belief_filt.status_code == 200
        cur = belief_filt.json()["current"]
        assert "mean" in cur
        for forbidden_key in ("variance", "alpha", "beta", "effective_n"):
            assert forbidden_key not in cur
        last_bw = belief_filt.json().get("lastBeliefWrite")
        if last_bw is not None:
            assert "posteriorAlpha" not in last_bw.get("committed", {})
            assert "posteriorBeta" not in last_bw.get("committed", {})

        # Live HTTP: GET /v1/search suppresses contested/variance/conflicts + P14 text
        search_filt = client.get("/v1/search", params={"q": "stellarcore", "limit": 10})
        assert search_filt.status_code == 200
        search_results = search_filt.json()["results"]
        search_by_id = {r["id"]: r for r in search_results}
        assert r_op not in search_by_id
        assert c_hidden_attack in search_by_id
        ha_hit = search_by_id[c_hidden_attack]
        assert ha_hit["ep"]["contested"] is False
        assert "variance" not in ha_hit["ep"]
        assert "conflict" not in ha_hit["ep"]
        assert "conflicts" not in ha_hit
        assert "Classified stellarcore erratum" not in json.dumps(search_results)
        assert "Classified stellarcore postmortem" not in json.dumps(search_results)

        # Verify resolver received authenticated HTTP context
        assert any(
            c.get("surface") == "http"
            and c.get("authenticated") is True
            and c.get("org_id") == test_org_id
            and c.get("user_id") == "user_vis_42"
            for c in seen_contexts
        )

        # Live MCP dispatch: mcp.call_tool binds ep_visibility_scope automatically
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set(test_org_id)
        try:
            conf_res = asyncio.run(
                mcp_server.mcp.call_tool(
                    "tortoise_get",
                    {"id_or_url": c_hidden_attack, "include_evidence": True},
                )
            )
            conf_payload = _extract_mcp_payload(conf_res)
            assert conf_payload
            conf_dumped = json.dumps(conf_payload, default=str)
            assert c_hidden_attack in conf_dumped
            assert "Classified stellarcore postmortem" not in conf_dumped
            for forbidden_key in ("variance", "alpha", "beta", "effective_n"):
                assert forbidden_key not in conf_payload

            mcp_search_res = asyncio.run(
                mcp_server.mcp.call_tool(
                    "tortoise_search",
                    {"query": "stellarcore", "limit": 10},
                )
            )
            mcp_search_payload = _extract_mcp_payload(mcp_search_res)
            mcp_dumped = json.dumps(mcp_search_payload, default=str)
            assert "Classified stellarcore erratum" not in mcp_dumped
            assert "Classified stellarcore postmortem" not in mcp_dumped
            assert r_op not in mcp_dumped
            mcp_hits = mcp_search_payload.get("results") or mcp_search_payload.get("result") or []
            mcp_by_id = {r["id"]: r for r in mcp_hits if isinstance(r, dict) and "id" in r}
            assert c_hidden_attack in mcp_by_id
            assert "variance" not in json.dumps(mcp_by_id[c_hidden_attack])
            assert "conflicts" not in json.dumps(mcp_by_id[c_hidden_attack])
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)

        assert any(
            c.get("surface") == "mcp"
            and c.get("tool") == "tortoise_get"
            and c.get("org_id") == test_org_id
            for c in seen_contexts
        )

        # ── 3. Non-widening under an active outer ep_visibility_scope ─────
        narrow_outer = frozenset({s_pub})
        with (
            ep_visibility_scope(narrow_outer),
            bind_request_ep_visibility({"surface": "http", "org_id": test_org_id}) as bound,
        ):
            assert bound == narrow_outer
            assert current_ep_visibility_scope() == narrow_outer

        # ── 4. Fail-closed on raising resolver (NEVER fail open to None) ──
        def _raising_resolver(_ctx):
            raise RuntimeError("external visibility provider down")

        set_ep_visibility_resolver(_raising_resolver)
        assert resolve_request_visible_ids({"surface": "http"}) == frozenset()

        # Live HTTP fails closed (404, never leaks hidden or unfiltered props)
        pt_fail_closed = client.get(f"/v1/points/{c_hidden_attack}")
        assert pt_fail_closed.status_code == 404
        assert current_ep_visibility_scope() is None

        # Live MCP fails closed (omits variance/alpha/beta/effective_n)
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set(test_org_id)
        try:
            conf_fail = asyncio.run(
                mcp_server.mcp.call_tool(
                    "tortoise_get",
                    {"id_or_url": c_hidden_attack, "include_evidence": True},
                )
            )
            conf_fail_payload = _extract_mcp_payload(conf_fail)
            fail_dumped = json.dumps(conf_fail_payload, default=str)
            assert c_hidden_attack not in fail_dumped
            assert "Classified stellarcore postmortem" not in fail_dumped
            for forbidden_key in ("variance", "alpha", "beta", "effective_n"):
                assert forbidden_key not in conf_fail_payload
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)
    finally:
        set_ep_visibility_resolver(prev_resolver)
        hosted_api.app.dependency_overrides.clear()
        for _k, _v in prev_overrides.items():
            hosted_api.app.dependency_overrides[_k] = _v
        sdk.close()


def test_16596_review_prune_and_connections_visibility_gating(
    tmp_path, monkeypatch,
):
    """_review_prune / _review_connections visibility gating (#16596 review P2):
    under ep_visibility_scope (and via registered resolver + MCP dispatch),
    hidden points are excluded, a visible claim contradicted ONLY by a hidden
    NAND with high persisted variance is NOT emitted as issue='contested' and
    does NOT leak detail.variance, a visible claim with a visible NAND AND a
    hidden edge stays contested while omitting detail.variance, and a purely
    visible contested claim retains its variance.
    """
    import asyncio

    import tortoise.mcp_server as mcp_server
    from tortoise.ep_visibility import (
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )
    from tortoise.mcp_auth import _current_org_id, _transport_mode

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_review_prune.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    try:
        s_pub = _claim(
            sdk,
            "Public verification confirms novamesh cluster safety",
            alpha=25.0, beta=1.0,
        )
        c_hidden_only = _claim(
            sdk,
            "Novamesh epoch failover completes in under 100ms",
            alpha=4.0, beta=1.0,
        )
        c_hidden_dir = _claim(
            sdk,
            "Novamesh snapshot replay preserves linearizability",
            alpha=4.0, beta=1.0,
        )
        c_mixed = _claim(
            sdk,
            "Novamesh cross-region sync maintains zero packet loss",
            alpha=4.0, beta=1.0,
        )
        c_pub_contested = _claim(
            sdk,
            "Novamesh cold boot stays below 2 seconds",
            alpha=4.0, beta=1.0,
        )
        c_mod = _claim(
            sdk,
            "Novamesh WAL compaction guarantees zero stall",
            alpha=4.0, beta=1.0,
        )
        p_vis = _claim(
            sdk,
            "Public load test shows novamesh sync drops and slow boots",
            alpha=25.0, beta=1.0,
        )
        r_op = _claim(
            sdk,
            "Restricted audit shows novamesh failover deadlock",
            alpha=10.0, beta=1.0,
        )
        r_dir = _claim(
            sdk,
            "Restricted incident proves novamesh replay divergence",
            alpha=10.0, beta=1.0,
        )

        # Public IMPL edges so each visible claim appears on a visible edge
        sdk._create_operator("IMPL", s_pub, [c_hidden_only], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_hidden_dir], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_mixed], direction="->")
        sdk._create_operator("IMPL", s_pub, [c_pub_contested], direction="->")
        op_mod = sdk._create_operator("IMPL", s_pub, [c_mod], direction="->")["id"]
        mod_res = sdk._mitigate_operator(
            op_mod,
            "Classified novamesh compaction erratum",
            charge="decrease",
            magnitude="strong",
        )
        m_restricted = mod_res["id"]
        sdk._set_point_baseline(m_restricted, 10.0, 1.0)

        # Hidden-only attacks
        sdk._create_operator("NAND", r_op, [c_hidden_only], direction="->")
        sdk._create_direct_edge("NAND", r_dir, c_hidden_dir, direction="->")
        # Mixed visible + hidden attack
        sdk._create_operator("NAND", p_vis, [c_mixed], direction="->")
        sdk._create_operator("NAND", r_op, [c_mixed], direction="->")
        # Purely visible attack
        sdk._create_operator("NAND", p_vis, [c_pub_contested], direction="->")

        _run_v347_ep(sdk)

        caller_visible = frozenset({
            s_pub, c_hidden_only, c_hidden_dir, c_mixed,
            c_pub_contested, c_mod, p_vis,
        })

        # ── Precondition (unfiltered): hidden-only contested claims + variance surface
        unfilt_prune = sdk._review_connections(
            mode="prune", variance_threshold=0.01, prune_limit=100,
        )["prune"]
        unfilt_contested_endpoints = {
            e["detail"]["contested_endpoint"]
            for e in unfilt_prune
            if e["issue"] == "contested"
        }
        assert c_hidden_only in unfilt_contested_endpoints
        assert c_hidden_dir in unfilt_contested_endpoints
        assert c_mixed in unfilt_contested_endpoints
        assert any(
            e["issue"] == "contested"
            and e["detail"].get("contested_endpoint") == c_hidden_only
            and "variance" in e["detail"]
            for e in unfilt_prune
        )

        # ── Filtered under ep_visibility_scope(caller_visible) ────────────
        with ep_visibility_scope(caller_visible):
            filt_res = sdk._review_connections(
                mode="both", variance_threshold=0.01, prune_limit=100,
            )
        filt_prune = filt_res["prune"]
        filt_dumped = json.dumps(filt_res, default=str)

        # 1. Hidden points never appear anywhere in add or prune results
        for hidden_id in (r_op, r_dir, m_restricted):
            assert hidden_id not in filt_dumped

        # 2. Hidden-only contested claims are NOT emitted as contested and leak no variance
        filt_contested = [e for e in filt_prune if e["issue"] == "contested"]
        filt_contested_endpoints = {
            e["detail"]["contested_endpoint"] for e in filt_contested
        }
        assert c_hidden_only not in filt_contested_endpoints
        assert c_hidden_dir not in filt_contested_endpoints
        assert c_mod not in filt_contested_endpoints

        # 3. Mixed (visible NAND + hidden NAND): stays contested, omits detail.variance!
        mixed_entries = [
            e for e in filt_contested
            if e["detail"]["contested_endpoint"] == c_mixed
        ]
        assert mixed_entries, "visible NAND should keep c_mixed contested"
        for e in mixed_entries:
            assert "variance" not in e["detail"], (
                f"c_mixed leaked detail.variance despite hidden NAND: {e}"
            )

        # 4. Purely visible contested claim retains contested + detail.variance
        pub_entries = [
            e for e in filt_contested
            if e["detail"]["contested_endpoint"] == c_pub_contested
        ]
        assert pub_entries
        assert any("variance" in e["detail"] for e in pub_entries)

        # ── End-to-end via registered visibility resolver + MCP tool dispatch
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        set_ep_visibility_resolver(lambda _ctx: caller_visible)
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set("org_review_16596")
        try:
            mcp_res = asyncio.run(
                mcp_server.mcp.call_tool(
                    "tortoise_get",
                    {"id_or_url": c_mixed, "include_evidence": True},
                )
            )
            sc = getattr(mcp_res, "structured_content", None)
            if not isinstance(sc, dict):
                sc = json.loads(mcp_res.content[0].text)
            mcp_dumped = json.dumps(sc, default=str)
            for hidden_id in (r_op, r_dir, m_restricted):
                assert hidden_id not in mcp_dumped
            assert "Classified novamesh compaction erratum" not in mcp_dumped
            assert "variance" not in mcp_dumped
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)
    finally:
        set_ep_visibility_resolver(prev_resolver)
        sdk.close()


def test_16596_direction_normalization_unidirectional_op_and_backward_direct_nand(
    tmp_path, monkeypatch,
):
    """#16596 review P1/P2 direction normalization regressions:
      1. Production-default `direction="unidirectional"` NAND operator (and
         omitted-direction default): visible SOURCE at idx 0 with a hidden NAND
         attacker is NOT treated as having an incoming visible NAND
         (`nand_count == 0`, `contested == False`), whereas a visible TARGET at
         idx 1 IS treated as having a visible incoming NAND.
      2. Backward direct NAND (`direction="<-"` via `create_direct_edge`) and
         backward operator NAND (`direction="<-"`): visible backward attacker
         attacking a visible source IS counted as a visible incoming NAND
         (`nand_count == 1`, `contested == True`), while the target is NOT, and
         a hidden backward attacker suppresses variance & conflict cleanly.
    """
    from tortoise import ep_visibility

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_dir_norm.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g
        ep_engine = sdk._get_ep()

        s_pub = _claim(sdk, "Public strong supporter for direction tests", alpha=20.0, beta=1.0)

        # ── Case 1: canonical `direction="unidirectional"` NAND operator ──
        src_vis = _claim(sdk, "Visible source claim attacked only by hidden NAND", alpha=4.0, beta=1.0)
        tgt_vis = _claim(sdk, "Visible target claim attacked by visible unidirectional NAND", alpha=4.0, beta=1.0)
        hidden_att = _claim(sdk, "Hidden attacker on visible source", alpha=20.0, beta=1.0)

        sdk._create_operator("IMPL", s_pub, [src_vis], direction="->")
        sdk._create_operator("IMPL", s_pub, [tgt_vis], direction="->")
        # Hidden attacker attacks src_vis using canonical "unidirectional"
        sdk._create_operator("NAND", hidden_att, [src_vis], direction="unidirectional")
        # src_vis (idx 0) attacks tgt_vis (idx 1) using canonical "unidirectional"
        op_uni = sdk._create_operator("NAND", src_vis, [tgt_vis], direction="unidirectional")
        assert op_uni.get("direction") == "unidirectional"

        # ── Case 2: backward direct NAND (`direction="<-"`) ───────────────
        bwd_attacked_src = _claim(sdk, "Visible source attacked by visible backward direct NAND", alpha=4.0, beta=1.0)
        bwd_attacker_tgt = _claim(sdk, "Visible target attacking source via backward direct NAND", alpha=20.0, beta=1.0)
        bwd_hidden_src = _claim(sdk, "Visible source attacked by hidden backward direct NAND", alpha=4.0, beta=1.0)
        bwd_hidden_attacker = _claim(sdk, "Hidden target attacking source via backward direct NAND", alpha=20.0, beta=1.0)

        sdk._create_operator("IMPL", s_pub, [bwd_attacked_src], direction="->")
        sdk._create_operator("IMPL", s_pub, [bwd_hidden_src], direction="->")
        sdk._create_direct_edge("NAND", bwd_attacked_src, bwd_attacker_tgt, direction="<-")
        sdk._create_direct_edge("NAND", bwd_hidden_src, bwd_hidden_attacker, direction="<-")

        # ── Case 3: backward operator NAND (`direction="<-"`) ─────────────
        op_bwd_src = _claim(sdk, "Visible source attacked by visible backward operator NAND", alpha=4.0, beta=1.0)
        op_bwd_tgt = _claim(sdk, "Visible target attacking source via backward operator NAND", alpha=20.0, beta=1.0)
        sdk._create_operator("IMPL", s_pub, [op_bwd_src], direction="->")
        sdk._create_operator("NAND", op_bwd_src, [op_bwd_tgt], direction="<-")

        _run_v347_ep(sdk)

        vis = frozenset({
            s_pub,
            src_vis,
            tgt_vis,
            bwd_attacked_src,
            bwd_attacker_tgt,
            bwd_hidden_src,
            op_bwd_src,
            op_bwd_tgt,
        })

        # Precondition (unfiltered): src_vis and bwd_hidden_src are globally contested
        global_contested = {r["id"] for r in ep_engine.get_contested_claims()}
        assert src_vis in global_contested
        assert tgt_vis in global_contested
        assert bwd_attacked_src in global_contested
        assert bwd_hidden_src in global_contested
        assert op_bwd_src in global_contested

        # Filtered visibility checks:
        all_checked = [
            src_vis, tgt_vis,
            bwd_attacked_src, bwd_attacker_tgt, bwd_hidden_src,
            op_bwd_src, op_bwd_tgt,
        ]
        vis_nands = ep_visibility.claims_with_visible_nands(g, all_checked, vis)
        assert src_vis not in vis_nands, "unidirectional source idx 0 must not count as incoming NAND"
        assert tgt_vis in vis_nands, "unidirectional target idx 1 must count as incoming NAND"
        assert bwd_attacked_src in vis_nands, "backward direct NAND source must count as incoming NAND"
        assert bwd_attacker_tgt not in vis_nands, "backward direct NAND target must not count as incoming NAND"
        assert bwd_hidden_src not in vis_nands, "hidden backward direct NAND must not count as visible NAND"
        assert op_bwd_src in vis_nands, "backward operator NAND source must count as incoming NAND"
        assert op_bwd_tgt not in vis_nands, "backward operator NAND target must not count as incoming NAND"

        ann = annotate_ep_batch(g, all_checked, visible_ids=vis)
        # Case 1: unidirectional operator
        assert ann[src_vis].evidence.nand_count == 0
        assert ann[src_vis].contested is False
        assert ann[src_vis].variance is None
        assert ann[tgt_vis].evidence.nand_count == 1
        assert ann[tgt_vis].contested is True
        assert ann[tgt_vis].variance is not None

        # Case 2: backward direct NAND
        assert ann[bwd_attacked_src].evidence.nand_count == 1
        assert ann[bwd_attacked_src].contested is True
        assert ann[bwd_attacked_src].variance is not None
        assert ann[bwd_attacker_tgt].evidence.nand_count == 0
        assert ann[bwd_attacker_tgt].contested is False
        assert ann[bwd_hidden_src].evidence.nand_count == 0
        assert ann[bwd_hidden_src].contested is False
        assert ann[bwd_hidden_src].variance is None

        # Case 3: backward operator NAND
        assert ann[op_bwd_src].evidence.nand_count == 1
        assert ann[op_bwd_src].contested is True
        assert ann[op_bwd_tgt].evidence.nand_count == 0
        assert ann[op_bwd_tgt].contested is False

        # get_contested_claims agrees 100%
        filt_contested = {r["id"] for r in ep_engine.get_contested_claims(visible_ids=vis)}
        assert tgt_vis in filt_contested
        assert bwd_attacked_src in filt_contested
        assert op_bwd_src in filt_contested
        assert src_vis not in filt_contested
        assert bwd_attacker_tgt not in filt_contested
        assert bwd_hidden_src not in filt_contested
        assert op_bwd_tgt not in filt_contested
    finally:
        sdk.close()


def test_16596_mcp_direct_reads_search_entities_and_list_points_pushdown(
    tmp_path, monkeypatch,
):
    """#16596 review P2/P3 regressions across MCP reads, SDK search, and HTTP list_points:
      3. MCP `_read_point_served` (`tortoise_get_point`, `tortoise_get_operator`),
         `tortoise_get_entity`, and `tortoise_get` refuse hidden IDs and
         operators with hidden endpoints as `{}` (zero existence oracle / leak).
      4. `sdk._tortoise_fts_query` filters hidden non-Point entities (Object,
         Subject, Event, Source) AND filters hidden Points BEFORE `[:limit]`
         truncation so visible matches below hidden hits fill the page.
      5. HTTP `GET /v1/points` (`list_points`) pushes visibility filtering into
         both the graph query (`n.id IN $vis_ids`) and the record query
         (`p.node_key = ANY(%s)`) BEFORE `LIMIT`, so older visible Points are
         returned with an exact `truncated` flag even when newer hidden Points
         outnumber `limit`.
    """
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.mcp_server as mcp_server
    from tortoise import record_serve
    from tortoise.ep_visibility import (
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "off")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_mcp_search_list.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(hosted_api.app.dependency_overrides)
    try:
        proj = sdk._get_proj()
        g = proj.g

        # ── Seed Points (3 older visible + 4 newer hidden) ────────────────
        p_vis_1 = _claim(sdk, "quantumflux_search_token visible claim one alpha")
        p_vis_2 = _claim(sdk, "quantumflux_search_token visible claim two beta")
        p_vis_3 = _claim(sdk, "quantumflux_search_token visible claim three gamma")
        p_hid_1 = _claim(sdk, "quantumflux_search_token SECRET_MCP_POINT_ONE")
        p_hid_2 = _claim(sdk, "quantumflux_search_token SECRET_MCP_POINT_TWO")
        p_hid_3 = _claim(sdk, "quantumflux_search_token SECRET_MCP_POINT_THREE")
        p_hid_4 = _claim(sdk, "quantumflux_search_token SECRET_MCP_POINT_FOUR")

        # Stamp deterministic createdAt so all 4 hidden Points sort NEWER than
        # the 3 visible Points on `ORDER BY n.createdAt DESC`.
        ts_map = {
            p_vis_1: "2026-01-01T00:00:00Z",
            p_vis_2: "2026-01-02T00:00:00Z",
            p_vis_3: "2026-01-03T00:00:00Z",
            p_hid_1: "2026-06-01T00:00:00Z",
            p_hid_2: "2026-06-02T00:00:00Z",
            p_hid_3: "2026-06-03T00:00:00Z",
            p_hid_4: "2026-06-04T00:00:00Z",
        }
        for pid, ts in ts_map.items():
            g._query(
                "MATCH (n:Point {id:$id}) "
                "SET n.createdAt = $ts, n.posterior_alpha = 5.0, n.posterior_beta = 2.0, "
                "    n.ep_conflict = 0.65, n.ep_support_pressure = 0.7",
                params={"id": pid, "ts": ts},
            )

        # Operators: one all-visible, one referencing a hidden endpoint
        op_vis = sdk._create_operator("IMPL", p_vis_1, [p_vis_2], direction="->")["id"]
        op_mixed = sdk._create_operator("IMPL", p_hid_1, [p_vis_1], direction="->")["id"]

        # Seed non-Point entities (visible & hidden pairs)
        obj_vis = sdk._create_object("quantumflux_entity_token visible object")["id"]
        obj_hid = sdk._create_object("quantumflux_entity_token SECRET_OBJECT")["id"]
        subj_vis = sdk._create_subject("quantumflux_entity_token visible subject")["id"]
        subj_hid = sdk._create_subject("quantumflux_entity_token SECRET_SUBJECT")["id"]
        ev_vis = sdk._create_event(
            "quantumflux_entity_token visible event", eventKind="meeting",
        )["id"]
        ev_hid = sdk._create_event(
            "quantumflux_entity_token SECRET_EVENT", eventKind="meeting",
        )["id"]
        src_vis = sdk._create_source(
            "https://example.test/quantumflux-vis", "web",
            title="quantumflux_entity_token visible source",
        )
        src_hid = sdk._create_source(
            "https://example.test/quantumflux-hid", "web",
            title="quantumflux_entity_token SECRET_SOURCE",
        )
        src_vis_url = src_vis.get("url") or "https://example.test/quantumflux-vis"
        src_hid_url = src_hid.get("url") or "https://example.test/quantumflux-hid"

        # Note: intentionally include `op_mixed` ID in `vis` to prove endpoint
        # visibility check blocks operators touching hidden endpoints fail-closed!
        vis = frozenset({
            p_vis_1, p_vis_2, p_vis_3,
            op_vis, op_mixed,
            obj_vis, subj_vis, ev_vis, src_vis_url,
        })

        # ── 3. MCP direct-by-ID reads refuse hidden IDs and mixed operators ─
        from tortoise.mcp_auth import _current_org_id, _transport_mode

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set("org_mcp_direct_16596")
        try:
            with ep_visibility_scope(vis):
                assert mcp_server.tortoise_get_point(p_hid_1) == {}
                assert mcp_server.tortoise_get_point("nonexistent-id-xyz") == {}
                vis_pt = mcp_server.tortoise_get_point(p_vis_1)
                assert vis_pt.get("id") == p_vis_1
                _assert_no_pressure_keys(vis_pt)
                _assert_no_ep_accumulator_keys(vis_pt)

                # Operator with hidden endpoint is refused even when op ID is in `vis`
                assert mcp_server.tortoise_get_operator(op_mixed) == {}
                assert mcp_server.tortoise_get_point(op_mixed) == {}
                assert mcp_server.tortoise_get_operator(op_vis).get("id") == op_vis
                assert mcp_server.tortoise_get_operator(p_hid_1) == {}

                # Generic entity & auto-detect getters also refuse hidden IDs
                assert mcp_server.tortoise_get_entity(p_hid_1) == {}
                assert mcp_server.tortoise_get_entity(obj_hid) == {}
                assert mcp_server.tortoise_get_entity(op_mixed) == {}
                assert mcp_server.tortoise_get_entity(obj_vis).get("id") == obj_vis
                assert mcp_server.tortoise_get(p_hid_1) == {}
                assert mcp_server.tortoise_get(obj_hid) == {}
                assert mcp_server.tortoise_get(obj_vis).get("id") == obj_vis
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)

        # ── 4. SDK search filters all entity types & promotes past hidden hits ─
        # Precondition unfiltered: hidden hits exist for each entity type
        assert any(
            r["id"] == obj_hid
            for r in sdk._tortoise_fts_query("quantumflux_entity_token", entity_type="object", limit=10)
        )
        assert any(
            r["id"] == subj_hid
            for r in sdk._tortoise_fts_query("quantumflux_entity_token", entity_type="subject", limit=10)
        )
        assert any(
            r["id"] == ev_hid
            for r in sdk._tortoise_fts_query("quantumflux_entity_token", entity_type="event", limit=10)
        )
        assert any(
            r["id"] == src_hid_url
            for r in sdk._tortoise_fts_query("quantumflux_entity_token", entity_type="source", limit=10)
        )

        with ep_visibility_scope(vis):
            # Pre-limit promotion: 4 hidden points match too, yet limit=2 fills
            # BOTH slots with visible Points!
            pt_hits = sdk._tortoise_fts_query(
                "quantumflux_search_token", entity_type="point", limit=2,
            )
            pt_hit_ids = [r["id"] for r in pt_hits]
            assert len(pt_hit_ids) == 2
            assert set(pt_hit_ids) <= {p_vis_1, p_vis_2, p_vis_3}

            # All non-Point entity types filter hidden rows
            obj_hits = sdk._tortoise_fts_query(
                "quantumflux_entity_token", entity_type="object", limit=10,
            )
            assert [r["id"] for r in obj_hits] == [obj_vis]

            subj_hits = sdk._tortoise_fts_query(
                "quantumflux_entity_token", entity_type="subject", limit=10,
            )
            assert [r["id"] for r in subj_hits] == [subj_vis]

            ev_hits = sdk._tortoise_fts_query(
                "quantumflux_entity_token", entity_type="event", limit=10,
            )
            assert [r["id"] for r in ev_hits] == [ev_vis]

            src_hits = sdk._tortoise_fts_query(
                "quantumflux_entity_token", entity_type="source", limit=10,
            )
            assert [r["id"] for r in src_hits] == [src_vis_url]

        # ── 5a. HTTP GET /v1/points graph-arm pre-LIMIT visibility pushdown ─
        fake_org = {"id": "org_list_16596", "scopes": ["graphs:read", "graphs:write"]}
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: fake_org

        async def _fake_data_sdk_offloaded(_org, *, attach_projection=False):
            return sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_data_sdk_offloaded)
        set_ep_visibility_resolver(lambda _ctx: frozenset({p_vis_1, p_vis_2, p_vis_3}))
        client = TestClient(hosted_api.app)

        # 4 newer hidden Points outnumber limit=2, yet caller gets 2 visible
        # Points and truncated=True (because p_vis_1 remains).
        r_page2 = client.get("/v1/points?limit=2")
        assert r_page2.status_code == 200
        body2 = r_page2.json()
        assert body2["count"] == 2
        assert [p["id"] for p in body2["points"]] == [p_vis_3, p_vis_2]
        assert body2["truncated"] is True

        # limit=3 returns all 3 visible Points with truncated=False.
        r_page3 = client.get("/v1/points?limit=3")
        assert r_page3.status_code == 200
        body3 = r_page3.json()
        assert body3["count"] == 3
        assert [p["id"] for p in body3["points"]] == [p_vis_3, p_vis_2, p_vis_1]
        assert body3["truncated"] is False

        # Empty visible set short-circuits cleanly.
        set_ep_visibility_resolver(lambda _ctx: frozenset())
        r_empty = client.get("/v1/points?limit=2")
        assert r_empty.status_code == 200
        assert r_empty.json() == {"points": [], "count": 0, "truncated": False}

        # ── 5b. HTTP GET /v1/points record-arm pre-LIMIT visibility pushdown ─
        record_rows = [
            {
                "org_id": "org_list_16596",
                "graph_id": "g_list_16596",
                "node_key": pid,
                "id": pid,
                "content": f"record body {pid}",
                "point_kind": "claim",
                "is_operator": False,
                "status": "live",
                "outdated": False,
                "created_at": ts,
                "ingested_at": ts,
                "props": {},
            }
            for pid, ts in ts_map.items()
        ]
        seen_sqls: list[str] = []

        class _FakeRecordCursor:
            def __init__(self):
                self._rows: list[dict] = []
                self.description = None

            def execute(self, sql, params=None):
                s = " ".join(str(sql).split())
                if "set_config" in s:
                    self._rows = []
                    return
                if "current_setting('app.current_org_id'" in s:
                    self._rows = [("org_list_16596", False)]
                    self.description = [("tenant",), ("bypassing",)]
                    return
                seen_sqls.append(s)
                assert "p.node_key = ANY(%s)" in s, f"expected visibility SQL pushdown: {s}"
                idx = 2
                excluded_statuses = set(params[idx])
                idx += 1
                vis_filter = set(params[idx])
                idx += 1
                limit_val = int(params[idx])
                matched = [
                    dict(r) for r in record_rows
                    if (r.get("status") or "") not in excluded_statuses
                    and r["node_key"] in vis_filter
                ]
                matched.sort(key=lambda r: r["created_at"], reverse=True)
                self._rows = matched[:limit_val]
                self.description = None

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

            def close(self):
                pass

        class _FakeRecordConn:
            def cursor(self):
                return _FakeRecordCursor()

            def close(self):
                pass

        # Direct read_points_filtered contract check
        direct_rec = record_serve.read_points_filtered(
            _FakeRecordConn(),
            org_id="org_list_16596",
            graph_id="g_list_16596",
            limit=2,
            visible_ids=frozenset({p_vis_1, p_vis_2, p_vis_3}),
        )
        assert [r["id"] for r in direct_rec] == [p_vis_3, p_vis_2, p_vis_1]

        # End-to-end HTTP record arm (`TORTOISE_RECORD_SERVE=record`)
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        monkeypatch.setattr(
            hosted_api, "_resolve_record_tenant",
            lambda _org: ("org_list_16596", "g_list_16596"),
        )
        monkeypatch.setattr(record_serve, "open_record", lambda: _FakeRecordConn())
        monkeypatch.setattr(
            record_serve, "scope_connection",
            lambda conn, _org_id: conn.cursor(),
            raising=False,
        )
        monkeypatch.setattr(
            "tortoise.record_projection.scope_connection",
            lambda conn, _org_id: conn.cursor(),
        )
        set_ep_visibility_resolver(lambda _ctx: frozenset({p_vis_1, p_vis_2, p_vis_3}))

        r_rec2 = client.get("/v1/points?limit=2")
        assert r_rec2.status_code == 200
        rec_body2 = r_rec2.json()
        assert rec_body2["count"] == 2
        assert [p["id"] for p in rec_body2["points"]] == [p_vis_3, p_vis_2]
        assert rec_body2["truncated"] is True

        r_rec3 = client.get("/v1/points?limit=3")
        assert r_rec3.status_code == 200
        rec_body3 = r_rec3.json()
        assert rec_body3["count"] == 3
        assert [p["id"] for p in rec_body3["points"]] == [p_vis_3, p_vis_2, p_vis_1]
        assert rec_body3["truncated"] is False
        assert seen_sqls
    finally:
        set_ep_visibility_resolver(prev_resolver)
        hosted_api.app.dependency_overrides.clear()
        for _k, _v in prev_overrides.items():
            hosted_api.app.dependency_overrides[_k] = _v
        sdk.close()


def test_16596_review_ep_visibility_scope_monotonic_nesting():
    """#16596 review P3: ep_visibility_scope must be strictly monotonic —
    nested scopes intersect the outer scope and can never widen or clear it."""
    from tortoise.ep_visibility import current_ep_visibility_scope

    assert current_ep_visibility_scope() is None
    with ep_visibility_scope({"a", "b"}):
        assert current_ep_visibility_scope() == frozenset({"a", "b"})
        # Passing None inside an active scope MUST preserve the outer scope.
        with ep_visibility_scope(None):
            assert current_ep_visibility_scope() == frozenset({"a", "b"})
        assert current_ep_visibility_scope() == frozenset({"a", "b"})
        # Passing an overlapping superset MUST intersect (never widen to "c").
        with ep_visibility_scope({"b", "c"}):
            assert current_ep_visibility_scope() == frozenset({"b"})
            with ep_visibility_scope({"a", "b", "c"}):
                assert current_ep_visibility_scope() == frozenset({"b"})
            with ep_visibility_scope(set()):
                assert current_ep_visibility_scope() == frozenset()
            assert current_ep_visibility_scope() == frozenset({"b"})
        assert current_ep_visibility_scope() == frozenset({"a", "b"})
    assert current_ep_visibility_scope() is None


def test_16596_review_paginated_query_list_knowledge_and_read_doors_visibility(
    tmp_path, monkeypatch,
):
    """#16596 review P1: _paginated_query, _query, _list_sources, _diary_read,
    all list_knowledge branches, and sibling MCP read doors enforce
    ep_visibility_scope BEFORE counting/SKIP/LIMIT and short-circuit empty sets."""
    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_id, _transport_mode

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_review_doors.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g

        # 1. Claims where hidden rows sort NEWER than visible rows (tests pre-LIMIT pushdown)
        p_vis_1 = _claim(sdk, "Visible claim alpha for paginated visibility")
        p_vis_2 = _claim(sdk, "Visible claim beta for paginated visibility")
        p_vis_3 = _claim(sdk, "Visible claim gamma for paginated visibility")
        p_hid_1 = _claim(sdk, "Hidden claim delta SECRET_PAGINATED_1")
        p_hid_2 = _claim(sdk, "Hidden claim epsilon SECRET_PAGINATED_2")
        p_hid_3 = _claim(sdk, "Hidden claim zeta SECRET_PAGINATED_3")

        ts_claims = {
            p_vis_1: "2020-01-01T00:00:01+00:00",
            p_vis_2: "2020-01-01T00:00:02+00:00",
            p_vis_3: "2020-01-01T00:00:03+00:00",
            p_hid_1: "2020-01-01T00:00:04+00:00",
            p_hid_2: "2020-01-01T00:00:05+00:00",
            p_hid_3: "2020-01-01T00:00:06+00:00",
        }
        for pid, ts in ts_claims.items():
            g._query(
                "MATCH (n:Point {id:$id}) SET n.createdAt = $ts, n.updatedAt = $ts, "
                "n.ep_support_pressure = 0.25, n.ep_conflict = 0.7",
                params={"id": pid, "ts": ts},
            )

        # 2. Sources: visible with mixed points, visible with ONLY hidden points, and hidden source
        src_vis_mixed = sdk._create_source(
            "https://example.test/src-vis-mixed", "web", tier="T2",
        )
        src_vis_only_hid = sdk._create_source(
            "https://example.test/src-vis-only-hid", "web", tier="T3",
        )
        src_hid = sdk._create_source(
            "https://example.test/src-hid-secret", "web", tier="T1",
        )
        u_vis_mixed = src_vis_mixed.get("url") or "https://example.test/src-vis-mixed"
        u_vis_only_hid = src_vis_only_hid.get("url") or "https://example.test/src-vis-only-hid"
        u_hid = src_hid.get("url") or "https://example.test/src-hid-secret"

        g._query(
            "MATCH (p:Point {id:$pid}), (s:Source {url:$url}) MERGE (p)-[:extractedFrom]->(s)",
            params={"pid": p_vis_1, "url": u_vis_mixed},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (s:Source {url:$url}) MERGE (p)-[:extractedFrom]->(s)",
            params={"pid": p_hid_1, "url": u_vis_mixed},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (s:Source {url:$url}) MERGE (p)-[:extractedFrom]->(s)",
            params={"pid": p_hid_2, "url": u_vis_only_hid},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (s:Source {url:$url}) MERGE (p)-[:extractedFrom]->(s)",
            params={"pid": p_hid_3, "url": u_hid},
        )

        # 3. Diary entries where newer entries are hidden
        d_vis_1 = sdk._diary_write("agent-vis-test", "Visible diary entry 1", wing="ops")["id"]
        d_vis_2 = sdk._diary_write("agent-vis-test", "Visible diary entry 2", wing="ops")["id"]
        d_hid_1 = sdk._diary_write("agent-vis-test", "Hidden diary entry SECRET_1", wing="ops")["id"]
        d_hid_2 = sdk._diary_write("agent-vis-test", "Hidden diary entry SECRET_2", wing="ops")["id"]
        for did, ts in (
            (d_vis_1, "2026-01-01T00:00:01+00:00"),
            (d_vis_2, "2026-01-01T00:00:02+00:00"),
            (d_hid_1, "2026-01-01T00:00:03+00:00"),
            (d_hid_2, "2026-01-01T00:00:04+00:00"),
        ):
            g._query(
                "MATCH (n:Point {id:$id}) SET n.createdAt = $ts, n.ep_conflict = 0.8",
                params={"id": did, "ts": ts},
            )

        # 4. Batches: one mixed, one hidden-only
        g._query(
            "MATCH (n:Point {id:$id}) SET n.batch_id = 'batch_mixed'",
            params={"id": p_vis_1},
        )
        g._query(
            "MATCH (n:Point {id:$id}) SET n.batch_id = 'batch_mixed'",
            params={"id": p_hid_1},
        )
        g._query(
            "MATCH (n:Point {id:$id}) SET n.batch_id = 'batch_hidden_only'",
            params={"id": p_hid_2},
        )

        # 5. Topics (2-hop operator neighbor: one visible, one hidden)
        sdk._create_operator("IMPL", p_vis_1, [p_vis_2], direction="->")
        sdk._create_operator("IMPL", p_vis_1, [p_hid_1], direction="->")

        # 6. Events + Decision for _get_events and _rank_options
        dec_vis = sdk._create_event("Visible Decision", "decision")["eventId"]
        dec_hid = sdk._create_event("Hidden Decision", "decision")["eventId"]
        g._query(
            "MATCH (p:Point {id:$pid}), (d:Event {eventId:$did}) MERGE (p)-[:consideredIn]->(d)",
            params={"pid": p_vis_1, "did": dec_vis},
        )
        g._query(
            "MATCH (p:Point {id:$pid}), (d:Event {eventId:$did}) MERGE (p)-[:consideredIn]->(d)",
            params={"pid": p_hid_1, "did": dec_vis},
        )

        caller_vis = frozenset({
            p_vis_1, p_vis_2, p_vis_3,
            u_vis_mixed, u_vis_only_hid,
            d_vis_1, d_vis_2,
            dec_vis,
        })
        hidden_ids = {p_hid_1, p_hid_2, p_hid_3, d_hid_1, d_hid_2, u_hid, dec_hid}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set("org_review_doors_16596")
        try:
            with ep_visibility_scope(caller_vis):
                # ── _paginated_query + list_knowledge(kind="claim") + MCP door ──
                # 3 newer hidden claims sort ahead of visible ones, yet limit=2 fills
                # BOTH slots with visible claims and computes exact visible total/hasMore!
                page1 = sdk._paginated_query(kind="statement", skip=0, limit=2)
                assert [r["id"] for r in page1["results"]] == [p_vis_3, p_vis_2]
                assert page1["total"] == 3
                assert page1["hasMore"] is True
                _assert_no_pressure_keys(page1)
                _assert_no_ep_accumulator_keys(page1)

                page2 = sdk._paginated_query(kind="statement", skip=2, limit=2)
                assert [r["id"] for r in page2["results"]] == [p_vis_1]
                assert page2["total"] == 3
                assert page2["hasMore"] is False

                lk_claims = sdk._list_knowledge(kind="claim", point_kind="statement", limit=2)
                assert [r["id"] for r in lk_claims["results"]] == [p_vis_3, p_vis_2]
                assert lk_claims["total"] == 3
                assert lk_claims["hasMore"] is True

                ft_claims = sdk.search_knowledge(mode="full_text", kind="statement", limit=2)
                assert [r["id"] for r in ft_claims["results"]] == [p_vis_3, p_vis_2]
                assert ft_claims["total"] == 3

                mcp_page = mcp_server.tortoise_paginated_query(kind="statement", skip=0, limit=2)
                assert [r["id"] for r in mcp_page["results"]] == [p_vis_3, p_vis_2]
                assert mcp_page["total"] == 3
                assert mcp_page["hasMore"] is True

                # ── _query ──
                q_rows = sdk._query(kind="statement")
                assert {r["id"] for r in q_rows} == {p_vis_1, p_vis_2, p_vis_3}
                _assert_no_pressure_keys(q_rows)
                _assert_no_ep_accumulator_keys(q_rows)

                # ── _list_sources & list_knowledge(kind="source") ──
                srcs = sdk._list_knowledge(kind="source")
                by_url = {s["url"]: s for s in srcs}
                assert set(by_url) == {u_vis_mixed, u_vis_only_hid}
                assert u_hid not in by_url
                # Mixed source counts ONLY visible extracted point (not p_hid_1)
                assert by_url[u_vis_mixed]["points"] == 1
                # Visible source whose only extracted point is hidden stays visible with 0
                assert by_url[u_vis_only_hid]["points"] == 0

                # ── list_knowledge(kind="source_reliability") ──
                hid_rel = sdk._list_knowledge(kind="source_reliability", url=u_hid)
                assert hid_rel["reliability"] is None
                assert hid_rel["cache"] == "miss"
                vis_rel = sdk._list_knowledge(kind="source_reliability", url=u_vis_mixed)
                assert vis_rel["reliability"] is not None

                # ── _diary_read & list_knowledge(kind="diary") ──
                # 2 newer hidden diary entries sort ahead of visible ones, yet limit=2
                # returns BOTH visible entries!
                diary = sdk._list_knowledge(
                    kind="diary", agent="agent-vis-test", wing="ops", limit=2,
                )
                assert [d["id"] for d in diary] == [d_vis_2, d_vis_1]
                _assert_no_pressure_keys(diary)
                _assert_no_ep_accumulator_keys(diary)

                # ── list_knowledge(kind="batch") ──
                batches = sdk._list_knowledge(kind="batch")
                batch_ids = {b["batch_id"] for b in batches}
                assert "batch_mixed" in batch_ids
                assert "batch_hidden_only" not in batch_ids
                mixed_b = sdk._list_knowledge(kind="batch", id="batch_mixed")
                assert [p["id"] for p in mixed_b["points"]] == [p_vis_1]
                assert mixed_b["counts"]["points"] == 1

                # ── list_knowledge(kind="topic") ──
                hid_topic = sdk._list_knowledge(kind="topic", entity_id=p_hid_1)
                assert "error" in hid_topic
                vis_topic = sdk._list_knowledge(kind="topic", entity_id=p_vis_1)
                assert vis_topic["id"] == p_vis_1
                assert len(vis_topic["neighbors"]) == 1

                # ── graph_overview sections (taxonomy / status / pointkinds / stale) ──
                tax = sdk.graph_overview(section="taxonomy")
                assert tax["Point"] == 5  # 3 visible claims + 2 visible diary points
                assert tax["Source"] == 2
                assert tax["Event"] == 1
                st = sdk.graph_overview(section="status")
                assert st["counts"]["Point"] == 5
                pks = {r["kind"]: r["count"] for r in sdk.graph_overview(section="pointkinds")}
                assert pks.get("statement") == 3
                assert pks.get("diary") == 2
                stale = sdk.graph_overview(section="stale", days=1, limit=2)
                assert len(stale["stale"]) == 2
                assert {r["id"] for r in stale["stale"]}.isdisjoint(hidden_ids)

                # ── _rank_options under ambient ep_visibility_scope ──
                with pytest.raises(ValueError, match="names no Event"):
                    sdk._rank_options(dec_hid)
                ranked = sdk._rank_options(dec_vis)
                assert [o["option_id"] for o in ranked["options"]] == [p_vis_1]
                assert p_hid_1 not in (ranked.get("scope") or [])

                # ── _suggest_entry_points & _get_events ──
                eps = sdk._suggest_entry_points("paginated visibility", limit=10)
                assert {r["id"] for r in eps} == {p_vis_1, p_vis_2, p_vis_3}
                evs = sdk._get_events(limit=10)
                assert {e.get("eventId") or e.get("id") for e in evs} == {dec_vis}

            # ── Empty ep_visibility_scope(set()) short-circuits cleanly ──
            with ep_visibility_scope(set()):
                assert sdk._paginated_query(limit=20) == {
                    "results": [], "total": 0, "hasMore": False,
                }
                assert sdk._query(kind="statement") == []
                assert sdk._list_sources() == []
                assert sdk._diary_read("agent-vis-test", last_n=10) == []
                assert sdk._list_knowledge(kind="batch") == []
                assert sdk._list_knowledge(kind="batch", id="batch_mixed")["counts"] == {
                    "points": 0, "direct_edges": 0,
                }
                assert sdk.graph_overview(section="taxonomy")["Point"] == 0
                assert sdk.graph_overview(section="pointkinds") == []
                assert sdk.graph_overview(section="stale", days=1, limit=10)["stale"] == []
                assert sdk._suggest_entry_points("paginated visibility", limit=10) == []
                assert sdk._get_events(limit=10) == []
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)
    finally:
        sdk.close()


def test_16596_review_7818695181_synthesized_items_stale_w4_keys_and_monotonic_rebind(
    tmp_path, monkeypatch,
):
    """PR #16617 review comment 7818695181 regressions:
    1. `why.enrich_items` under an active visibility scope preserves id-less
       synthesized rows (e.g. `assembly._assemble_connected`) across W4-on and
       W4-off paths while still dropping rows with hidden IDs.
    2. `_redact_unfiltered_item_for_visibility` / `project_item` strip
       pre-existing unfiltered `why`, `assessment`, `tradeoffs`, `dig_deeper`,
       and `supersession` keys whenever the visibility-filtered block omits
       those dimensions.
    3. Request frames preserve HTTP request metadata (`path`, `method`,
       `headers`, `state`) across request-less `_bind_http_ep_visibility(org)` /
       `_rebind_authenticated_ep_visibility(...)` calls AND enforce strict
       monotonic narrowing once authenticated (never widening a route- or
       state-restricted scope).
    """
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    from tortoise.ep_visibility import (
        _rebind_authenticated_ep_visibility,
        _request_ep_visibility_frame,
        _resolve_authenticated_ep_visibility,
        current_ep_visibility_scope,
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )
    from tortoise.why import (
        _redact_unfiltered_item_for_visibility,
        project_item,
    )

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "off")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_review_7818695181.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(hosted_api.app.dependency_overrides)
    try:
        p_narrow = _claim(sdk, "Public narrow claim visible on restricted route")
        p_wide = _claim(sdk, "Public wider claim restricted on narrow route")
        p_hidden = _claim(sdk, "SECRET_HIDDEN_CLAIM_7818695181")

        proj = sdk._get_proj()
        caller_vis = frozenset({p_narrow, p_wide})

        # ── 1. enrich_items preserves id-less synthesized hits under scope ──
        synth_no_id = {
            "content": "Synthesized multi-point summary block",
            "synthesized": True,
            "ep_support_pressure": 1.5,
            "why": {"support_chain": [{"point_id": p_hidden, "content_snippet": "SECRET"}]},
        }
        synth_empty_id = {
            "id": "",
            "content": "Synthesized row with empty id",
            "synthesized": True,
        }
        vis_row = {"id": p_narrow, "content": "Public narrow claim visible on restricted route"}
        hid_row = {"id": p_hidden, "content": "SECRET_HIDDEN_CLAIM_7818695181"}

        for w4_flag in ("1", "0"):
            monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", w4_flag)
            with ep_visibility_scope(caller_vis):
                mixed_out = enrich_items(
                    proj, [synth_no_id, vis_row, hid_row, synth_empty_id],
                )
                assert len(mixed_out) == 3
                assert mixed_out[0]["content"] == "Synthesized multi-point summary block"
                assert mixed_out[0]["synthesized"] is True
                assert "why" not in mixed_out[0]
                _assert_no_pressure_keys(mixed_out[0])
                assert mixed_out[1]["id"] == p_narrow
                assert mixed_out[2]["content"] == "Synthesized row with empty id"
                assert all(r.get("id") != p_hidden for r in mixed_out)
                assert p_hidden not in json.dumps(mixed_out)

                # All-synthesized batch (zero IDs) is preserved without error
                only_synth = enrich_items(proj, [synth_no_id, synth_empty_id])
                assert len(only_synth) == 2
                assert only_synth[0]["synthesized"] is True
                assert "why" not in only_synth[0]

        # ── 2. Stale unfiltered why/assessment/tradeoffs/dig_deeper stripped ──
        monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
        pre_enriched_item = {
            "id": p_narrow,
            "content": "Public narrow claim visible on restricted route",
            "ep": {
                "confidence_mean": 0.7,
                "variance": 0.08,
                "contested": True,
                "conflict": 0.9,
            },
            "warnings": ["contested", "low_sample_size"],
            "why": {
                "support_chain": [
                    {"point_id": p_hidden, "content_snippet": "SECRET_HIDDEN_SUPPORT"},
                ],
            },
            "conflicts": {
                "contested": True,
                "nands": [{"point_id": p_hidden, "content_snippet": "SECRET_HIDDEN_NAND"}],
            },
            "supersession": {
                "line": "superseded",
                "successor_label": "SECRET_HIDDEN_SUCCESSOR",
            },
            "assessment": [
                {"judgement_id": p_hidden, "indicator_id": "ind_secret", "state": "red"},
            ],
            "tradeoffs": [
                {"option_id": p_hidden, "content_snippet": "SECRET_HIDDEN_OPTION"},
            ],
            "dig_deeper": [
                {"kind": "evidence", "target_id": p_hidden, "label": "SECRET_HIDDEN_DIG"},
            ],
        }

        redacted = _redact_unfiltered_item_for_visibility(pre_enriched_item, caller_vis)
        for stale_key in (
            "why", "conflicts", "supersession", "assessment", "tradeoffs", "dig_deeper",
        ):
            assert stale_key not in redacted
        assert redacted.get("warnings") == ["low_sample_size"]
        assert p_hidden not in json.dumps(redacted)

        # project_item with a filtered block that omits those dimensions must not leak them
        empty_filtered_block = {
            "point_id": p_narrow,
            "ep": {"has_ep": True, "confidence_mean": 0.7, "contested": False},
            "support_chain": [],
            "conflicts": {"contested": False, "nands": []},
            "supersession": {"status": "live", "superseded_by": None, "supersedes": []},
        }
        projected = project_item(
            pre_enriched_item,
            empty_filtered_block,
            visibility_filtered=True,
            visible_ids=caller_vis,
        )
        for stale_key in ("why", "conflicts", "assessment", "tradeoffs", "dig_deeper"):
            assert stale_key not in projected
        assert projected["supersession"] == {"line": "live", "successor_label": None}
        assert p_hidden not in json.dumps(projected)
        for tok in (
            "SECRET_HIDDEN_SUPPORT",
            "SECRET_HIDDEN_NAND",
            "SECRET_HIDDEN_SUCCESSOR",
            "SECRET_HIDDEN_OPTION",
            "SECRET_HIDDEN_DIG",
            "ind_secret",
        ):
            assert tok not in json.dumps(projected)

        # Via enrich_items under active scope
        with ep_visibility_scope(caller_vis):
            re_enriched = enrich_items(proj, [pre_enriched_item])
        assert len(re_enriched) == 1
        for stale_key in ("why", "conflicts", "assessment", "tradeoffs", "dig_deeper"):
            assert stale_key not in re_enriched[0]
        assert p_hidden not in json.dumps(re_enriched[0])

        # ── 3a. Request-frame metadata inheritance & monotonic rebind (unit) ──
        seen_rebind_ctxs: list[dict] = []
        call_counter = {"n": 0}

        def _adversarial_route_resolver(ctx):
            seen_rebind_ctxs.append(dict(ctx))
            if not ctx.get("authenticated"):
                # Pre-auth fail-closed: first auth transition must still work.
                return frozenset()
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                # First authenticated bind restricts via path + state.
                st = ctx.get("state")
                state_flag = (
                    getattr(st, "restricted_tier", False)
                    or (isinstance(st, dict) and st.get("restricted_tier"))
                )
                if ctx.get("path") == "/v1/points/restricted" and state_flag:
                    return frozenset({p_narrow})
                return frozenset({p_narrow, p_wide})
            if call_counter["n"] == 2:
                # Deliberately try to widen on second authenticated rebind.
                return frozenset({p_narrow, p_wide})
            if call_counter["n"] == 3:
                # Deliberately try to clear/widen to None on third rebind.
                return None
            # Fourth rebind narrows further to empty set.
            return frozenset()

        set_ep_visibility_resolver(_adversarial_route_resolver)
        req_state = {"restricted_tier": True}
        pre_ctx = {
            "surface": "http",
            "authenticated": False,
            "path": "/v1/points/restricted",
            "method": "GET",
            "headers": {"x-route-tag": "narrow"},
            "state": req_state,
        }
        assert current_ep_visibility_scope() is None
        with _request_ep_visibility_frame(pre_ctx):
            assert current_ep_visibility_scope() == frozenset()
            # First authenticated bind (omits path/headers/state — inherits from frame!)
            b1 = _rebind_authenticated_ep_visibility({
                "surface": "http",
                "authenticated": True,
                "org_id": "org_mono_1",
            })
            assert b1 == frozenset({p_narrow})
            assert current_ep_visibility_scope() == frozenset({p_narrow})
            assert seen_rebind_ctxs[-1]["path"] == "/v1/points/restricted"
            assert seen_rebind_ctxs[-1]["method"] == "GET"
            assert seen_rebind_ctxs[-1]["headers"] == {"x-route-tag": "narrow"}
            assert seen_rebind_ctxs[-1]["state"] is req_state

            # Second authenticated rebind tries to widen to {p_narrow, p_wide}: MUST NOT widen!
            b2 = _rebind_authenticated_ep_visibility({
                "surface": "http",
                "authenticated": True,
                "org_id": "org_mono_1",
                "path": None,
                "method": None,
                "headers": {},
                "state": None,
            })
            assert b2 == frozenset({p_narrow})
            assert current_ep_visibility_scope() == frozenset({p_narrow})
            # Request metadata was STILL preserved on the request-less rebind!
            assert seen_rebind_ctxs[-1]["path"] == "/v1/points/restricted"
            assert seen_rebind_ctxs[-1]["method"] == "GET"
            assert seen_rebind_ctxs[-1]["headers"] == {"x-route-tag": "narrow"}
            assert seen_rebind_ctxs[-1]["state"] is req_state

            # Third resolve returning None MUST NOT widen/clear the bound scope!
            b3 = _resolve_authenticated_ep_visibility({
                "surface": "http",
                "authenticated": True,
                "org_id": "org_mono_1",
            })
            assert b3 == frozenset({p_narrow})

            # Fourth rebind narrowing to empty set DOES narrow monotonically.
            b4 = _rebind_authenticated_ep_visibility({
                "surface": "http",
                "authenticated": True,
                "org_id": "org_mono_1",
            })
            assert b4 == frozenset()
            assert current_ep_visibility_scope() == frozenset()
        assert current_ep_visibility_scope() is None

        # ── 3b. End-to-end HTTP: get_current_org(request) + _data_sdk_offloaded(org) ──
        http_seen_ctxs: list[dict] = []

        def _http_route_and_state_resolver(ctx):
            http_seen_ctxs.append(dict(ctx))
            if not ctx.get("authenticated"):
                return frozenset()
            path = ctx.get("path") or ""
            st = ctx.get("state")
            is_restricted_state = bool(
                getattr(st, "force_narrow", False)
                or (isinstance(st, dict) and st.get("force_narrow"))
            )
            # Restrict based on BOTH route path and request.state; if path/state
            # were dropped on _data_sdk_offloaded's request-less rebind, this
            # resolver would erroneously return {p_narrow, p_wide}!
            if is_restricted_state and path.startswith("/v1/points/"):
                return frozenset({p_narrow})
            return frozenset({p_narrow, p_wide})

        set_ep_visibility_resolver(_http_route_and_state_resolver)

        class _NonClosingSDKProxy:
            def __init__(self, target):
                self._target = target

            def close(self):
                pass

            def __getattr__(self, name):
                return getattr(self._target, name)

        test_org = {
            "org_id": "org_http_mono_16596",
            "key_id": "key_mono_1",
            "tier": "pro",
            "legacy_full_access": True,
            "scopes": ["graphs:read", "graphs:write"],
            "graph_id": None,
            "graph_namespace": "org_http_mono_16596",
            "actor_user_id": "user_mono_1",
        }

        def _override_org(request: hosted_api.Request):
            request.state.force_narrow = True
            return dict(test_org)

        hosted_api.app.dependency_overrides[hosted_api.get_current_org] = _override_org
        monkeypatch.setattr(
            hosted_api, "_data_sdk", lambda _org: _NonClosingSDKProxy(sdk),
        )
        client = TestClient(hosted_api.app)

        # GET /v1/points/{p_wide}: get_current_org_gated binds with Request
        # (state.force_narrow=True, path=/v1/points/{p_wide}) -> {p_narrow},
        # then _data_sdk_offloaded calls _bind_http_ep_visibility(org) WITHOUT
        # Request. Scope must stay {p_narrow}, so p_wide returns 404!
        resp_wide = client.get(
            f"/v1/points/{p_wide}", headers={"x-test-route": "strict"},
        )
        assert resp_wide.status_code == 404

        # Verify every authenticated resolver invocation saw path, headers, and state
        authed_calls = [c for c in http_seen_ctxs if c.get("authenticated")]
        assert len(authed_calls) >= 2  # get_current_org_gated + _data_sdk_offloaded
        for c in authed_calls:
            assert c.get("path") == f"/v1/points/{p_wide}"
            assert c.get("method") == "GET"
            assert (c.get("headers") or {}).get("x-test-route") == "strict"
            st = c.get("state")
            assert getattr(st, "force_narrow", False) is True

        # GET /v1/points/{p_narrow} succeeds under the narrowed scope
        resp_narrow = client.get(f"/v1/points/{p_narrow}")
        assert resp_narrow.status_code == 200
        assert resp_narrow.json()["id"] == p_narrow
        assert current_ep_visibility_scope() is None
    finally:
        set_ep_visibility_resolver(prev_resolver)
        hosted_api.app.dependency_overrides.clear()
        for _k, _v in prev_overrides.items():
            hosted_api.app.dependency_overrides[_k] = _v
        sdk.close()


def test_16596_review_7819223979_op_mixed_rest_navigation_and_query_parity(
    tmp_path, monkeypatch,
):
    """PR #16617 review comment 7819223979 regressions:
    An operator node ``op_mixed`` whose own ``id`` IS in ``visible_ids`` but
    which references a hidden endpoint must be refused/omitted across:
    1. REST direct-by-ID doors (``GET /v1/points/{id}`` on both graph and
       record arms, ``GET /v1/entities/{id}/belief``, ``_read_labelled_entity``
       via ``GET /v1/objects/{id}``, and ``GET /v1/entities/{id}/relations``),
       while a fully-visible operator ``op_vis`` returns 200.
    2. Navigation doors (``navigation.entityProfile``,
       ``navigation.tortoise_traverse``, and ``sdk.explore_connections``),
       while ``op_vis`` resolves normally.
    3. List/query/search doors (``GET /v1/points``, ``sdk._paginated_query``,
       ``sdk._query``, ``sdk.search_knowledge``, and ``list_topics``).
    """
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.navigation as navigation
    import tortoise.record_serve as record_serve
    from tortoise.ep_visibility import (
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "off")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_review_7819223979.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(hosted_api.app.dependency_overrides)
    try:
        p_vis_a = _claim(
            sdk, "Public alpha anchor opmixedparity claim", alpha=6.0, beta=1.0,
        )
        p_vis_b = _claim(
            sdk, "Public beta anchor opmixedparity claim", alpha=5.0, beta=1.0,
        )
        p_hid = _claim(
            sdk, "SECRET_HIDDEN_ENDPOINT_7819223979", alpha=9.0, beta=1.0,
        )

        op_vis = sdk._create_operator(
            "IMPL", p_vis_a, [p_vis_b], direction="->",
            label="opmixedparity_visible_rel",
        )["id"]
        op_mixed = sdk._create_operator(
            "IMPL", p_vis_a, [p_hid], direction="->",
            label="opmixedparity_mixed_rel",
        )["id"]

        # Hybrid (:Point:Object) operators to exercise _read_labelled_entity too.
        op_vis_obj = sdk._create_operator(
            "IMPL", p_vis_a, [p_vis_b], direction="->",
            label="opmixedparity_vis_obj",
        )["id"]
        op_mixed_obj = sdk._create_operator(
            "IMPL", p_vis_a, [p_hid], direction="->",
            label="opmixedparity_mixed_obj",
        )["id"]

        proj = sdk._get_proj()
        g = proj.g
        graph_name = getattr(proj, "graph_name", "tortoise")

        # Give operators searchable content + pointKind="operator" so query/search
        # doors can match them, and add :Object onto the hybrid operator fixtures.
        g._query(
            "MATCH (n:Point) WHERE n.id IN $ids "
            "SET n.pointKind = 'operator', n.content = 'opmixedparity operator body'",
            params={"ids": [op_vis, op_mixed]},
        )
        g._query(
            "MATCH (n:Point) WHERE n.id IN $ids SET n:Object, n.name = n.label",
            params={"ids": [op_vis_obj, op_mixed_obj]},
        )

        # Caller can see both visible claims AND all four operator IDs,
        # but CANNOT see p_hid (an endpoint of op_mixed and op_mixed_obj).
        caller_vis = frozenset({
            p_vis_a, p_vis_b, op_vis, op_mixed, op_vis_obj, op_mixed_obj,
        })

        # ── 1. HTTP direct-by-ID doors & list_points under registered resolver ──
        def _resolver(ctx):
            if not ctx.get("authenticated"):
                return frozenset()
            return caller_vis

        set_ep_visibility_resolver(_resolver)

        class _NonClosingSDKProxy:
            def __init__(self, target):
                self._target = target

            def close(self):
                pass

            def __getattr__(self, name):
                return getattr(self._target, name)

        test_org = {
            "org_id": "org_op_mixed_7819223979",
            "key_id": "key_op_mixed_1",
            "tier": "pro",
            "legacy_full_access": True,
            "scopes": ["graphs:read", "graphs:write"],
            "graph_id": None,
            "graph_namespace": "org_op_mixed_7819223979",
            "actor_user_id": "user_op_mixed_1",
        }
        hosted_api.app.dependency_overrides[hosted_api.get_current_org] = (
            lambda: dict(test_org)
        )
        monkeypatch.setattr(
            hosted_api, "_data_sdk", lambda _org: _NonClosingSDKProxy(sdk),
        )
        client = TestClient(hosted_api.app)

        # GET /v1/points/{id} — graph arm
        assert client.get(f"/v1/points/{op_mixed}").status_code == 404
        resp_op_vis = client.get(f"/v1/points/{op_vis}")
        assert resp_op_vis.status_code == 200
        assert resp_op_vis.json()["id"] == op_vis

        # GET /v1/entities/{id}/belief
        assert client.get(f"/v1/entities/{op_mixed}/belief").status_code == 404
        resp_belief_vis = client.get(f"/v1/entities/{op_vis}/belief")
        assert resp_belief_vis.status_code == 200
        assert resp_belief_vis.json()["entity"]["id"] == op_vis

        # GET /v1/objects/{id} (_read_labelled_entity)
        assert client.get(f"/v1/objects/{op_mixed_obj}").status_code == 404
        resp_obj_vis = client.get(f"/v1/objects/{op_vis_obj}")
        assert resp_obj_vis.status_code == 200
        assert resp_obj_vis.json()["id"] == op_vis_obj

        # GET /v1/entities/{id}/relations (root via _resolve_root + neighbours)
        assert client.get(f"/v1/entities/{op_mixed}/relations").status_code == 404
        resp_rels_vis = client.get(f"/v1/entities/{op_vis}/relations")
        assert resp_rels_vis.status_code == 200
        assert resp_rels_vis.json()["entity"]["id"] == op_vis
        resp_rels_a = client.get(f"/v1/entities/{p_vis_a}/relations")
        assert resp_rels_a.status_code == 200
        rel_other_ids = {r["other"]["id"] for r in resp_rels_a.json()["relations"]}
        assert op_mixed not in rel_other_ids
        assert op_mixed_obj not in rel_other_ids
        assert p_hid not in rel_other_ids

        # GET /v1/points/{id} — Postgres/record arm (both graph-available & unavailable)
        op_mixed_row = dict(sdk._get_point(op_mixed))
        op_vis_row = dict(sdk._get_point(op_vis))
        with monkeypatch.context() as mp:
            mp.setenv("TORTOISE_RECORD_SERVE", "prefer")
            mp.setattr(
                hosted_api, "_resolve_record_tenant", lambda _org: ("org1", "g1"),
            )

            def _fake_serve_point(*, tenant, point_id, cache_answer, mode):
                row = op_mixed_row if point_id == op_mixed else op_vis_row
                return record_serve.ServedAnswer(
                    read=record_serve.READ_POINT_BY_ID,
                    coordinate=f"Point:{point_id}",
                    served_from="record",
                    fallback_reason=None,
                    props=dict(row),
                    matched_label="Point",
                    labels=("Point",),
                )

            mp.setattr(record_serve, "serve_point", _fake_serve_point)
            assert client.get(f"/v1/points/{op_mixed}").status_code == 404
            r_rec_vis = client.get(f"/v1/points/{op_vis}")
            assert r_rec_vis.status_code == 200
            assert r_rec_vis.json()["id"] == op_vis

            # Fail closed when graph is unavailable on the record arm
            mp.setattr(
                hosted_api,
                "_data_sdk",
                lambda _org: (_ for _ in ()).throw(RuntimeError("graph down")),
            )
            assert client.get(f"/v1/points/{op_mixed}").status_code == 404

        # GET /v1/points (list_points) — omits op_mixed on both graph and record arms
        resp_list = client.get("/v1/points?limit=50")
        assert resp_list.status_code == 200
        listed_ids = {p["id"] for p in resp_list.json()["points"]}
        assert p_vis_a in listed_ids
        assert op_mixed not in listed_ids
        assert p_hid not in listed_ids

        with monkeypatch.context() as mp:
            mp.setenv("TORTOISE_RECORD_SERVE", "prefer")
            mp.setattr(
                hosted_api, "_resolve_record_tenant", lambda _org: ("org1", "g1"),
            )

            class _DummyCur:
                def close(self):
                    pass

            class _DummyConn:
                def close(self):
                    pass

            mp.setattr(record_serve, "open_record", lambda: _DummyConn())
            mp.setattr(
                "tortoise.record_projection.scope_connection",
                lambda _conn, _org_id: _DummyCur(),
            )
            mp.setattr(
                record_serve,
                "read_points_filtered",
                lambda *a, **kw: [
                    dict(sdk._get_point(p_vis_a)),
                    dict(op_mixed_row),
                    dict(op_vis_row),
                ],
            )
            resp_list_rec = client.get("/v1/points?limit=50")
            assert resp_list_rec.status_code == 200
            rec_ids = {p["id"] for p in resp_list_rec.json()["points"]}
            assert p_vis_a in rec_ids
            assert op_vis in rec_ids
            assert op_mixed not in rec_ids

        # Reset process resolver before testing ambient ep_visibility_scope directly
        set_ep_visibility_resolver(None)

        # ── 2. Navigation doors under ep_visibility_scope(caller_vis) ──
        with ep_visibility_scope(caller_vis):
            prof_mixed = navigation.entityProfile(proj.db, graph_name, op_mixed)
            assert prof_mixed["entity"] == {}
            assert all(not bucket for bucket in prof_mixed["connected"].values())

            prof_vis = navigation.entityProfile(proj.db, graph_name, op_vis)
            assert prof_vis["entity"]["id"] == op_vis
            assert p_hid not in json.dumps(prof_vis)

            trav_mixed = navigation.tortoise_traverse(proj.db, graph_name, op_mixed)
            assert trav_mixed == {"entity": {}, "nodes": []}

            trav_vis = navigation.tortoise_traverse(proj.db, graph_name, op_vis)
            assert trav_vis["entity"]["id"] == op_vis
            assert len(trav_vis["nodes"]) >= 1
            assert p_hid not in json.dumps(trav_vis)

            exp_mixed = sdk.explore_connections(op_mixed)
            assert exp_mixed["entity"] == {}
            assert all(not bucket for bucket in exp_mixed["connected"].values())
            assert sdk.explore_connections(op_mixed, include_content=True) == []

            exp_vis = sdk.explore_connections(op_vis)
            assert exp_vis["entity"]["id"] == op_vis

            # ── 3. _query / _paginated_query / search / list_topics parity ──
            q_ops = sdk._query(kind="operator")
            q_op_ids = {r["id"] for r in q_ops}
            assert op_vis in q_op_ids
            assert op_mixed not in q_op_ids

            pq_ops = sdk._paginated_query(kind="operator", skip=0, limit=10)
            pq_op_ids = {r["id"] for r in pq_ops["results"]}
            assert op_vis in pq_op_ids
            assert op_mixed not in pq_op_ids
            assert pq_ops["total"] == len(pq_ops["results"])

            search_ops = sdk.search_knowledge(
                query="opmixedparity", entity_type="operator", limit=10,
            )
            search_op_ids = {r["id"] for r in search_ops}
            assert op_vis in search_op_ids
            assert op_mixed not in search_op_ids
            assert op_mixed_obj not in search_op_ids

            search_pts = sdk.search_knowledge(
                query="opmixedparity", entity_type="point", limit=10,
            )
            search_pt_ids = {r["id"] for r in search_pts}
            assert p_vis_a in search_pt_ids
            assert op_mixed not in search_pt_ids
            assert op_mixed_obj not in search_pt_ids
            assert p_hid not in search_pt_ids

            topic_mixed = sdk._list_knowledge(kind="topic", entity_id=op_mixed)
            assert "error" in topic_mixed
    finally:
        set_ep_visibility_resolver(prev_resolver)
        hosted_api.app.dependency_overrides.clear()
        for _k, _v in prev_overrides.items():
            hosted_api.app.dependency_overrides[_k] = _v
        sdk.close()


def test_16596_review_7820121224_mcp_graph_switch_and_gaps_source_visibility(
    tmp_path, monkeypatch,
):
    """Regression coverage for review comment 7820121224 (#16596):

    1. Authorized MCP per-call ``graph`` switch inside an already-bound
       ``OrgResolutionMiddleware`` request frame must rebind visibility against
       ``frame.outer_visible_ids`` (never intersecting with the pre-switch
       graph's disjoint visible IDs), preserve request metadata, keep
       downstream same-graph rebinds strictly monotonic, respect any
       pre-request outer ceiling, and restore the pre-switch graph scope on
       exit.
    2. ``GapsRanker._fetch_support_signals`` and ``GapsRanker.rerank`` must
       ignore hidden ``:Source`` nodes under both ambient
       ``ep_visibility_scope`` and explicit ``visible_ids``, while counting
       visible ``:Source`` nodes matched by either ``src.id`` or ``src.url``.
    """
    import asyncio

    import tortoise.mcp_auth as mcp_auth
    import tortoise.mcp_server as mcp_server
    from tortoise.ep_visibility import (
        _rebind_authenticated_ep_visibility,
        _request_ep_visibility_frame,
        current_ep_visibility_scope,
        get_ep_visibility_resolver,
        set_ep_visibility_resolver,
    )
    from tortoise.ranking import GapsRanker, fetch_entity_signals

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "off")

    events_a = tmp_path / "events_a"
    events_a.mkdir()
    events_b = tmp_path / "events_b"
    events_b.mkdir()
    sdk_a = TortoiseSDK(
        db_path=str(tmp_path / "graph_a.db"),
        event_log_path=str(events_a / "events.jsonl"),
    )
    sdk_b = TortoiseSDK(
        db_path=str(tmp_path / "graph_b.db"),
        event_log_path=str(events_b / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    try:
        # ── 1. Authorized MCP graph switch visibility rebinding ───────────
        a_vis = _claim(sdk_a, "Graph A visible claim")
        b_vis = _claim(sdk_b, "Graph B visible claim")
        b_hidden = _claim(sdk_b, "SECRET_GRAPH_B_HIDDEN_7820121224")
        b_extra = _claim(sdk_b, "Graph B extra claim outside outer ceiling")

        seen_ctxs: list[dict] = []
        resolver_mode = {"mode": "normal"}

        def _per_graph_resolver(ctx):
            seen_ctxs.append(dict(ctx))
            mode = resolver_mode["mode"]
            if mode == "raise_on_b" and ctx.get("graph_id") == "graph_b":
                raise RuntimeError("resolver boom on graph_b")
            if mode == "widen_attempt":
                return frozenset({b_vis, b_hidden})
            if mode == "none_attempt":
                return None
            if mode == "b_with_extra" and ctx.get("graph_id") == "graph_b":
                return frozenset({b_vis, b_extra})
            gid = ctx.get("graph_id")
            if gid == "graph_a":
                return frozenset({a_vis})
            if gid == "graph_b":
                return frozenset({b_vis})
            return frozenset()

        set_ep_visibility_resolver(_per_graph_resolver)

        observed: dict[str, object] = {}

        async def _fake_original_call_tool(
            name, arguments, *, version=None, run_middleware=True,
        ):
            observed["scope"] = current_ep_visibility_scope()
            observed["read_b_vis"] = sdk_b.get_entity(b_vis)
            observed["read_b_hidden"] = sdk_b.get_entity(b_hidden)
            # Downstream same-graph rebind inside switched graph must stay
            # strictly monotonic (cannot widen to b_hidden or clear to None).
            prev_mode = resolver_mode["mode"]
            try:
                resolver_mode["mode"] = "widen_attempt"
                observed["rebind_widen"] = _rebind_authenticated_ep_visibility({
                    "surface": "mcp",
                    "authenticated": True,
                    "org_id": "org_switch_1",
                    "graph_id": "graph_b",
                })
                resolver_mode["mode"] = "none_attempt"
                observed["rebind_none"] = _rebind_authenticated_ep_visibility({
                    "surface": "mcp",
                    "authenticated": True,
                    "org_id": "org_switch_1",
                    "graph_id": "graph_b",
                })
            finally:
                resolver_mode["mode"] = prev_mode
            return {"ok": True, "tool": name}

        async def _fake_resolve_graph_arg(ref, stack):
            if ref == "graph_b":
                mcp_auth.use_graph_target({
                    "kind": "custom",
                    "graph_id": "graph_b",
                    "namespace": "ns_graph_b",
                })
            elif ref == "graph_a":
                mcp_auth.use_graph_target({
                    "kind": "custom",
                    "graph_id": "graph_a",
                    "namespace": "ns_graph_a",
                })

        monkeypatch.setattr(
            mcp_server, "_original_call_tool", _fake_original_call_tool,
        )
        monkeypatch.setattr(
            mcp_server, "_resolve_graph_argument", _fake_resolve_graph_arg,
        )

        req_state = {"tenant_tier": "strict"}
        mw_ctx_a = {
            "surface": "mcp_http",
            "authenticated": True,
            "org_id": "org_switch_1",
            "user_id": "user_switch_1",
            "key_id": "key_switch_1",
            "graph_id": "graph_a",
            "graph_namespace": "ns_graph_a",
            "path": "/mcp",
            "method": "POST",
            "headers": {"x-client-tag": "mcp-test"},
            "state": req_state,
        }

        async def _run_mcp_graph_switch_checks():
            t_org = mcp_server._current_org_id.set("org_switch_1")
            t_gid = mcp_server._current_graph_id.set("graph_a")
            t_ns = mcp_auth._current_graph_namespace.set("ns_graph_a")
            t_tr = mcp_server._transport_mode.set("http")
            try:
                # 1a. Normal authorized switch: graph_a -> graph_b via _scoped_dispatch
                with _request_ep_visibility_frame(mw_ctx_a):
                    assert current_ep_visibility_scope() == frozenset({a_vis})
                    # Run inside a child task like _await_under_mcp_wait_bound does
                    # so use_graph_target stays confined to the dispatch task.
                    res = await asyncio.create_task(
                        mcp_server._scoped_dispatch(
                            "tortoise_get_entity",
                            {"entity_id": b_vis},
                            "graph_b",
                            version=None,
                        )
                    )
                    assert res == {"ok": True, "tool": "tortoise_get_entity"}
                    assert observed["scope"] == frozenset({b_vis})
                    assert observed["read_b_vis"].get("id") == b_vis
                    assert not observed["read_b_hidden"]
                    assert b_hidden not in json.dumps(observed["read_b_hidden"])
                    # Downstream same-graph rebinds inside graph_b stayed monotonic
                    assert observed["rebind_widen"] == frozenset({b_vis})
                    assert observed["rebind_none"] == frozenset({b_vis})
                    # Outer graph_a visibility scope cleanly restored after exit
                    assert current_ep_visibility_scope() == frozenset({a_vis})

                # Confirm switched resolver call inherited request metadata + new graph
                switch_calls = [
                    c for c in seen_ctxs
                    if c.get("graph_id") == "graph_b" and c.get("tool") == "tortoise_get_entity"
                ]
                assert switch_calls
                sc = switch_calls[0]
                assert sc["graph_namespace"] == "ns_graph_b"
                assert sc["path"] == "/mcp"
                assert sc["method"] == "POST"
                assert sc["headers"] == {"x-client-tag": "mcp-test"}
                assert sc["state"] is req_state
                assert sc["key_id"] == "key_switch_1"

                # 1b. Pre-request outer ceiling is NEVER widened on graph switch
                resolver_mode["mode"] = "b_with_extra"
                outer_ceiling = frozenset({a_vis, b_vis})
                with ep_visibility_scope(outer_ceiling):
                    with _request_ep_visibility_frame(mw_ctx_a):
                        assert current_ep_visibility_scope() == frozenset({a_vis})
                        await asyncio.create_task(
                            mcp_server._scoped_dispatch(
                                "tortoise_get_entity",
                                {"entity_id": b_vis},
                                "graph_b",
                                version=None,
                            )
                        )
                        # b_extra was returned by resolver but clipped by outer ceiling!
                        assert observed["scope"] == frozenset({b_vis})
                        # graph_a scope restored immediately on exit
                        assert current_ep_visibility_scope() == frozenset({a_vis})
                    assert current_ep_visibility_scope() == outer_ceiling
                assert current_ep_visibility_scope() is None

                # 1c. Fail-closed if resolver raises during graph switch
                resolver_mode["mode"] = "raise_on_b"
                with _request_ep_visibility_frame(mw_ctx_a):
                    assert current_ep_visibility_scope() == frozenset({a_vis})
                    await asyncio.create_task(
                        mcp_server._scoped_dispatch(
                            "tortoise_get_entity",
                            {"entity_id": b_vis},
                            "graph_b",
                            version=None,
                        )
                    )
                    assert observed["scope"] == frozenset()
                    assert not observed["read_b_vis"]
                    assert current_ep_visibility_scope() == frozenset({a_vis})

                # 1d. Same-graph dispatch (_graph_switched=False) stays strictly monotonic
                resolver_mode["mode"] = "widen_attempt"
                with (
                    _request_ep_visibility_frame({**mw_ctx_a, "graph_id": "graph_b"}),
                    ep_visibility_scope(frozenset({b_vis})),
                ):
                    await asyncio.create_task(
                        mcp_server._dispatch_with_ui_enrichment(
                            "tortoise_get_entity",
                            {"entity_id": b_vis},
                            _graph_switched=False,
                        )
                    )
                    assert observed["scope"] == frozenset({b_vis})
            finally:
                mcp_server._current_org_id.reset(t_org)
                mcp_server._current_graph_id.reset(t_gid)
                mcp_auth._current_graph_namespace.reset(t_ns)
                mcp_server._transport_mode.reset(t_tr)

        asyncio.run(_run_mcp_graph_switch_checks())

        # Clear resolver before testing GapsRanker directly
        set_ep_visibility_resolver(None)

        # ── 2. GapsRanker hidden :Source visibility invariance ────────────
        proj = sdk_a._get_proj()
        p_load = _claim(sdk_a, "Load-bearing visible claim for gaps source test")
        p_tgt = _claim(sdk_a, "Target visible claim implied by load-bearing claim")
        sdk_a._create_direct_edge("IMPL", p_load, p_tgt)

        vis_base = frozenset({p_load, p_tgt})
        ranker = GapsRanker(proj)

        # Baseline before any :Source links: load=1, source_count=0, support=0, score=1.0
        base_explicit = ranker.rerank([{"id": p_load}], visible_ids=vis_base)[0]["gaps_ranking"]
        with ep_visibility_scope(vis_base):
            base_ambient = ranker.rerank([{"id": p_load}])[0]["gaps_ranking"]
        assert base_explicit["source_count"] == 0
        assert base_explicit["support"] == 0
        assert base_explicit["score"] == pytest.approx(1.0)
        assert base_ambient["source_count"] == 0
        assert base_ambient["support"] == 0
        assert base_ambient["score"] == pytest.approx(1.0)

        # Attach TWO hidden :Source nodes (one with id+url, one legacy url-only)
        proj.g._query(
            "MATCH (p:Point {id: $pid}) "
            "CREATE (s1:Source {id: 'src_hidden_1', url: 'https://secret.example/1', sourceKind: 'web'}) "
            "CREATE (s2:Source {url: 'https://secret.example/legacy-no-id', sourceKind: 'web'}) "
            "CREATE (p)-[:extractedFrom]->(s1) "
            "CREATE (p)-[:extractedFrom]->(s2)",
            params={"pid": p_load},
        )

        # Unfiltered precondition: both hidden sources ARE counted when no scope is active
        unfilt = ranker.rerank([{"id": p_load}])[0]["gaps_ranking"]
        assert unfilt["source_count"] == 2
        assert unfilt["support"] == 2
        assert unfilt["score"] == pytest.approx(1.0 / 3.0)

        # Under visibility scope (explicit AND ambient): ZERO change from baseline!
        after_hid_explicit = ranker.rerank([{"id": p_load}], visible_ids=vis_base)[0]["gaps_ranking"]
        with ep_visibility_scope(vis_base):
            after_hid_ambient = ranker.rerank([{"id": p_load}])[0]["gaps_ranking"]
            direct_sup = ranker._fetch_support_signals([p_load])[p_load]
        for gr in (after_hid_explicit, after_hid_ambient):
            assert gr["source_count"] == 0
            assert gr["support"] == base_explicit["support"] == 0
            assert gr["score"] == pytest.approx(base_explicit["score"])
        assert direct_sup["source_count"] == 0

        # Empty visibility scope short-circuits cleanly to 0
        empty_sup = ranker._fetch_support_signals([p_load], visible_ids=frozenset())
        assert empty_sup[p_load]["source_count"] == 0
        empty_rerank = ranker.rerank([{"id": p_load}], visible_ids=frozenset())[0]["gaps_ranking"]
        assert empty_rerank["source_count"] == 0
        assert empty_rerank["support"] == 0
        assert empty_rerank["score"] == pytest.approx(0.0)

        # Attach TWO visible :Source nodes: one matched by src.id, one matched by src.url
        proj.g._query(
            "MATCH (p:Point {id: $pid}) "
            "CREATE (sv1:Source {id: 'src_vis_by_id', url: 'https://public.example/by-id', sourceKind: 'web'}) "
            "CREATE (sv2:Source {id: 'src_other_id', url: 'https://public.example/by-url', sourceKind: 'web'}) "
            "CREATE (p)-[:extractedFrom]->(sv1) "
            "CREATE (p)-[:extractedFrom]->(sv2)",
            params={"pid": p_load},
        )
        vis_with_sources = frozenset({
            p_load,
            p_tgt,
            "src_vis_by_id",
            "https://public.example/by-url",
        })
        with_vis_explicit = ranker.rerank(
            [{"id": p_load}], visible_ids=vis_with_sources,
        )[0]["gaps_ranking"]
        with ep_visibility_scope(vis_with_sources):
            with_vis_ambient = ranker.rerank([{"id": p_load}])[0]["gaps_ranking"]
            ent_sigs = fetch_entity_signals(
                proj,
                [
                    "https://public.example/by-id",
                    "https://public.example/by-url",
                    "https://secret.example/1",
                ],
                entity_type="source",
                point_signals=lambda _pids: {p_load: {"confidence": 0.8, "has_ep": True}},
            )

        for gr in (with_vis_explicit, with_vis_ambient):
            assert gr["source_count"] == 2
            assert gr["support"] == 2
            assert gr["score"] == pytest.approx(1.0 / 3.0)

        # fetch_entity_signals sees both visible sources (by id and by url) and zeroes hidden source
        assert ent_sigs["https://public.example/by-id"]["degree"] == 1
        assert ent_sigs["https://public.example/by-url"]["degree"] == 1
        assert ent_sigs["https://secret.example/1"]["degree"] == 0
        assert ent_sigs["https://secret.example/1"]["confidence"] is None
    finally:
        set_ep_visibility_resolver(prev_resolver)
        sdk_a.close()
        sdk_b.close()


def test_16596_review_7820673951_legacy_op_sources_and_about_edges(
    tmp_path, monkeypatch,
):
    """Regression coverage for review comment 7820673951 (#16596):

    1. Legacy ``op_type``-only operator (``op_type='NAND'`` WITHOUT
       ``is_operator: true``) whose own ID is in ``visible_ids`` but which
       references a hidden endpoint is flagged by ``operator_visible_endpoints``
       and refused/omitted by ``filter_visible_operator_rows``,
       ``navigation._resolve_root``, and REST ``GET /v1/points/{id}``.
    2. ``_cross_lens_pool``, ``_get_cross_lens_candidates``, and
       ``_review_pool`` / ``_review_connections`` under
       ``ep_visibility_scope(vis)`` omit/redact hidden Source ``id``/``url``
       from ``source_id``, ``source``, ``document_sources``, ``lenses``,
       ``src_source``, and ``dst_source``, while preserving visible Sources
       matched by either ``id`` or ``url``.
    3. ``_STATE_ABOUT_EDGES_CYPHER`` / ``visible_state_ep_degrees`` /
       ``StateRanker`` exclude ``aboutObject``, ``aboutSubject``,
       ``aboutEvent``, and ``aboutDocument`` edges pointing to hidden
       non-Point entities when ``visible_ids`` is active.
    4. ``why.assemble_why_blocks`` preserves visible claim-to-claim support
       and tradeoff entries when only claim IDs are in ``visible_ids`` while
       redacting hidden mediating ``operator_id``/``operator_label``.
    """
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.navigation as navigation
    from tortoise.ep_visibility import (
        filter_visible_operator_rows,
        get_ep_visibility_resolver,
        operator_visible_endpoints,
        set_ep_visibility_resolver,
        visible_state_ep_degrees,
    )
    from tortoise.ranking import StateRanker

    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "off")

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "review_7820673951.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(hosted_api.app.dependency_overrides)
    try:
        proj = sdk._get_proj()
        g = proj.g
        graph_name = getattr(proj, "graph_name", "tortoise")

        # ── 1. Legacy op_type-only operator (NO is_operator: true) ────────
        p_vis_a = _claim(sdk, "Public claim A for legacy operator check")
        p_vis_b = _claim(sdk, "Public claim B for legacy operator check")
        p_hid = _claim(sdk, "SECRET_HIDDEN_ENDPOINT_7820673951")

        op_legacy_mixed = "op_legacy_nand_mixed"
        op_legacy_vis = "op_legacy_nand_vis"
        g._query(
            "MATCH (pa:Point {id:$pa}), (pb:Point {id:$pb}), (ph:Point {id:$ph}) "
            "CREATE (om:Point {id:$om, op_type:'NAND', label:'legacy mixed nand', "
            "                  content:'legacy mixed nand', status:'live'}) "
            "CREATE (ov:Point {id:$ov, op_type:'NAND', label:'legacy vis nand', "
            "                  content:'legacy vis nand', status:'live'}) "
            "CREATE (om)-[:NAND {idx:0}]->(pa) "
            "CREATE (om)-[:NAND {idx:1}]->(ph) "
            "CREATE (ov)-[:NAND {idx:0}]->(pa) "
            "CREATE (ov)-[:NAND {idx:1}]->(pb)",
            params={
                "pa": p_vis_a,
                "pb": p_vis_b,
                "ph": p_hid,
                "om": op_legacy_mixed,
                "ov": op_legacy_vis,
            },
        )
        caller_vis_ops = frozenset({
            p_vis_a, p_vis_b, op_legacy_mixed, op_legacy_vis,
        })

        ops_hidden, vis_family = operator_visible_endpoints(
            g, [op_legacy_mixed, op_legacy_vis], caller_vis_ops,
        )
        assert op_legacy_mixed in ops_hidden
        assert op_legacy_vis not in ops_hidden
        assert (op_legacy_vis, "NAND") in vis_family
        assert (op_legacy_mixed, "NAND") not in vis_family

        filtered_rows = filter_visible_operator_rows(
            g,
            [
                {"id": p_vis_a, "content": "Public claim A"},
                {"id": op_legacy_mixed, "op_type": "NAND"},
                {"id": op_legacy_vis, "op_type": "NAND"},
            ],
            caller_vis_ops,
        )
        assert [r["id"] for r in filtered_rows] == [p_vis_a, op_legacy_vis]

        with ep_visibility_scope(caller_vis_ops):
            assert navigation._resolve_root(g, op_legacy_mixed) == (None, {}, None, [])
            resolved_label, resolved_props, _, _ = navigation._resolve_root(g, op_legacy_vis)
            assert resolved_label == "Point"
            assert resolved_props.get("id") == op_legacy_vis
            prof_mixed = navigation.entityProfile(proj.db, graph_name, op_legacy_mixed)
            assert prof_mixed["entity"] == {}

        # REST GET /v1/points/{id} refuses legacy mixed op (404) & serves visible one (200)
        set_ep_visibility_resolver(
            lambda ctx: caller_vis_ops if ctx.get("authenticated") else frozenset()
        )

        class _NonClosingSDKProxy:
            def __init__(self, target):
                self._target = target

            def close(self):
                pass

            def __getattr__(self, name):
                return getattr(self._target, name)

        test_org = {
            "org_id": "org_legacy_op_7820673951",
            "key_id": "key_legacy_op_1",
            "tier": "pro",
            "legacy_full_access": True,
            "scopes": ["graphs:read", "graphs:write"],
            "graph_id": None,
            "graph_namespace": "org_legacy_op_7820673951",
            "actor_user_id": "user_legacy_op_1",
        }
        hosted_api.app.dependency_overrides[hosted_api.get_current_org] = (
            lambda: dict(test_org)
        )
        monkeypatch.setattr(
            hosted_api, "_data_sdk", lambda _org: _NonClosingSDKProxy(sdk),
        )
        client = TestClient(hosted_api.app)
        assert client.get(f"/v1/points/{op_legacy_mixed}").status_code == 404
        resp_vis_op = client.get(f"/v1/points/{op_legacy_vis}")
        assert resp_vis_op.status_code == 200
        assert resp_vis_op.json()["id"] == op_legacy_vis
        set_ep_visibility_resolver(None)

        # ── 2. _cross_lens_pool / _get_cross_lens_candidates / _review_pool ──
        cl_hid_a = _claim(sdk, "Cross lens claim alpha from hidden source")
        cl_hid_b = _claim(sdk, "Cross lens claim beta from same hidden source")
        cl_vis_id = _claim(sdk, "Cross lens claim gamma from source visible by id")
        cl_vis_url = _claim(sdk, "Cross lens claim delta from source visible by url")
        cl_both = _claim(sdk, "Cross lens claim epsilon with both hidden and visible sources")

        # Give all five identical normalized unit embeddings so cosine == 1.0
        unit_vec = [1.0, 0.0, 0.0, 0.0]
        g._query(
            "MATCH (p:Point) WHERE p.id IN $ids SET p.embedding = $vec",
            params={"ids": [cl_hid_a, cl_hid_b, cl_vis_id, cl_vis_url, cl_both], "vec": unit_vec},
        )
        g._query(
            "CREATE (sh:Source {id:'src_secret_7820673951', "
            "                   url:'https://classified.example/dossier-7820673951', "
            "                   sourceKind:'document'}) "
            "CREATE (sv1:Source {id:'src_public_by_id_7820673951', "
            "                    url:'https://public.example/lens-by-id', "
            "                    sourceKind:'github_issue'}) "
            "CREATE (sv2:Source {id:'src_public_other_id', "
            "                    url:'https://public.example/lens-by-url', "
            "                    sourceKind:'document'}) "
            "WITH sh, sv1, sv2 "
            "MATCH (a:Point {id:$a}), (b:Point {id:$b}), (c:Point {id:$c}), "
            "      (d:Point {id:$d}), (e:Point {id:$e}) "
            "CREATE (a)-[:extractedFrom]->(sh) "
            "CREATE (b)-[:extractedFrom]->(sh) "
            "CREATE (c)-[:extractedFrom]->(sv1) "
            "CREATE (d)-[:extractedFrom]->(sv2) "
            "CREATE (e)-[:extractedFrom]->(sh) "
            "CREATE (e)-[:extractedFrom]->(sv1)",
            params={
                "a": cl_hid_a,
                "b": cl_hid_b,
                "c": cl_vis_id,
                "d": cl_vis_url,
                "e": cl_both,
            },
        )

        # Visibility includes the 5 points + sv1 by id + sv2 by url (NOT sh)
        vis_sources = frozenset({
            cl_hid_a,
            cl_hid_b,
            cl_vis_id,
            cl_vis_url,
            cl_both,
            "src_public_by_id_7820673951",
            "https://public.example/lens-by-url",
        })

        # Unfiltered precondition: hidden source URL IS in _cross_lens_pool & _review_pool
        unfilt_cl_pool = sdk._cross_lens_pool()
        assert unfilt_cl_pool[cl_hid_a]["source_id"] == "src_secret_7820673951"
        assert unfilt_cl_pool[cl_hid_a]["source"] == "https://classified.example/dossier-7820673951"
        unfilt_rev_pool = sdk._review_pool(None)
        assert "https://classified.example/dossier-7820673951" in unfilt_rev_pool[cl_hid_a]["document_sources"]

        with ep_visibility_scope(vis_sources):
            cl_pool = sdk._cross_lens_pool()
            # Hidden-only sources redacted to None
            assert cl_pool[cl_hid_a]["source_id"] is None
            assert cl_pool[cl_hid_a]["source"] is None
            assert cl_pool[cl_hid_b]["source_id"] is None
            assert cl_pool[cl_hid_b]["source"] is None
            # Partial-identity scopes expose only the identity actually in view
            # (#16596): the visible Source id with its hidden URL redacted, or
            # the visible URL with its hidden Source id redacted.
            assert cl_pool[cl_vis_id]["source_id"] == "src_public_by_id_7820673951"
            assert cl_pool[cl_vis_id]["source"] == "src_public_by_id_7820673951"
            assert "https://public.example/lens-by-id" not in json.dumps(cl_pool)
            assert cl_pool[cl_vis_url]["source_id"] is None
            assert cl_pool[cl_vis_url]["source"] == "https://public.example/lens-by-url"
            assert "src_public_other_id" not in json.dumps(cl_pool)
            # Point with BOTH hidden and visible source keeps only the visible source
            assert cl_pool[cl_both]["source_id"] == "src_public_by_id_7820673951"
            assert cl_pool[cl_both]["source"] == "src_public_by_id_7820673951"
            assert "src_secret_7820673951" not in json.dumps(cl_pool)
            assert "classified.example" not in json.dumps(cl_pool)

            # _get_cross_lens_candidates never emits hidden source or pairs hidden-source points
            import tortoise.search_engine as search_engine

            all_cl_ids = [cl_hid_a, cl_hid_b, cl_vis_id, cl_vis_url, cl_both]
            with monkeypatch.context() as mp:
                mp.setattr(
                    search_engine,
                    "run_vector_query",
                    lambda *a, **kw: [(pid, 0.0) for pid in all_cl_ids],
                )
                cl_res = sdk._get_cross_lens_candidates(threshold=0.5)
            cl_dump = json.dumps(cl_res)
            assert "src_secret_7820673951" not in cl_dump
            assert "classified.example" not in cl_dump
            cl_pairs = {frozenset((c["src"], c["dst"])) for c in cl_res["candidates"]}
            # Visible cross-lens pairs survive (by id vs by url)
            assert frozenset((cl_vis_id, cl_vis_url)) in cl_pairs
            assert frozenset((cl_both, cl_vis_url)) in cl_pairs
            # Hidden-source points are NEVER paired into cross-lens candidates
            assert all(cl_hid_a not in pair and cl_hid_b not in pair for pair in cl_pairs)
            for cand in cl_res["candidates"]:
                assert (
                    cand["src_source"] is not None
                    or cand["dst_source"] is not None
                )
                assert all(lens is not None for lens in cand["lenses"])
            assert "src_public_other_id" not in cl_dump
            cl_list = sdk.list_link_suggestions(
                kind="cross_lens", limit=10, threshold=0.5
            )
            cl_list_dump = json.dumps(cl_list)
            assert "src_secret_7820673951" not in cl_list_dump
            assert "classified.example" not in cl_list_dump
            assert "src_public_other_id" not in cl_list_dump
            assert "https://public.example/lens-by-id" not in cl_list_dump

            # _review_pool & _review_connections(mode="add")
            rev_pool = sdk._review_pool(None)
            assert rev_pool[cl_hid_a]["document_sources"] == set()
            assert rev_pool[cl_hid_b]["document_sources"] == set()
            assert rev_pool[cl_vis_id]["document_sources"] == {"https://public.example/lens-by-id"}
            assert rev_pool[cl_vis_url]["document_sources"] == {"https://public.example/lens-by-url"}
            assert rev_pool[cl_both]["document_sources"] == {"https://public.example/lens-by-id"}

            # Shared HIDDEN source must NOT suppress (cl_hid_a, cl_hid_b) in mode=add,
            # while shared VISIBLE source MUST still suppress (cl_vis_id, cl_both)!
            def _pair_sim(_pts):
                return {
                    tuple(sorted((cl_hid_a, cl_hid_b))): 0.95,
                    tuple(sorted((cl_vis_id, cl_both))): 0.95,
                    tuple(sorted((cl_vis_id, cl_vis_url))): 0.90,
                }

            rev_add = sdk._review_connections(mode="add", similarity_fn=_pair_sim)["add"]
            add_pairs = {frozenset((e["from"], e["to"])) for e in rev_add}
            assert frozenset((cl_hid_a, cl_hid_b)) in add_pairs
            assert frozenset((cl_vis_id, cl_vis_url)) in add_pairs
            assert frozenset((cl_vis_id, cl_both)) not in add_pairs

        # ── 3. _STATE_ABOUT_EDGES_CYPHER / visible_state_ep_degrees / StateRanker ──
        p_about_clean = _claim(sdk, "About-edge control claim")
        p_about_hidden = _claim(sdk, "About-edge claim with hidden non-Point targets")
        obj_vis = sdk.create_entity("object", name="VisibleAboutObject7820673951")["node"]["id"]
        obj_hid = sdk.create_entity("object", name="HiddenAboutObject7820673951")["node"]["id"]
        subj_hid = sdk.create_entity("subject", name="HiddenAboutSubject7820673951")["node"]["id"]
        evt_hid = sdk.create_entity(
            "event", name="HiddenAboutEvent7820673951", eventKind="milestone",
        )["node"]["id"]
        g._query(
            "MATCH (pc:Point {id:$pc}), (ph:Point {id:$ph}), "
            "      (ov:Object {id:$ov}), (oh:Object {id:$oh}), "
            "      (sh:Subject {id:$sh}), (eh:Event {id:$eh}) "
            "CREATE (doc_hid:Source {id:'doc_about_hid', url:'doc://hidden-about.md'}) "
            "CREATE (doc_vis:Source {id:'doc_about_vis', url:'doc://visible-about.md'}) "
            "CREATE (pc)-[:aboutObject]->(ov) "
            "CREATE (pc)-[:aboutDocument]->(doc_vis) "
            "CREATE (ph)-[:aboutObject]->(ov) "
            "CREATE (ph)-[:aboutDocument]->(doc_vis) "
            "CREATE (ph)-[:aboutObject]->(oh) "
            "CREATE (ph)-[:aboutSubject]->(sh) "
            "CREATE (ph)-[:aboutEvent]->(eh) "
            "CREATE (ph)-[:aboutDocument]->(doc_hid)",
            params={
                "pc": p_about_clean,
                "ph": p_about_hidden,
                "ov": obj_vis,
                "oh": obj_hid,
                "sh": subj_hid,
                "eh": evt_hid,
            },
        )
        vis_about = frozenset({
            p_about_clean, p_about_hidden, obj_vis, "doc://visible-about.md",
        })
        sr = StateRanker(proj)
        about_items = [
            {"id": p_about_clean, "similarity": 0.8, "entity_type": "point"},
            {"id": p_about_hidden, "similarity": 0.8, "entity_type": "point"},
        ]
        # Unfiltered precondition: hidden about* edges inflate p_about_hidden degree
        sr_unfilt = {r["id"]: r["recall_ranking"] for r in sr.rerank(about_items)}
        assert sr_unfilt[p_about_hidden]["degree"] == 6
        assert sr_unfilt[p_about_clean]["degree"] == 2
        assert sr_unfilt[p_about_hidden]["final_score"] > sr_unfilt[p_about_clean]["final_score"]

        # Filtered: only the 2 visible about* targets (obj_vis + doc_vis) count
        vis_deg = visible_state_ep_degrees(g, [p_about_clean, p_about_hidden], vis_about)
        assert vis_deg[p_about_clean] == 2
        assert vis_deg[p_about_hidden] == 2
        sr_filt = {
            r["id"]: r["recall_ranking"]
            for r in sr.rerank(about_items, visible_ids=vis_about)
        }
        assert sr_filt[p_about_hidden]["degree"] == sr_filt[p_about_clean]["degree"] == 2
        assert sr_filt[p_about_hidden]["final_score"] == pytest.approx(
            sr_filt[p_about_clean]["final_score"],
        )

        # ── 4. why.assemble_why_blocks redacts hidden operator_id/operator_label ──
        w_src = _claim(sdk, "Public supporting evidence for why operator check")
        w_tgt = _claim(sdk, "Public supported claim for why operator check")
        w_op = sdk._create_operator(
            "IMPL", w_src, [w_tgt], direction="->",
            label="SECRET_OP_LABEL_7820673951",
        )["id"]
        # Claims-only vis: edge survives, operator_id/operator_label redacted
        why_claims_only = assemble_why_blocks(
            proj, [w_tgt], visible_ids=frozenset({w_src, w_tgt}),
        )[w_tgt]
        assert [s["point_id"] for s in why_claims_only["support_chain"]] == [w_src]
        assert why_claims_only["support_chain"][0]["operator_id"] is None
        assert why_claims_only["support_chain"][0]["operator_label"] is None
        assert w_op not in json.dumps(why_claims_only)
        assert "SECRET_OP_LABEL_7820673951" not in json.dumps(why_claims_only)

        # With operator ID visible: operator_id/operator_label preserved
        why_with_op = assemble_why_blocks(
            proj, [w_tgt], visible_ids=frozenset({w_src, w_tgt, w_op}),
        )[w_tgt]
        assert why_with_op["support_chain"][0]["operator_id"] == w_op
        assert why_with_op["support_chain"][0]["operator_label"] == "SECRET_OP_LABEL_7820673951"
    finally:
        set_ep_visibility_resolver(prev_resolver)
        hosted_api.app.dependency_overrides.clear()
        for _k, _v in prev_overrides.items():
            hosted_api.app.dependency_overrides[_k] = _v
        sdk.close()


def test_16596_review_7821502688_source_reliability_provenance_and_read_doors(
    tmp_path, monkeypatch,
):
    """Covers review 7821502688 P1s and remaining MCP read-door audit (#16596):
    1. `_compute_source_prior` & `_get_source_reliability` (tiered + untiered,
       fresh-cache bypass, no cache pollution, hidden source redaction).
    2. `_provenance`, `_raw_entry_for_point`, and `check_confidence(claim_id=...)`
       (hidden claim refusal, hidden authoredBy/Subject/delegation/Source
       redaction while preserving visible provenance, mixed-endpoint operator).
    3. `poll_events`, `_calibrate_summary`, `_belief_timeline`, and
       `_summarize_structure` under `ep_visibility_scope`.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_id, _transport_mode

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_7821502688.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g

        # ── 1. Source reliability: tiered & untiered + fresh-cache bypass ──
        s_tiered = sdk._create_source(
            "https://public.example/tiered-7821502688", "web", tier="T2",
        )
        u_tiered = s_tiered.get("url") or "https://public.example/tiered-7821502688"
        s_untiered = sdk._create_source(
            "https://public.example/untiered-7821502688", "custom_untiered",
        )
        u_untiered = s_untiered.get("url") or "https://public.example/untiered-7821502688"
        s_hidden = sdk._create_source(
            "https://classified.example/secret-source-7821502688", "web", tier="T1",
        )
        u_hidden = s_hidden.get("url") or "https://classified.example/secret-source-7821502688"
        hid_src_rows = g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.id",
            params={"url": u_hidden},
        ).result_set
        hid_src_id = hid_src_rows[0][0] if hid_src_rows else None

        # Visible assessments first → record baseline before hidden assessments exist
        a_tiered_vis = sdk._assess_source(
            u_tiered, "assessor_public", 0.9, "Public audit confirms tiered source",
        )["assessment_point_id"]
        a_untiered_vis = sdk._assess_source(
            u_untiered, "assessor_public", 0.85, "Public audit confirms untiered source",
        )["assessment_point_id"]
        # Give assessors real reputation (>0.5) so assessment_factor genuinely shifts
        g._query(
            "MATCH (p:Point {id:$id}) SET p.assessorReputation = 0.95",
            params={"id": a_tiered_vis},
        )
        sdk._clear_reliability_cache(u_tiered)

        vis_src_scope = frozenset({
            u_tiered, u_untiered, a_tiered_vis, a_untiered_vis,
        })
        with ep_visibility_scope(vis_src_scope):
            base_tiered = sdk._get_source_reliability(u_tiered)
            base_untiered = sdk._get_source_reliability(u_untiered)
        assert base_tiered["reliability"] is not None
        assert base_tiered["components"]["assessment_count"] == 1
        assert base_untiered["reliability"] == pytest.approx(0.85)
        assert base_untiered["components"]["assessment_count"] == 1

        # Add HIDDEN assessments that strongly shift both sources' reliability
        a_tiered_hid = sdk._assess_source(
            u_tiered, "assessor_secret", 0.05, "Classified negative assessment",
        )["assessment_point_id"]
        a_untiered_hid = sdk._assess_source(
            u_untiered, "assessor_secret", 0.05, "Classified negative assessment",
        )["assessment_point_id"]
        g._query(
            "MATCH (p:Point {id:$id}) SET p.assessorReputation = 0.95",
            params={"id": a_tiered_hid},
        )
        sdk._clear_reliability_cache(u_tiered)
        assert a_tiered_hid not in vis_src_scope
        assert a_untiered_hid not in vis_src_scope

        # Prime the global cache while UNFILTERED (recompute + verify fresh hit)
        unfilt_tiered_1 = sdk._get_source_reliability(u_tiered)
        unfilt_tiered_2 = sdk._get_source_reliability(u_tiered)
        assert unfilt_tiered_1["cache"] == "recomputed"
        assert unfilt_tiered_2["cache"] == "fresh"
        assert unfilt_tiered_2["components"]["assessment_count"] == 2
        assert unfilt_tiered_2["reliability"] != pytest.approx(base_tiered["reliability"])
        assert unfilt_tiered_2["components"]["factor"] != pytest.approx(
            base_tiered["components"]["factor"],
        )

        unfilt_untiered = sdk._get_source_reliability(u_untiered)
        assert unfilt_untiered["cache"] == "recomputed"
        assert unfilt_untiered["components"]["assessment_count"] == 2
        assert unfilt_untiered["reliability"] != pytest.approx(base_untiered["reliability"])

        # Under active visibility scope: MUST bypass fresh cache, ignore hidden
        # assessments completely, agree with _compute_source_prior, and NOT
        # pollute the global cache for subsequent unfiltered callers!
        with ep_visibility_scope(vis_src_scope):
            scoped_tiered = sdk._get_source_reliability(u_tiered)
            scoped_prior = sdk._compute_source_prior(u_tiered)
            scoped_untiered = sdk._get_source_reliability(u_untiered)
            scoped_hidden_by_url = sdk._get_source_reliability(u_hidden)
            scoped_hidden_by_id = (
                sdk._get_source_reliability(hid_src_id) if hid_src_id else None
            )

        assert scoped_tiered["cache"] == "recomputed"
        assert scoped_tiered["reliability"] == pytest.approx(base_tiered["reliability"])
        assert scoped_tiered["components"]["factor"] == pytest.approx(
            base_tiered["components"]["factor"],
        )
        assert scoped_tiered["components"]["assessment_count"] == 1
        assert scoped_prior is not None
        assert scoped_prior["factor"] == pytest.approx(base_tiered["components"]["factor"])
        assert scoped_prior["assessment_count"] == 1
        assert scoped_prior["alpha"] / (scoped_prior["alpha"] + scoped_prior["beta"]) == (
            pytest.approx(scoped_tiered["reliability"])
        )

        assert scoped_untiered["cache"] == "recomputed"
        assert scoped_untiered["reliability"] == pytest.approx(base_untiered["reliability"])
        assert scoped_untiered["components"]["assessment_count"] == 1

        # Hidden Source returns absent/miss and never leaks canonical URL when probed by id
        assert scoped_hidden_by_url["reliability"] is None
        assert scoped_hidden_by_url["cache"] == "miss"
        assert scoped_hidden_by_url["components"]["assessment_count"] == 0
        if scoped_hidden_by_id is not None:
            assert scoped_hidden_by_id["reliability"] is None
            assert scoped_hidden_by_id["cache"] == "miss"
            assert "classified.example" not in json.dumps(scoped_hidden_by_id)

        # Global cache was NOT polluted by the visibility-scoped read
        post_unfilt_tiered = sdk._get_source_reliability(u_tiered)
        assert post_unfilt_tiered["cache"] == "fresh"
        assert post_unfilt_tiered["reliability"] == pytest.approx(
            unfilt_tiered_2["reliability"],
        )
        assert post_unfilt_tiered["components"]["assessment_count"] == 2
        post_unfilt_untiered = sdk._get_source_reliability(u_untiered)
        assert post_unfilt_untiered["reliability"] == pytest.approx(
            unfilt_untiered["reliability"],
        )
        assert post_unfilt_untiered["components"]["assessment_count"] == 2

        # ── 2. _provenance, _raw_entry_for_point, check_confidence(claim_id=...) ──
        sub_vis = sdk.create_entity("subject", name="PublicLead7821502688")["node"]["id"]
        sub_hid = sdk.create_entity("subject", name="SecretDirector7821502688")["node"]["id"]
        org_vis = sdk.create_entity("subject", name="PublicOrg7821502688")["node"]["id"]
        org_hid = sdk.create_entity("subject", name="SecretOrg7821502688")["node"]["id"]

        # Delegation edges from both Subjects (including EP props on visible neighbour)
        g._query(
            "MATCH (sv:Subject {id:$sv}), (sh:Subject {id:$sh}), "
            "      (ov:Subject {id:$ov}), (oh:Subject {id:$oh}) "
            "SET ov.ep_conflict = 0.77, ov.posterior_alpha = 9.0, ov.posterior_beta = 2.0 "
            "CREATE (sv)-[:memberOf]->(ov) "
            "CREATE (sv)-[:delegatesTo]->(oh) "
            "CREATE (sh)-[:memberOf]->(oh)",
            params={"sv": sub_vis, "sh": sub_hid, "ov": org_vis, "oh": org_hid},
        )

        # Sources where hidden source sorts lexicographically BEFORE visible source
        s_prov_hid = sdk._create_source(
            "https://aaa-secret.example/classified-doc-7821502688", "web", tier="T1",
        )
        u_prov_hid = s_prov_hid.get("url") or "https://aaa-secret.example/classified-doc-7821502688"
        s_prov_vis = sdk._create_source(
            "https://zzz-public.example/public-doc-7821502688", "web", tier="T2",
        )
        u_prov_vis = s_prov_vis.get("url") or "https://zzz-public.example/public-doc-7821502688"

        c_hidden = sdk._create_point(
            "statement",
            "CLASSIFIED_CLAIM_BODY_7821502688",
            props={"authoredBy": sub_hid},
            dedup=False,
        )["id"]
        sdk._set_point_baseline(c_hidden, 9.0, 1.0)
        c_vis_hid_author = sdk._create_point(
            "statement",
            "Visible claim authored by hidden subject with mixed sources",
            props={"authoredBy": sub_hid},
            dedup=False,
        )["id"]
        c_vis_vis_author = sdk._create_point(
            "statement",
            "Visible claim authored by visible subject with mixed delegation",
            props={"authoredBy": sub_vis},
            dedup=False,
        )["id"]
        # Mixed-endpoint operator Point: operator itself is in vis, one endpoint is hidden
        op_mixed = sdk._create_operator(
            "IMPL", c_hidden, [c_vis_vis_author], direction="->",
        )["id"]
        g._query(
            "MATCH (p1:Point {id:$p1}), (p2:Point {id:$p2}), "
            "      (sh:Source {url:$uh}), (sv:Source {url:$uv}), "
            "      (subv:Subject {id:$subv}), (op:Point {id:$op}) "
            "CREATE (p1)-[:extractedFrom]->(sh) "
            "CREATE (p1)-[:extractedFrom]->(sv) "
            "CREATE (p2)-[:extractedFrom]->(sh) "
            "CREATE (subv)-[:references]->(op)",
            params={
                "p1": c_vis_hid_author,
                "p2": c_hidden,
                "uh": u_prov_hid,
                "uv": u_prov_vis,
                "subv": sub_vis,
                "op": op_mixed,
            },
        )

        # Unfiltered preconditions confirm all hidden links exist in the graph
        unfilt_prov_hid_claim = sdk._provenance(c_hidden)
        assert "CLASSIFIED_CLAIM_BODY_7821502688" in unfilt_prov_hid_claim["point"]["content"]
        assert unfilt_prov_hid_claim["subject"]["id"] == sub_hid
        unfilt_prov_vis_hid = sdk._provenance(c_vis_hid_author)
        assert unfilt_prov_vis_hid["subject"]["id"] == sub_hid
        assert unfilt_prov_vis_hid["raw"]["source_id"] == u_prov_hid
        unfilt_prov_vis_vis = sdk._provenance(c_vis_vis_author)
        assert any(
            d["props"].get("id") == org_hid for d in unfilt_prov_vis_vis["delegation"]
        )

        vis_prov_scope = frozenset({
            c_vis_hid_author, c_vis_vis_author, sub_vis, org_vis, u_prov_vis, op_mixed,
        })
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        t_tok = _transport_mode.set("stdio")
        o_tok = _current_org_id.set("org_7821502688")
        try:
            with ep_visibility_scope(vis_prov_scope):
                # Hidden claim: _provenance, check_confidence(include_provenance=False/True),
                # and MCP tortoise_provenance all refuse without leaking existence/body/author!
                prov_hid = sdk._provenance(c_hidden)
                assert "error" in prov_hid
                assert "CLASSIFIED_CLAIM_BODY_7821502688" not in json.dumps(prov_hid)
                assert sub_hid not in json.dumps(prov_hid)
                assert org_hid not in json.dumps(prov_hid)

                cc_hid_no_prov = sdk._check_confidence(
                    claim_id=c_hidden, include_provenance=False,
                )
                assert "error" in cc_hid_no_prov
                assert "mean" not in cc_hid_no_prov

                cc_hid_with_prov = sdk._check_confidence(
                    claim_id=c_hidden, include_provenance=True,
                )
                assert "error" in cc_hid_with_prov["confidence"]
                assert "error" in cc_hid_with_prov["provenance"]
                cc_hid_dump = json.dumps(cc_hid_with_prov)
                assert "CLASSIFIED_CLAIM_BODY_7821502688" not in cc_hid_dump
                assert sub_hid not in cc_hid_dump
                assert u_prov_hid not in cc_hid_dump

                mcp_prov_hid = mcp_server.tortoise_provenance(c_hidden)
                assert "error" in mcp_prov_hid
                assert "CLASSIFIED_CLAIM_BODY_7821502688" not in json.dumps(mcp_prov_hid)

                # Visible claim with hidden author + hidden & visible Sources:
                # omits hidden author/subject/delegation and hidden source, keeps visible source!
                prov_vh = sdk._provenance(c_vis_hid_author)
                prov_vh_dump = json.dumps(prov_vh)
                assert prov_vh["subject"] is None
                assert "delegation" not in prov_vh
                assert "authoredBy" not in prov_vh["point"]
                assert sub_hid not in prov_vh_dump
                assert "SecretDirector7821502688" not in prov_vh_dump
                assert org_hid not in prov_vh_dump
                assert u_prov_hid not in prov_vh_dump
                assert prov_vh["raw"]["source_id"] == u_prov_vis

                # Visible claim with visible author + mixed delegation neighbours:
                # keeps visible org (with EP props stripped), drops hidden org + mixed-endpoint op!
                prov_vv = sdk._provenance(c_vis_vis_author)
                prov_vv_dump = json.dumps(prov_vv)
                assert prov_vv["subject"]["id"] == sub_vis
                assert [d["props"].get("id") for d in prov_vv["delegation"]] == [org_vis]
                assert org_hid not in prov_vv_dump
                assert "SecretOrg7821502688" not in prov_vv_dump
                assert op_mixed not in prov_vv_dump
                _assert_no_ep_accumulator_keys(prov_vv)

                # Mixed-endpoint operator itself refuses provenance fail-closed
                prov_op_mixed = sdk._provenance(op_mixed)
                assert "error" in prov_op_mixed

                # ── 3. Audited read doors: poll_events, calibrate, timeline, structure ──
                # poll_events drops events naming hidden points/operators and strips EP props
                evs_scoped = sdk.poll_events(limit=100)
                evs_dump = json.dumps(evs_scoped)
                assert c_hidden not in evs_dump
                assert "CLASSIFIED_CLAIM_BODY_7821502688" not in evs_dump
                assert op_mixed not in evs_dump
                _assert_no_ep_accumulator_keys(evs_scoped)
                assert any(
                    (ev.get("payload") or {}).get("id") == c_vis_vis_author
                    or ((ev.get("payload") or {}).get("point") or {}).get("id") == c_vis_vis_author
                    for ev in evs_scoped["events"]
                )

                # _calibrate_summary (check_confidence default / calibrate=True)
                cal_scoped = sdk._check_confidence(calibrate=True)
                cal_ids = {row["id"] for row in cal_scoped}
                assert c_vis_hid_author in cal_ids
                assert c_vis_vis_author in cal_ids
                assert c_hidden not in cal_ids
                assert u_prov_hid not in json.dumps(cal_scoped)

                # _summarize_structure (graph_overview(section="structure"))
                struct_scoped = sdk.graph_overview(section="structure")
                assert struct_scoped["total"] == 2
                assert struct_scoped["operators"] == 0

            # _belief_timeline (check_confidence(topic=...)): hidden topic, decision, and option
            topic_vis = sdk.create_entity("object", name="PublicTopic7821502688")["node"]["id"]
            topic_hid = sdk.create_entity("object", name="SecretTopic7821502688")["node"]["id"]
            dec_vis_ev = sdk._create_event("Public Decision 7821502688", "decision")["eventId"]
            dec_hid_ev = sdk._create_event("Secret Decision 7821502688", "decision")["eventId"]
            g._query(
                "MATCH (ov:Object {id:$ov}), (oh:Object {id:$oh}), "
                "      (dv:Event {eventId:$dv}), (dh:Event {eventId:$dh}), "
                "      (pv:Point {id:$pv}), (ph:Point {id:$ph}) "
                "SET dv.endedAt = '2026-06-01T00:00:00Z', dh.endedAt = '2026-06-02T00:00:00Z' "
                "CREATE (pv)-[:selectedIn]->(dv) "
                "CREATE (ph)-[:selectedIn]->(dv) "
                "CREATE (dv)-[:aboutObject]->(ov) "
                "CREATE (ph)-[:selectedIn]->(dh) "
                "CREATE (dh)-[:aboutObject]->(ov) "
                "CREATE (ph)-[:selectedIn]->(dh) "
                "CREATE (dh)-[:aboutObject]->(oh)",
                params={
                    "ov": topic_vis, "oh": topic_hid,
                    "dv": dec_vis_ev, "dh": dec_hid_ev,
                    "pv": c_vis_vis_author, "ph": c_hidden,
                },
            )
            vis_tl_scope = frozenset({topic_vis, dec_vis_ev, c_vis_vis_author})
            with ep_visibility_scope(vis_tl_scope):
                tl_vis = sdk._check_confidence(topic=topic_vis)
                assert len(tl_vis) == 1
                assert tl_vis[0]["decision_id"] == dec_vis_ev
                assert tl_vis[0]["selected"] == [c_vis_vis_author]
                assert c_hidden not in json.dumps(tl_vis)
                assert dec_hid_ev not in json.dumps(tl_vis)
                assert sdk._check_confidence(topic=topic_hid) == []

            # Empty visibility scope fails closed across all doors
            with ep_visibility_scope(frozenset()):
                assert sdk.poll_events(limit=50)["events"] == []
                assert sdk._check_confidence(calibrate=True) == []
                assert sdk._check_confidence(topic=topic_vis) == []
                assert sdk.graph_overview(section="structure")["total"] == 0
                assert sdk._get_source_reliability(u_tiered)["reliability"] is None
        finally:
            _transport_mode.reset(t_tok)
            _current_org_id.reset(o_tok)
    finally:
        sdk.close()


def test_16596_position_ended_subject_is_not_a_live_provenance_author(
    tmp_path, monkeypatch,
):
    """A Subject ended only via isClosed=True must not resolve as a live author."""
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_closed_subject.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        sfx = uuid.uuid4().hex[:8]
        closed_name = f"ClosedAuthor{sfx}"
        live_name = f"LiveAuthor{sfx}"
        closed_sub = sdk.create_entity("subject", name=closed_name)["node"]["id"]
        live_sub = sdk.create_entity("subject", name=live_name)["node"]["id"]
        closed_pt = sdk._create_point(
            "statement", f"closed-author-claim-{sfx}",
            props={"authoredBy": closed_name}, dedup=False,
        )["id"]
        live_pt = sdk._create_point(
            "statement", f"live-author-claim-{sfx}",
            props={"authoredBy": live_name}, dedup=False,
        )["id"]
        sdk._update_entity(closed_sub, isClosed=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s:Subject {id:$id}) RETURN s.status, s.isClosed",
            params={"id": closed_sub},
        ).result_set
        assert rows and not rows[0][0] and bool(rows[0][1]), (
            "fixture must end the Subject on the position axis only", rows)

        with ep_visibility_scope(
            frozenset({closed_sub, live_sub, closed_pt, live_pt})
        ):
            closed_prov = sdk._provenance(closed_pt)
            live_prov = sdk._provenance(live_pt)

        assert closed_prov.get("subject") is None, closed_prov
        assert (live_prov.get("subject") or {}).get("id") == live_sub, live_prov
    finally:
        sdk.close()




def test_16685_cache_only_entity_and_poll_events_operator_nested_stripping(
    tmp_path, monkeypatch,
):
    """#16685: `get_entity(cache_only=True)` applies the same hidden-id and
    fail-closed operator-endpoint visibility gate as the served read, and
    `poll_events` strips internal EP props from a nested `payload["operator"]`
    map under an active caller-visibility scope."""
    from tortoise import event_store

    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "ep_vis_16685.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        g = proj.g
        p_vis = _claim(
            sdk, "Visible claim for cache_only hardening 16685",
            alpha=4.0, beta=1.0,
        )
        p_hid = _claim(
            sdk, "CLASSIFIED_HIDDEN_16685", alpha=9.0, beta=1.0,
        )
        # Operator id is itself visible, one of its endpoints is hidden.
        op_mixed = sdk._create_operator(
            "IMPL", p_hid, [p_vis], direction="->",
        )["id"]
        g._query(
            "MATCH (pv:Point {id:$pv}), (ph:Point {id:$ph}), (o:Point {id:$op}) "
            "SET pv.ep_conflict = 0.42, pv.posterior_alpha = 7.0, "
            "    pv.posterior_beta = 2.0, ph.ep_conflict = 0.99, "
            "    o.ep_conflict = 0.31, o.posterior_alpha = 3.0",
            params={"pv": p_vis, "ph": p_hid, "op": op_mixed},
        )
        # Synthetic event whose nested operator map carries internal EP props.
        ev_id = "evt-16685-op-nested"
        event_store.append_event(
            proj,
            event_store.next_seq(proj),
            "PointAdded",
            {
                "id": p_vis,
                "operator": {
                    "id": p_vis,
                    "op_type": "IMPL",
                    "ep_conflict": 0.5,
                    "posterior_alpha": 6.0,
                    "posterior_beta": 1.5,
                    "ep_support_pressure": 0.7,
                },
            },
            ev_id,
        )

        # Unfiltered baseline: raw rows expose the hidden node / internal props.
        assert sdk.get_entity(p_hid, cache_only=True).get("content") == \
            "CLASSIFIED_HIDDEN_16685"
        assert sdk.get_entity(p_vis, cache_only=True).get("ep_conflict") == \
            pytest.approx(0.42)
        ev_unfilt = sdk.poll_events(limit=100)
        nested_unfilt = next(
            ev["payload"].get("operator")
            for ev in ev_unfilt["events"]
            if ev.get("event_id") == ev_id
        )
        assert nested_unfilt.get("ep_conflict") == pytest.approx(0.5)
        assert nested_unfilt.get("ep_support_pressure") == pytest.approx(0.7)

        vis_scope = frozenset({p_vis, op_mixed})
        with ep_visibility_scope(vis_scope):
            # Hidden node is withheld from the cache-only accessor.
            assert sdk.get_entity(p_hid, cache_only=True) == {}
            # Visible node is served, with EP accumulator props stripped.
            vis_read = sdk.get_entity(p_vis, cache_only=True)
            assert vis_read.get("id") == p_vis
            assert vis_read.get("content") == \
                "Visible claim for cache_only hardening 16685"
            _assert_no_ep_accumulator_keys(vis_read)
            # Mixed-endpoint operator fails closed even though its own id is visible.
            assert sdk.get_entity(op_mixed, cache_only=True) == {}
            # Internal derived-state readers must still see the graph's true
            # state under a caller-visibility scope (a hidden node is not gone).
            from tortoise import derived_invalidation as di
            from tortoise import goal_judgement as gj

            assert di._Nodes(sdk).get(p_hid).get("content") == \
                "CLASSIFIED_HIDDEN_16685"
            assert gj._point_status(sdk, p_hid) is not gj._ABSENT
            # Nested operator map in poll_events payloads is sanitized too.
            evs = sdk.poll_events(limit=100)
            assert "CLASSIFIED_HIDDEN_16685" not in json.dumps(evs)
            nested = next(
                ev["payload"].get("operator")
                for ev in evs["events"]
                if ev.get("event_id") == ev_id
            )
            assert nested.get("op_type") == "IMPL"
            assert nested.get("id") == p_vis
            _assert_no_ep_accumulator_keys(evs)
            _assert_no_pressure_keys(evs)

        # Fail closed when the operator-endpoint visibility probe raises.
        from tortoise import ep_visibility

        def _boom(*_a, **_kw):
            raise RuntimeError("simulated visibility read failure")

        with ep_visibility_scope(vis_scope):
            monkeypatch.setattr(ep_visibility, "_graph_ro_query", _boom)
            assert sdk.get_entity(op_mixed, cache_only=True) == {}

        # Empty visibility scope fails closed across both doors.
        with ep_visibility_scope(frozenset()):
            assert sdk.get_entity(p_vis, cache_only=True) == {}
            assert sdk.poll_events(limit=100)["events"] == []
    finally:
        sdk.close()
