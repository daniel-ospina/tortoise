"""Tests for the domain integrity constraint system (issue #405).

Approved scope 2026-08-15: JTBD canonical chain (manifest step-0),
constraint-registration API on domain_loader, import-time validators
(domain_validators.py), additive warn-first warnings[] on the commit 200,
`tortoise validate --domain` CLI (exit 0/1/2/3), MCP tortoise_validate_domain,
actionable messages (rule/kind/ref/fix), draft exclusion.

Runnable with: .venv/bin/python -m pytest tests/test_domain_validators.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from tests._http_fixtures import patched_tortoise_sdk
from tortoise.domain_loader import (
    SURFACE_GRAPH,
    SURFACE_PAYLOAD_LOCAL,
    domain_chain_spec,
    domain_validator,
    domain_validators,
    known_domains,
    pack_kind_overlap,
    register_domain_validator,
)
from tortoise.sdk import TortoiseSDK

# ── No-DB helpers ──────────────────────────────────────────────────────────

EXPECTED_CHAIN = [
    "jobToBeDone", "useCase", "feature", "userJourney",
    # #15643: the terminal step is `component` — `architecture` was retired with
    # the kind it labelled, and the chain was re-pointed at its successor rather
    # than left ending at a kind no pack declares.
    "workflow", "requirement", "component",
]


def _mk_point(i: int, kind: str) -> dict:
    return {
        "id": f"pt_{i:064d}", "content": f"point {i}", "pointKind": kind,
        "reason": "NEW", "confidence": 0.9, "c_cal": 0.8,
        "about_entities": ["Alpha"], "source_ref": "session.md",
        "quote": "", "status": "live",
    }


_TELEMETRY = {
    "extractor": {"version": "v1", "mode": "byok"},
    "model": {"provider": "x", "id": "y", "cfg_hash": "h"},
    "counts": {"kept": 5, "candidate": 10, "segment": 12, "window": 3,
               "empty_windows": 0},
    "keep_ratio": 0.5, "dedup_hits": 0, "frontier_calls": 1,
    "llm_cost_usd": 0.02, "extraction_ms": 1, "retry_count": 0,
    "last_error_code": None, "confidence_histogram": [0] * 10,
}


def _raw_payload(points: list[dict], operators: list[dict] | None = None,
                 **overrides) -> dict:
    """Raw §6.1 dict with an EMPTY client_commit_id (finalize computes it)."""
    from tortoise.commit_schema import compute_client_commit_id
    payload = {
        "schema_version": "1", "session_id": "s1", "client_commit_id": "",
        "captured_at": "2026-08-11T10:00:00Z",
        "extractor": {"version": "value@1.0.0", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "summary", "story_arc": "arc",
        "provenance_refs": [{"path": "session.md", "spans": ["0-10"]}],
        "sources": [],
        "entities": [{"name": "Alpha", "kind": "Project",
                      "passes_frequency_gate": True}],
        "points": points, "operators": operators or [],
        "telemetry": _TELEMETRY,
    }
    payload.update(overrides)
    payload["client_commit_id"] = compute_client_commit_id(
        payload["session_id"], payload["points"], payload["entities"],
        payload["operators"], payload["summary"], payload["story_arc"])
    return payload


def _impl_op(src_i: int, dst_i: int) -> dict:
    return {"src": f"pt_{src_i:064d}", "dst": f"pt_{dst_i:064d}",
            "op_type": "IMPL", "direction": "bidirectional"}


# ── 1. Manifest chain (JTBD canonical-chain decision) ──────────────────────

class TestManifestChain:
    def test_product_delivery_steps_have_jtbd_at_step_zero(self):
        """Decision 2026-08-15: jobToBeDone is step-0 of productDelivery."""
        spec = domain_chain_spec("product-strategy")
        chain = spec.get("productDelivery")
        assert chain is not None
        assert chain["steps"] == EXPECTED_CHAIN

    def test_chain_enforcement_is_warn(self):
        spec = domain_chain_spec("product-strategy")
        assert spec["productDelivery"]["enforcement"] == "warn"

    def test_declared_chain_relations_are_read_from_the_shipped_manifest(self):
        """#16665: the productDelivery checks follow the pack's own
        ``relations[]`` declarations — never a private list of undeclared
        mechanisms and never an invented link.

        The two adjacent chain pairs the shipped manifest declares today are
        resolved from the pack; the pairs the manifest does not declare yet are
        EMPTY (their missing spine links are tracked by #16667, not invented
        here)."""
        from tortoise.domain_validators import (
            _chain_steps,
            _declared_chain_relations,
        )

        assert _chain_steps() == EXPECTED_CHAIN
        uc_feature = _declared_chain_relations("useCase", "feature")
        assert any(
            r.get("predicate") == "addresses"
            and r.get("fromKind") == "product-strategy:useCase"
            and r.get("toKind") == "product-strategy:feature"
            for r in uc_feature
        ), uc_feature
        req_comp = _declared_chain_relations("requirement", "component")
        assert any(
            r.get("predicate") == "addresses"
            and r.get("fromKind") == "product-strategy:requirement"
            and r.get("toKind") == "product-strategy:component"
            for r in req_comp
        ), req_comp
        # #16716 / #16667 added jobToBeDone -> useCase (hasPart) and
        # core:workflow -> requirement (hasPart); the remaining non-declared
        # pairs stay empty rather than fabricating links.
        jtbd_uc = _declared_chain_relations("jobToBeDone", "useCase")
        assert any(
            r.get("predicate") == "hasPart"
            and r.get("fromKind") == "product-strategy:jobToBeDone"
            and r.get("toKind") == "product-strategy:useCase"
            for r in jtbd_uc
        ), jtbd_uc
        wf_req = _declared_chain_relations("workflow", "requirement")
        assert any(
            r.get("predicate") == "hasPart"
            and r.get("fromKind") == "core:workflow"
            and r.get("toKind") == "product-strategy:requirement"
            for r in wf_req
        ), wf_req
        assert _declared_chain_relations("userJourney", "useCase") == []
        assert _declared_chain_relations("workflow", "jobToBeDone") == []


# ── 2. Constraint-registration API ─────────────────────────────────────────

class TestRegistry:
    def test_register_and_discover(self):
        seen = []

        def _fn(graph):
            seen.append(graph)
            return []

        register_domain_validator("test-reg-405", chain_id="c1",
                                  surface=SURFACE_GRAPH, fn=_fn)
        specs = domain_validators("test-reg-405", surface=SURFACE_GRAPH)
        assert len(specs) == 1
        assert specs[0]["domain"] == "test-reg-405"
        assert specs[0]["chain_id"] == "c1"
        assert specs[0]["surface"] == SURFACE_GRAPH
        assert specs[0]["fn"] is _fn

    def test_decorator_form(self):
        @domain_validator("test-deco-405", chain_id="c2", surface=SURFACE_GRAPH)
        def _deco(graph):
            return [{"rule": "x", "ref": "y"}]

        specs = domain_validators("test-deco-405")
        assert any(s["fn"] is _deco for s in specs)
        assert _deco(None) == [{"rule": "x", "ref": "y"}]

    def test_surface_filtering(self):
        def _g(graph):
            return []

        def _p(payload):
            return []

        register_domain_validator("test-surf-405", chain_id="g",
                                  surface=SURFACE_GRAPH, fn=_g)
        register_domain_validator("test-surf-405", chain_id="p",
                                  surface=SURFACE_PAYLOAD_LOCAL, fn=_p)
        assert {s["surface"] for s in domain_validators("test-surf-405")} \
            == {SURFACE_GRAPH, SURFACE_PAYLOAD_LOCAL}
        assert [s["surface"] for s in domain_validators(
            "test-surf-405", surface=SURFACE_PAYLOAD_LOCAL)] \
            == [SURFACE_PAYLOAD_LOCAL]

    def test_unknown_domain_empty(self):
        assert domain_validators("no-such-domain-405") == []

    def test_idempotent_registration(self):
        def _fn(graph):
            return []

        register_domain_validator("test-idem-405", chain_id="c", fn=_fn)
        register_domain_validator("test-idem-405", chain_id="c", fn=_fn)
        assert len(domain_validators("test-idem-405")) == 1

    def test_discovery_returns_copy(self):
        def _fn(graph):
            return []

        register_domain_validator("test-copy-405", chain_id="c", fn=_fn)
        specs = domain_validators("test-copy-405")
        specs.clear()
        assert domain_validators("test-copy-405")

    def test_invalid_surface_rejected(self):
        with pytest.raises(ValueError):
            register_domain_validator("x-405", surface="bogus", fn=lambda g: [])
        with pytest.raises(ValueError):
            domain_validators("x-405", surface="bogus")

    def test_requires_fn(self):
        with pytest.raises(ValueError):
            register_domain_validator("x-405")  # type: ignore[call-overload]

    def test_known_domains_includes_product_strategy(self):
        assert "product-strategy" in known_domains()

    def test_pack_kind_overlap(self):
        # #15147 S11: `useCase` (and the other three product-strategy
        # option/state kinds) is an OBJECT kind now, so it does NOT overlap the
        # compiled pointKind vocabulary — which is exactly the point of the
        # promotion, and what makes `CommitPayload` refuse a `useCase` Point.
        assert pack_kind_overlap(
            "product-strategy", "pointKind",
            ["product-strategy:useCase", "statement"]) == 0
        assert pack_kind_overlap(
            "product-strategy", "pointKind", ["statement"]) == 0
        assert pack_kind_overlap(
            "product-strategy", "objectKind",
            ["product-strategy:useCase", "feature"]) == 2

    def test_import_time_registrations_present(self):
        """Production validators register at import (domain_validators)."""
        import tortoise.domain_validators  # noqa: F401
        graph_fns = {s["fn"].__name__ for s in domain_validators(
            "product-strategy", surface=SURFACE_GRAPH)}
        assert "validate_chain_integrity" in graph_fns


# ── 3. Payload-local surface — RETIRED for product-strategy (#15147 S11) ──
#
# The leapfrog rule that used to live here read `payload.points[].pointKind`
# against the `productDelivery` chain. Every chain kind is an OBJECT kind since
# the pack amendment, and `Entity` carries no id, so no intra-payload chain edge
# over entities is expressible. The rule was retired rather than left registered
# over an empty population (a no-op gate) — see the note in
# tortoise/domain_validators.py. These tests pin BOTH halves of that decision:
# the surface is empty, and the shape that used to reach it is now REFUSED at
# Layer-1 instead of silently passing.

class TestPayloadLocalRules:
    def test_no_payload_local_validator_is_registered(self):
        """The surface is EMPTY for product-strategy, not inertly populated.

        Pins the retirement: if a rule is ever re-registered here it must say
        what it reads, and this test is where that conversation starts.
        """
        import tortoise.domain_validators  # noqa: F401
        assert domain_validators(
            "product-strategy", surface=SURFACE_PAYLOAD_LOCAL) == []

    def test_a_chain_kind_point_is_refused_at_layer1(self):
        """The RETIRED rule's population cannot exist: a `useCase` Point is
        refused by the closed pointKind vocabulary (it is an objectKind now).

        This is why retiring was correct rather than lazy — the rule did not
        stop finding violations, it stopped having anything to look at.
        """
        from tortoise.commit_schema import validate_payload_dict
        raw = _raw_payload(
            [_mk_point(1, "product-strategy:useCase"),
             _mk_point(2, "product-strategy:userJourney")],
            [_impl_op(1, 2)])
        result, _ = validate_payload_dict(raw)
        assert result.ok is False
        assert any("pointKind" in str(errs)
                   for errs in result.errors.values()), result.errors

    @pytest.mark.parametrize("spelling", [
        "product-strategy:useCase",
        "product-strategy:jobToBeDone",
        "product-strategy:userJourney",
        "product-strategy:valueProposition",
    ])
    def test_a_promoted_chain_kind_is_an_object_kind_and_no_longer_a_point_kind(
            self, spelling):
        """The PROMOTION, asserted as a pair — the only thing that can red on a revert.

        ⛔ The earlier test here round-tripped a `CommitPayload` carrying these as
        ``entities[].kind`` and called that "the promoted shape lands". It could not
        fail: Layer-1 does not gate ``entities[].kind`` at all (#5202; see
        ``commit_schema.py``'s scope note — ``Entity.kind`` is ``min_length=1`` and the
        hosted door persists it verbatim, and the only entity gate is namespace
        approval, which the promotion does not change). Measured under review: every
        revert of the promotion left it green.

        So this asserts the promotion itself, where it lives: the same spelling is a
        known **objectKind** AND is no longer a known **pointKind**. Restore
        ``pointKinds: [jobToBeDone, useCase, userJourney, valueProposition]`` to the
        pack and this reds on the bucket membership.
        """
        from tortoise.domain_loader import kind_is_known

        assert kind_is_known(spelling, "objectKind") is True, (
            f"{spelling} is not a known objectKind — the pack promotion is gone")
        assert kind_is_known(spelling, "pointKind") is False, (
            f"{spelling} is a known pointKind again — the retired claim spelling "
            "came back")

    def test_a_chain_kind_entity_payload_round_trips(self):
        """Shape only: a promoted kind is accepted in ``entities[]`` — no promotion claim.

        This is deliberately NOT evidence for the promotion (the entity-kind leg is
        ungated, #5202, so it passes before and after). It pins that the payload model
        carries the spelling through, which is the half a schema change would break; the
        promotion's discriminating assertions are the pair above and the Layer-1 refusal
        at ``:230``.
        """
        from tortoise.commit_schema import CommitPayload
        payload = CommitPayload.model_validate(_raw_payload(
            [_mk_point(1, "statement")], [],
            entities=[
                {"name": "Alpha", "kind": "Project"},
                {"name": "As a PM I can see the roadmap",
                 "kind": "product-strategy:useCase"},
                {"name": "Plan releases",
                 "kind": "product-strategy:jobToBeDone"},
            ]))
        assert [e.kind for e in payload.entities] == [
            "Project", "product-strategy:useCase",
            "product-strategy:jobToBeDone"]

    def test_clean_payload_empty_warnings(self):
        from tortoise.commit_schema import validate_payload_dict
        raw = _raw_payload([_mk_point(1, "decision")])
        result, _ = validate_payload_dict(raw)
        assert result.ok is True
        assert result.warnings == []

    def test_layer1_result_warnings_field_defaults_empty(self):
        from tortoise.commit_schema import Layer1Result
        assert Layer1Result(ok=True).warnings == []

    def test_validate_domain_rules_skips_unknown_domain(self):
        from tortoise.commit_schema import validate_domain_rules  # noqa: I001
        from tortoise.commit_schema import CommitPayload
        payload = CommitPayload.model_validate(_raw_payload([_mk_point(1, "decision")]))
        assert validate_domain_rules(payload, domain=None) == []


# ── 4. Phase B (block severity — wired-but-inactive in prod) ───────────────

class TestPhaseB:
    def test_domain_block_warnings_selector(self):
        from tortoise.commit_schema import domain_block_warnings
        warnings = [
            {"rule": "a", "severity": "warn"},
            {"rule": "b", "severity": "block"},
            {"rule": "c", "severity": "retry"},
        ]
        blocking = domain_block_warnings(warnings)
        assert [w["rule"] for w in blocking] == ["b"]

    def test_severity_resolves_from_manifest(self, monkeypatch):
        """A synthetic block chain → warnings stamped block (Phase B fires)."""
        from tortoise import domain_validators as dv  # noqa: I001
        from tortoise.commit_schema import (
            CommitPayload, validate_domain_rules,
        )

        def _block_rule(payload):
            return [{"rule": "synthetic_block", "kind": "useCase",
                     "ref": "pt_x", "message": "synthetic", "fix": "none"}]

        register_domain_validator(
            "test-block-405", chain_id="blockChain",
            surface=SURFACE_PAYLOAD_LOCAL, fn=_block_rule)
        monkeypatch.setattr(
            dv, "domain_chain_spec",
            lambda domain: {"blockChain": {
                "id": "blockChain", "name": "B", "steps": ["a", "b"],
                "enforcement": "block"}})

        payload = CommitPayload.model_validate(
            _raw_payload([_mk_point(1, "decision")]))
        warnings = validate_domain_rules(payload, domain="test-block-405")
        assert warnings[0]["severity"] == "block"


# ── 5. Graph validators (embedded FalkorDBLite) ────────────────────────────

def _make_sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_405_"), "t.db")
    return TortoiseSDK(db_path)


def _seed_chain_violations(sdk: TortoiseSDK) -> dict:
    """Seed a fixture with every violation class + the clean control cases.

    Returns {id → point dict} for the seeded points.
    """
    ids = {}
    # Live orphan useCase (fires orphan_use_case)
    ids["orphan_uc"] = sdk._create_point(
        "product-strategy:useCase", "orphan uc", uc_id="UC-ORPH-405",
        status="live")
    # Draft orphan useCase (must be EXCLUDED from orphan_use_case — draft rule)
    # Draft is EXPLICIT now: since #1088 a no-status create_point is LIVE, so
    # the fixture states the status it means.
    ids["draft_uc"] = sdk._create_point(
        "product-strategy:useCase", "draft orphan uc", uc_id="UC-DRAFT-405",
        status="draft")
    # Properly parented chain (clean control)
    ids["jtbd"] = sdk._create_point(
        "product-strategy:jobToBeDone", "JTBD", jtbd_id="JTBD-405",
        status="live")
    ids["wired_uc"] = sdk._create_point(
        "product-strategy:useCase", "wired uc", uc_id="UC-WIRED-405",
        status="live")
    sdk._create_operator("composedOf", ids["jtbd"]["id"], [ids["wired_uc"]["id"]])
    # Dangling refs (live)
    ids["uj"] = sdk._create_point(
        "product-strategy:userJourney", "uj dangling",
        covered_use_cases="UC-MISSING-405", status="live")
    ids["wf"] = sdk._create_point(
        "workflow", "wf dangling", enables_jtbd="JTBD-MISSING-405",
        status="live")
    # #7848: `requirement` is now an Object kind, but stored graphs still hold
    # the LEGACY point shape `dev:requirement` (`migrate_kinds` wrote it before
    # the kind moved to product-strategy). The rule must still see it — the
    # registry keeps `dev:requirement` as a read alias in
    # `expand_kind('requirement')` (LEGACY_KIND_ALIASES). The Object shape is
    # covered by test_object_requirement_fires_dangling_workflow_ref below.
    ids["req"] = sdk._create_point(
        "dev:requirement", "req dangling", enabled_workflow="WF-MISSING-405",
        status="live")
    return ids


def _legacy_check_structure(graph) -> list[dict]:
    """VERBATIM copy of the pre-#405 sdk.check_structure (reference for the
    wrapper-equivalence test — the migration must not change behavior on
    live-only fixtures)."""
    violations: list[dict] = []
    from tortoise.sdk import _get_kind_expander
    expander = _get_kind_expander()
    uc_kind = expander.expand_kind("useCase")
    jtbd_kind = expander.expand_kind("jobToBeDone")
    uj_kind = expander.expand_kind("userJourney")
    wf_kind = expander.expand_kind("workflow")
    req_kind = expander.expand_kind("requirement")

    def kind_in(kinds):
        return ", ".join(f"'{k}'" for k in kinds)

    ucs = graph.g.query(
        f"MATCH (uc:Point) WHERE uc.pointKind IN [{kind_in(uc_kind)}] RETURN uc.id, uc.uc_id"
    ).result_set
    for uc_id, uc_ref in ucs:
        parents = graph.g.query(
            f"MATCH (op:Point {{is_operator:true, op_type:'composedOf'}})"
            f"-[:hasPart]->(uc:Point {{id:$id}}), "
            f"(op)-[:hasPart]->(jtbd:Point) WHERE jtbd.pointKind IN [{kind_in(jtbd_kind)}] "
            f"RETURN jtbd.id",
            params={"id": uc_id},
        ).result_set
        if not parents:
            violations.append({
                "type": "orphan_use_case", "id": uc_id,
                "message": f"useCase {uc_ref or uc_id} has no parent JTBD",
            })
    for uj_id, covered in graph.g.query(
        f"MATCH (uj:Point) WHERE uj.pointKind IN [{kind_in(uj_kind)}] RETURN uj.id, uj.covered_use_cases"
    ).result_set:
        if not covered:
            continue
        for uc_ref in covered.split(","):
            uc_ref = uc_ref.strip()
            if not graph.g.query(
                f"MATCH (uc:Point) WHERE uc.pointKind IN [{kind_in(uc_kind)}] AND uc.uc_id=$ref RETURN count(uc) > 0",
                params={"ref": uc_ref},
            ).result_set[0][0]:
                violations.append({
                    "type": "dangling_use_case_ref", "id": uj_id,
                    "message": f"userJourney {uj_id} refs non-existent useCase {uc_ref}",
                })
    for wf_id, enables in graph.g.query(
        f"MATCH (wf:Point) WHERE wf.pointKind IN [{kind_in(wf_kind)}] RETURN wf.id, wf.enables_jtbd"
    ).result_set:
        if not enables:
            continue
        for jtbd_ref in enables.split(","):
            jtbd_ref = jtbd_ref.strip()
            if not graph.g.query(
                f"MATCH (j:Point) WHERE j.pointKind IN [{kind_in(jtbd_kind)}] AND j.jtbd_id=$ref RETURN count(j) > 0",
                params={"ref": jtbd_ref},
            ).result_set[0][0]:
                violations.append({
                    "type": "dangling_jtbd_ref", "id": wf_id,
                    "message": f"workflow {wf_id} refs non-existent JTBD {jtbd_ref}",
                })
    for req_id, wf_ref in graph.g.query(
        f"MATCH (req:Point) WHERE req.pointKind IN [{kind_in(req_kind)}] RETURN req.id, req.enabled_workflow"
    ).result_set:
        if not wf_ref or wf_ref == "ALL":
            continue
        if not graph.g.query(
            f"MATCH (w:Point) WHERE w.pointKind IN [{kind_in(wf_kind)}] AND w.wf_id=$ref RETURN count(w) > 0",
            params={"ref": wf_ref},
        ).result_set[0][0]:
            violations.append({
                "type": "dangling_workflow_ref", "id": req_id,
                "message": f"requirement {req_id} refs non-existent workflow {wf_ref}",
            })
    for row in graph.g.query(
        "MATCH (n:Point {status:'draft'}) "
        "WHERE n.is_operator = false "
        "OPTIONAL MATCH (n)-[r]-() "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "WITH n, count(r) AS deg "
        "WHERE deg = 0 "
        "RETURN n.id, n.content, n.pointKind, n.createdAt "
        "ORDER BY n.createdAt"
    ).result_set:
        violations.append({
            "type": "orphaned_draft", "id": row[0],
            "message": (
                f"Draft point '{row[1][:80] if row[1] else ''}' "
                f"of kind '{row[2] or 'unknown'}' has no edges "
                f"(created {row[3] or 'unknown'})"
            ),
        })
    return violations


@pytest.fixture
def graph_sdk():
    """Embedded SDK; skips when FalkorDBLite is unavailable (epic #1647).

    Task 9 (P3): the vacuous-probe retirement — under a supported
    TORTOISE_DB_URI has_falkor() short-circuits True (P2-16), so this
    fixture always proceeds on the docker lane; on an embedded lane the
    skip is VISIBLE with the guard-exempt reason family (never a vacuous
    pass, never a FalkorDB-guard trip).
    """
    try:
        from tests._embedded import has_falkor
        if not has_falkor():
            pytest.skip("embedded FalkorDBLite unavailable — migrated tests run on docker (epic #1647)")
    except Exception:
        pytest.skip("embedded FalkorDBLite unavailable — migrated tests run on docker (epic #1647)")
    sdk = _make_sdk()
    yield sdk
    sdk.close()
    # #4096: reclaim this fixture's temp tree on teardown.
    shutil.rmtree(os.path.dirname(sdk._db_path), ignore_errors=True)


class TestGraphValidators:
    def test_orphan_use_case_fires(self, graph_sdk):
        ids = _seed_chain_violations(graph_sdk)
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        orphans = [v for v in res["violations"]
                   if v["rule"] == "orphan_use_case"]
        assert any(v["ref"] == ids["orphan_uc"]["id"] for v in orphans)

    def test_draft_points_excluded_from_chain_rules(self, graph_sdk):
        """Draft orphan useCase → NOT orphan_use_case (draft exclusion)."""
        ids = _seed_chain_violations(graph_sdk)
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        draft_id = ids["draft_uc"]["id"]
        chain_rules = [v for v in res["violations"]
                       if v["rule"] in ("orphan_use_case",
                                        "dangling_use_case_ref",
                                        "dangling_jtbd_ref",
                                        "dangling_workflow_ref")]
        assert not any(v["ref"] == draft_id for v in chain_rules)
        # ... but the draft IS flagged by orphaned_draft (its rule's job)
        drafts = [v for v in res["violations"] if v["rule"] == "orphaned_draft"]
        assert any(v["ref"] == draft_id for v in drafts)

    def test_dangling_refs_fire(self, graph_sdk):
        ids = _seed_chain_violations(graph_sdk)  # noqa: F841
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        rules = {v["rule"] for v in res["violations"]}
        assert {"dangling_use_case_ref", "dangling_jtbd_ref",
                "dangling_workflow_ref"} <= rules

    def test_object_requirement_fires_dangling_workflow_ref(self, graph_sdk):
        """#7848: `requirement` is an OBJECT kind (owner ruling), so the rule
        must see an Object-shaped requirement. Before the widening the query
        matched `(req:Point)` only and this node was invisible to it."""
        graph_sdk.create_entity(
            "object", "object-shaped requirement",
            objectKind="product-strategy:requirement",
            enabled_workflow="WF-MISSING-405",
        )
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert any(v["rule"] == "dangling_workflow_ref"
                   for v in res["violations"]), res["violations"]

    def test_object_use_case_fires_orphan_use_case(self, graph_sdk):
        """#15147 S11: the chain kinds are OBJECT kinds, so every rule must see
        an Object-shaped chain node.

        Before the widening these legs matched `(uc:Point)` only, so after the
        pack promotion they would have gone SILENTLY DEAD over exactly the
        nodes they exist for — the #7848 failure, four more times.
        """
        graph_sdk.create_entity(
            "object", "object-shaped use case",
            objectKind="product-strategy:useCase",
            uc_id="UC-OBJECT-405",
        )
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert any(v["rule"] == "orphan_use_case"
                   for v in res["violations"]), res["violations"]

    def test_object_user_journey_fires_dangling_use_case_ref(self, graph_sdk):
        graph_sdk.create_entity(
            "object", "object-shaped journey",
            objectKind="product-strategy:userJourney",
            covered_use_cases="UC-MISSING-405",
        )
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert any(v["rule"] == "dangling_use_case_ref"
                   for v in res["violations"]), res["violations"]

    def test_object_workflow_fires_dangling_jtbd_ref(self, graph_sdk):
        """`workflow` was ALREADY a core Object kind, so this leg's Point-only
        form was dead for every legal write even before the promotion."""
        graph_sdk.create_entity(
            "object", "object-shaped workflow",
            objectKind="workflow",
            enables_jtbd="JTBD-MISSING-405",
        )
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert any(v["rule"] == "dangling_jtbd_ref"
                   for v in res["violations"]), res["violations"]

    def test_a_wired_object_use_case_is_not_orphan(self, graph_sdk):
        """The widened clause must not FALSE-POSITIVE: an Object useCase
        parented to an Object JTBD by a `composedOf` operator is clean."""
        jtbd = graph_sdk.create_entity(
            "object", "object JTBD",
            objectKind="product-strategy:jobToBeDone", jtbd_id="JTBD-OBJECT-405",
        )["node"]
        uc = graph_sdk.create_entity(
            "object", "wired object use case",
            objectKind="product-strategy:useCase", uc_id="UC-OBJECT-OK-405",
        )["node"]
        graph_sdk._create_operator("composedOf", jtbd["id"], [uc["id"]])
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        orphans = [v for v in res["violations"] if v["rule"] == "orphan_use_case"]
        assert not any(v["ref"] == uc["id"] for v in orphans), orphans

    def test_a_direct_haspart_edge_parents_a_use_case(self, graph_sdk):
        """#16665: the canonical ONTOLOGY §3.7 `hasPart` edge
        (`Whole -[:hasPart]-> Part`, here JTBD → useCase) is a valid parent.

        Before the repair the orphan rule read ONLY a `composedOf` operator
        bridge, so a useCase wired through the declared structural predicate was
        reported orphan."""
        jtbd = graph_sdk.create_entity(
            "object", "hasPart JTBD", objectKind="product-strategy:jobToBeDone",
            jtbd_id="JTBD-HASPART-405",
        )["node"]
        uc = graph_sdk.create_entity(
            "object", "hasPart-parented use case",
            objectKind="product-strategy:useCase", uc_id="UC-HASPART-405",
        )["node"]
        graph_sdk._create_edge("hasPart", jtbd["id"], uc["id"])
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        orphans = [v for v in res["violations"] if v["rule"] == "orphan_use_case"]
        assert not any(v["ref"] == uc["id"] for v in orphans), orphans

    def test_a_reversed_haspart_edge_does_not_parent_a_use_case(self, graph_sdk, monkeypatch):
        """ONTOLOGY §3.7: ``hasPart`` is whole -> part. An inverted
        ``useCase -[:hasPart]-> jobToBeDone`` edge is not a parent link, so
        the useCase is still an orphan (no false clean on the inversion)."""
        import tortoise.kind_pair_binding as _kpb

        jtbd = graph_sdk.create_entity(
            "object", "reversed hasPart JTBD",
            objectKind="product-strategy:jobToBeDone", jtbd_id="JTBD-REV-405",
        )["node"]
        uc = graph_sdk.create_entity(
            "object", "reversed hasPart use case",
            objectKind="product-strategy:useCase", uc_id="UC-REV-405",
        )["node"]
        # #11656 D1 overrides #1934: deliberately seed inverted edge to test validator.
        with monkeypatch.context() as mp:
            mp.setattr(_kpb, "resolve_kind_pair_severity", lambda *a, **kw: "warn")
            graph_sdk._create_edge("hasPart", uc["id"], jtbd["id"])
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        orphans = [v for v in res["violations"] if v["rule"] == "orphan_use_case"]
        assert any(v["ref"] == uc["id"] for v in orphans), orphans

    def test_a_declared_chain_relation_checks_graph_links(self, graph_sdk, monkeypatch):
        """#16665: when the manifest declares a relation for a chain pair, the
        rule validates the graph against that declared predicate/semantics
        instead of the legacy string property.

        Simulated here with a synthetic declared relation so the check is
        exercised before #16667 lands the real spine declarations."""
        from tortoise import domain_validators as dv

        declared = [{
            "predicate": "addresses", "semantics": "addresses",
            "fromKind": "product-strategy:userJourney",
            "toKind": "product-strategy:useCase",
        }]
        real = dv._declared_chain_relations
        monkeypatch.setattr(
            dv, "_declared_chain_relations",
            lambda a, b, **kw: declared
            if {a, b} == {"userJourney", "useCase"} else real(a, b, **kw))
        uc = graph_sdk.create_entity(
            "object", "linked use case", objectKind="product-strategy:useCase",
            uc_id="UC-DECLARED-405",
        )["node"]
        wiring_uj = graph_sdk.create_entity(
            "object", "wired journey", objectKind="product-strategy:userJourney",
        )["node"]
        orphan_uj = graph_sdk.create_entity(
            "object", "unwired journey", objectKind="product-strategy:userJourney",
        )["node"]
        import tortoise.kind_pair_binding as _kpb

        # #11656 D1 overrides #1934: synthetic chain rule fixture.
        with monkeypatch.context() as mp:
            mp.setattr(_kpb, "resolve_kind_pair_severity", lambda *a, **kw: "warn")
            graph_sdk._create_operator(
                "IMPL", wiring_uj["id"], [uc["id"]],
                label="addresses", semantics="addresses")
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        dangling = [v for v in res["violations"]
                    if v["rule"] == "dangling_use_case_ref"]
        assert not any(v["ref"] == wiring_uj["id"] for v in dangling), dangling
        assert any(v["ref"] == orphan_uj["id"] for v in dangling), dangling

    def test_declared_chain_relation_honours_operator_direction(
            self, graph_sdk, monkeypatch):
        """The declared relation runs userJourney -> useCase, so an operator
        whose source/target slots are reversed is not a declared link."""
        from tortoise import domain_validators as dv

        declared = [{
            "predicate": "addresses", "semantics": "addresses",
            "fromKind": "product-strategy:userJourney",
            "toKind": "product-strategy:useCase",
        }]
        real = dv._declared_chain_relations
        monkeypatch.setattr(
            dv, "_declared_chain_relations",
            lambda a, b, **kw: declared
            if {a, b} == {"userJourney", "useCase"} else real(a, b, **kw))
        uc = graph_sdk.create_entity(
            "object", "reversed journey use case",
            objectKind="product-strategy:useCase", uc_id="UC-REVOP-405",
        )["node"]
        uj = graph_sdk.create_entity(
            "object", "reversed operator journey",
            objectKind="product-strategy:userJourney",
        )["node"]
        import tortoise.kind_pair_binding as _kpb

        # #11656 D1 overrides #1934: synthetic reversed chain rule fixture.
        with monkeypatch.context() as mp:
            mp.setattr(_kpb, "resolve_kind_pair_severity", lambda *a, **kw: "warn")
            graph_sdk._create_operator(
                "IMPL", uc["id"], [uj["id"]],
                label="addresses", semantics="addresses")
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        dangling = [v for v in res["violations"]
                    if v["rule"] == "dangling_use_case_ref"]
        assert any(v["ref"] == uj["id"] for v in dangling), dangling

    def test_chain_queries_read_both_labels(self):
        """A STRUCTURAL pin, for the reason the anchoring test needs one.

        The bucket-widening is invisible on a tiny fixture (a Point-shaped
        node still matches) and a regression would read as a clean verdict over
        an Object-only graph, which is now the NORMAL shape. Assert the
        compiled queries split into label-anchored ``:Point`` and ``:Object``
        legs (never an unlabelled ``(x:Point OR x:Object)`` All-Node Scan,
        #16999) and keep both kind properties covered.
        """
        import inspect

        from tortoise import domain_validators as dv
        src = " ".join(
            inspect.getsource(dv.validate_chain_integrity).split())
        linked_src = " ".join(
            inspect.getsource(dv._linked_chain_ids).split())
        # Label-pair legs drive both Point (pointKind) and Object (objectKind)
        assert ("Point", "pointKind") in dv._LABEL_KIND_PAIRS
        assert ("Object", "objectKind") in dv._LABEL_KIND_PAIRS
        assert "_LABEL_KIND_PAIRS" in src
        assert "_LABEL_KIND_PAIRS" in linked_src
        # Never fall back to unlabelled (x:Point OR x:Object) scans (#16999)
        for kind in ("uc", "uj", "wf", "req", "s"):
            assert f"({kind}:Point OR {kind}:Object)" not in src, kind
            assert f"({kind}:Point OR {kind}:Object)" not in linked_src, kind
        # Explicit WITH barriers before re-matching (#6976)
        assert "WITH uc" in src
        assert "WITH s" in linked_src
        # the lookup is pattern-anchored per label, like rule 4's helper
        assert "(ucp:Point {uc_id: ref})" in src
        assert "(uco:Object {uc_id: ref})" in src
        assert "(jp:Point {jtbd_id: ref})" in src
        assert "(jo:Object {jtbd_id: ref})" in src

    def test_legacy_dev_requirement_point_still_checked(self, graph_sdk):
        """#7848 regression guard: removing the dev↔ps `equivalentTo` bridge
        must not drop the legacy `dev:requirement` Points `migrate_kinds` wrote.
        `expand_kind('requirement')` carries the old spelling as a read alias
        (LEGACY_KIND_ALIASES), so the rule still sees them."""
        graph_sdk._create_point(
            "dev:requirement", "legacy-shaped requirement",
            enabled_workflow="WF-MISSING-405", status="live")
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert any(v["rule"] == "dangling_workflow_ref"
                   for v in res["violations"]), res["violations"]

    def test_dangling_workflow_ref_query_anchors_wf_id_in_the_pattern(self):
        """#7848 / #16999 regression guard for a MEASURED failure.

        Widening the rule to Object originally wrote the workflow lookup as a
        bare ``OPTIONAL MATCH (w) WHERE … w.wf_id = req.enabled_workflow``.
        FalkorDB cannot anchor that, so the leg degraded to ``|req| x |V|``:
        on a ~3 000-node graph the shipped query exceeded the default 1000 ms
        ``GRAPH.CONFIG TIMEOUT``, and ``run_domain_graph_validators`` SWALLOWS
        the exception — 300 genuine dangling requirements reported as none.
        Each leg returned by ``_dangling_workflow_ref_queries`` must anchor
        ``req`` on its own label AND anchor ``wf_id`` inside the pattern.
        """
        from tortoise.domain_validators import (
            _dangling_workflow_ref_queries,
            _dangling_workflow_ref_query,
        )
        point_q, object_q = _dangling_workflow_ref_queries()
        assert _dangling_workflow_ref_query("Point") == point_q
        assert _dangling_workflow_ref_query("Object") == object_q
        assert _dangling_workflow_ref_query() == object_q
        for label, prop, raw_q in (
            ("Point", "pointKind", point_q),
            ("Object", "objectKind", object_q),
        ):
            q = " ".join(raw_q.split())
            assert f"MATCH (req:{label}) WHERE req.{prop} IN $req_kinds" in q
            assert "WITH req OPTIONAL MATCH" in q
            assert ":Point {wf_id: req.enabled_workflow}" in q
            assert ":Object {wf_id: req.enabled_workflow}" in q
            assert "MATCH (w) WHERE" not in q
            assert "MATCH (req) WHERE" not in q

    def test_wired_requirement_is_not_dangling(self, graph_sdk, monkeypatch):
        """The anchored two-leg lookup must not FALSE-POSITIVE: a requirement
        whose ``enabled_workflow`` names an existing workflow is clean on the
        legacy fallback branch (Point or Object), and a requirement linked via
        the manifest-declared ``hasPart`` edge is clean under the shipped pack."""
        from tortoise import domain_validators as dv

        wf = graph_sdk._create_point(
            "workflow", "a real workflow", wf_id="WF-OK-405", status="live")
        req_pt = graph_sdk._create_point(
            "dev:requirement", "wired point requirement",
            enabled_workflow="WF-OK-405", status="live")
        req_obj = graph_sdk.create_entity(
            "object", "wired object requirement",
            objectKind="product-strategy:requirement",
            enabled_workflow="WF-OK-405",
        )["node"]
        # Legacy enabled_workflow property path (no declared req/wf relation)
        real_declared = dv._declared_chain_relations
        monkeypatch.setattr(
            dv, "_declared_chain_relations",
            lambda a, b, **kw: []
            if {a, b} == {"requirement", "workflow"} else real_declared(a, b, **kw),
        )
        res_legacy = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert not any(v["rule"] == "dangling_workflow_ref"
                       for v in res_legacy["violations"]), res_legacy["violations"]

        # Shipped manifest path (#16667 declared core:workflow -> requirement hasPart)
        monkeypatch.setattr(dv, "_declared_chain_relations", real_declared)
        graph_sdk._create_operator(
            "IMPL", wf["id"], [req_pt["id"], req_obj["id"]],
            label="hasPart", semantics="hasPart")
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert not any(v["rule"] == "dangling_workflow_ref"
                       for v in res["violations"]), res["violations"]

    def test_wired_use_case_not_orphan(self, graph_sdk):
        ids = _seed_chain_violations(graph_sdk)
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        wired_v = [v for v in res["violations"]
                   if v["ref"] == ids["wired_uc"]["id"]]
        assert not any(v["rule"] == "orphan_use_case" for v in wired_v)

    def test_actionable_fields(self, graph_sdk):
        ids = _seed_chain_violations(graph_sdk)  # noqa: F841
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert res["violations"], "expected seeded violations"
        for v in res["violations"]:
            assert {"rule", "kind", "ref", "message", "fix"} <= set(v)

    def test_drift_empty_for_product_strategy(self, graph_sdk):
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert res["drift"] == []

    def test_unknown_domain_raises(self, graph_sdk):
        with pytest.raises(ValueError):
            graph_sdk.graph_overview("validate_domain", domain="no-such-domain-405")

    def test_wrapper_equivalence_with_legacy(self, graph_sdk, monkeypatch):
        """sdk.check_structure (registry delegation) == legacy implementation
        on a live-points fixture (output contract + messages preserved).

        ``_legacy_check_structure`` predates #16667's declared
        ``core:workflow -> requirement`` ``hasPart`` relation, so compare with
        that pair stubbed to ``[]`` to isolate the legacy property contract."""
        from tortoise import domain_validators as dv

        real_declared = dv._declared_chain_relations
        monkeypatch.setattr(
            dv, "_declared_chain_relations",
            lambda a, b, **kw: []
            if {a, b} == {"requirement", "workflow"} else real_declared(a, b, **kw),
        )
        _seed_chain_violations(graph_sdk)
        proj = graph_sdk._get_proj()
        new = graph_sdk._check_structure()
        legacy = _legacy_check_structure(proj)
        # Draft-exclusion divergence: the draft orphan is orphaned_draft-only
        # in the NEW output; legacy double-flags it as orphan_use_case.
        legacy_without_draft_orphan = [
            v for v in legacy
            if not (v["type"] == "orphan_use_case"
                    and "UC-DRAFT-405" in v["message"])
        ]
        assert new == legacy_without_draft_orphan

    def test_empty_db_clean(self, graph_sdk):
        res = graph_sdk.graph_overview("validate_domain", domain="product-strategy")
        assert res["ok"] is True
        assert res["violations"] == []


# ── 6. CLI (tortoise validate) ─────────────────────────────────────────────

def _cli_args(domain: str, db: str, *, json: bool = False,
              warn_only: bool = False):
    import argparse
    return argparse.Namespace(domain=domain, db=db, json=json,
                              warn_only=warn_only)


class TestValidateCLI:
    def test_clean_exit_zero(self, graph_sdk):
        from tortoise.__main__ import _cmd_validate
        assert _cmd_validate(_cli_args("product-strategy",
                                       graph_sdk._db_path)) == 0

    def test_violations_exit_one(self, graph_sdk):
        from tortoise.__main__ import _cmd_validate
        _seed_chain_violations(graph_sdk)
        assert _cmd_validate(_cli_args("product-strategy",
                                       graph_sdk._db_path)) == 1

    def test_warn_only_exits_zero(self, graph_sdk):
        from tortoise.__main__ import _cmd_validate
        _seed_chain_violations(graph_sdk)
        assert _cmd_validate(_cli_args("product-strategy", graph_sdk._db_path,
                                       warn_only=True)) == 0

    def test_unknown_domain_exit_two(self, graph_sdk):
        from tortoise.__main__ import _cmd_validate
        assert _cmd_validate(_cli_args("nope-405", graph_sdk._db_path)) == 2

    def test_registered_validator_domain_not_unknown(self, graph_sdk):
        """A domain with a registered validator runs even when no pack is
        loaded (pip-installed wheel without packs/ — the registry is the
        source of truth, not the pack dir)."""
        from tortoise.__main__ import _cmd_validate

        def _fn(graph):
            return []

        register_domain_validator("test-cli-405", chain_id="c",
                                  surface=SURFACE_GRAPH, fn=_fn)
        assert _cmd_validate(_cli_args("test-cli-405",
                                       graph_sdk._db_path)) == 0

    def test_missing_domain_exit_two(self, graph_sdk):
        from tortoise.__main__ import _cmd_validate
        assert _cmd_validate(_cli_args("", graph_sdk._db_path)) == 2

    def test_no_packs_env_valid_domain_exit_zero(self, graph_sdk,
                                                 monkeypatch, tmp_path):
        """Packs-less environment (pip wheel without packs/): a valid domain
        must STILL exit 0 — the CLI imports tortoise.domain_validators BEFORE
        the unknown-domain guard, so the registry is populated even when
        known_domains() is empty (review P1, PR #1271 regression).

        Simulates a fresh process: empty packs dir + empty validator registry
        + the validators module evicted from sys.modules so the import inside
        _cmd_validate re-executes and re-registers."""
        import sys  # noqa: I001
        import tortoise.domain_loader as dl
        empty_packs = tmp_path / "empty-packs"
        empty_packs.mkdir()
        monkeypatch.setattr(dl, "_PACKS_DIR", empty_packs)
        monkeypatch.setattr(dl, "_registry", None)
        monkeypatch.setattr(dl, "_DOMAIN_VALIDATORS", {})
        monkeypatch.delitem(sys.modules, "tortoise.domain_validators",
                            raising=False)
        assert dl.known_domains() == []  # simulation is real
        assert dl.domain_validators("product-strategy") == []
        from tortoise.__main__ import _cmd_validate
        assert _cmd_validate(_cli_args("product-strategy",
                                       graph_sdk._db_path)) == 0

    def test_non_contract_validator_dict_renders(self, graph_sdk, capsys):
        """Third-party validator dicts missing {rule, kind, ref, message, fix}
        must not raise KeyError in the human render path — .get() with '?'
        defaults (review P2, PR #1271)."""
        from tortoise.__main__ import _cmd_validate

        def _fn(graph):
            return [{"foo": "bar"}]

        register_domain_validator("render-405", chain_id="c",
                                  surface=SURFACE_GRAPH, fn=_fn)
        assert _cmd_validate(_cli_args("render-405",
                                       graph_sdk._db_path)) == 1
        assert "[?]" in capsys.readouterr().out

    def test_runtime_failure_exit_three(self, graph_sdk, monkeypatch):
        from tortoise import __main__ as m
        from tortoise.__main__ import _cmd_validate
        monkeypatch.setattr(m, "_projection_for",
                            lambda t: (_ for _ in ()).throw(RuntimeError("boom")))
        assert _cmd_validate(_cli_args("product-strategy",
                                       graph_sdk._db_path)) == 3

    def test_json_output_contract(self, graph_sdk, capsys):
        import json  # noqa: I001
        from tortoise.__main__ import _cmd_validate
        _seed_chain_violations(graph_sdk)
        rc = _cmd_validate(_cli_args("product-strategy", graph_sdk._db_path,
                                     json=True))
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["domain"] == "product-strategy"
        assert out["ok"] is False
        assert out["violations"]
        assert "chains" in out
        assert out["chains"]["productDelivery"]["steps"] == EXPECTED_CHAIN


# ── 7. MCP tool ────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _transport_context(monkeypatch):
    """MCP tools require an initialized transport mode (#236 auth gate).

    Stdio is chosen deliberately, and it means the dev-mode auth gate in
    ``_safe`` must hold: a caller shell that exports ``TORTOISE_API_KEY``
    would make every tool return the "Authentication required. The MCP stdio
    transport cannot carry auth tokens" envelope instead of the graph result
    (#2734). The precondition is pinned here rather than inherited from the
    invoking environment, so these tests exercise the handler, not whatever
    key the shell happens to carry.
    """
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    from tortoise.mcp_auth import (  # noqa: I001
        _current_org_id, _current_org_limits, _transport_mode,
    )
    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    yield
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


class TestMCPValidateTool:
    def test_registry_entry_readonly(self):
        from tortoise.mcp_v2 import DEFERRED_TOOLS, REMOVED_TOOL_MESSAGES
        from tortoise.tool_registry import TOOL_REGISTRY

        entries = {tool.name: tool for tool in TOOL_REGISTRY}
        assert "tortoise_validate_domain" not in entries
        assert entries["tortoise_read_tool"].annotations.read_only_hint is True
        assert DEFERRED_TOOLS["graph_overview"].risk == "read"
        guidance = REMOVED_TOOL_MESSAGES["tortoise_validate_domain"]
        assert "TOOL REMOVED" in guidance
        assert "tortoise_read_tool" in guidance and "graph_overview" in guidance

    def test_handler_returns_violations(self, graph_sdk, monkeypatch):
        import tortoise.mcp_server as mcp_mod
        from tortoise.mcp_server import tortoise_validate_domain
        ids = _seed_chain_violations(graph_sdk)
        # The handler resolves its SDK through mcp_server._get_org_sdk (the
        # #236 auth refactor), so that is the seam to swap — the same
        # convention as tests/test_mcp_server.py.
        monkeypatch.setattr(mcp_mod, "_get_org_sdk", lambda: graph_sdk)
        res = tortoise_validate_domain("product-strategy")
        assert res["ok"] is False
        assert any(v["rule"] == "orphan_use_case"
                   and v["ref"] == ids["orphan_uc"]["id"]
                   for v in res["violations"])

    def test_handler_unknown_domain_error(self, graph_sdk, monkeypatch):
        import tortoise.mcp_server as mcp_mod
        from tortoise.mcp_server import tortoise_validate_domain
        monkeypatch.setattr(mcp_mod, "_get_org_sdk", lambda: graph_sdk)
        res = tortoise_validate_domain("nope-405")
        # Name the domain: a bare "error" key also matches the stdio auth
        # envelope, which made this assertion vacuously true (#2734).
        assert "nope-405" in res["error"]
        assert "unknown domain" in res["error"]


# ── 8. Commit endpoint: warnings[] on the 200 (additive) ───────────────────

@pytest.fixture
def commit_client():
    from fastapi.testclient import TestClient  # noqa: I001
    from tortoise.hosted_api import app, get_current_org

    os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    os.environ.setdefault("RATE_LIMIT_DISABLED", "1")
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": "test-team-405", "key_id": "k", "legacy_full_access": True, "tier": "free",
            "max_users": 1, "max_graphs": 1, "max_points": 10000,
            "max_api_keys": 2, "max_sessions": None}
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch_tortoise_sdk_init copy).
        with patched_tortoise_sdk(db_path), TestClient(app) as tc:
            # #9567 D12: STORE-BACK the stubbed org dict — production's
            # `get_current_org` resolves the limits FROM the store, and the
            # commit lane's points door fills missing ALLOWANCE keys from
            # `quota.resolve_org_limits`, so a store-backed org is the branch
            # production takes. (A MISSING `:Team` row is NOT a refusal: since
            # review round 11 the fill leaves the dict unarmed on
            # `quota.OrgNotFoundError` — a cap cannot be armed from a record
            # that does not exist.) `MERGE` with no properties
            # (`tests/test_hosted_api.py`'s shape): the resolver takes the tier
            # default and emits no allowance key, so the dict overridden above
            # is unchanged.
            import tortoise.hosted_api as _ha_mod
            _ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (t:Team {id:$id})", params={"id": "test-team-405"})
            yield tc


class TestCommitEndpointWarnings:
    def test_clean_commit_has_no_DOMAIN_warnings(self, commit_client):
        """A clean payload raises no DOMAIN warning; the narrative-home ADVISORY
        is the only entry, and it is present.

        ⛔ The old premise — "a clean commit has EMPTY `warnings`" — died with
        #10000. The commit's only narrative write is now the `SessionNarrated`
        carrier, and when that does not take the prose the receipt SAYS so
        (`_report_narrative_home` → `_narrative_home_advisory`) instead of a 200
        implying it landed. Here it cannot take it: `tests/conftest.py`'s
        autouse `_no_ambient_record_arming` deletes `TORTOISE_RECORD_DSN` for
        every test and `tests/_http_fixtures.py` drops the journal path, so the
        home is `"nowhere"` — which is also the hosted steady state while the
        record is unarmed (#9548). That is the intended behaviour; this pin owns
        the DOMAIN rules, and `advisory: True` (#7819's additive channel, never
        a 4xx) is how the other entry declares it is not one.

        Discriminating both ways: pre-#10000 `warnings` was `[]`, so the code
        assertion below fails; with the advisory dropped it fails as well.
        """
        from tortoise.hosted_api import NARRATIVE_NOT_RECORDED

        raw = _raw_payload([_mk_point(1, "decision")])
        r = commit_client.post("/v1/sessions/commit", json=raw)
        assert r.status_code == 200
        body = r.json()
        assert "warnings" in body
        # No DOMAIN warning: every entry is marked advisory.
        assert [w for w in body["warnings"]
                if w.get("advisory") is not True] == []
        # …and the one advisory is the narrative's home, never a silent 200.
        assert [w["code"] for w in body["warnings"]] == [
            NARRATIVE_NOT_RECORDED]
        assert body["warnings"][0]["session_id"] == "s1"

    def test_a_promoted_chain_kind_commits_as_an_entity(self, commit_client):
        """The REACHED door: an `entities[]` write carrying the promoted kind is a 200.

        Replaces the retired leapfrog test: a `useCase` is an Object now, so it
        arrives in `entities[]` (not `points[]`) and the write goes through.

        ⛔ WHAT THIS DOES AND DOES NOT PROVE. It proves the door is reachable with this
        payload — which is what the deleted leapfrog test was about. It does NOT prove
        the promotion: `entities[].kind` is ungated at Layer-1 (#5202, see
        ``commit_schema.py``'s scope note), so this read 200 before the pack moved too.
        The assertion that CAN vary is the second one below, which reds if the spelling
        returns to the point bucket — the promotion's real acceptance evidence is the
        bucket pair asserted in the promotion test above and the Layer-1 refusal at
        ``test_a_chain_kind_point_is_refused_at_layer1``.
        """
        from tortoise.domain_loader import kind_is_known

        spelling = "product-strategy:useCase"
        raw = _raw_payload(
            [_mk_point(1, "statement")], [],
            entities=[
                {"name": "Alpha", "kind": "Project"},
                {"name": "As a PM I can see the roadmap", "kind": spelling},
            ])
        r = commit_client.post("/v1/sessions/commit", json=raw)
        assert r.status_code == 200, r.text
        assert r.json()["duplicate"] is False
        # The discriminating half: re-open the point bucket and this goes red.
        assert kind_is_known(spelling, "pointKind") is False, (
            "the promoted spelling is a known pointKind again — the pack reverted")
        assert kind_is_known(spelling, "objectKind") is True

    def test_a_chain_kind_point_is_refused_by_the_commit_door(self, commit_client):
        """…and the RETIRED shape is refused rather than warned about.

        The payload the deleted leapfrog rule used to warn over is now invalid
        at Layer-1 — which is exactly why the rule was retired instead of left
        registered over an empty population.
        """
        raw = _raw_payload(
            [_mk_point(1, "product-strategy:useCase"),
             _mk_point(2, "product-strategy:userJourney")],
            [_impl_op(1, 2)])
        r = commit_client.post("/v1/sessions/commit", json=raw)
        assert r.status_code == 422, r.text

    def test_block_severity_rejects_422(self, commit_client, monkeypatch):
        """Phase B (wired-but-inactive in prod): block-severity warning → 422."""
        import tortoise.commit_schema as cs
        from tortoise import hosted_api as ha  # noqa: F401

        def _blocking(payload, domain=None):
            return [{"rule": "synthetic_block", "kind": "useCase",
                     "ref": "pt_x", "message": "block", "fix": "none",
                     "severity": "block"}]

        monkeypatch.setattr(cs, "validate_domain_rules", _blocking)
        raw = _raw_payload([_mk_point(1, "decision")])
        r = commit_client.post("/v1/sessions/commit", json=raw)
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "domain_rule_block"


class TestDomainValidatorsPerfAndRoQuery16999:
    """Regression suite for #16999: zero All Node Scans and ro_query only."""

    def test_chain_and_portfolio_validators_use_ro_query_without_all_node_scan(
        self, graph_sdk, monkeypatch
    ):
        from tortoise import domain_validators as dv
        from tortoise.domain_validators import (
            validate_chain_integrity,
            validate_portfolio_shape,
        )

        _seed_chain_violations(graph_sdk)
        proj = graph_sdk._get_proj()
        raw_g = proj.g

        ro_calls: list[tuple[str, dict | None]] = []
        write_calls: list[str] = []

        class _SpyGraph:
            def __init__(self, inner):
                self._inner = inner

            def ro_query(self, cypher, params=None):
                ro_calls.append((cypher, params))
                return self._inner.ro_query(cypher, params=params)

            def query(self, cypher, params=None):
                write_calls.append(cypher)
                return self._inner.query(cypher, params=params)

        class _SpyProj:
            def __init__(self, inner_g):
                self.g = _SpyGraph(inner_g)

        spy_proj = _SpyProj(raw_g)
        chain_violations = validate_chain_integrity(spy_proj)
        assert chain_violations, "expected seeded chain violations"
        chain_call_count = len(ro_calls)
        assert chain_call_count > 0, "expected ro_query calls for chain validator"
        assert write_calls == [], f"validator used write-locked .query(): {write_calls}"

        # Also exercise the legacy enabled_workflow fallback (_dangling_workflow_ref_queries)
        real_declared = dv._declared_chain_relations
        monkeypatch.setattr(
            dv, "_declared_chain_relations",
            lambda a, b, **kw: []
            if {a, b} == {"requirement", "workflow"} else real_declared(a, b, **kw),
        )
        legacy_violations = validate_chain_integrity(spy_proj)
        assert legacy_violations, "expected violations on legacy fallback branch"
        assert len(ro_calls) > chain_call_count
        assert write_calls == [], f"legacy branch used write-locked .query(): {write_calls}"
        monkeypatch.setattr(dv, "_declared_chain_relations", real_declared)

        portfolio_start = len(ro_calls)
        validate_portfolio_shape(spy_proj)
        assert len(ro_calls) > portfolio_start, "expected ro_query calls for portfolio validator"
        assert write_calls == [], f"portfolio validator used write-locked .query(): {write_calls}"

        for cypher, params in ro_calls:
            plan = [str(line).strip() for line in raw_g.explain(cypher, params=params)]
            assert not any("All Node Scan" in line for line in plan), (
                f"FalkorDB planned All Node Scan (#16999):\n{cypher}\nPLAN: {plan}"
            )

    def test_operator_bridge_direction_enforced_for_reverse_and_forward(
        self, graph_sdk, monkeypatch
    ):
        """Anchored operator-bridge walks must preserve INPUT.idx directionality."""
        import tortoise.kind_pair_binding as _kpb
        from tortoise.domain_validators import _linked_chain_ids

        proj = graph_sdk._get_proj()
        jtbd = graph_sdk.create_entity(
            "object", "JTBD Dir", objectKind="product-strategy:jobToBeDone")["node"]
        uc_ok = graph_sdk.create_entity(
            "object", "UC Properly Linked", objectKind="product-strategy:useCase")["node"]
        uc_rev = graph_sdk.create_entity(
            "object", "UC Inverted Link", objectKind="product-strategy:useCase")["node"]
        # Canonical §3.7 direction: hasPart runs jtbd (idx 0) -> useCase (idx 1)
        graph_sdk._create_operator(
            "IMPL", jtbd["id"], [uc_ok["id"]], label="hasPart", semantics="hasPart")
        # Inverted direction: useCase (idx 0) -> jtbd (idx 1) must NOT match reverse_preds
        # #11656 D1 overrides #1934: deliberately seed inverted edge to test walker.
        with monkeypatch.context() as mp:
            mp.setattr(_kpb, "resolve_kind_pair_severity", lambda *a, **kw: "warn")
            graph_sdk._create_operator(
                "IMPL", uc_rev["id"], [jtbd["id"]], label="hasPart", semantics="hasPart")

        linked_rev = _linked_chain_ids(
            proj,
            source_kinds=["product-strategy:useCase", "useCase"],
            target_kinds=["product-strategy:jobToBeDone", "jobToBeDone"],
            forward_preds=[],
            reverse_preds=["hasPart"],
        )
        assert str(uc_ok["id"]) in linked_rev
        assert str(uc_rev["id"]) not in linked_rev

        linked_fwd = _linked_chain_ids(
            proj,
            source_kinds=["product-strategy:useCase", "useCase"],
            target_kinds=["product-strategy:jobToBeDone", "jobToBeDone"],
            forward_preds=["hasPart"],
            reverse_preds=[],
        )
        assert str(uc_rev["id"]) in linked_fwd
        assert str(uc_ok["id"]) not in linked_fwd

    def test_ro_query_falls_back_to_query_for_minimal_doubles(self):
        from tortoise.domain_validators import _ro_query

        seen = []

        class _MinimalResult:
            result_set = (("ok",),)

        class _MinimalG:
            def query(self, cypher, params=None):
                seen.append((cypher, params))
                return _MinimalResult()

        class _MinimalProj:
            g = _MinimalG()

        res = _ro_query(_MinimalProj(), "RETURN 1", {"k": "v"})
        assert res.result_set == (("ok",),)
        assert seen == [("RETURN 1", {"k": "v"})]
