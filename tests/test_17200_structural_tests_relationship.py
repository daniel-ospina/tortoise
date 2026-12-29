"""#17200 — the neutral structural `tests` relationship.

Contract:
  * core declares `tests` only for WorkItem/plan Object and experiment Event
    sources -> non-operator statement Point target, many-to-many, structural,
    non-extractable, with no mechanism/semantics, inverse alias, or transfer;
  * live and cache-declined writers require valid kinds. Both rebuild paths
    preserve historical kind drift but omit wrong layers and operators;
  * public SDK writes and reads both directions; retry is idempotent; rebuild
    and supersession preserve the edge on the original statement; linking
    alone never changes confidence or source trust.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import tortoise.sdk as sdk_mod
from tortoise import record_projection
from tortoise.allowance_gate import CacheFoldDenial
from tortoise.ep import TortoiseEP
from tortoise.extractor_v2 import _pack_relations_text
from tortoise.kind_pair_binding import (
    KindPairViolationError,
    allowed_relations_for_pair,
    kind_pair_verdict,
)
from tortoise.pack_registry import (
    CORE_RELATIONS,
    SEMANTICS_MECHANISMS,
    SEMANTICS_VALUES,
    PackRegistry,
    default_packs_dir,
)
from tortoise.projection import edges as edges_mod
from tortoise.projection.edges import (
    _VALID_EDGE_PREDICATES,
    RECORD_CARRIED_STRUCTURAL_RELS,
    STRUCTURAL_REL_LABELS,
)
from tortoise.sdk import TortoiseSDK
from tortoise.security import KNOWN_REL_TYPES


def _sdk(tmp_path: Path, *, journal: bool = False) -> TortoiseSDK:
    log = tmp_path / "journal.jsonl"
    return TortoiseSDK(
        str(tmp_path / ("j.db" if journal else "n.db")),
        event_log_path=str(log) if journal else None,
    )


def _tests_edges(sdk: TortoiseSDK, rel: str = "tests") -> set[tuple[str, str]]:
    # Project the relationship ID. FalkorDB can collapse parallel edges
    # when a query asks only for endpoint properties.
    rows = sdk._get_proj().g.query(
        f"MATCH (a)-[r:{rel}]->(b) RETURN a.id, b.id, id(r)"
    ).result_set
    pairs = {(r[0], r[1]) for r in rows}
    assert len(rows) == len(pairs), "duplicate structural edges"
    return pairs


def _nodes(sdk: TortoiseSDK):
    work = sdk._create_object("Work", "core:WorkItem")["id"]
    plan = sdk._create_object("Plan", "core:plan")["id"]
    experiment = sdk._create_event("Attempt", "experiment")
    experiment_id = experiment.get("eventId") or experiment["id"]
    stmt = sdk._create_point("statement", "Pricing is the constraint",
                             status="live", dedup=False)["id"]
    stmt2 = sdk._create_point("statement", "Pricing threshold is 20",
                              status="live", dedup=False)["id"]
    return work, plan, experiment_id, stmt, stmt2


def _set_evidence(sdk: TortoiseSDK, node_id: str, alpha: float, beta: float) -> None:
    sdk._get_proj().g.query(
        "MATCH (n {id:$id}) SET n.ep_alpha=$al, n.ep_beta=$be, n.baseline_set=true",
        params={"id": node_id, "al": alpha, "be": beta},
    )


def _run_ep(sdk: TortoiseSDK) -> dict[str, float]:
    proj = sdk._get_proj()
    op_ids = [
        r[0] for r in proj.g.query(
            "MATCH (o:Point) WHERE o.is_operator = true RETURN o.id"
        ).result_set
    ]
    evidence = {
        r[0]: (r[1], r[2])
        for r in proj.g.query(
            "MATCH (n) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
            "RETURN n.id, n.ep_alpha, n.ep_beta"
        ).result_set
    }
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-3,
                    evidence=evidence)
    if op_ids:
        ep.run(op_ids, max_hops=2)
    return {
        r[0]: r[1]
        for r in proj.g.query(
            "MATCH (n) WHERE n.id IS NOT NULL AND n.confidence IS NOT NULL "
            "RETURN n.id, n.confidence"
        ).result_set
    }


def test_registry_contract_for_test_targets():
    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9 and reg.errors == {}

    rows = [r for r in CORE_RELATIONS if r.get("predicate") == "tests"]
    assert {
        (r["fromKind"], r["toKind"], r["cardinality"], r["extractable"])
        for r in rows
    } == {
        ("core:WorkItem", "core:statement", "many_to_many", False),
        ("core:plan", "core:statement", "many_to_many", False),
        ("core:experiment", "core:statement", "many_to_many", False),
    }
    assert [r["effective_direction"] for r in reg.list_relations()
            if r["predicate"] == "tests"] == ["->"] * 3
    for row in rows:
        assert "mechanism" not in row
        assert "semantics" not in row
    assert "tests" not in SEMANTICS_MECHANISMS
    assert "tests" not in SEMANTICS_VALUES
    assert "testedBy" not in {r.get("predicate") for r in reg.list_relations()}

    # Core-only and pack-subclass pairs resolve through the registry.
    assert any(
        r["predicate"] == "tests"
        for r in allowed_relations_for_pair(
            "core:WorkItem", "core:statement", bound_ns=frozenset(), registry=reg)
    )
    assert any(
        r["predicate"] == "tests"
        for r in allowed_relations_for_pair(
            "dev:issue", "core:statement", registry=reg)
    )
    # Not extractable / not advertised to extraction prompts.
    assert "tests(" not in _pack_relations_text()
    packs_dir = Path(__file__).resolve().parent.parent / "packs"
    for manifest in sorted(packs_dir.glob("*/manifest.yaml")):
        data = yaml.safe_load(manifest.read_text()) or {}
        for rel in (data.get("ontology") or {}).get("relations") or []:
            assert rel.get("predicate") not in ("tests", "testedBy"), manifest

    # Positive kind verdicts: valid core pairs ok; wrong/missing/operator refuse.
    for fk, fl, tk, tl in (
        ("core:WorkItem", "Object", "core:statement", "Point"),
        ("core:plan", "Object", "core:statement", "Point"),
        ("core:experiment", "Event", "core:statement", "Point"),
    ):
        assert kind_pair_verdict(
            predicate="tests", from_kind=fk, to_kind=tk,
            from_label=fl, to_label=tl, registry=reg,
        ).verdict == "ok"
    for fk, fl, tk, tl, op in (
        ("core:meeting", "Event", "core:statement", "Point", None),
        ("core:statement", "Point", "core:WorkItem", "Object", None),
        ("core:WorkItem", "Object", "core:WorkItem", "Object", None),
        ("core:hypothesis", "Point", "core:statement", "Point", None),
        (None, "Point", "core:statement", "Point", None),
        ("core:WorkItem", "Object", "core:statement", "Point", True),
        ("core:plan", "Point", "core:statement", "Point", None),
    ):
        v = kind_pair_verdict(
            predicate="tests", from_kind=fk, to_kind=tk,
            from_label=fl, to_label=tl, registry=reg,
            to_is_operator=op,
        )
        assert v.verdict == "mismatch", (fk, tk, fl, tl, op, v)


def test_only_structural_writers_carry_test_targets():
    assert "tests" in _VALID_EDGE_PREDICATES
    assert "tests" in RECORD_CARRIED_STRUCTURAL_RELS
    assert edges_mod.structural_edge_record_carrier("tests") == "record"
    assert "tests" in KNOWN_REL_TYPES
    # Structural, not operator/transfer vocabulary.
    assert "tests" not in STRUCTURAL_REL_LABELS
    assert "tests" not in edges_mod.STRUCTURAL_REPOINT_RELS
    assert "tests" not in edges_mod.SUPERSEDE_TRANSFERRED_RELS


@pytest.mark.parametrize("override", ["inference", "inverse", "downgrade", "both"])
def test_reserved_predicate_cannot_be_redefined_by_a_pack(override):
    reg = PackRegistry(default_packs_dir())
    manifest = yaml.safe_load((Path(default_packs_dir()) / "dev/manifest.yaml").read_text())
    assert reg._validate(manifest) == []
    key = "testedBy" if override == "inverse" else "tests"
    if override != "downgrade":
        manifest["ontology"]["relations"].append({
            "predicate": key, "fromKind": "dev:issue",
            "toKind": "core:statement", "mechanism": "IMPL",
        })
    if override in ("downgrade", "both"):
        rules = manifest.setdefault("extraction", {}).setdefault("enforcement", {})
        rules.setdefault("relations", {})["tests"] = "warn"

    errors = reg._validate(manifest)
    if override != "downgrade":
        assert any("ontology.relations" in e and key in e and "reserved" in e for e in errors), errors
    if override in ("downgrade", "both"):
        # The generic "not a declared predicate" error disappears when a pack
        # also declares the predicate. Require the independent reservation.
        assert any("extraction.enforcement.relations" in e and "tests" in e
                   and "reserved" in e for e in errors), errors


@pytest.mark.parametrize("spelling", ["te sts", "te\tsts", "te-sts", "tested by", "tested_by"])
def test_reserved_predicate_uses_the_writer_spelling_rules(spelling):
    reg = PackRegistry(default_packs_dir())
    manifest = yaml.safe_load((Path(default_packs_dir()) / "dev/manifest.yaml").read_text())
    manifest["ontology"]["relations"].append({
        "predicate": spelling, "fromKind": "dev:issue",
        "toKind": "core:statement", "mechanism": "IMPL",
    })
    assert any("reserved" in e and spelling in e for e in reg._validate(manifest))
    if not spelling.startswith("tested"):
        assert kind_pair_verdict(
            predicate=spelling, from_kind="dev:issue", to_kind="statement",
            from_label="Object", to_label="Point", registry=reg,
            surface="create_operator(IMPL)",
        ).verdict == "mismatch"


def test_reserved_predicate_cannot_be_a_hierarchy_or_inference_meaning():
    reg = PackRegistry(default_packs_dir())
    manifest = yaml.safe_load((Path(default_packs_dir()) / "dev/manifest.yaml").read_text())
    manifest["ontology"]["hierarchies"].append({"path": "Epic → Issue", "type": "tests"})
    manifest["ontology"]["relations"].append({
        "predicate": "tracks", "fromKind": "dev:issue", "toKind": "core:statement",
        "mechanism": "IMPL", "semantics": "tested by",
    })
    errors = reg._validate(manifest)
    assert any("ontology.hierarchies" in e and "reserved" in e and "tests" in e for e in errors)
    assert any("ontology.relations" in e and "reserved" in e and "tested by" in e for e in errors)


def test_unknown_kind_cannot_become_valid_through_pack_inheritance():
    class Registry:
        def read_filter_kinds(self, kind):
            return ["dev:unknown", "dev:unclassified"]

    registry = Registry()
    for fk, tk in (("dev:unknown", "statement"), ("WorkItem", "dev:unclassified")):
        assert kind_pair_verdict(
            predicate="tests", from_kind=fk, to_kind=tk, registry=registry,
            from_label="Object", to_label="Point",
        ).verdict == "mismatch"


def test_strict_verdict_registry_unavailable_and_severity(monkeypatch):
    import tortoise.kind_pair_binding as binding

    pair = dict(predicate="tests", from_kind="core:WorkItem", from_label="Object",
                to_kind="core:statement", to_label="Point")
    monkeypatch.setattr(binding, "resolve_kind_pair_severity", lambda *a, **k: "warn")
    for unknown in (None, "", "unknown", "unclassified", "missing:unregistered"):
        with pytest.raises(KindPairViolationError):
            binding.enforce_kind_pair(**{**pair, "to_kind": unknown})
    monkeypatch.setattr(binding, "_get_registry", lambda *a, **k: None)
    assert binding.kind_pair_verdict(**pair).verdict == "mismatch"
    with pytest.raises(KindPairViolationError):
        binding.enforce_kind_pair(**pair)
    assert binding.kind_pair_verdict(**{**pair, "predicate": "related"}).verdict == "unbound"


def test_public_sdk_round_trip_many_to_many_retry_readback_and_pack_cases(tmp_path):
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "roundtrip.db"),
                      event_log_path=str(journal))
    try:
        work, plan, experiment, stmt, stmt2 = _nodes(sdk)
        # Many-to-many: three sources -> one statement; one source -> two statements.
        for src in (work, plan, experiment):
            res = sdk.link_entities("tests", src, stmt)
            assert isinstance(res, dict) and res.get("created") is True, res
        expected = {(work, stmt), (plan, stmt), (experiment, stmt), (experiment, stmt2)}

        def check_targets():
            assert _tests_edges(sdk) == expected
            for node, direction, index in (
                (stmt, "incoming", 1), (stmt2, "incoming", 1), (experiment, "outgoing", 0),
            ):
                actual = [
                    (edge["from"], edge["to"], edge["direction"])
                    for edge in sdk.explore_connections(node, hops=1, include_content=True)
                    if edge.get("predicate") == "tests"
                ]
                assert sorted(actual) == sorted(
                    (src, tgt, direction) for src, tgt in expected if (src, tgt)[index] == node
                )

        # A second target must neither replace the first nor spread to the plan.
        for _ in range(3):
            assert sdk.link_entities("tests", experiment, stmt2)["created"] is True
            check_targets()
        # Relevant pack case: a declared subclass of core:WorkItem (dev:issue)
        # is accepted with the packs loaded.
        issue = sdk._create_object("Pack issue", "dev:issue")["id"]
        assert sdk.link_entities("tests", issue, stmt)["created"] is True
        # Core-only graph: the core pair still works.
        from tortoise.pack_state import set_graph_packs
        set_graph_packs(sdk, packs=[])
        work_core_only = sdk._create_object("Core-only work", "core:WorkItem")["id"]
        assert sdk.link_entities("tests", work_core_only, stmt)["created"] is True
        expected.update({(issue, stmt), (work_core_only, stmt)})
        check_targets()
        sdk.close()
        sdk = TortoiseSDK(str(tmp_path / "roundtrip.db"), event_log_path=str(journal))
        check_targets()
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        check_targets()

        # Neutrality: twin statements with identical support operators and
        # evidence. Only stmt receives a high-confidence `tests` source; both
        # posteriors must match (the support operators are the positive control
        # that EP actually computed and raised both above baseline).
        strong = sdk._create_point("statement", "Strong support",
                                   status="live", dedup=False)["id"]
        strong_twin = sdk._create_point("statement", "Strong twin",
                                        status="live", dedup=False)["id"]
        twin = sdk._create_point("statement", "Twin claim",
                                 status="live", dedup=False)["id"]
        sdk.link_entities("supports", strong, stmt)
        sdk.link_entities("supports", strong_twin, twin)
        for node in (stmt, twin):
            _set_evidence(sdk, node, 8.0, 2.0)         # 0.80 baseline
        for node in (strong, strong_twin):
            _set_evidence(sdk, node, 9.5, 0.5)         # 0.95 support
        high_source = sdk._create_object("High support work", "core:WorkItem")["id"]
        assert sdk.link_entities("tests", high_source, stmt)["created"] is True
        _set_evidence(sdk, high_source, 9.5, 0.5)      # 0.95
        conf = _run_ep(sdk)
        assert stmt in conf and twin in conf, conf
        assert conf[stmt] > 0.80 + 1e-3, conf
        assert conf[stmt] == pytest.approx(conf[twin], abs=1e-6), conf
    finally:
        sdk.close()


def test_wrong_endpoints_operator_missing_kind_and_operator_label_are_refused(tmp_path):
    sdk = _sdk(tmp_path)
    try:
        work, plan, experiment, stmt, _ = _nodes(sdk)
        meeting = sdk._create_event("Meeting", "meeting")
        meeting_id = meeting.get("eventId") or meeting["id"]
        hyp = sdk._create_point("hypothesis", "Legacy hypothesis",
                                status="live", dedup=False)["id"]
        statement_plan = sdk._create_point("plan", "Point plan",
                                           status="live", dedup=False)["id"]
        p1 = sdk._create_point("statement", "Support a", status="live", dedup=False)["id"]
        p2 = sdk._create_point("statement", "Support b", status="live", dedup=False)["id"]
        op_id = sdk._create_operator("IMPL", p1, [p2], promote_source=False)["id"]
        # Even an operator carrying a pointKind is refused by the explicit
        # non-operator rule.
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$id}) SET o.pointKind='statement'",
            params={"id": op_id},
        )
        with pytest.raises(ValueError, match="structural"):
            sdk.update_knowledge(op_id, label="tests")
        no_kind = "nokind-17200"
        sdk._get_proj().g.query(
            "CREATE (:Point {id:$id, content:'missing kind', status:'live'})",
            params={"id": no_kind},
        )
        refused = [
            (meeting_id, stmt),     # wrong Event kind
            (stmt, work),           # reversed endpoints
            (work, work),           # WorkItem as target
            (plan, hyp),            # legacy hypothesis-kind target
            (work, op_id),          # operator target (with pointKind set)
            (work, no_kind),        # missing target kind
            (statement_plan, stmt), # Point labelled plan is not the plan Object
        ]
        for src, tgt in refused:
            with pytest.raises(KindPairViolationError):
                sdk.link_entities("tests", src, tgt)
        # An unresolved endpoint is an ordinary no-op refusal (False), not a
        # kind-pair write.
        assert sdk.link_entities("tests", work, "missing-node")["created"] is False
        # No operator/direct label meaning (structural only).
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("IMPL", work, stmt, label="tests")
        assert _tests_edges(sdk) == set()
        # Valid experiment and plan still write.
        assert sdk.link_entities("tests", experiment, stmt)["created"] is True
        assert sdk.link_entities("tests", plan, stmt)["created"] is True
    finally:
        sdk.close()


def _append_valid_target_after(journal, work, claim):
    # A later valid record must survive even if an earlier one was rejected.
    with journal.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "DirectEdgeCreated", "id": f"{work}->{claim}:tests",
            "src": work, "tgt": claim, "edge_type": "tests",
            "source_label": "Object", "target_label": "Point",
        }) + "\n")


def test_supersession_rebuild_record_carrier_and_invalid_replay(tmp_path):
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "rebuild.db"),
                      event_log_path=str(journal))
    try:
        work, _, experiment, old_stmt, new_stmt = _nodes(sdk)
        other_work = sdk._create_object("Other work", "core:WorkItem")["id"]
        sdk.link_entities("tests", experiment, old_stmt)
        sdk.link_entities("tests", experiment, old_stmt)  # retry
        assert _tests_edges(sdk) == {(experiment, old_stmt)}
        sdk.link_entities("tests", other_work, new_stmt)
        # Full supersede (default transfers moved edges); tests stays on old.
        sdk.supersede_knowledge(old_stmt, new_stmt)
        # Explicit invalidate-only correction also leaves it on old.
        old2 = sdk._create_point("statement", "Old 2", status="live", dedup=False)["id"]
        new2 = sdk._create_point("statement", "New 2", status="live", dedup=False)["id"]
        sdk.link_entities("tests", work, old2)
        sdk.supersede_knowledge(old2, new2, transfer_edges=False)
        assert (experiment, old_stmt) in _tests_edges(sdk)
        assert (experiment, new_stmt) not in _tests_edges(sdk)
        assert (work, old2) in _tests_edges(sdk)
        assert (work, new2) not in _tests_edges(sdk)

        # Journal carries DirectEdgeCreated for tests, and the descriptor maps
        # to a relation row through the existing record projection.
        records = [json.loads(line) for line in journal.read_text().splitlines()
                   if line.strip()]
        carriers = [
            r for r in records
            if r.get("type") == "DirectEdgeCreated"
            and r.get("edge_type") == "tests"
            and r.get("src") == experiment and r.get("tgt") == old_stmt
        ]
        assert carriers, records
        assert carriers[0]["source_label"] == "Event"
        assert carriers[0]["target_label"] == "Point"
        statements = record_projection.mutations_for(
            carriers[0], org_id="o", graph_id="g",
            columns=record_projection.table_columns(),
            refused=record_projection.refused_props_names(),
        )
        relation_rows = [
            s for s in statements if "INSERT INTO public.relation" in s.sql
        ]
        assert len(relation_rows) == 1
        assert "tests" in relation_rows[0].params

        # Forged invalid tests record (operator target) must not replay.
        p1 = sdk._create_point("statement", "Replay a", status="live", dedup=False)["id"]
        p2 = sdk._create_point("statement", "Replay b", status="live", dedup=False)["id"]
        op_id = sdk._create_operator("IMPL", p1, [p2], promote_source=False)["id"]
        # Give the operator a valid statement kind in the journal too. A
        # missing-kind check cannot accidentally satisfy the operator test.
        sdk._update_point(op_id, pointKind="statement")
        with journal.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "DirectEdgeCreated",
                "id": f"{other_work}->{op_id}:tests",
                "src": other_work, "tgt": op_id, "edge_type": "tests",
                "source_label": "Object", "target_label": "Point",
            }) + "\n")

        _append_valid_target_after(journal, work, p1)
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        proj = sdk._get_proj()
        assert proj.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.pointKind, p.is_operator",
            params={"id": op_id}).result_set == [["statement", True]]
        assert proj._kind_pair_replay_stats.get("mismatch", 0) >= 1
        assert any(m["predicate"] == "tests" and "operator" in m["message"].lower()
                   for m in proj._kind_pair_replay_mismatches)
        after = _tests_edges(sdk)
        assert (work, p1) in after
        assert (other_work, new_stmt) in after
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _tests_edges(sdk) == after
        assert (experiment, old_stmt) in after
        assert (work, old2) in after
        assert (other_work, op_id) not in after
        assert (experiment, new_stmt) not in after
        assert (work, new2) not in after
        count = sdk._get_proj().g.query(
            "MATCH (a)-[r:tests]->(b) WHERE a.id=$a AND b.id=$b "
            "RETURN count(r)",
            params={"a": experiment, "b": old_stmt},
        ).result_set
        assert count == [[1]], count
    finally:
        sdk.close()


def test_cache_declined_and_mixed_batch_writes_validate_positively(
        tmp_path, monkeypatch):
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "denial.db"),
                      event_log_path=str(journal))
    denial = CacheFoldDenial(
        dimension="graph_storage", used=200, limit=100, allowance=100,
        estimated=False, detail="storage cap reached",
    )
    try:
        work, _, experiment, stmt, _ = _nodes(sdk)
        p1 = sdk._create_point("statement", "Denial a", status="live", dedup=False)["id"]
        p2 = sdk._create_point("statement", "Denial b", status="live", dedup=False)["id"]
        op_id = sdk._create_operator("IMPL", p1, [p2], promote_source=False)["id"]
        sdk._get_proj().g.query(
            "MATCH (o:Point {id:$id}) SET o.pointKind='statement'", params={"id": op_id})
        monkeypatch.setattr(sdk_mod, "_published_cache_fold_denial", lambda: denial)
        # Cache-declined valid write succeeds and journals the edge.
        assert sdk.link_entities("tests", work, stmt)["created"] is True
        for src, tgt in ((work, op_id), (stmt, work), (experiment, op_id)):
            with pytest.raises(KindPairViolationError):
                sdk.link_entities("tests", src, tgt)
        events = [
            json.loads(line) for line in journal.read_text().splitlines()
            if line.strip()
        ]
        bad = [
            e for e in events
            if e.get("type") == "DirectEdgeCreated"
            and e.get("edge_type") == "tests"
            and e.get("tgt") == op_id
        ]
        assert bad == []
        valid = [
            e for e in events
            if e.get("type") == "DirectEdgeCreated"
            and e.get("edge_type") == "tests"
            and e.get("src") == work and e.get("tgt") == stmt
        ]
        assert len(valid) == 1
        monkeypatch.undo()

        # Mixed batch: invalid connection is refused even beside a valid one.
        bundle = {
            "entities": [
                {"type": "object", "name": "Batch work", "objectKind": "core:WorkItem",
                 "ref": "bw"},
                {"type": "object", "name": "Batch Meeting", "objectKind": "core:goal",
                 "ref": "bm"},
            ],
            "points": [
                {"kind": "statement", "content": "Batch claim", "ref": "bc"},
            ],
            "connections": [
                {"from": "bw", "to": "bc", "relation": "tests"},
                {"from": "bm", "to": "bc", "relation": "tests"},
            ],
        }
        with pytest.raises(KindPairViolationError):
            sdk.write_knowledge_batch(bundle)
        rows = sdk._get_proj().g.query(
            "MATCH (a)-[r:tests]->(b) WHERE b.content = 'Batch claim' "
            "RETURN a.name, b.content"
        ).result_set
        # Only the valid connection may have landed; the invalid meeting source
        # never does.
        assert all(name != "Batch Meeting" for name, _ in rows), rows
    finally:
        sdk.close()


@pytest.mark.parametrize("predicate", ["supports", "refutes"])
def test_investigating_a_sourced_claim_is_neutral_until_a_finding(tmp_path, predicate, monkeypatch):
    monkeypatch.setenv("TORTOISE_EP_RECENCY_DECAY", "1")  # isolate link effects from elapsed time
    sdk = _sdk(tmp_path)
    try:
        url = "https://tests17200.test/source"
        sdk.register_source(url, "web", documentKind="page")
        sdk.manage_source_trust(url, tier="T1")
        claim = sdk._create_point(
            "statement", "Repeat use requires shared access",
            extractedFrom=url, status="live", dedup=False,
        )["id"]
        work = sdk._create_object("Review shared access", "core:WorkItem")["id"]
        observation = sdk._create_point(
            "statement", "Observed a repeat visit", status="live", dedup=False,
        )["id"]
        _set_evidence(sdk, observation, 9.5, 0.5)

        def trust():
            # Force independent derivations. A cache hit can hide a changed input.
            sdk._clear_reliability_cache(url)
            result = sdk._get_source_reliability(url)
            assert result["cache"] == "recomputed"
            components = result["components"]
            assert components["tier"] == "T1"
            derived = sdk._derive_source_inheritance(
                recompute_interval=0, point_ids=[claim])[0]
            alpha, beta = derived[claim]
            assert alpha > beta > 0
            assert result["reliability"] == pytest.approx(alpha / (alpha + beta))
            return result["reliability"], components, derived[claim]

        before = trust()
        sdk.link_entities("tests", work, claim)
        assert (work, claim) in _tests_edges(sdk)
        assert trust() == before
        _set_evidence(sdk, claim, 6.0, 4.0)
        sdk.link_entities(predicate, observation, claim, operator=True, direction="->")
        confidence = _run_ep(sdk)[claim]
        if predicate == "supports":
            assert confidence > 0.60
        else:
            assert confidence < 0.60
        # A real change to the source must be visible to the same reliability read.
        sdk.manage_source_trust(url, tier="T2")
        changed = sdk._get_source_reliability(url)
        assert changed["components"]["tier"] == "T2"
        assert changed["reliability"] < before[0]
    finally:
        sdk.close()


def test_pack_unavailable_on_replay_preserves_history_and_reports_mismatch(
        tmp_path, monkeypatch):
    import tortoise.kind_pair_binding as binding

    sdk = _sdk(tmp_path, journal=True)
    try:
        _, _, _, claim, _ = _nodes(sdk)
        work = sdk._create_object("Pilot issue", "dev:issue")["id"]
        assert sdk.link_entities("tests", work, claim)["created"]
        proj = sdk._get_proj()
        monkeypatch.setattr(binding, "_get_registry", lambda *a, **k: None)
        for _ in range(2):
            proj._kind_pair_replay_stats.clear()
            proj._kind_pair_replay_mismatches.clear()
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert _tests_edges(sdk) == {(work, claim)}
            assert proj._kind_pair_replay_stats.get("mismatch", 0) >= 1
            assert any(m["predicate"] == "tests" for m in proj._kind_pair_replay_mismatches)
    finally:
        sdk.close()


@pytest.mark.parametrize(
    ("case", "kinds", "preserve"),
    [
        ("point_source", ("statement", "statement"), False),
        ("object_target", ("WorkItem", "plan"), False),
        ("historical_kind", ("Project", "statement"), True),
        ("legacy_operator", ("WorkItem", "statement"), False),
        ("flag_only", ("WorkItem", "statement"), False),
    ],
)
def test_replay_distinguishes_malformed_layers_from_changed_kinds(
        tmp_path, case, kinds, preserve):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, plan, _, claim, other = _nodes(sdk)
        project = sdk._create_object("Archived project", "core:Project")["id"]
        assert sdk.link_entities("tests", work, claim)["created"]
        if case == "legacy_operator":
            legacy = sdk._create_point("statement", "Old operator", status="live",
                                       op_type="IMPL", dedup=False)["id"]
            assert sdk._resolve_entity_in_record(legacy)[0]["properties"]["op_type"] == "IMPL"
        else:
            legacy = other
        src, tgt = {
            "legacy_operator": (work, legacy),
            "flag_only": (work, "flag-only"),
            "point_source": (other, claim),
            "object_target": (work, plan),
            "historical_kind": (project, claim),
        }[case]
        # Plausible labels in a record cannot override actual node layers.
        journal = tmp_path / "journal.jsonl"
        with journal.open("a", encoding="utf-8") as fh:
            if case == "flag_only":
                fh.write(json.dumps({
                    "type": "PointAdded", "id": tgt, "point": {
                        "id": tgt, "content": "Legacy", "pointKind": "statement", "is_operator": True},
                }) + "\n")
            fh.write(json.dumps({
                "type": "DirectEdgeCreated", "id": f"{src}->{tgt}:tests",
                "src": src, "tgt": tgt, "edge_type": "tests",
                "source_label": "Object", "target_label": "Point",
            }) + "\n")
        _append_valid_target_after(journal, plan, other)
        original = journal.read_bytes()
        expected = {(work, claim), (plan, other)}
        if preserve:
            expected.add((src, tgt))
        proj = sdk._get_proj()
        for _ in range(2):
            proj._kind_pair_replay_stats.clear()
            proj._kind_pair_replay_mismatches.clear()
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert journal.read_bytes() == original
            assert proj._kind_pair_replay_stats.get("mismatch", 0) == 1
            diagnostics = [
                (m["from_kind"].split(":")[-1], m["to_kind"].split(":")[-1])
                for m in proj._kind_pair_replay_mismatches
                if m["predicate"] == "tests" and m["surface"] == "DirectEdgeCreated.replay"
            ]
            assert diagnostics == [kinds]
            assert _tests_edges(sdk) == expected
    finally:
        sdk.close()


def test_record_view_rejects_malformed_test_targets_even_without_sql(tmp_path):
    """A pre-existing row or a supplied view bypasses the current SQL writer."""
    from tortoise import cache_projection as cp

    labels = {"work": "Object", "old": "Object", "run": "Event",
              "claim": "Point", "other": "Point", "op": "Point", "legacy": "Point"}
    nodes = (
        cp.node_from_row("Object", {"id": "work", "object_kind": "core:WorkItem"}),
        cp.node_from_row("Object", {"id": "old", "object_kind": "core:Project"}),
        cp.node_from_row("Event", {"id": "run", "event_kind": "experiment"}),
        cp.node_from_row("Point", {"id": "claim", "point_kind": "statement"}),
        cp.node_from_row("Point", {"id": "other", "point_kind": "statement"}),
        cp.node_from_row("Point", {"id": "legacy", "point_kind": "statement",
                                   "op_type": "IMPL"}),
        cp.node_from_row("Point", {"id": "op", "point_kind": "statement",
                                   "is_operator": True, "op_type": "IMPL"}),
    )
    expected = {("work", "claim"), ("run", "claim"), ("old", "claim")}
    pairs = [("work", "op"), ("work", "legacy"), ("other", "claim"), ("work", "old"), *sorted(expected)]
    rels = tuple(cp.relation_from_row({
        "rel_type": "tests", "src_label": labels[src], "src_key": src,
        "tgt_label": labels[tgt], "tgt_key": tgt,
    }) for src, tgt in pairs)
    duplicate = cp.relation_from_row({
        "rel_type": "tests", "src_label": "Object", "src_key": "work",
        "tgt_label": "Point", "tgt_key": "claim", "idx": 1,
    })
    view = cp.RecordView(nodes=nodes, relations=(*rels, duplicate), skos_relations=({
        "rel_type": "tests", "src_label": "Object", "src_key": "work",
        "tgt_label": "Concept", "tgt_key": "term",
    },))
    sdk = _sdk(tmp_path)
    try:
        proj = sdk._get_proj()
        for _ in range(2):
            report = proj.rebuild_from_record(view, confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (p:Point {id:'op'}) RETURN p.pointKind, p.is_operator"
            ).result_set == [["statement", True]]
            assert _tests_edges(sdk) == expected
            assert report["relations_written"] == len(expected)
            assert report["relations_selected"] == len(expected)
    finally:
        sdk.close()


@pytest.mark.parametrize("mechanism", ["IMPL", "NAND"])
@pytest.mark.parametrize("source_label", ["Point", "Object"])
def test_old_user_label_tests_does_not_retype_or_remove_an_inference(tmp_path, mechanism, source_label):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, plan, _, src, tgt = _nodes(sdk)
        if source_label == "Object":
            src = plan
        journal = tmp_path / "journal.jsonl"
        with journal.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "DirectEdgeCreated", "id": f"{src}->{tgt}:{mechanism}",
                "edge_type": mechanism, "label": "tests", "direction": "->",
                "source_label": source_label, "target_label": "Point",
                "src": src, "tgt": tgt,
            }) + "\n")
        _append_valid_target_after(journal, work, tgt)
        proj = sdk._get_proj()
        for _ in range(2):
            proj._kind_pair_replay_stats.clear()
            proj._kind_pair_replay_mismatches.clear()
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert _tests_edges(sdk) == {(work, tgt)}
            assert proj.g.ro_query(
                f"MATCH (a:{source_label})-[r:{mechanism}]->(b:Point) RETURN a.id,b.id,r.label"
            ).result_set == [[src, tgt, "tests"]]
            assert proj._kind_pair_replay_stats.get("mismatch") == 1
            assert [m["predicate"] for m in proj._kind_pair_replay_mismatches] == ["tests"]
    finally:
        sdk.close()


def test_intent_requires_explicit_choice_and_cannot_be_an_inference(tmp_path):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, plan, run, claim, _ = _nodes(sdk)
        for source in (work, plan, run):
            with pytest.raises(ValueError, match="explicit"):
                sdk.link_entities("", source, claim)
        for mechanism in ("IMPL", "NAND", "coherence"):
            with pytest.raises(KindPairViolationError):
                sdk.link_entities(mechanism, work, claim, label="tests", operator=True)
        assert not _tests_edges(sdk)
        assert not any(json.loads(line).get("edge_type") == "tests"
                       for line in (tmp_path / "journal.jsonl").read_text().splitlines())
    finally:
        sdk.close()


@pytest.mark.parametrize("declined", [False, True])
def test_only_the_actual_layer_kind_identifies_test_endpoints(tmp_path, monkeypatch, declined):
    sdk = _sdk(tmp_path, journal=True)
    try:
        project = sdk._create_object("Archive", "core:Project", pointKind="plan")["id"]
        work = sdk._create_object("Work", "core:WorkItem", pointKind="other")["id"]
        claim = sdk._create_point("statement", "A claim", status="live", dedup=False)["id"]
        legacy = sdk._create_point("statement", "Hybrid", status="live",
                                   op_type="IMPL", dedup=False)["id"]
        if declined:
            denial = CacheFoldDenial(
                dimension="graph_storage", used=200, limit=100, allowance=100,
                estimated=False, detail="storage cap reached",
            )
            monkeypatch.setattr(sdk_mod, "_published_cache_fold_denial", lambda: denial)
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", project, claim)
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", work, legacy)
        assert sdk.link_entities("tests", work, claim)["created"]
        proj = sdk._get_proj()
        proj._kind_pair_replay_mismatches.clear()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _tests_edges(sdk) == {(work, claim)}
        assert not [m for m in proj._kind_pair_replay_mismatches if m["predicate"] == "tests"]
        monkeypatch.undo()
        assert proj.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.is_operator, p.op_type",
            params={"id": legacy}).result_set == [[False, "IMPL"]]
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", work, legacy)
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _tests_edges(sdk) == {(work, claim)}
    finally:
        sdk.close()


def test_repoint_cannot_move_or_create_test_targets(tmp_path):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, plan, _, claim, other = _nodes(sdk)
        journal = tmp_path / "journal.jsonl"
        with journal.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "DirectEdgeRepoint", "edge_type": "tests",
                                 "src": work, "tgt": other, "attrs": {}}) + "\n")
        _append_valid_target_after(journal, plan, claim)
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _tests_edges(sdk) == {(plan, claim)}
    finally:
        sdk.close()


def test_batch_cannot_silently_drop_a_second_target(tmp_path):
    from tortoise.exceptions import BundleValidationError

    sdk = _sdk(tmp_path, journal=True)
    try:
        work, _, _, claim, other = _nodes(sdk)
        with pytest.raises(BundleValidationError, match="one target"):
            sdk.write_knowledge_batch({"connections": [
                {"from": work, "to": [claim, other], "relation": "tests"}]})
        assert not _tests_edges(sdk)
        sdk.write_knowledge_batch({"connections": [
            {"from": work, "to": target, "relation": "tests"} for target in (claim, other)]})
        assert _tests_edges(sdk) == {(work, claim), (work, other)}
    finally:
        sdk.close()


def test_automatic_dispatch_never_offers_test_intent():
    from tortoise.connection_dispatch import admissible_predicates

    for source in ("core:WorkItem", "core:plan", "core:experiment"):
        for pair in [(source, "core:statement"), ("core:statement", source)]:
            assert "tests" not in {row["predicate"] for row in admissible_predicates(*pair)}


def test_declined_write_validates_the_current_record_kind(tmp_path, monkeypatch):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, _, _, claim, _ = _nodes(sdk)
        denial = CacheFoldDenial(
            dimension="graph_storage", used=200, limit=100, allowance=100,
            estimated=False, detail="storage cap reached",
        )
        monkeypatch.setattr(sdk_mod, "_published_cache_fold_denial", lambda: denial)
        sdk._update_point(claim, pointKind="observation")
        assert sdk._get_proj().g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.pointKind",
            params={"id": claim}).result_set == [["statement"]]
        assert sdk._resolve_entity_in_record(claim)[0]["properties"]["pointKind"] == "observation"
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", work, claim)
        # Lifting the cap does not refresh the cache.
        monkeypatch.undo()
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", work, claim)
        with pytest.raises(KindPairViolationError):
            sdk.write_knowledge_batch({"connections": [
                {"from": work, "to": claim, "relation": "tests"}]})
        sdk._update_point(claim, pointKind="statement")
        assert sdk.link_entities("tests", work, claim)["created"]
    finally:
        sdk.close()


def test_capture_cannot_invent_test_intent():
    from tortoise.extractor_v2 import _assemble_relations

    warnings = []
    kept, dropped = _assemble_relations(
        {"relations": [{"src": "Pilot", "dst": "Claim", "predicate": "Tests"}]},
        [{"name": "Pilot", "kind": "core:WorkItem"}, {"name": "Claim", "kind": "core:statement"}],
        warnings)
    assert kept == [] and dropped == 1
    assert any("explicit" in w for w in warnings)


@pytest.mark.parametrize(("flat", "identity"), [
    ({"op_type": "IMPL"}, (False, "IMPL")),
    ({"is_operator": True}, (True, None)),
    ({}, (False, None)),
])
def test_flat_promotion_agrees_with_rebuilt_target_identity(tmp_path, flat, identity):
    from tortoise.consistency import _fold_journal

    sdk = _sdk(tmp_path, journal=True)
    try:
        pid = sdk._create_point("statement", "Draft", status="draft", dedup=False)["id"]
        path = tmp_path / "journal.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "PointPromoted", "id": pid, "point": {
                    "id": pid, "content": "Draft", "pointKind": "statement",
                    "status": "live", **flat},
            }) + "\n")
        proj = sdk._get_proj()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        row = proj.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.is_operator, p.op_type",
            params={"id": pid}).result_set
        assert row == [list(identity)]
        expected = _fold_journal([json.loads(line) for line in path.read_text().splitlines()])[pid]
        assert (expected["is_operator"], expected["op_type"]) == identity
    finally:
        sdk.close()


def test_nested_snapshot_preserves_operator_identity_under_denial(tmp_path, monkeypatch):
    sdk = _sdk(tmp_path, journal=True)
    try:
        work, *_ = _nodes(sdk)
        with (tmp_path / "journal.jsonl").open("a") as journal:
            for kind, key, flags in (
                ("OperatorAdded", "nested", {}),
                ("PointAdded", "mitigation", {}),
                ("PointAdded", "mitigation", {"is_operator": False}),
                ("PointAdded", "plain", {}),
                ("PointAdded", "plain", {"operator": None}),
            ):
                point = {"id": key, "pointKind": "statement", "content": key,
                         "operator": {"op_type": "IMPL", "inputs": []}, **flags}
                print(json.dumps({"type": kind, "id": key, "point": point}), file=journal)
        proj = sdk._get_proj()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert proj.g.ro_query(
            "MATCH (p:Point) WHERE p.id IN ['nested','mitigation','plain'] "
            "RETURN p.id, p.is_operator, p.op_type ORDER BY p.id"
        ).result_set == [["mitigation", False, None], ["nested", True, "IMPL"], ["plain", False, None]]
        denial = CacheFoldDenial(
            dimension="graph_storage", used=200, limit=100, allowance=100,
            estimated=False, detail="storage cap reached",
        )
        monkeypatch.setattr(sdk_mod, "_published_cache_fold_denial", lambda: denial)
        assert sdk.link_entities("tests", work, "mitigation")["created"]
        assert sdk.link_entities("tests", work, "plain")["created"]
        with pytest.raises(KindPairViolationError):
            sdk.link_entities("tests", work, "nested")
        with pytest.raises(ValueError, match="structural"):
            sdk.update_knowledge("nested", label="tests")
        monkeypatch.undo()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _tests_edges(sdk) == {(work, "mitigation"), (work, "plain")}
    finally:
        sdk.close()


def test_no_record_backend_reports_cache_quota_failure(tmp_path, monkeypatch):
    from tortoise.quota import QuotaExceededError

    sdk = _sdk(tmp_path)
    try:
        assert sdk._get_event_log() is None
        work, _, _, claim, _ = _nodes(sdk)
        denial = CacheFoldDenial(
            dimension="graph_storage", used=200, limit=100, allowance=100,
            estimated=False, detail="storage cap reached",
        )
        monkeypatch.setattr(sdk_mod, "_published_cache_fold_denial", lambda: denial)
        with pytest.raises(QuotaExceededError):
            sdk.link_entities("tests", work, claim)
        assert not _tests_edges(sdk)
    finally:
        sdk.close()
