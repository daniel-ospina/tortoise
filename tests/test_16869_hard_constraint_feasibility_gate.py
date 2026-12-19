"""#16869 — Track C1: orthogonal `enforcement` (`hard`/`soft`) on governance
kinds + deterministic pre-ranking feasibility gate in `_rank_options`.

Behavioral coverage (coarsest sensible grain):
  1. Default (`enforcement` omitted or `"soft"`) preserves exact probabilistic
     ranking, and explicit `enforcement` values are normalized / validated on
     `create_entity` and `update_knowledge`.
  2. Live hard constraints (`enforcement="hard"` across `core:rule`,
     `core:standard`, `core:agreement`, `product-strategy:requirement`)
     disqualify a higher-scoring candidate (operator `NAND`/`refutes` or direct
     `NAND` edge in either direction), rank the feasible candidate #1, and
     surface `feasible=False`, `violated_constraints`, and top-level
     `infeasible` transparently without dropping the option.
  3. Non-live hard constraints (`draft`, `retracted`, `archived`, `deprecated`)
     do NOT disqualify.
  4. Reversible waivers — both `approvedBy` via a live approval/decision Event
     and `waived=True` on the constraint — restore feasibility, and retracting
     the waiver or setting `waived=False` re-activates disqualification.
  5. FalkorDB graph-served and record-served (overlay) paths produce identical
     feasibility verdicts and rankings.
"""
from __future__ import annotations

import pytest


def _setup_two_option_decision(sdk):
    """Create a decision with a high-scoring opt_a and a lower-scoring opt_b."""
    opt_a = sdk.create_entity(
        "object", "Fast unencrypted cache", objectKind="WorkItem", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Encrypted cache with KMS", objectKind="WorkItem", status="draft"
    )["node"]["id"]
    dec_id = sdk.create_entity(
        "event", "Select caching design", eventKind="decision"
    )["node"]["id"]
    sdk.link_entities("consideredIn", opt_a, dec_id)
    sdk.link_entities("consideredIn", opt_b, dec_id)

    # Give opt_a strong positive soft evidence so its probabilistic confidence
    # stays strictly higher than opt_b even when a soft/waived NAND edge is
    # attached to opt_a.
    for idx in (1, 2):
        pro_a = sdk._create_point(
            "statement",
            f"Unencrypted cache cuts p99 latency by 40% (evidence {idx})",
            dedup=False,
        )["id"]
        sdk._set_point_baseline(pro_a, 20.0, 1.0)
        sdk._create_operator("IMPL", pro_a, [opt_a], direction="->")

    pro_b = sdk._create_point(
        "statement", "KMS cache adds operational overhead", dedup=False
    )["id"]
    sdk._set_point_baseline(pro_b, 3.0, 7.0)
    sdk._create_operator("IMPL", pro_b, [opt_b], direction="->")

    return dec_id, opt_a, opt_b


def test_soft_and_default_enforcement_preserve_probabilistic_ranking_and_validate_inputs(
    sdk_factory,
):
    sdk = sdk_factory()
    try:
        dec_id, opt_a, opt_b = _setup_two_option_decision(sdk)

        # Governance entities with omitted enforcement (defaults to soft) and
        # explicit case-insensitive "SOFT" do NOT disqualify opt_a.
        rule_default = sdk.create_entity(
            "object", "Prefer low-memory caches", objectKind="core:rule"
        )["node"]["id"]
        std_soft = sdk.create_entity(
            "object", "Prefer standard TLS", objectKind="core:standard",
            enforcement="  SOFT ",
        )["node"]
        assert std_soft["enforcement"] == "soft"

        sdk.link_entities("refutes", rule_default, opt_a)
        sdk.link_entities("refutes", std_soft["id"], opt_a)

        ranked = sdk._rank_options(dec_id)
        assert ranked["infeasible"] == []
        by_id = {row["option_id"]: row for row in ranked["options"]}
        assert by_id[opt_a]["feasible"] is True
        assert by_id[opt_b]["feasible"] is True
        assert by_id[opt_a]["violated_constraints"] == []
        # Probabilistic winner (opt_a) remains #1 because both constraints are soft.
        assert ranked["options"][0]["option_id"] == opt_a
        assert by_id[opt_a]["rank"] == 1
        assert by_id[opt_b]["rank"] == 2

        # Validation rejects invalid enforcement strings/types on create & update.
        with pytest.raises(ValueError, match="enforcement must be 'hard' or 'soft'"):
            sdk.create_entity(
                "object", "Bad rule", objectKind="core:rule", enforcement="strict"
            )
        with pytest.raises(ValueError, match="enforcement must be 'hard' or 'soft'"):
            sdk.create_entity(
                "object", "Bad rule int", objectKind="core:rule", enforcement=1
            )
        with pytest.raises(ValueError, match="enforcement must be 'hard' or 'soft'"):
            sdk.update_knowledge(rule_default, enforcement="mandatory")

        # Valid case-insensitive normalization on update_knowledge works.
        sdk.update_knowledge(rule_default, enforcement="HARD")
        updated = sdk._get_entity(rule_default)
        assert updated["enforcement"] == "hard"
    finally:
        sdk.close()


@pytest.mark.parametrize(
    "kind,wire_mode",
    [
        ("core:rule", "op_constraint_to_option"),
        ("core:standard", "op_option_to_constraint"),
        ("core:agreement", "direct_constraint_to_option"),
        ("product-strategy:requirement", "direct_option_to_constraint"),
    ],
)
def test_hard_constraint_disqualifies_high_scoring_option_across_governance_kinds(
    sdk_factory, kind, wire_mode
):
    sdk = sdk_factory()
    try:
        dec_id, opt_a, opt_b = _setup_two_option_decision(sdk)

        constraint = sdk.create_entity(
            "object",
            f"Hard governance {kind}",
            objectKind=kind,
            enforcement="hard",
        )["node"]["id"]

        if wire_mode == "op_constraint_to_option":
            sdk.link_entities("refutes", constraint, opt_a)
        elif wire_mode == "op_option_to_constraint":
            sdk.link_entities("refutes", opt_a, constraint)
        elif wire_mode == "direct_constraint_to_option":
            sdk.link_entities("NAND", constraint, opt_a, operator=False, direction="->")
        else:
            sdk.link_entities("NAND", opt_a, constraint, operator=False, direction="->")

        ranked = sdk._rank_options(dec_id)
        by_id = {row["option_id"]: row for row in ranked["options"]}

        # Feasible lower-scoring opt_b MUST rank #1 ahead of higher-scoring
        # infeasible opt_a.
        assert by_id[opt_a]["confidence"] > by_id[opt_b]["confidence"], (
            f"expected opt_a to outscore opt_b probabilistically: {by_id}"
        )
        assert ranked["options"][0]["option_id"] == opt_b
        assert by_id[opt_b]["feasible"] is True
        assert by_id[opt_b]["rank"] == 1
        assert by_id[opt_b]["violated_constraints"] == []

        # opt_a is NOT dropped — surfaced transparently as infeasible.
        assert by_id[opt_a]["feasible"] is False
        assert by_id[opt_a]["rank"] is None
        assert len(by_id[opt_a]["violated_constraints"]) == 1
        vc = by_id[opt_a]["violated_constraints"][0]
        assert vc["id"] == constraint
        assert vc["name"] == f"Hard governance {kind}"
        assert vc["kind"] == kind
        assert vc["enforcement"] == "hard"
        assert vc["relation"] in ("refutes", "NAND")

        # Top-level `infeasible` mirrors disqualified options + blocking constraints.
        assert len(ranked["infeasible"]) == 1
        inf = ranked["infeasible"][0]
        assert inf["option_id"] == opt_a
        assert inf["violated_constraints"] == by_id[opt_a]["violated_constraints"]
    finally:
        sdk.close()


def test_non_live_hard_constraints_do_not_disqualify(sdk_factory):
    sdk = sdk_factory()
    try:
        dec_id, opt_a, _opt_b = _setup_two_option_decision(sdk)

        draft_rule = sdk.create_entity(
            "object", "Draft hard rule", objectKind="core:rule",
            status="draft", enforcement="hard",
        )["node"]["id"]
        retracted_rule = sdk.create_entity(
            "object", "Retracted hard rule", objectKind="core:rule",
            enforcement="hard",
        )["node"]["id"]
        sdk.update_knowledge(retracted_rule, status="retracted")

        archived_std = sdk.create_entity(
            "object", "Archived hard standard", objectKind="core:standard",
            enforcement="hard",
        )["node"]["id"]
        sdk.update_knowledge(archived_std, status="archived")

        for cid in (draft_rule, retracted_rule, archived_std):
            sdk.link_entities("refutes", cid, opt_a)

        ranked = sdk._rank_options(dec_id)
        assert ranked["infeasible"] == []
        assert ranked["options"][0]["option_id"] == opt_a
        assert ranked["options"][0]["feasible"] is True
        assert ranked["options"][0]["rank"] == 1
    finally:
        sdk.close()


def test_waivers_restore_feasibility_and_are_reversible(sdk_factory):
    sdk = sdk_factory()
    try:
        dec_id, opt_a, opt_b = _setup_two_option_decision(sdk)

        hard_rule = sdk.create_entity(
            "object", "SOC2 encryption at rest", objectKind="core:rule",
            enforcement="hard",
        )["node"]["id"]
        sdk.link_entities("refutes", hard_rule, opt_a)

        # Initially disqualified.
        r0 = sdk._rank_options(dec_id)
        assert r0["options"][0]["option_id"] == opt_b
        assert len(r0["infeasible"]) == 1

        # 1. Explicit `waived=True` on the constraint restores feasibility.
        sdk.update_knowledge(hard_rule, waived=True)
        r1 = sdk._rank_options(dec_id)
        assert r1["infeasible"] == []
        assert r1["options"][0]["option_id"] == opt_a
        assert r1["options"][0]["feasible"] is True

        # Reversing `waived=False` re-disqualifies.
        sdk.update_knowledge(hard_rule, waived=False)
        r2 = sdk._rank_options(dec_id)
        assert r2["options"][0]["option_id"] == opt_b
        assert len(r2["infeasible"]) == 1

        # 2. Live `approvedBy` waiver decision Event restores feasibility.
        waiver_dec = sdk.create_entity(
            "event", "Temporary SOC2 waiver for internal cache",
            eventKind="decision",
        )["node"]["id"]
        sdk._create_operator(
            "IMPL", waiver_dec, [opt_a],
            label="approvedBy", direction="unidirectional",
        )
        r3 = sdk._rank_options(dec_id)
        assert r3["infeasible"] == []
        assert r3["options"][0]["option_id"] == opt_a
        assert r3["options"][0]["feasible"] is True

        # Deprecating/calling off the waiver decision restores the hard constraint gate!
        sdk.update_knowledge(
            waiver_dec, status="deprecated", endedAt="2026-12-19T00:00:00Z"
        )
        r4 = sdk._rank_options(dec_id)
        assert r4["options"][0]["option_id"] == opt_b
        assert len(r4["infeasible"]) == 1
    finally:
        sdk.close()


def test_graph_served_and_record_served_overlay_paths_agree(
    tmp_path, monkeypatch
):
    """FalkorDB graph-served and JSONL record-served paths produce identical
    feasibility verdicts, violated constraints, and waiver reversibility."""
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(
        db_path=str(tmp_path / "c1_parity.db"),
        event_log_path=str(tmp_path / "c1_parity.jsonl"),
    )
    try:
        dec_id, opt_a, opt_b = _setup_two_option_decision(sdk)
        hard_req = sdk.create_entity(
            "object", "GDPR EU residency",
            objectKind="product-strategy:requirement",
            enforcement="hard",
        )["node"]["id"]
        sdk.link_entities("refutes", hard_req, opt_a)

        # Graph-served verdict (default local FalkorDB).
        graph_ranked = sdk._rank_options(dec_id)

        # Force record-served JSONL overlay path on the exact same SDK/journal.
        monkeypatch.setattr(
            sdk, "_truth_store_source", lambda: ("jsonl", None)
        )
        record_ranked = sdk._rank_options(dec_id)

        assert [r["option_id"] for r in graph_ranked["options"]] == [
            r["option_id"] for r in record_ranked["options"]
        ]
        assert graph_ranked["options"][0]["option_id"] == opt_b
        assert record_ranked["options"][0]["option_id"] == opt_b
        assert [
            (r["option_id"], r["feasible"], r["rank"], r["violated_constraints"])
            for r in graph_ranked["options"]
        ] == [
            (r["option_id"], r["feasible"], r["rank"], r["violated_constraints"])
            for r in record_ranked["options"]
        ]
        assert graph_ranked["infeasible"] == record_ranked["infeasible"]

        # Apply an approvedBy waiver and verify both paths still agree.
        waiver_dec = sdk.create_entity(
            "event", "EU residency waiver", eventKind="decision"
        )["node"]["id"]
        sdk._create_operator(
            "IMPL", waiver_dec, [hard_req],
            label="approvedBy", direction="unidirectional",
        )

        record_waived = sdk._rank_options(dec_id)
        monkeypatch.undo()
        graph_waived = sdk._rank_options(dec_id)

        assert graph_waived["infeasible"] == []
        assert record_waived["infeasible"] == []
        assert graph_waived["options"][0]["option_id"] == opt_a
        assert record_waived["options"][0]["option_id"] == opt_a

        # Revoking (deprecating) the waiver decision must restore the hard
        # constraint on BOTH graph-served and JSONL record-served paths.
        sdk.update_knowledge(
            waiver_dec, status="deprecated", endedAt="2026-12-19T00:00:00Z"
        )
        graph_revoked = sdk._rank_options(dec_id)

        # Open a second SDK with a genuinely EMPTY FalkorDB in an isolated
        # subdirectory (no adjacent *.jsonl so embedded auto-recovery cannot
        # populate the graph) paired to the same JSONL journal. Proves
        # record-served feasibility reads the overlay/record and NEVER silently
        # falls back to FalkorDB (kills scenario_overlay=None mutants).
        evicted_dir = tmp_path / "evicted_cache"
        evicted_dir.mkdir()
        sdk_record_only = TortoiseSDK(
            db_path=str(evicted_dir / "c1_empty_cache.db"),
            event_log_path=str(tmp_path / "c1_parity.jsonl"),
        )
        try:
            # Assert the FalkorDB cache genuinely does NOT hold hard_req.
            cache_rows = sdk_record_only._get_proj().g.ro_query(
                "MATCH (n:Object {id: $id}) RETURN count(n)",
                params={"id": hard_req},
            ).result_set
            assert cache_rows[0][0] == 0, "FalkorDB cache must be empty for record-only test"
            monkeypatch.setattr(
                sdk_record_only, "_truth_store_source", lambda: ("jsonl", None)
            )
            record_revoked = sdk_record_only._rank_options(dec_id)
        finally:
            sdk_record_only.close()

        assert graph_revoked["options"][0]["option_id"] == opt_b
        assert record_revoked["options"][0]["option_id"] == opt_b
        assert len(graph_revoked["infeasible"]) == 1
        assert len(record_revoked["infeasible"]) == 1
        assert record_revoked["infeasible"][0]["option_id"] == opt_a
    finally:
        sdk.close()


def test_multi_endpoint_approval_waiver_lapses_when_approval_deprecated(
    tmp_path, monkeypatch
):
    """Fan-out approvedBy waivers (e.g. _file_human_approval across multiple
    targets) lapse as soon as the approval decision is deprecated — sibling
    live targets must never keep the waiver alive on graph or record paths."""
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(
        db_path=str(tmp_path / "c1_fanout.db"),
        event_log_path=str(tmp_path / "c1_fanout.jsonl"),
    )
    try:
        dec_id, opt_a, opt_b = _setup_two_option_decision(sdk)
        approver = sdk.create_entity("subject", "Security Lead")["node"]["id"]
        artifact = sdk.create_entity("object", "Security review packet")["node"]["id"]
        hard_claim = sdk.create_entity(
            "point", "Hard compliance rule", pointKind="rule",
            enforcement="hard",
        )["node"]["id"]
        other_live_claim = sdk.create_entity(
            "point", "Unrelated approved note", pointKind="observation",
        )["node"]["id"]
        sdk.link_entities("refutes", hard_claim, opt_a)

        # Canonical fan-out approval over [hard_claim, other_live_claim].
        approval = sdk._file_human_approval(
            approver, artifact, [hard_claim, other_live_claim],
            decision_content="Temporary exception approved",
        )
        approval_ev = approval["event_id"]

        # Active approval waives hard_claim on both graph-served and record-served paths.
        assert sdk._rank_options(dec_id)["infeasible"] == []
        monkeypatch.setattr(sdk, "_truth_store_source", lambda: ("jsonl", None))
        assert sdk._rank_options(dec_id)["infeasible"] == []
        monkeypatch.undo()

        # Deprecating the approval event must immediately re-activate
        # disqualification even though `other_live_claim` remains live.
        sdk.update_knowledge(
            approval_ev, status="deprecated", endedAt="2026-12-19T00:00:00Z"
        )
        graph_after = sdk._rank_options(dec_id)
        assert graph_after["options"][0]["option_id"] == opt_b
        assert len(graph_after["infeasible"]) == 1
        assert graph_after["infeasible"][0]["option_id"] == opt_a

        # Also verify on a genuinely empty FalkorDB cache paired to the JSONL record.
        evicted_dir = tmp_path / "evicted_fanout"
        evicted_dir.mkdir()
        sdk_rec = TortoiseSDK(
            db_path=str(evicted_dir / "c1_fanout_empty.db"),
            event_log_path=str(tmp_path / "c1_fanout.jsonl"),
        )
        try:
            monkeypatch.setattr(sdk_rec, "_truth_store_source", lambda: ("jsonl", None))
            rec_after = sdk_rec._rank_options(dec_id)
        finally:
            sdk_rec.close()
        assert rec_after["options"][0]["option_id"] == opt_b
        assert len(rec_after["infeasible"]) == 1
        assert rec_after["infeasible"][0]["option_id"] == opt_a

        # Same guarantee for a multi-target waiver operator directly over [opt_a, hard_claim].
        waiver_dec = sdk.create_entity(
            "event", "Dual-target waiver", eventKind="decision",
        )["node"]["id"]
        sdk._create_operator(
            "IMPL", waiver_dec, [opt_a, hard_claim],
            label="approvedBy", direction="unidirectional",
        )
        assert sdk._rank_options(dec_id)["infeasible"] == []
        sdk.update_knowledge(
            waiver_dec, status="deprecated", endedAt="2026-12-19T00:00:00Z"
        )
        assert sdk._rank_options(dec_id)["options"][0]["option_id"] == opt_b
        assert len(sdk._rank_options(dec_id)["infeasible"]) == 1
    finally:
        sdk.close()
