"""Task 2 tests (#15703): entity-first relation oracle & Jev/LLM suggester."""
from __future__ import annotations

import pytest


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def test_relation_candidates_work_when_write_query_is_disabled(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates

        goal = sdk.create_entity("object", "Oracle Goal", objectKind="core:goal")["node"]["id"]
        claim = sdk.create_entity("point", "Oracle claim", status="live")["node"]["id"]
        from tortoise.projection import _GuardedGraph

        write_markers = ("CREATE ", "MERGE ", "SET ", "DELETE ", "DETACH ", "REMOVE ")
        orig_ro_query = _GuardedGraph.ro_query

        def _forbid_query(self, cypher, *a, **kw):
            raise AssertionError(f"relation oracle used the write query door: {str(cypher)[:80]}")

        def _guarded_ro(self, cypher, *a, **kw):
            upper = str(cypher).upper()
            if any(m in upper for m in write_markers):
                raise AssertionError(f"relation oracle attempted a write: {str(cypher)[:80]}")
            return orig_ro_query(self, cypher, *a, **kw)

        monkeypatch.setattr(_GuardedGraph, "query", _forbid_query)
        monkeypatch.setattr(_GuardedGraph, "ro_query", _guarded_ro)
        res = legal_relation_candidates(sdk, claim, goal)
        assert res["from"]["id"] == claim
    finally:
        sdk.close()


def test_goal_indicator_dora_and_subject_auto_select_plus_access_excluded(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates, suggest_relation

        goal = sdk.create_entity("object", "Cut deploy failures", objectKind="core:goal")["node"]["id"]
        dora = sdk.create_entity("object", "Change failure rate", objectKind="dev:doraMetric")["node"]["id"]
        ind = sdk.create_entity("object", "Latency p99", objectKind="core:indicator")["node"]["id"]
        team = sdk.create_entity("subject", "Platform SRE", subjectKind="core:team")["node"]["id"]
        target = sdk.create_entity("object", "Under 2%", objectKind="core:target")["node"]["id"]

        for metric_id in (dora, ind):
            res = legal_relation_candidates(sdk, goal, metric_id)
            assert res["auto_selected"] is True
            assert res["suggested_id"] == "measuredBy"
            top = res["primary"][0]
            assert top["id"] == "measuredBy"
            assert top["predicate"] == "measuredBy"
            assert top["display_label"] == "Measured by"
            assert "access" not in res["legal_ids"]
            assert "related" in res["legal_ids"]

            # auto_selected skips Jev/LLM (0 calls)
            calls = 0

            def _fail_if_called(_payload):
                nonlocal calls
                calls += 1
                raise AssertionError("auto_selected pair must not call Jev/LLM")

            sug = suggest_relation(res, {"title": "Goal"}, {"title": "Metric"}, transport=_fail_if_called)
            assert sug["suggested_id"] == "measuredBy"
            assert sug["skipped"] is True
            assert calls == 0

        # Goal + Subject auto-selects ownedBy and never exposes bare access
        subj_res = legal_relation_candidates(sdk, goal, team)
        assert subj_res["auto_selected"] is True
        assert subj_res["suggested_id"] == "ownedBy"
        assert subj_res["primary"][0]["display_label"] == "Accountable owner"
        assert "access" not in subj_res["legal_ids"]
        assert "opposes" not in str(subj_res).lower()
        assert "challenges" not in str(subj_res).lower()

        # Indicator + target offers hasTarget ("Target bar") and auto-selects it
        tgt_res = legal_relation_candidates(sdk, dora, target)
        assert tgt_res["auto_selected"] is True
        assert tgt_res["suggested_id"] == "hasTarget"
        assert tgt_res["primary"][0]["display_label"] == "Target bar"
    finally:
        sdk.close()


def test_claim_to_claim_meanings_three_mechanism_and_serves_depends_on_suppression(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates

        c1 = sdk.create_entity("point", "Claim A", status="live")["node"]["id"]
        c2 = sdk.create_entity("point", "Claim B", status="live")["node"]["id"]
        c3 = sdk.create_entity("point", "Claim C", status="live")["node"]["id"]
        c4 = sdk.create_entity("point", "Claim D", status="live")["node"]["id"]

        res = legal_relation_candidates(sdk, c1, c2)
        assert set(["supports", "mutuallySupportive", "refutes", "mutuallyExclusive", "related"]).issubset(
            set(res["legal_ids"])
        )
        assert "opposes" not in str(res).lower()
        assert "challenges" not in str(res).lower()

        # 3-mechanism closure: IMPL closes NAND & coherence
        sdk.link_entities("supports", c1, c2, operator=True, direction="->")
        impl_blocked = legal_relation_candidates(sdk, c1, c2)
        assert "refutes" not in impl_blocked["legal_ids"]
        assert "mutuallyExclusive" not in impl_blocked["legal_ids"]
        assert impl_blocked["existing_mechanism"] == "IMPL"

        # NAND closes IMPL & coherence
        sdk.link_entities("refutes", c2, c3, operator=True, direction="->")
        nand_blocked = legal_relation_candidates(sdk, c2, c3)
        assert "supports" not in nand_blocked["legal_ids"]
        assert "mutuallySupportive" not in nand_blocked["legal_ids"]
        assert nand_blocked["existing_mechanism"] == "NAND"

        # coherence closes NAND while permitting orthogonal IMPL (ONTOLOGY v3.47+ §8)
        sdk._create_operator("coherence", c3, [c4], direction="->")
        coh_blocked = legal_relation_candidates(sdk, c3, c4)
        assert "supports" in coh_blocked["legal_ids"]
        assert "refutes" not in coh_blocked["legal_ids"]
        assert "mutuallyExclusive" not in coh_blocked["legal_ids"]
        assert coh_blocked["existing_mechanism"] == "coherence"

        # Inverse serves/dependsOn check: Y serves X suppresses X dependsOn Y
        svc_x = sdk.create_entity("object", "Auth Gateway", objectKind="product-strategy:component")["node"]["id"]
        svc_y = sdk.create_entity("object", "Token Signer", objectKind="product-strategy:component")["node"]["id"]
        before = legal_relation_candidates(sdk, svc_x, svc_y)
        assert "dependsOn" in before["legal_ids"]
        sdk.link_entities("serves", svc_y, svc_x)
        after = legal_relation_candidates(sdk, svc_x, svc_y)
        assert "dependsOn" not in after["legal_ids"]
    finally:
        sdk.close()


def test_edge_mitigation_mode_uses_weights_ladder_and_visibility_fails_closed(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates
        from tortoise.sense_making import SenseMakingNotFoundError
        from tortoise.weights import MITIGATION_MODULATOR_LADDER

        opt = sdk.create_entity("object", "Option A", objectKind="core:Project")["node"]["id"]
        claim = sdk.create_entity("point", "Option A cuts p99 latency by 40%", status="live")["node"]["id"]
        op = sdk.link_entities("supports", claim, opt, operator=True, direction="->")

        expected_ladder_count = sum(len(charges) for charges in MITIGATION_MODULATOR_LADDER.values())

        edge_res = legal_relation_candidates(sdk, claim, opt, target_operator_id=op["id"])
        assert edge_res["mode"] == "edge_mitigation"
        assert edge_res["prompt"] == "Add relevance modifier for Option A cuts p99 latency by 40% on Option A"
        assert len(edge_res["candidates"]) == expected_ladder_count
        assert "increase:decisive" not in edge_res["legal_ids"]
        assert edge_res["active_mitigation"] is None

        # Adding relevance modifier flips prompt to "Update relevance modifier"
        sdk._mitigate_operator(op["id"], "Only tested synthetic load", charge="decrease", magnitude="moderate")
        updated_edge = legal_relation_candidates(sdk, claim, opt, target_operator_id=op["id"])
        assert updated_edge["prompt"] == "Update relevance modifier"
        assert updated_edge["active_mitigation"] is not None

        # Visibility fails closed BEFORE inspecting edges or touching Jev/LLM
        policy = _DenySetPolicy({claim})
        with pytest.raises(SenseMakingNotFoundError):
            legal_relation_candidates(sdk, claim, opt, target_operator_id=op["id"], visibility=policy)
        with pytest.raises(SenseMakingNotFoundError):
            legal_relation_candidates(sdk, claim, opt, visibility=policy)
    finally:
        sdk.close()


def test_s2_decision_seam_relation_choose_and_suggest_relation_fallbacks(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates, suggest_relation
        from tortoise.s2_decision_seam import UNTRUSTED_STATE_FRAMING, relation_choose

        # Direct relation_choose checks wire shape & UNTRUSTED_STATE_FRAMING
        seen_payloads = []

        def _ok_transport(payload):
            seen_payloads.append(payload)
            return {
                "model": "jev-1.14.0",
                "answers": {"rel_rel0": {"type": "choice", "choice": "addresses"}},
                "usage": {"total_cost": 0.0001},
            }

        choice, stats = relation_choose(
            "Launch canary deploys",
            "Cut deploy failure rate",
            {"addresses": "Initiative works toward goal", "related": "Loose association"},
            transport=_ok_transport,
        )
        assert choice == "addresses"
        assert stats["model_served"] == "jev-1.14.0"
        assert UNTRUSTED_STATE_FRAMING.format(ref="rel0") in seen_payloads[0]["questions"]["rel_rel0"]["instructions"]

        # Hallucinated out-of-set choice degrades cleanly to None
        bad_choice, bad_stats = relation_choose(
            "A",
            "B",
            {"addresses": "Works toward", "related": "Related"},
            transport=lambda _p: {"model": "jev", "answers": {"rel_rel0": {"type": "choice", "choice": "inventedVerb"}}},
        )
        assert bad_choice is None
        assert "schema_reject" in (bad_stats.get("degraded_reason") or "")

        # Timeout/network failure degrades cleanly without raising
        epic = sdk.create_entity("object", "Canary rollout", objectKind="dev:epic")["node"]["id"]
        goal = sdk.create_entity("object", "Zero bad deploys", objectKind="core:goal")["node"]["id"]
        cands = legal_relation_candidates(sdk, epic, goal)

        # Valid object suggestion via transport
        sug_ok = suggest_relation(
            cands,
            {"title": "Canary rollout"},
            {"title": "Zero bad deploys"},
            transport=lambda _p: {"model": "jev", "answers": {"rel_rel0": {"type": "choice", "choice": "addresses"}}},
        )
        assert sug_ok["suggested_id"] in cands["legal_ids"]

        # Hallucinated out-of-set suggestion from fallback/transport returns suggested_id=None
        sug_bad = suggest_relation(
            cands,
            {"title": "Canary rollout"},
            {"title": "Zero bad deploys"},
            transport=lambda _p: {"model": "jev", "answers": {"rel_rel0": {"type": "choice", "choice": "bogus"}}},
            escalate=lambda **_kw: "bogus",
        )
        assert sug_bad["suggested_id"] is None

        # Claim <-> claim NLI mapping + failure fallback
        p1 = sdk.create_entity("point", "Canary catches regressions early", status="live")["node"]["id"]
        p2 = sdk.create_entity("point", "Deploy failure risk drops", status="live")["node"]["id"]
        claim_cands = legal_relation_candidates(sdk, p1, p2)

        def _nli_entail(payload):
            qkey = next(iter(payload["questions"]))
            return {"model": "jev", "answers": {qkey: {"type": "choice", "choice": "entailment"}}}

        sug_nli = suggest_relation(
            claim_cands,
            {"title": "Canary catches regressions early"},
            {"title": "Deploy failure risk drops"},
            transport=_nli_entail,
        )
        assert sug_nli["suggested_id"] == "supports"

        def _slow_raise(_payload):
            raise TimeoutError("timed out")

        sug_timeout = suggest_relation(
            claim_cands,
            {"title": "Canary catches regressions early"},
            {"title": "Deploy failure risk drops"},
            transport=_slow_raise,
            escalate=lambda **_kw: None,
        )
        assert sug_timeout["suggested_id"] is None
        assert sug_timeout["degraded_reason"]
    finally:
        sdk.close()


def test_upward_ancestors_excludes_transitive_descendants(sdk_factory):
    """The oracle's candidate kinds walk UP only — never into a descendant.

    ``expand_kind`` is the registry's MEMBERSHIP closure (ancestors AND
    descendants AND equivalents). The downward half must be removed with the
    registry's own DOWN-ONLY closure (``read_filter_kinds``), not
    ``get_subclasses`` (direct children only): a depth-≥2 descendant leaked in
    as a fake ancestor and made the oracle offer a relation declared only for
    that descendant.
    """
    sdk = sdk_factory()
    try:
        from tortoise.domain_loader import _get_registry
        from tortoise.relation_candidates import (
            _upward_ancestors,
            legal_relation_candidates,
        )

        registry = _get_registry()
        anc = _upward_ancestors("core:Object", "Object", registry)
        # `venture:condition` reaches `core:Object` through
        # `product-strategy:requirement` (depth ≥ 2): it is a DESCENDANT.
        assert "venture:condition" not in anc
        assert "product-strategy:requirement" not in anc
        # Upward inheritance (the contract the oracle exists to honour) is kept.
        assert "core:indicator" in _upward_ancestors("dev:doraMetric", "Object", registry)

        # End-to-end: `gatedBy` (`venture:tranche -> venture:condition`) must not
        # be offered for a target that is a plain `core:Object`.
        tranche = sdk.create_entity("object", "Seed tranche", objectKind="venture:tranche")["node"]["id"]
        obj = sdk.create_entity("object", "Plain thing", objectKind="core:Object")["node"]["id"]
        res = legal_relation_candidates(sdk, tranche, obj)
        assert "gatedBy" not in res["legal_ids"]
    finally:
        sdk.close()


def test_draft_target_lowercase_layers_normalize_to_canonical_layers(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates

        c1 = sdk.create_entity("point", "Draft layer claim", status="live")["node"]["id"]
        res = legal_relation_candidates(sdk, c1, draft_target={"layer": "point", "title": "New claim"})
        assert "supports" in res["legal_ids"]
        assert "refutes" in res["legal_ids"]
        # The normalisation itself, not only the predicates it happens to allow:
        # the raw lowercase "point" must not reach the echo.
        assert res["to"]["layer"] == "Point"
    finally:
        sdk.close()


def test_ambiguous_declared_plan_is_not_offered_as_writable(sdk_factory, monkeypatch):
    """A predicate with an ambiguous declaration must not be offered.

    ``declared_write_plan`` returns ``PLAN_AMBIGUOUS`` (no paths, several
    mechanisms/meanings) when one verb is declared more than one way. Offering
    it would guess a mechanism and write path from declaration order.
    """
    sdk = sdk_factory()
    try:
        import tortoise.relation_candidates as rc
        from tortoise.relation_guards import PLAN_AMBIGUOUS
        from tortoise.relation_guards import declared_write_plan as real_plan

        tranche = sdk.create_entity("object", "Ambiguous tranche", objectKind="venture:tranche")["node"]["id"]
        cond = sdk.create_entity("object", "Ambiguous condition", objectKind="venture:condition")["node"]["id"]

        # Baseline: the declared `gatedBy` verb IS offered for tranche -> condition.
        base = rc.legal_relation_candidates(sdk, tranche, cond)
        assert "gatedBy" in base["legal_ids"]

        def _ambiguous_gated_by(predicate):
            real = real_plan(predicate)
            if predicate == "gatedBy":
                return {
                    "state": PLAN_AMBIGUOUS,
                    "predicate": "gatedBy",
                    "mechanisms": ["IMPL", "NAND"],
                    "meanings": ["dependsOn", "addresses"],
                    "paths": [],
                    "pairs": real["pairs"] if real else [],
                }
            return real

        monkeypatch.setattr(rc, "declared_write_plan", _ambiguous_gated_by)
        res = rc.legal_relation_candidates(sdk, tranche, cond)
        assert "gatedBy" not in res["legal_ids"]
    finally:
        sdk.close()


def test_hidden_operator_does_not_influence_candidates_or_admit_denied_endpoints(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates
        from tortoise.sense_making import SenseMakingNotFoundError

        c1 = sdk.create_entity("point", "Hidden op A", status="live")["node"]["id"]
        c2 = sdk.create_entity("point", "Hidden op B", status="live")["node"]["id"]
        op = sdk._create_operator("IMPL", c1, [c2], direction="->")["id"]

        class _DenyOp:
            def allows_node(self, eid: str) -> bool:
                return eid != op

        res = legal_relation_candidates(sdk, c1, c2, visibility=_DenyOp())
        assert res["existing_mechanism"] is None
        assert "refutes" in res["legal_ids"]

        class _DenyEndpoint:
            def allows_node(self, eid: str) -> bool:
                return eid != c1

        try:
            legal_relation_candidates(sdk, c1, c2, target_operator_id=op, visibility=_DenyEndpoint())
            raise AssertionError("denied endpoint was admitted")
        except SenseMakingNotFoundError:
            pass
    finally:
        sdk.close()


def test_edge_mitigation_multi_target_selects_requested_pair_and_fails_closed(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.relation_candidates import legal_relation_candidates
        from tortoise.sense_making import SenseMakingNotFoundError

        alpha = sdk.create_entity("object", "Alpha", objectKind="dev:service")["node"]["id"]
        beta = sdk.create_entity("object", "Beta", objectKind="dev:dataStore")["node"]["id"]
        gamma = sdk.create_entity("object", "Gamma", objectKind="dev:dataStore")["node"]["id"]
        other = sdk.create_entity("object", "Other", objectKind="dev:dataStore")["node"]["id"]
        op = sdk._create_operator(
            "coherence", alpha, [beta, gamma], label="dependsOn", semantics="dependsOn"
        )["id"]
        # Attach a mitigation on the shared operator; pair-scoped multi-target candidates must not claim it
        sdk._mitigate_operator(op, "Shared note", charge="decrease", magnitude="moderate")

        res_gamma = legal_relation_candidates(sdk, alpha, gamma, target_operator_id=op)
        assert res_gamma["x"]["id"] == alpha
        assert res_gamma["y"]["id"] == gamma
        assert res_gamma["y"]["title"] == "Gamma"
        assert res_gamma["prompt"] == "Add relevance modifier for Alpha on Gamma"
        assert res_gamma["active_mitigation"] is None
        assert all("Gamma" in c["preview"] and "Beta" not in c["preview"] for c in res_gamma["candidates"])

        try:
            legal_relation_candidates(sdk, alpha, other, target_operator_id=op)
            raise AssertionError("unmatched pair was accepted")
        except ValueError as exc:
            assert "does not link" in str(exc)

        # Visibility still fails closed if ANY sibling endpoint on the shared operator is denied
        try:
            legal_relation_candidates(
                sdk, alpha, gamma, target_operator_id=op, visibility=_DenySetPolicy({beta})
            )
            raise AssertionError("denied sibling endpoint was admitted")
        except SenseMakingNotFoundError:
            pass

        # Self-support shapes: [a] -> a->a (single-pair, shows active_mitigation) and
        # [a, b] -> a->b (multi-target, suppresses shared active_mitigation)
        op_self = sdk._create_operator(
            "coherence", alpha, [alpha], label="A", direction="->"
        )["id"]
        sdk._mitigate_operator(op_self, "Self note", charge="decrease", magnitude="moderate")
        res_self = legal_relation_candidates(sdk, alpha, alpha, target_operator_id=op_self)
        assert res_self["x"]["id"] == alpha
        assert res_self["y"]["id"] == alpha
        assert res_self["active_mitigation"] is not None
        assert res_self["prompt"] == "Update relevance modifier"

        op_self_and_b = sdk._create_operator(
            "coherence", alpha, [alpha, beta], label="A", direction="->"
        )["id"]
        sdk._mitigate_operator(op_self_and_b, "Shared self note", charge="decrease", magnitude="moderate")
        res_self_b = legal_relation_candidates(sdk, alpha, beta, target_operator_id=op_self_and_b)
        assert res_self_b["x"]["id"] == alpha
        assert res_self_b["y"]["id"] == beta
        assert res_self_b["active_mitigation"] is None
        assert res_self_b["prompt"] == "Add relevance modifier for Alpha on Beta"
    finally:
        sdk.close()
