"""#17480 — partially-resident operators in EP overlay and record-first structural edges.

Pins two live-v4 defects that surface whenever the derived FalkorDB hot cache
evicts a node (#17485) or lags behind the truth store without an active
``CacheFoldDenial`` on the current request:

1. ``TortoiseEP._affected_factors`` Batch 2 skipped ``ov_ops[op_id]`` whenever
   ``op_id in resident_op_ids``.  An operator linking a resident ``:Point``
   criterion to an evicted ``:Object`` option had only 1 edge in FalkorDB and
   collapsed to a degenerate factor, producing flat 0.50 ties in
   ``tortoise_rank_options``.  Merging missing edges from ``ov_ops`` (deduped
   on ``(op_id, claim_id)`` and re-sorted by ``(coalesce(idx, 0), claim_id)``)
   restores exact directional EP ranking and honors truth-store mitigations.
2. ``TortoiseSDK._create_structural_edge_with_denial`` returned ``False``
   immediately when ``_cache_denial is None`` and ``proj.create_edge`` missed
   an evicted/record-only endpoint, causing ``consideredIn`` / ``selectedIn`` /
   ``hasPart`` to return ``created: False`` silently.  And
   ``link_entities(selectedIn)`` gated its record-first ``endedAt`` revision
   and ``consideredIn`` self-heal check on ``_cache_denial is not None``,
   dropping ``endedAt`` on evicted decision Events.
"""
from __future__ import annotations

import json
import types

import pytest

from tortoise.allowance_gate import clear_cache_fold_denial
from tortoise.ep import TortoiseEP
from tortoise.sdk import TortoiseSDK
from tortoise.weights import OPERATOR_BASE_WEIGHT


@pytest.fixture
def journal_sdk(tmp_path):
    clear_cache_fold_denial()
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_17480.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk
    finally:
        clear_cache_fold_denial()
        sdk.close()


def _evict_from_falkor(sdk: TortoiseSDK, ids: list[str]) -> None:
    """Delete *ids* ONLY from the derived FalkorDB cache (simulating #17485 eviction)."""
    proj = sdk._get_proj()
    for label in ("Point", "Subject", "Object", "Event", "Source"):
        if label == "Source":
            proj.g.query(
                "MATCH (n:Source) WHERE n.id IN $ids OR n.url IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )
        elif label == "Event":
            proj.g.query(
                "MATCH (n:Event) WHERE n.id IN $ids OR n.eventId IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )
        else:
            proj.g.query(
                f"MATCH (n:{label}) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": list(ids)},
            )


def test_partially_resident_operator_merges_evicted_option_and_ranks_asymmetrically(
    journal_sdk,
):
    """Exact #17480 live repro: resident criterion + operators, evicted draft options."""
    sdk = journal_sdk
    dec = sdk._create_event("Permission architecture choice", "decision")
    dec_id = dec["id"]
    opt_a = sdk.create_entity(
        "object", "Option A — Postgres RLS", objectKind="core:concept", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Option B — App-only filter", objectKind="core:concept", status="draft"
    )["node"]["id"]
    crit = sdk._create_point(
        "statement", "Zero cross-tenant leak requirement", dedup=False
    )["id"]
    sdk._set_point_baseline(crit, 12.0, 1.0)

    assert sdk.link_entities("consideredIn", opt_a, dec_id)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec_id)["created"] is True
    sdk._create_operator("IMPL", crit, [opt_a], direction="->", label="supports")
    sdk._create_operator("NAND", crit, [opt_b], direction="->", label="refutes")

    # Evict ONLY the two draft options from FalkorDB; the decision, criterion,
    # and both operators stay resident with dangling 1-edge subgraphs in cache.
    _evict_from_falkor(sdk, [opt_a, opt_b])
    sdk._mark_cache_skipped_write()

    ranked = sdk._rank_options(dec_id)
    by_opt = {row["option_id"]: row for row in ranked["options"]}
    assert by_opt[opt_a]["confidence"] is not None
    assert by_opt[opt_b]["confidence"] is not None
    assert by_opt[opt_a]["confidence"] > 0.70, (
        f"partially-resident IMPL operator was dropped: {by_opt}"
    )
    assert by_opt[opt_b]["confidence"] < 0.30, (
        f"partially-resident NAND operator was dropped: {by_opt}"
    )
    assert by_opt[opt_a]["rank"] == 1
    assert by_opt[opt_b]["rank"] == 2


def test_partially_resident_operator_preserves_idx_order_when_source_is_evicted(
    journal_sdk,
):
    """Evicting the idx=0 source must NOT invert directional IMPL (source stays slot 0)."""
    sdk = journal_sdk
    dec = sdk._create_event("Source-evicted choice", "decision")
    dec_id = dec["id"]
    opt_a = sdk.create_entity(
        "object", "Resident target option", objectKind="core:concept", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Neutral rival option", objectKind="core:concept", status="draft"
    )["node"]["id"]
    src_crit = sdk._create_point(
        "statement", "Strong evicted premise", dedup=False
    )["id"]
    sdk._set_point_baseline(src_crit, 12.0, 1.0)

    assert sdk.link_entities("consideredIn", opt_a, dec_id)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec_id)["created"] is True
    op = sdk._create_operator("IMPL", src_crit, [opt_a], direction="->", label="supports")
    op_id = op["id"]

    # Evict the idx=0 SOURCE (src_crit), leaving the operator and idx=1 TARGET
    # (opt_a) resident in FalkorDB. Without re-sorting merged rows by idx, the
    # overlay-hydrated idx=0 source would be appended after idx=1 and invert
    # directional IMPL (`opt_a -> src_crit` instead of `src_crit -> opt_a`).
    _evict_from_falkor(sdk, [src_crit])
    sdk._mark_cache_skipped_write()

    overlay = sdk._record_scenario_overlay([opt_a, opt_b, src_crit])
    ep = TortoiseEP(sdk._get_proj())
    ep._scenario_overlay = overlay
    factors = ep._affected_factors({opt_a, opt_b, src_crit}, include_draft=True)
    matched = [f for f in factors if f[0] == op_id]
    assert len(matched) == 1, factors
    assert matched[0][2] == [src_crit, opt_a], (
        f"directional slot order inverted: expected [{src_crit}, {opt_a}], got {matched[0][2]}"
    )

    ranked = sdk._rank_options(dec_id)
    by_opt = {row["option_id"]: row["confidence"] for row in ranked["options"]}
    assert by_opt[opt_a] > 0.70, (
        f"directional IMPL from evicted idx=0 source failed to boost target: {by_opt}"
    )
    assert by_opt[opt_b] == pytest.approx(0.5, abs=0.02)


def test_partially_resident_operator_honors_evicted_mitigation_and_dedupes_inputs():
    """Overlay mitigations on resident ops apply, and overlay-discovered ops with
    resident FalkorDB edges do not duplicate inputs."""

    def _q(rows):
        return types.SimpleNamespace(result_set=rows)

    op_mit = "op-mit-17480"
    op_boundary = "op-boundary-17480"

    def ro_query(q, params=None):
        ids = (params or {}).get("ids", [])
        if "RETURN DISTINCT o.id, o.op_type, o.label, o.direction" in q:
            # Batch 1: only op_mit is discovered in FalkorDB (via claim-a);
            # op_boundary's resident endpoint (boundary-src) is NOT in affected_claims.
            if "claim-a" in ids:
                return _q([[op_mit, "IMPL", "supports", "->"]])
            return _q([])
        if "RETURN o.id, c.id, r.idx" in q:
            # Batch 2: BOTH op_mit and op_boundary exist in FalkorDB, with
            # op_boundary holding only its idx=0 resident source (boundary-src).
            out = []
            if op_mit in ids:
                out.extend([
                    [op_mit, "claim-a", 0, "live", False, False, None, "asserted", ["Point"], False],
                    [op_mit, "claim-b", 1, "live", False, False, None, "asserted", ["Point"], False],
                ])
            if op_boundary in ids:
                out.append([
                    op_boundary, "boundary-src", 0, "live", False, False, None,
                    "asserted", ["Point"], False,
                ])
            return _q(out)
        if "coalesce(o.annotator_bias" in q:
            return _q([[oid, "IMPL", 0.5, 0.5, 0.5, 0.5] for oid in ids])
        if "AND p.is_operator = true" in q:
            return _q([[oid, 0] for oid in ids])
        if "mitigated_by" in q:
            # Mitigation was evicted from FalkorDB -> cache sees none.
            return _q([])
        return _q([])

    proj = types.SimpleNamespace(
        g=types.SimpleNamespace(ro_query=ro_query, query=ro_query),
    )
    ep = TortoiseEP(proj)
    ep._scenario_overlay = {
        "nodes": {
            "claim-a": {"id": "claim-a", "status": "live"},
            "claim-b": {"id": "claim-b", "status": "live"},
            "boundary-src": {"id": "boundary-src", "status": "live"},
            "evicted-tgt": {"id": "evicted-tgt", "status": "draft"},
        },
        "labels": {
            "claim-a": "Point",
            "claim-b": "Point",
            "boundary-src": "Point",
            "evicted-tgt": "Object",
        },
        "operators": {
            op_mit: {
                "props": {"id": op_mit, "is_operator": True, "op_type": "IMPL", "direction": "->"},
                "edges": [
                    {"tgt": "claim-a", "idx": 0, "rel": "IMPL"},
                    {"tgt": "claim-b", "idx": 1, "rel": "IMPL"},
                ],
                "mitigations": [
                    {
                        "id": "mit-evicted",
                        "status": "live",
                        "mitigation_charge": "increase",
                        "mitigation_magnitude": "strong",
                        "confidence": 0.9,
                    }
                ],
            },
            op_boundary: {
                "props": {
                    "id": op_boundary, "is_operator": True,
                    "op_type": "IMPL", "direction": "->", "status": "live",
                },
                "edges": [
                    {"tgt": "boundary-src", "idx": 0, "rel": "IMPL"},
                    {"tgt": "evicted-tgt", "idx": 1, "rel": "IMPL"},
                ],
                "mitigations": [],
            },
        },
        "direct_edges": [],
    }

    factors = ep._affected_factors({"claim-a", "evicted-tgt"}, include_draft=True)
    by_op = {f[0]: f for f in factors}

    assert op_mit in by_op
    assert by_op[op_mit][3] > OPERATOR_BASE_WEIGHT, (
        f"evicted strong-increase mitigation on resident operator was ignored: {by_op[op_mit]}"
    )

    assert op_boundary in by_op
    assert by_op[op_boundary][2] == ["boundary-src", "evicted-tgt"], (
        f"overlay-discovered partially-resident operator duplicated or misordered inputs: "
        f"{by_op[op_boundary][2]}"
    )


def test_structural_edge_on_evicted_endpoints_without_cache_denial_commits_to_record(
    journal_sdk,
):
    """With _cache_denial=None, structural edges onto evicted endpoints commit to record."""
    sdk = journal_sdk
    dec_id = sdk._create_event("Evicted decision", "decision")["id"]
    opt_id = sdk.create_entity(
        "object", "Evicted option", objectKind="core:concept", status="draft"
    )["node"]["id"]
    goal_id = sdk.create_entity(
        "object", "Top-level goal", objectKind="core:goal", status="live"
    )["node"]["id"]
    subgoal_id = sdk.create_entity(
        "object", "Evicted sub-goal", objectKind="core:goal", status="live"
    )["node"]["id"]
    non_doc_src = sdk.register_source(
        "session:17480-non-doc", "agentSession"
    )["url"]
    owner_a = sdk.create_entity("object", "Component A", objectKind="core:concept")["node"]["id"]
    owner_b = sdk.create_entity("object", "Component B", objectKind="core:concept")["node"]["id"]
    assert sdk.link_entities("ownedBy", owner_a, owner_b)["created"] is True

    # Evict endpoints from FalkorDB with NO CacheFoldDenial active.
    _evict_from_falkor(sdk, [dec_id, opt_id, subgoal_id, non_doc_src, owner_b])

    res_menu = sdk.link_entities("consideredIn", opt_id, dec_id)
    assert res_menu["created"] is True, res_menu
    assert sdk._has_edge_in_record(opt_id, dec_id, "consideredIn") is True

    res_part = sdk.link_entities("hasPart", goal_id, subgoal_id)
    assert res_part["created"] is True, res_part
    assert sdk._has_edge_in_record(goal_id, subgoal_id, "hasPart") is True

    # Verify DirectEdgeCreated records actually hit the journal.
    with open(sdk._event_log_path, encoding="utf-8") as fh:
        events = [json.loads(line) for line in fh if line.strip()]
    direct_edges = {
        (e.get("src"), e.get("tgt"), e.get("edge_type"))
        for e in events
        if e.get("type") == "DirectEdgeCreated"
    }
    assert (opt_id, dec_id, "consideredIn") in direct_edges
    assert (goal_id, subgoal_id, "hasPart") in direct_edges

    # Ranking immediately discovers the newly linked menu option from truth store.
    ranked = sdk._rank_options(dec_id)
    assert [r["option_id"] for r in ranked["options"]] == [opt_id]

    # Guard & negative controls remain intact:
    # 1. Genuine missing endpoint still returns created=False.
    assert sdk.link_entities("hasPart", goal_id, "nonexistent-node-17480")["created"] is False
    # 2. Self-loop still returns created=False.
    assert sdk.link_entities("hasPart", subgoal_id, subgoal_id)["created"] is False
    # 3. aboutDocument target guard still refuses non-document Source even when evicted.
    with pytest.raises(ValueError, match="aboutDocument"):
        sdk.link_entities("aboutDocument", goal_id, non_doc_src)
    # 4. ownedBy cycle guard still refuses circular ownership on evicted nodes.
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", owner_b, owner_a)


def test_selected_in_on_evicted_decision_without_cache_denial_concludes_and_heals_menu(
    journal_sdk,
):
    """selectedIn on an evicted decision with _cache_denial=None must commit selectedIn,
    conclude endedAt in truth store, avoid duplicate menu self-heal when already in
    record, and self-heal when absent."""
    sdk = journal_sdk
    dec_id = sdk._create_event("Evicted selection decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Winner A", objectKind="core:concept", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Runner-up B", objectKind="core:concept", status="draft"
    )["node"]["id"]
    opt_c = sdk.create_entity(
        "object", "Unlisted C", objectKind="core:concept", status="draft"
    )["node"]["id"]

    # Evict decision and all three options before linking anything.
    _evict_from_falkor(sdk, [dec_id, opt_a, opt_b, opt_c])

    # Pre-populate menu in truth store for opt_a and opt_b (not opt_c).
    assert sdk.link_entities("consideredIn", opt_a, dec_id)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec_id)["created"] is True

    # Selecting opt_a (already in record menu): concludes decision in record,
    # does NOT falsely echo added_to_menu, and writes close readings on the cold
    # decision (#17511 — previously skipped with decision_not_resident).
    sel_a = sdk.link_entities("selectedIn", opt_a, dec_id)
    assert sel_a["created"] is True, sel_a
    assert sel_a.get("concluded", {}).get("endedAt"), sel_a
    assert "added_to_menu" not in sel_a, (
        f"consideredIn was already in truth store; menu self-heal duplicated it: {sel_a}"
    )
    assert sel_a["close_readings"]["reason"] is None
    assert sel_a["close_readings"]["written"] == 2
    assert "error" not in sel_a["close_readings"]

    # Truth store now holds selectedIn + endedAt -> rank_options reflects selection & rejection.
    ranked = sdk._rank_options(dec_id)
    assert ranked["selected"] == [opt_a]
    roles = {r["option_id"]: r["role"] for r in ranked["options"]}
    assert roles == {opt_a: "selected", opt_b: "rejected"}

    # Selecting opt_c (absent from menu) self-heals consideredIn into the truth store.
    sel_c = sdk.link_entities("selectedIn", opt_c, dec_id)
    assert sel_c["created"] is True, sel_c
    assert "concluded" not in sel_c  # already concluded by sel_a
    assert sel_c.get("added_to_menu", {}).get("relation") == "consideredIn", sel_c
    assert sdk._has_edge_in_record(opt_c, dec_id, "consideredIn") is True

    ranked2 = sdk._rank_options(dec_id)
    assert set(ranked2["selected"]) == {opt_a, opt_c}
    roles2 = {r["option_id"]: r["role"] for r in ranked2["options"]}
    assert roles2 == {opt_a: "selected", opt_b: "rejected", opt_c: "selected"}
