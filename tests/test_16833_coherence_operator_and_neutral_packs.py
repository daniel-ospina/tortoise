"""#16833 / #16956 (D3.3b-A) / #12067 — `coherence` operator carriage and neutral packs.

End-to-end verification across the SDK, MCP door, `relation_write`, `TortoiseEP`,
and `PackRegistry`:

  1. `#16833`: `sdk.link_entities("coherence"|"COHERENCE", a, b)` and MCP
     `tortoise_link_entities("coherence"|"COHERENCE", a, [b])` mint a
     `coherence` operator Point (`op_type="coherence"`, `direction="->"`) and
     refuse `operator=False`.
  2. `D3.3b-A` `serves`: `sdk.link_entities("serves", provider, consumer)` and
     `apply_relation_edges` mint real mitigable `coherence` operators (`->`).
     In `TortoiseEP`, provider >= 50% (including >80%) is neutral (never
     raises consumer above baseline), provider < 50% pulls consumer down, and
     `sdk._mitigate_operator(..., charge="decrease", magnitude="strong")` damps
     the downside pull so consumer recovers toward baseline.
  3. `D3.3b-A` `realises`: stays a plain structural `:realises` edge with no
     operator Point and zero EP propagation regardless of source confidence.
  4. Pack validator & `list_relations()`: neutral structural rows may omit
     `mechanism` (leaving the key absent in `list_relations()` and silent in
     `declared_mechanisms()`), non-structural Layer-3 neutral verbs without
     `declarationOnly: true` fail validation, epistemic rows missing `mechanism`
     fail validation, and `mechanism: coherence` validates on both
     `ontology.relations[]` and `extraction.relationTemplates[]` and dispatches
     `gatedBy` to a `coherence` operator via `_declared_verb_plan`.
"""
from __future__ import annotations

import logging

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import mcp_server as ms
from tortoise.ep import TortoiseEP
from tortoise.pack_registry import (
    CARRIABLE_PACK_MECHANISMS,
    PackRegistry,
    declared_mechanisms,
)
from tortoise.relation_write import RELATION_OPERATOR, apply_relation_edges
from tortoise.sdk import TortoiseSDK


def _on_fold(**props):
    """Only update_point unfolds this second layer after a dedup hit.

    A top-level or singly nested pointKind now selects the lookup itself
    (#17669). Migration fixtures need to change kind after selecting a holder.
    """
    return {"props": {"props": props}}


def _set_evidence(sdk: TortoiseSDK, node_id: str, alpha: float, beta: float) -> None:
    sdk._get_proj().g.query(
        "MATCH (n {id:$id}) SET n.ep_alpha=$al, n.ep_beta=$be, n.baseline_set=true",
        params={"id": node_id, "al": alpha, "be": beta},
    )


def _run_ep(sdk: TortoiseSDK) -> dict[str, float]:
    proj = sdk._get_proj()
    op_ids = [
        r[0]
        for r in proj.g.query(
            "MATCH (o:Point) WHERE o.is_operator = true RETURN o.id"
        ).result_set
    ]
    ev = {
        r[0]: (r[1], r[2])
        for r in proj.g.query(
            "MATCH (n) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
            "RETURN n.id, n.ep_alpha, n.ep_beta"
        ).result_set
    }
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-3, evidence=ev)
    if op_ids:
        ep.run(op_ids, max_hops=2)
    return {
        r[0]: r[1]
        for r in proj.g.query(
            "MATCH (n) WHERE n.id IS NOT NULL AND n.confidence IS NOT NULL "
            "RETURN n.id, n.confidence"
        ).result_set
    }


def _op_row(sdk: TortoiseSDK, src_id: str, dst_id: str) -> list:
    return sdk._get_proj().g.query(
        "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b) "
        "WHERE a.id = $s AND b.id = $d "
        "RETURN op.id, op.op_type, op.label, op.direction, op.direction_basis",
        params={"s": src_id, "d": dst_id},
    ).result_set


def test_16833_link_entities_coherence_sdk_and_mcp(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        for spelling, op_flag in (
            ("coherence", None),
            ("COHERENCE", None),
            ("coherence", True),
            ("COHERENCE", True),
        ):
            a = sdk._create_point("statement", f"cond {spelling} {op_flag}", dedup=False)["id"]
            b = sdk._create_point("statement", f"dep {spelling} {op_flag}", dedup=False)["id"]
            res = sdk.link_entities(spelling, a, b, operator=op_flag)
            assert isinstance(res, dict) and res.get("id"), (spelling, op_flag, res)
            rows = _op_row(sdk, a, b)
            assert len(rows) == 1, rows
            assert rows[0][1] == "coherence"
            assert rows[0][3] == "->"

        x = sdk._create_point("statement", "cond false", dedup=False)["id"]
        y = sdk._create_point("statement", "dep false", dedup=False)["id"]
        with pytest.raises(ValueError, match="coherence"):
            sdk.link_entities("coherence", x, y, operator=False)
    finally:
        sdk.close()

    sdk_mcp = sdk_factory()
    token = ms._transport_mode.set("stdio")
    monkeypatch.setattr(ms, "_is_dev_mode", lambda: True)
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk_mcp)
    try:
        for spelling in ("coherence", "COHERENCE"):
            for target_kind in ("scalar", "list"):
                a = sdk_mcp._create_point(
                    "statement", f"mcp cond {spelling} {target_kind}", dedup=False
                )["id"]
                b = sdk_mcp._create_point(
                    "statement", f"mcp dep {spelling} {target_kind}", dedup=False
                )["id"]
                target = b if target_kind == "scalar" else [b]
                out = ms.tortoise_link_entities(spelling, a, target)
                assert isinstance(out, dict) and out.get("id"), (spelling, target_kind, out)
                rows = _op_row(sdk_mcp, a, b)
                assert len(rows) == 1, (spelling, target_kind, rows)
                assert rows[0][1] == "coherence"
                assert rows[0][3] == "->"

        mx = sdk_mcp._create_point("statement", "mcp cond false", dedup=False)["id"]
        my = sdk_mcp._create_point("statement", "mcp dep false", dedup=False)["id"]
        refused = ms.tortoise_link_entities("coherence", mx, my, operator=False)
        assert isinstance(refused, ms._SafeError), refused
        assert "coherence" in str(refused.get("error", "")), refused
    finally:
        ms._transport_mode.reset(token)
        sdk_mcp.close()


def test_serves_coherence_ep_downside_only_and_mitigable(sdk_factory):
    # 1. Neutral at >=50% (including >80%)
    sdk_hi = sdk_factory()
    try:
        p_def = sdk_hi._create_object("Prov Def", "product-strategy:component")["id"]
        c_def = sdk_hi._create_object("Cons Def", "product-strategy:component")["id"]
        p_hi = sdk_hi._create_object("Prov Hi", "product-strategy:component")["id"]
        c_hi = sdk_hi._create_object("Cons Hi", "product-strategy:component")["id"]

        op_def = sdk_hi.link_entities("serves", p_def, c_def)
        assert op_def.get("id")
        rows_def = _op_row(sdk_hi, p_def, c_def)
        assert rows_def and rows_def[0][1:] == ["coherence", "serves", "->", "semantics"], rows_def

        sdk_hi.link_entities("serves", p_hi, c_hi)
        _set_evidence(sdk_hi, p_def, 5.0, 5.0)    # 0.50
        _set_evidence(sdk_hi, c_def, 5.0, 5.0)    # 0.50
        _set_evidence(sdk_hi, p_hi, 9.0, 1.0)     # 0.90
        _set_evidence(sdk_hi, c_hi, 5.0, 5.0)     # 0.50

        conf_hi = _run_ep(sdk_hi)
        assert conf_hi[c_def] == pytest.approx(0.5, abs=1e-3), conf_hi
        assert conf_hi[c_hi] <= 0.5 + 1e-3, conf_hi
    finally:
        sdk_hi.close()

    # 2. Downside propagation when provider < 50%, damped by mitigate_operator
    sdk_lo = sdk_factory()
    try:
        p_lo = sdk_lo._create_object("Prov Lo", "product-strategy:component")["id"]
        c_lo = sdk_lo._create_object("Cons Lo", "product-strategy:component")["id"]
        op_lo = sdk_lo.link_entities("serves", p_lo, c_lo)
        op_id = op_lo["id"]
        _set_evidence(sdk_lo, p_lo, 0.5, 9.5)     # 0.05
        _set_evidence(sdk_lo, c_lo, 9.0, 1.0)     # 0.90

        conf_unmit = _run_ep(sdk_lo)
        assert conf_unmit[c_lo] < 0.90 - 1e-2, (
            f"weakened provider must pull consumer down from 0.90 baseline: {conf_unmit}"
        )

        sdk_lo._mitigate_operator(
            op_id, "Fallback queue buffers provider outage",
            charge="decrease", magnitude="strong",
        )
        conf_mit = _run_ep(sdk_lo)
        assert conf_mit[c_lo] > conf_unmit[c_lo] + 1e-3, (
            f"mitigation must damp downside pull: unmit={conf_unmit[c_lo]}, mit={conf_mit[c_lo]}"
        )
    finally:
        sdk_lo.close()

    # 3. apply_relation_edges mints coherence operators and returns operator_id
    sdk_rec = sdk_factory()
    try:
        prov = sdk_rec._create_object("Auth Service", "product-strategy:component")["id"]
        cons = sdk_rec._create_object("API Gateway", "product-strategy:component")["id"]
        tranche = sdk_rec._create_object("Tranche A", "venture:tranche")["id"]
        cond = sdk_rec._create_object("Audit Passed", "venture:condition")["id"]
        idx = {
            "Auth Service": [(prov, "product-strategy:component")],
            "API Gateway": [(cons, "product-strategy:component")],
            "Tranche A": [(tranche, "venture:tranche")],
            "Audit Passed": [(cond, "venture:condition")],
        }
        receipt = apply_relation_edges(
            sdk_rec,
            [
                {"src": "Auth Service", "dst": "API Gateway", "predicate": "serves"},
                {"src": "Tranche A", "dst": "Audit Passed", "predicate": "gatedBy"},
            ],
            idx,
        )
        assert receipt["written"] == 2 and receipt["dropped"] == 0, receipt
        for row in receipt["edges"]:
            assert row["write_path"] == RELATION_OPERATOR, row
            assert row["predicate"] == "coherence", row
            assert row.get("operator_id"), row
        assert _op_row(sdk_rec, prov, cons)[0][1:3] == ["coherence", "serves"]
        assert _op_row(sdk_rec, tranche, cond)[0][1:3] == ["coherence", "gatedBy"]

        # Direct sdk.link_entities on pack-declared coherence verb (`gatedBy`)
        tranche2 = sdk_rec._create_object("Tranche B", "venture:tranche")["id"]
        cond2 = sdk_rec._create_object("Board Signoff", "venture:condition")["id"]
        gated = sdk_rec.link_entities("gatedBy", tranche2, cond2)
        assert gated.get("id") and gated["relation_write"]["mechanism"] == "coherence", gated
        assert gated["relation_write"]["path"] == "create_operator", gated
        assert _op_row(sdk_rec, tranche2, cond2)[0][1:3] == ["coherence", "gatedBy"]
    finally:
        sdk_rec.close()


def test_realises_stays_structural_and_ep_neutral(sdk_factory):
    sdk = sdk_factory()
    try:
        feat_lo = sdk._create_object("Feat Lo", "product-strategy:feature")["id"]
        cap_lo = sdk._create_object("Cap Lo", "product-strategy:capability")["id"]
        feat_hi = sdk._create_object("Feat Hi", "product-strategy:feature")["id"]
        cap_hi = sdk._create_object("Cap Hi", "product-strategy:capability")["id"]

        sdk.link_entities("realises", feat_lo, cap_lo)
        idx = {
            "Feat Hi": [(feat_hi, "product-strategy:feature")],
            "Cap Hi": [(cap_hi, "product-strategy:capability")],
        }
        receipt = apply_relation_edges(
            sdk,
            [{"src": "Feat Hi", "dst": "Cap Hi", "predicate": "realises"}],
            idx,
        )
        assert receipt["written"] == 1 and receipt["dropped"] == 0, receipt
        assert receipt["edges"][0]["write_path"] == "structural", receipt

        g = sdk._get_proj().g
        ops = g.query(
            "MATCH (o:Point) WHERE o.is_operator = true RETURN count(o)"
        ).result_set[0][0]
        assert ops == 0, f"realises must not mint an operator Point: {ops}"
        edges = g.query(
            "MATCH (a)-[:realises]->(b) WHERE a.id IN [$f1, $f2] RETURN a.id, b.id",
            params={"f1": feat_lo, "f2": feat_hi},
        ).result_set
        assert {tuple(r) for r in edges} == {(feat_lo, cap_lo), (feat_hi, cap_hi)}

        _set_evidence(sdk, feat_lo, 0.5, 9.5)  # 0.05
        _set_evidence(sdk, cap_lo, 8.0, 2.0)   # 0.80
        _set_evidence(sdk, feat_hi, 9.5, 0.5)  # 0.95
        _set_evidence(sdk, cap_hi, 5.0, 5.0)   # 0.50

        conf = _run_ep(sdk)
        assert conf.get(cap_lo, 0.8) == pytest.approx(0.8, abs=1e-9), conf
        assert conf.get(cap_hi, 0.5) == pytest.approx(0.5, abs=1e-9), conf
    finally:
        sdk.close()


def test_pack_validator_and_list_relations_neutral_and_coherence(tmp_path, caplog):
    assert frozenset({"IMPL", "NAND", "coherence"}) == CARRIABLE_PACK_MECHANISMS
    validator = PackRegistry("/tmp/nonexistent")

    # 1. Neutral structural predicates may omit `mechanism`
    for pred in ("realises", "ownedBy", "related", "managedBy", "authoredBy", "participatesIn"):
        errs = validator._validate({
            "namespace": "acme", "name": "Acme",
            "ontology": {
                "extends": "core",
                "objectKinds": ["a", "b"],
                "relations": [{
                    "predicate": pred,
                    "semantics": pred,
                    "fromKind": "acme:a",
                    "toKind": "acme:b",
                }],
            },
        })
        assert errs == [], (pred, errs)

    # 2. Non-structural Layer-3 neutral verb omitting `mechanism` fails unless declarationOnly
    l3_errs = validator._validate({
        "namespace": "acme", "name": "Acme",
        "ontology": {
            "extends": "core",
            "objectKinds": ["a", "b"],
            "relations": [{
                "predicate": "customNeutral",
                "semantics": "related",
                "fromKind": "acme:a",
                "toKind": "acme:b",
            }],
        },
    })
    assert any("non-structural Layer-3" in e for e in l3_errs), l3_errs

    decl_only_errs = validator._validate({
        "namespace": "acme", "name": "Acme",
        "ontology": {
            "extends": "core",
            "objectKinds": ["a", "b"],
            "relations": [{
                "predicate": "customView",
                "semantics": "related",
                "fromKind": "acme:a",
                "toKind": "acme:b",
                "declarationOnly": True,
                "declarationOnlyReason": "read-only view",
            }],
        },
    })
    assert decl_only_errs == [], decl_only_errs

    # 3. Epistemic semantics omitting `mechanism` fails
    for ep_sem in ("supports", "serves", "dependsOn", "hasPart"):
        ep_errs = validator._validate({
            "namespace": "acme", "name": "Acme",
            "ontology": {
                "extends": "core",
                "objectKinds": ["a", "b"],
                "relations": [{
                    "predicate": ep_sem,
                    "semantics": ep_sem,
                    "fromKind": "acme:a",
                    "toKind": "acme:b",
                }],
            },
        })
        assert any("mechanism is required" in e for e in ep_errs), (ep_sem, ep_errs)

    # 4. `mechanism: coherence` validates on both ontology.relations[] and relationTemplates[]
    tpl_errs = validator._validate({
        "namespace": "acme", "name": "Acme",
        "ontology": {
            "extends": "core",
            "objectKinds": ["a", "b"],
            "relations": [{
                "predicate": "reliesOn",
                "semantics": "dependsOn",
                "mechanism": "coherence",
                "fromKind": "acme:a",
                "toKind": "acme:b",
            }],
        },
        "extraction": {
            "relationTemplates": [{
                "predicate": "reliesOn",
                "mechanism": "coherence",
                "fromKind": "acme:a",
                "toKind": "acme:b",
            }],
        },
    })
    assert tpl_errs == [], tpl_errs

    # 5. list_relations() omits `"mechanism"` when absent in YAML, keeping declared_mechanisms silent
    pack_dir = tmp_path / "acme"
    pack_dir.mkdir()
    (pack_dir / "manifest.yaml").write_text(
        "namespace: acme\n"
        "name: Acme\n"
        "version: '0.1.0'\n"
        "tier: free\n"
        "ontology:\n"
        "  extends: core\n"
        "  objectKinds:\n"
        "  - a\n"
        "  - b\n"
        "  relations:\n"
        "  - predicate: realises\n"
        "    semantics: realises\n"
        "    fromKind: acme:a\n"
        "    toKind: acme:b\n",
        encoding="utf-8",
    )
    reg = PackRegistry(tmp_path)
    assert reg.load_all() == 1, reg.errors
    acme_rows = [r for r in reg.list_relations() if r["pack"] == "acme"]
    assert len(acme_rows) == 1
    assert "mechanism" not in acme_rows[0], acme_rows[0]
    with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
        assert declared_mechanisms(label="realises", registry=reg) == []
    assert "NoneType" not in caplog.text, caplog.text


def test_apply_relation_edges_operator_idempotence_and_jsonl_reuse(sdk_factory, tmp_path, monkeypatch):
    """Codex F1: re-finalising serves/gatedBy reuses the live operator; outdated is replaced; JSONL record-only is reused."""
    import json

    sdk = sdk_factory()
    try:
        prov = sdk._create_object("Idem Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Idem Cons", "product-strategy:component")["id"]
        tranche = sdk._create_object("Idem Tranche", "venture:tranche")["id"]
        cond = sdk._create_object("Idem Cond", "venture:condition")["id"]
        idx = {
            "Idem Prov": [(prov, "product-strategy:component")],
            "Idem Cons": [(cons, "product-strategy:component")],
            "Idem Tranche": [(tranche, "venture:tranche")],
            "Idem Cond": [(cond, "venture:condition")],
        }
        rels = [
            {"src": "Idem Prov", "dst": "Idem Cons", "predicate": "serves"},
            {"src": "Idem Tranche", "dst": "Idem Cond", "predicate": "gatedBy"},
        ]
        first = apply_relation_edges(sdk, rels, idx)
        second = apply_relation_edges(sdk, rels, idx)
        assert first["written"] == 2 and second["written"] == 2, (first, second)
        first_ids = {r["label"]: r["operator_id"] for r in first["edges"]}
        second_ids = {r["label"]: r["operator_id"] for r in second["edges"]}
        assert first_ids == second_ids, (first_ids, second_ids)
        assert len(_op_row(sdk, prov, cons)) == 1
        assert len(_op_row(sdk, tranche, cond)) == 1

        # Legacy outdated=true operator must NOT be reused.
        sdk._get_proj().g.query(
            "MATCH (o:Point {id: $id}) SET o.outdated = true",
            params={"id": first_ids["serves"]},
        )
        third = apply_relation_edges(sdk, [rels[0]], idx)
        assert third["written"] == 1
        assert third["edges"][0]["operator_id"] != first_ids["serves"]
    finally:
        sdk.close()

    # JSONL record-only reuse + PointInvalidated exclusion.
    ev_log = tmp_path / "record_only_ops.jsonl"
    rec_sdk = TortoiseSDK(db_path=str(tmp_path / "rec.db"), event_log_path=str(ev_log))
    try:
        a = rec_sdk._create_object("Rec A", "product-strategy:component")["id"]
        b = rec_sdk._create_object("Rec B", "product-strategy:component")["id"]
        ev_log.write_text(
            json.dumps({
                "type": "OperatorAdded",
                "point": {
                    "id": "op-jsonl-serves-1",
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "operator": {"op_type": "coherence", "inputs": [a, b]},
                },
            }) + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(rec_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert rec_sdk._find_live_binary_operator(
            "coherence", a, b, label="serves", direction="->", semantics="serves"
        ) == "op-jsonl-serves-1"

        with ev_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "PointInvalidated", "id": "op-jsonl-serves-1"}) + "\n")
        assert rec_sdk._find_live_binary_operator(
            "coherence", a, b, label="serves", direction="->", semantics="serves"
        ) is None
    finally:
        rec_sdk.close()


def test_memory_consolidation_operator_star_clique_and_outdated(sdk_factory):
    """Codex F2 & F7: stars do not invent sibling edges; mutual coherence keeps clique; outdated=true drops bridge."""
    from tortoise.memory_consolidation import (
        _load_graph_snapshot,
        measure_spine_connectedness,
    )

    # 1. One-way coherence star A -> [B, C] => 2 edges, never (B, C)
    s_star = sdk_factory()
    try:
        a = s_star.create_entity("object", "Star A", objectKind="product-strategy:capability")["node"]["id"]
        b = s_star.create_entity("object", "Star B", objectKind="product-strategy:customerSegment")["node"]["id"]
        c = s_star.create_entity("object", "Star C", objectKind="product-strategy:customerSegment")["node"]["id"]
        s_star._create_operator("coherence", a, [b, c], label="serves", direction="->")
        assert measure_spine_connectedness(s_star)["spine_edge_count"] == 2
        _objs, _claims, existing_pairs, neighbors = _load_graph_snapshot(s_star, max_nodes=50)
        assert (a, b) in existing_pairs and (a, c) in existing_pairs
        assert (b, c) not in existing_pairs and c not in neighbors[b]
    finally:
        s_star.close()

    # 2. Mutual coherence <-> over [A, B, C] => clique (3 edges)
    s_mut = sdk_factory()
    try:
        a = s_mut.create_entity("object", "Mut A", objectKind="product")["node"]["id"]
        b = s_mut.create_entity("object", "Mut B", objectKind="product")["node"]["id"]
        c = s_mut.create_entity("object", "Mut C", objectKind="product")["node"]["id"]
        s_mut._create_operator("coherence", a, [b, c], direction="<->")
        assert measure_spine_connectedness(s_mut)["spine_edge_count"] == 3
        _objs, _claims, existing_pairs, _neighbors = _load_graph_snapshot(s_mut, max_nodes=50)
        assert (b, c) in existing_pairs
    finally:
        s_mut.close()

    # 3. IMPL over [A, B, C] stays a star (2 edges)
    s_impl = sdk_factory()
    try:
        a = s_impl.create_entity("object", "Impl A", objectKind="product")["node"]["id"]
        b = s_impl.create_entity("object", "Impl B", objectKind="product-strategy:customerSegment")["node"]["id"]
        c = s_impl.create_entity("object", "Impl C", objectKind="product-strategy:customerSegment")["node"]["id"]
        s_impl._create_operator("IMPL", a, [b, c], direction="<->")
        assert measure_spine_connectedness(s_impl)["spine_edge_count"] == 2
        _objs, _claims, existing_pairs, _neighbors = _load_graph_snapshot(s_impl, max_nodes=50)
        assert (b, c) not in existing_pairs
    finally:
        s_impl.close()

    # 4. Legacy outdated=true with status='live' excludes the operator bridge
    s_out = sdk_factory()
    try:
        a = s_out.create_entity("object", "Out A", objectKind="product-strategy:capability")["node"]["id"]
        b = s_out.create_entity("object", "Out B", objectKind="product-strategy:customerSegment")["node"]["id"]
        op_id = s_out._create_operator("coherence", a, [b], label="serves", direction="->")["id"]
        assert measure_spine_connectedness(s_out)["spine_edge_count"] == 1
        s_out._get_proj().g.query(
            "MATCH (o:Point {id: $id}) SET o.outdated = true, o.status = 'live'",
            params={"id": op_id},
        )
        assert measure_spine_connectedness(s_out)["spine_edge_count"] == 0
        _objs, _claims, existing_pairs, _neighbors = _load_graph_snapshot(s_out, max_nodes=50)
        assert (a, b) not in existing_pairs
    finally:
        s_out.close()


def test_link_entities_pack_verbs_honor_explicit_operator_flags(sdk_factory):
    """Codex F3: pack verbs route before generic operator=True and refuse contradictory operator=False."""
    sdk = sdk_factory()
    try:
        epic = sdk._create_object("Flag Epic", "dev:epic")["id"]
        issue = sdk._create_object("Flag Issue", "dev:issue")["id"]
        tranche = sdk._create_object("Flag Tranche", "venture:tranche")["id"]
        cond = sdk._create_object("Flag Cond", "venture:condition")["id"]
        pr = sdk._create_object("Flag PR", "dev:pullRequest")["id"]
        bug = sdk._create_object("Flag Bug", "dev:bug")["id"]

        dec = sdk.link_entities("decomposesInto", epic, issue, operator=True)
        assert dec["relation_write"]["mechanism"] == "coherence"
        assert dec["relation_write"]["path"] == "create_operator"
        assert _op_row(sdk, epic, issue)[0][1:3] == ["coherence", "decomposesInto"]

        gated = sdk.link_entities("gatedBy", tranche, cond, operator=True)
        assert gated["relation_write"]["mechanism"] == "coherence"
        assert gated["relation_write"]["path"] == "create_operator"
        assert _op_row(sdk, tranche, cond)[0][1:3] == ["coherence", "gatedBy"]

        with pytest.raises(ValueError, match="coherence"):
            sdk.link_entities("decomposesInto", epic, issue, operator=False)
        with pytest.raises(ValueError, match="coherence"):
            sdk.link_entities("gatedBy", tranche, cond, operator=False)

        fixed = sdk.link_entities("fixes", pr, bug, operator=True)
        assert fixed["relation_write"]["mechanism"] == "IMPL"
        assert fixed["relation_write"]["path"] == "create_operator"
        rows = sdk._get_proj().g.query(
            "MATCH (a {id: $s})-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b {id: $d}) "
            "RETURN op.op_type, op.label",
            params={"s": pr, "d": bug},
        ).result_set
        assert rows == [["IMPL", "fixes"]], rows
    finally:
        sdk.close()


def test_mcp_serves_label_multitarget_suppression_and_neutral_candidates(sdk_factory, monkeypatch):
    """Codex F4, F5, F6: MCP list-target serves keeps label and suppresses dependsOn on all targets; neutral candidates keep mechanism=None."""
    from tortoise.relation_candidates import legal_relation_candidates

    sdk = sdk_factory()
    token = ms._transport_mode.set("stdio")
    monkeypatch.setattr(ms, "_is_dev_mode", lambda: True)
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    try:
        prov = sdk._create_object("Cand Prov", "product-strategy:component")["id"]
        cons1 = sdk._create_object("Cand Cons 1", "product-strategy:component")["id"]
        cons2 = sdk._create_object("Cand Cons 2", "product-strategy:component")["id"]

        out = ms.tortoise_link_entities("serves", prov, [cons1, cons2])
        assert isinstance(out, dict) and out.get("id"), out
        stored = sdk._get_proj().g.query(
            "MATCH (op:Point {id: $id}) RETURN op.op_type, op.label, op.direction",
            params={"id": out["id"]},
        ).result_set
        assert stored == [["coherence", "serves", "->"]], stored

        for cons in (cons1, cons2):
            cands = legal_relation_candidates(sdk, cons, prov)
            assert "dependsOn" not in cands["legal_ids"], (cons, cands["legal_ids"])

        feat = sdk._create_object("Cand Feat", "product-strategy:feature")["id"]
        cap = sdk._create_object("Cand Cap", "product-strategy:capability")["id"]
        feat_cands = {c["predicate"]: c for c in legal_relation_candidates(sdk, feat, cap)["candidates"]}
        assert "realises" in feat_cands
        assert feat_cands["realises"]["mechanism"] is None
        assert feat_cands["realises"]["epistemic"] is False

        goal = sdk._create_object("Cand Goal", "core:goal")["id"]
        person = sdk.create_entity("subject", "Cand Person", subjectKind="core:naturalPerson")["node"]["id"]
        goal_cands = {c["predicate"]: c for c in legal_relation_candidates(sdk, goal, person)["candidates"]}
        assert "ownedBy" in goal_cands
        assert goal_cands["ownedBy"]["mechanism"] is None
        assert goal_cands["ownedBy"]["epistemic"] is False
    finally:
        ms._transport_mode.reset(token)
        sdk.close()


def test_stale_positive_cache_reconciliation_and_pg_reuse(sdk_factory, tmp_path, monkeypatch):
    """Codex R2-F1: stale FalkorDB cache hits lose to pending JSONL mutations and authoritative Postgres."""
    import contextlib
    import json

    ev_log = tmp_path / "stale_cache.jsonl"
    sdk = TortoiseSDK(db_path=str(tmp_path / "stale_cache.db"), event_log_path=str(ev_log))
    try:
        prov = sdk._create_object("Stale Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Stale Cons", "product-strategy:component")["id"]
        idx = {
            "Stale Prov": [(prov, "product-strategy:component")],
            "Stale Cons": [(cons, "product-strategy:component")],
        }
        rel = {"src": "Stale Prov", "dst": "Stale Cons", "predicate": "serves"}
        first = apply_relation_edges(sdk, [rel], idx)
        first_op_id = first["edges"][0]["operator_id"]

        # 1. Stale positive cache hit vs JSONL OperatorAdded + PointInvalidated
        ev_log.write_text(
            json.dumps({
                "type": "OperatorAdded",
                "point": {
                    "id": first_op_id,
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "operator": {"op_type": "coherence", "inputs": [prov, cons]},
                },
            }) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": first_op_id}) + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None
        replaced = apply_relation_edges(sdk, [rel], idx)
        assert replaced["written"] == 1
        assert replaced["edges"][0]["operator_id"] != first_op_id

        # 2. PointInvalidated ALONE (no OperatorAdded) invalidates the live cached operator
        second_op_id = replaced["edges"][0]["operator_id"]
        sdk._get_proj().g.query(
            "MATCH (o:Point {id: $id}) SET o.outdated = true",
            params={"id": first_op_id},
        )
        ev_log.write_text(
            json.dumps({"type": "PointInvalidated", "id": second_op_id}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # 3. Postgres authoritative reuse (record-only live match) under tenant RLS
        #    and stale-cache defeat.
        from tortoise.record_projection import (
            TENANT_GUC_PROLOGUE_SQLS,
            TENANT_SCOPE_SQL,
            TENANT_SCOPE_VERIFY_SQL,
        )

        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "g-1"))
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: False)

        def _fake_pg(rows, expected_org="org-1"):
            class _Cur:
                def __init__(self):
                    self._tenant = None
                    self._verified = False
                    self._last_row = None

                def execute(self, sql, params=None):
                    if sql in TENANT_GUC_PROLOGUE_SQLS:
                        self._tenant = params[0] if params else None
                        self._verified = False
                        self._last_row = None
                    elif sql == TENANT_SCOPE_SQL:
                        self._verified = self._tenant == expected_org
                        self._last_row = (self._tenant, False)
                    elif sql == TENANT_SCOPE_VERIFY_SQL:
                        self._verified = self._tenant == expected_org
                        self._last_row = (self._tenant,)
                    else:
                        self._last_row = None

                def fetchone(self):
                    return self._last_row

                def fetchall(self):
                    return rows if (self._tenant == expected_org and self._verified) else []

                def close(self):
                    return None

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            class _Conn(Psycopg2ConnectionDouble):
                def cursor(self):
                    return _Cur()

                def close(self):
                    return None

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            return contextlib.nullcontext(_Conn())

        monkeypatch.setattr(
            sdk,
            "_open_pg_record",
            lambda: _fake_pg([
                ("op-pg-live-1", "coherence", "->", "serves", "live", False, {}, 0, prov),
                ("op-pg-live-1", "coherence", "->", "serves", "live", False, {}, 1, cons),
            ]),
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) == "op-pg-live-1"
        reused = apply_relation_edges(sdk, [rel], idx)
        assert reused["written"] == 1
        assert reused["edges"][0]["operator_id"] == "op-pg-live-1", reused

        # Stale FalkorDB cache hit must NOT win when Postgres marks the row outdated=True or deleted
        monkeypatch.setattr(
            sdk,
            "_open_pg_record",
            lambda: _fake_pg([
                (second_op_id, "coherence", "->", "serves", "live", True, {}, 0, prov),
                (second_op_id, "coherence", "->", "serves", "live", True, {}, 1, cons),
            ]),
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None
        monkeypatch.setattr(sdk, "_open_pg_record", lambda: _fake_pg([]))
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None
    finally:
        sdk.close()


def test_find_live_binary_operator_entity_mutated_scoping(tmp_path, monkeypatch):
    """Codex R3-F1: JSONL EntityMutated honours canonical label scoping and record_only evictions."""
    import json

    ev_log = tmp_path / "entity_mutated.jsonl"
    sdk = TortoiseSDK(db_path=str(tmp_path / "entity_mutated.db"), event_log_path=str(ev_log))
    try:
        prov = sdk._create_object("Scoping Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Scoping Cons", "product-strategy:component")["id"]
        op_id = sdk._create_operator("coherence", prov, [cons], label="serves", direction="->")["id"]
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)

        # Non-Point delete, record_only cache eviction, and non-Point revise must preserve the live operator.
        ev_log.write_text(
            json.dumps({"type": "EntityMutated", "op": "delete", "label": "Object", "id": op_id}) + "\n"
            + json.dumps({
                "type": "EntityMutated",
                "op": "delete",
                "label": "Point",
                "cache_tier": "record_only",
                "id": op_id,
            }) + "\n"
            + json.dumps({
                "type": "EntityMutated",
                "op": "revise",
                "label": "Object",
                "id": op_id,
                "state": {"status": "deprecated"},
            }) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) == op_id

        # Point delete (not record_only) removes it.
        ev_log.write_text(
            json.dumps({"type": "EntityMutated", "op": "delete", "label": "Point", "id": op_id}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Point revise to deprecated invalidates it.
        ev_log.write_text(
            json.dumps({
                "type": "EntityMutated",
                "op": "revise",
                "label": "Point",
                "id": op_id,
                "state": {"status": "deprecated"},
            }) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R4-F1: OperatorAdded -> PointInvalidated -> OperatorAdded (omitting
        # `outdated`, or carrying `outdated: None`) must preserve invalidation.
        base_pt = {
            "id": op_id,
            "is_operator": True,
            "op_type": "coherence",
            "label": "serves",
            "direction": "->",
            "status": "live",
            "operator": {"op_type": "coherence", "inputs": [prov, cons]},
        }
        for reemit_pt in (dict(base_pt), {**base_pt, "outdated": None}):
            ev_log.write_text(
                json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
                + json.dumps({"type": "PointInvalidated", "id": op_id}) + "\n"
                + json.dumps({"type": "OperatorAdded", "point": reemit_pt}) + "\n",
                encoding="utf-8",
            )
            assert sdk._find_live_binary_operator(
                "coherence", prov, cons, label="serves", direction="->", semantics="serves"
            ) is None, reemit_pt

        # Codex R5-F1: explicit None/False clears of op_type, direction, or is_operator
        # must reject stale cached reuse.
        for clear_ev in (
            {"type": "PointRevised", "id": op_id, "op_type": None},
            {"type": "EntityMutated", "label": "Point", "op": "revise", "id": op_id, "state": {"direction": None}},
            {"type": "PointRevised", "id": op_id, "is_operator": False},
            {"type": "EntityMutated", "label": "Point", "op": "revise", "id": op_id, "state": {"is_operator": None}},
        ):
            ev_log.write_text(json.dumps(clear_ev) + "\n", encoding="utf-8")
            assert sdk._find_live_binary_operator(
                "coherence", prov, cons, label="serves", direction="->", semantics="serves"
            ) is None, clear_ev

        for ann_ev in (
            {"type": "OperatorAnnotated", "id": op_id, "direction": None},
            {"type": "OperatorAnnotated", "id": op_id, "is_operator": None},
            {"type": "OperatorAnnotated", "id": op_id, "status": "retracted"},
        ):
            ev_log.write_text(json.dumps(ann_ev) + "\n", encoding="utf-8")
            assert sdk._find_live_binary_operator(
                "coherence", prov, cons, label="serves", direction="->", semantics="serves"
            ) == op_id, ann_ev

        # Codex R5-F2: partial OperatorAdded re-emission omitting is_operator/op_type must merge outdated=True.
        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": {"id": op_id, "outdated": True}}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R5-F3: invalidation issued while deleted must not poison subsequent recreation.
        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [op_id]}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": op_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) == op_id

        # Codex R6-F1: partial PointAdded establishes Point existence, so a subsequent
        # PointInvalidated must survive a full OperatorAdded re-emission omitting outdated.
        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [op_id]}) + "\n"
            + json.dumps({"type": "PointAdded", "point": {"id": op_id}}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": op_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R6-F2: OperatorPromoted with empty/absent point snapshot falls through
        # to envelope id for live Points, while respecting deletion.
        for promo_ev in (
            {"type": "OperatorPromoted", "id": op_id, "point": {}},
            {"type": "OperatorPromoted", "id": op_id},
        ):
            ev_log.write_text(
                json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
                + json.dumps({"type": "PointRetracted", "id": op_id}) + "\n"
                + json.dumps(promo_ev) + "\n",
                encoding="utf-8",
            )
            assert sdk._find_live_binary_operator(
                "coherence", prov, cons, label="serves", direction="->", semantics="serves"
            ) == op_id, promo_ev

        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [op_id]}) + "\n"
            + json.dumps({"type": "OperatorPromoted", "id": op_id, "point": {}}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R7-F1: JSON-escaped event type name must not be skipped by a byte filter.
        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
            + f'{{"type": "Operator\\u0041dded", "point": {{"id": {json.dumps(op_id)}, "outdated": true}}}}\n',
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R7-F2: prove OperatorPromoted existence guard blocks subsequent invalidation
        # from poisoning recreation after deletion.
        ev_log.write_text(
            json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [op_id]}) + "\n"
            + json.dumps({"type": "OperatorPromoted", "id": op_id, "point": {}}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": op_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": base_pt}) + "\n",
            encoding="utf-8",
        )
        assert sdk._find_live_binary_operator(
            "coherence", prov, cons, label="serves", direction="->", semantics="serves"
        ) == op_id
    finally:
        sdk.close()

    # Journal-only counterparts for R5-F1, R5-F2, R5-F3, R6-F1, and R6-F2.
    ev_log_j = tmp_path / "entity_mutated_journal_only.jsonl"
    j_sdk = TortoiseSDK(db_path=str(tmp_path / "entity_mutated_journal_only.db"), event_log_path=str(ev_log_j))
    try:
        j_prov = j_sdk._create_object("J Scoping Prov", "product-strategy:component")["id"]
        j_cons = j_sdk._create_object("J Scoping Cons", "product-strategy:component")["id"]
        monkeypatch.setattr(j_sdk, "_has_unprojected_jsonl_writes", lambda: True)

        partial_id = "op-partial-r5"
        partial_pt = {
            "id": partial_id,
            "is_operator": True,
            "op_type": "coherence",
            "label": "serves",
            "direction": "->",
            "status": "live",
            "operator": {"op_type": "coherence", "inputs": [j_prov, j_cons]},
        }
        for clear_ev in (
            {"type": "PointRevised", "id": partial_id, "op_type": None},
            {"type": "EntityMutated", "label": "Point", "op": "revise", "id": partial_id, "state": {"direction": None}},
            {"type": "PointRevised", "id": partial_id, "is_operator": False},
            {"type": "EntityMutated", "label": "Point", "op": "revise", "id": partial_id, "state": {"is_operator": None}},
        ):
            ev_log_j.write_text(
                json.dumps({"type": "OperatorAdded", "point": partial_pt}) + "\n"
                + json.dumps(clear_ev) + "\n",
                encoding="utf-8",
            )
            assert j_sdk._find_live_binary_operator(
                "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
            ) is None, clear_ev

        for ann_ev in (
            {"type": "OperatorAnnotated", "id": partial_id, "direction": None},
            {"type": "OperatorAnnotated", "id": partial_id, "is_operator": None},
            {"type": "OperatorAnnotated", "id": partial_id, "status": "retracted"},
        ):
            ev_log_j.write_text(
                json.dumps({"type": "OperatorAdded", "point": partial_pt}) + "\n"
                + json.dumps(ann_ev) + "\n",
                encoding="utf-8",
            )
            assert j_sdk._find_live_binary_operator(
                "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
            ) == partial_id, ann_ev

        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": partial_pt}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": {"id": partial_id, "outdated": True}}) + "\n",
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) is None

        recreate_id = "op-recreate-r5"
        recreate_pt = {**partial_pt, "id": recreate_id}
        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": recreate_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [recreate_id]}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": recreate_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": recreate_pt}) + "\n",
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) == recreate_id

        # Codex R6-F1 (journal-only)
        partial_recreate_id = "op-partial-recreate-r6"
        partial_recreate_pt = {**partial_pt, "id": partial_recreate_id}
        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": partial_recreate_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [partial_recreate_id]}) + "\n"
            + json.dumps({"type": "PointAdded", "point": {"id": partial_recreate_id}}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": partial_recreate_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": partial_recreate_pt}) + "\n",
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R6-F2 (journal-only)
        promo_id = "op-promo-r6"
        promo_pt = {**partial_pt, "id": promo_id}
        for promo_ev in (
            {"type": "OperatorPromoted", "id": promo_id, "point": {}},
            {"type": "OperatorPromoted", "id": promo_id},
        ):
            ev_log_j.write_text(
                json.dumps({"type": "OperatorAdded", "point": promo_pt}) + "\n"
                + json.dumps({"type": "PointRetracted", "id": promo_id}) + "\n"
                + json.dumps(promo_ev) + "\n",
                encoding="utf-8",
            )
            assert j_sdk._find_live_binary_operator(
                "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
            ) == promo_id, promo_ev

        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": promo_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [promo_id]}) + "\n"
            + json.dumps({"type": "OperatorPromoted", "id": promo_id, "point": {}}) + "\n",
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R7-F1 (journal-only): JSON-escaped event type name must be parsed.
        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": partial_pt}) + "\n"
            + f'{{"type": "Operator\\u0041dded", "point": {{"id": {json.dumps(partial_id)}, "outdated": true}}}}\n',
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) is None

        # Codex R7-F2 (journal-only): deleted-point promotion guard kills guard-removal mutant.
        ev_log_j.write_text(
            json.dumps({"type": "OperatorAdded", "point": promo_pt}) + "\n"
            + json.dumps({"type": "PointsMerged", "merge_ids": [promo_id]}) + "\n"
            + json.dumps({"type": "OperatorPromoted", "id": promo_id, "point": {}}) + "\n"
            + json.dumps({"type": "PointInvalidated", "id": promo_id}) + "\n"
            + json.dumps({"type": "OperatorAdded", "point": promo_pt}) + "\n",
            encoding="utf-8",
        )
        assert j_sdk._find_live_binary_operator(
            "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
        ) == promo_id
    finally:
        j_sdk.close()


def test_mixed_kind_star_neutral_related_and_mechanism_coexistence(sdk_factory):
    """Codex R2-F2, R2-F3 & note: mixed-kind star, neutral related, and IMPL/coherence vs NAND/coherence."""
    from tortoise.memory_consolidation import (
        _load_graph_snapshot,
        measure_spine_connectedness,
    )
    from tortoise.relation_candidates import legal_relation_candidates

    # 1. Mixed-kind star: Point at slot 0, two Spine Objects at slots 1 & 2
    s_mix = sdk_factory()
    try:
        pt = s_mix._create_point("statement", "Upstream gate claim", dedup=False)["id"]
        b = s_mix.create_entity("object", "Mix B", objectKind="product")["node"]["id"]
        c = s_mix.create_entity("object", "Mix C", objectKind="product-strategy:customerSegment")["node"]["id"]
        s_mix._create_operator("coherence", pt, [b, c], direction="->")
        assert measure_spine_connectedness(s_mix)["spine_edge_count"] == 0
        _objs, _claims, existing_pairs, _neighbors = _load_graph_snapshot(s_mix, max_nodes=50)
        assert (b, c) not in existing_pairs
    finally:
        s_mix.close()

    # 2. Neutral `related` (both pack-declared core:risk -> core:goal and fallback core:Object)
    #    plus IMPL+coherence coexistence vs NAND+coherence exclusion
    s_cand = sdk_factory()
    try:
        risk = s_cand._create_object("Risk A", "core:risk")["id"]
        goal = s_cand._create_object("Goal A", "core:goal")["id"]
        risk_cands = {c["predicate"]: c for c in legal_relation_candidates(s_cand, risk, goal)["candidates"]}
        assert risk_cands["related"]["mechanism"] is None
        assert risk_cands["related"]["epistemic"] is False

        o1 = s_cand._create_object("Obj 1", "core:Object")["id"]
        o2 = s_cand._create_object("Obj 2", "core:Object")["id"]
        obj_cands = {c["predicate"]: c for c in legal_relation_candidates(s_cand, o1, o2)["candidates"]}
        assert obj_cands["related"]["mechanism"] is None
        assert obj_cands["related"]["epistemic"] is False

        comp_a = s_cand._create_object("Comp A", "product-strategy:component")["id"]
        comp_b = s_cand._create_object("Comp B", "product-strategy:component")["id"]
        s_cand._create_operator("IMPL", comp_a, [comp_b], direction="->")
        impl_cands = legal_relation_candidates(s_cand, comp_a, comp_b)
        assert "serves" in impl_cands["legal_ids"], impl_cands["legal_ids"]

        comp_c = s_cand._create_object("Comp C", "product-strategy:component")["id"]
        comp_d = s_cand._create_object("Comp D", "product-strategy:component")["id"]
        s_cand._create_operator("NAND", comp_c, [comp_d], direction="->")
        nand_cands = legal_relation_candidates(s_cand, comp_c, comp_d)
        assert "serves" not in nand_cands["legal_ids"], nand_cands["legal_ids"]
    finally:
        s_cand.close()


def test_scalar_abuse_weight_and_serves_label_consistency(sdk_factory):
    """Codex R8-F1 & R8-F2: scalar MCP abuse metering covers coherence/pack verbs; serves rejects conflicting labels."""
    from tortoise import mcp_server as ms
    from tortoise.relation_candidates import legal_relation_candidates

    # R8-F1: static classification via TortoiseSDK._scalar_relation_creates_operator
    for rel in (
        "coherence", "COHERENCE", " coherence ", "serves", "dependsOn",
        "gatedBy", "blocks", "decomposesInto", "partOfSprint",
        "constrainedBy", "boundedBy", "contains",
    ):
        assert ms._link_entities_scalar_abuse_weight({"edge": 1}, (rel, "a", "b"), {}) == 1, rel
    for rel in ("IMPL", "NAND", "hasPart", "realises", "performs", "ownedBy"):
        assert ms._link_entities_scalar_abuse_weight({"edge": 1}, (rel, "a", "b"), {}) == 0, rel

    # R8-F1: result-based detection catches operator writes even without a recognizable relation string
    assert ms._link_entities_scalar_abuse_weight(
        {"id": "op-1", "is_operator": True, "op_type": "coherence"}, ("", "a", "b"), {}
    ) == 1
    assert ms._link_entities_scalar_abuse_weight(
        {"relation_write": {"path": "create_operator"}}, ("", "a", "b"), {}
    ) == 1

    # R8-F1 & R8-F2: live SDK dispatch + serves label consistency / inverse suppression
    sdk = sdk_factory()
    try:
        comp_a = sdk._create_object("Meter Comp A", "product-strategy:component")["id"]
        comp_b = sdk._create_object("Meter Comp B", "product-strategy:component")["id"]
        cap_b = sdk._create_object("Meter Cap B", "product-strategy:capability")["id"]
        tranche = sdk._create_object("Meter Tranche", "venture:tranche")["id"]
        cond = sdk._create_object("Meter Cond", "venture:condition")["id"]
        card_a = sdk._create_object("Meter Card A", "pm:card")["id"]
        card_b = sdk._create_object("Meter Card B", "pm:card")["id"]
        epic = sdk._create_object("Meter Epic", "dev:epic")["id"]
        issue = sdk._create_object("Meter Issue", "dev:issue")["id"]
        coh_a = sdk._create_object("Meter Coh A", "product-strategy:component")["id"]
        coh_b = sdk._create_object("Meter Coh B", "product-strategy:component")["id"]

        for rel, src, dst in (
            ("coherence", coh_a, coh_b),
            ("gatedBy", tranche, cond),
            ("blocks", card_a, card_b),
            ("decomposesInto", epic, issue),
            ("serves", comp_a, comp_b),
        ):
            res = sdk.link_entities(rel, src, dst)
            assert res.get("is_operator") is True, (rel, res)
            assert ms._link_entities_scalar_abuse_weight(res, (rel, src, dst), {}) == 1, (rel, res)

        real_res = sdk.link_entities("realises", comp_a, cap_b)
        assert ms._link_entities_scalar_abuse_weight(real_res, ("realises", comp_a, cap_b), {}) == 0, real_res

        # R8-F2: conflicting custom labels are refused consistently across both entry points
        prov = sdk._create_object("Serves Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Serves Cons", "product-strategy:component")["id"]
        with pytest.raises(ValueError, match="semantics='serves'"):
            sdk.link_entities("serves", prov, cons, label="providesPlatform")
        with pytest.raises(ValueError, match="semantics='serves'"):
            sdk._create_operator("coherence", prov, [cons], semantics="serves", label="providesPlatform")

        # Case-insensitive 'SERVES' normalizes to canonical 'serves' and preserves inverse suppression
        srv_res = sdk.link_entities("serves", prov, cons, label="SERVES")
        assert srv_res.get("label") == "serves", srv_res
        inv = legal_relation_candidates(sdk, cons, prov)
        assert "dependsOn" not in inv["legal_ids"], inv["legal_ids"]
    finally:
        sdk.close()


def test_template_manifest_and_census_coherence_alignment():
    """Codex R10-F3 & R10-F4: template omits transacts; census marks serves operator/mediated."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    template = (root / "packs" / "_template" / "manifest.yaml").read_text(encoding="utf-8")
    omit_block = template.split("omit for epistemically neutral structural relations", 1)[1].split("#   - semantics:", 1)[0]
    assert "transacts" not in omit_block, omit_block

    census = json.loads((root / "docs" / "evidence" / "11083" / "pack-relation-census.json").read_text(encoding="utf-8"))
    serves_rows = [
        row
        for pack_data in census["packs"].values()
        for row in pack_data.get("relations", [])
        if row.get("predicate") == "serves"
    ]
    assert serves_rows, "expected serves rows in pack-relation-census.json"
    for row in serves_rows:
        assert row["write_path"] == "operator", row
        assert row["written"] == "mediated", row


def test_serves_direction_descriptor_parity_and_capture_provenance(sdk_factory, tmp_path, monkeypatch):
    """Codex R11-F1, R11-F2 & R11-F3: pinned serves direction, canonical operator descriptor, capture operator_ids."""
    # R11-F1 / R12 P2-1, P2-3, P2-4: serves pins direction='->' across SDK,
    # _create_operator (incl. mismatched op_type and label-only serves), MCP
    # list/operator=True arms, and FastMCP wire dispatch.
    import asyncio
    import json
    from unittest.mock import patch

    from tortoise import mcp_server as ms
    from tortoise.relation_write import apply_relation_edges

    sdk = sdk_factory()
    token = ms._transport_mode.set("stdio")
    monkeypatch.setattr(ms, "_is_dev_mode", lambda: True)
    monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)
    try:
        prov = sdk._create_object("Dir Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Dir Cons", "product-strategy:component")["id"]
        bad_dirs = ("<-", "<->", "-", "bidirectional", "")
        for bad_dir in bad_dirs:
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk.link_entities("serves", prov, cons, direction=bad_dir)
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk.link_entities("coherence", prov, cons, label="serves", direction=bad_dir)
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk._create_operator("coherence", prov, [cons], semantics="serves", direction=bad_dir)
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk._create_operator("coherence", prov, [cons], label="serves", direction=bad_dir)
        for mismatch_op in ("IMPL", "NAND"):
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk._create_operator(
                    mismatch_op, prov, [cons], semantics="serves", direction="bidirectional"
                )
        for bad_dir in bad_dirs:
            for rel, kw in (("serves", {}), ("coherence", {"label": "serves"})):
                list_res = ms.tortoise_link_entities(rel, prov, [cons], direction=bad_dir, **kw)
                assert isinstance(list_res, ms._SafeError), (rel, bad_dir, list_res)
                assert "pins direction to '->'" in str(list_res.get("error", "")), (rel, bad_dir, list_res)
                if bad_dir == "":
                    assert "got direction=''" in str(list_res.get("error", "")), (rel, list_res)
                op_res = ms.tortoise_link_entities(
                    rel, prov, cons, operator=True, direction=bad_dir, **kw
                )
                assert isinstance(op_res, ms._SafeError), (rel, bad_dir, op_res)
                assert "pins direction to '->'" in str(op_res.get("error", "")), (rel, bad_dir, op_res)
                if bad_dir == "":
                    assert "got direction=''" in str(op_res.get("error", "")), (rel, op_res)

        ok_omitted = sdk._create_operator("coherence", prov, [cons], semantics="serves")
        assert (
            ok_omitted.get("is_operator") is True
            and ok_omitted.get("direction") == "->"
            and ok_omitted.get("direction_basis") == "semantics"
        ), ok_omitted

        ok_res = sdk.link_entities("serves", prov, cons, direction="unidirectional")
        assert (
            ok_res.get("is_operator") is True
            and ok_res.get("direction") == "->"
            and ok_res.get("direction_basis") == "explicit"
        ), ok_res

        ok_lbl = sdk.link_entities("coherence", prov, cons, label="serves", direction="unidirectional")
        assert (
            ok_lbl.get("is_operator") is True
            and ok_lbl.get("label") == "serves"
            and ok_lbl.get("direction") == "->"
            and ok_lbl.get("direction_basis") == "explicit"
        ), ok_lbl

        mcp_list_ok = ms.tortoise_link_entities("serves", prov, [cons])
        assert (
            isinstance(mcp_list_ok, dict)
            and mcp_list_ok.get("id")
            and mcp_list_ok.get("direction") == "->"
            and mcp_list_ok.get("direction_basis") == "semantics"
        ), mcp_list_ok

        mcp_op_ok = ms.tortoise_link_entities(
            "serves", prov, cons, operator=True, direction="unidirectional"
        )
        assert (
            isinstance(mcp_op_ok, dict)
            and mcp_op_ok.get("id")
            and mcp_op_ok.get("direction") == "->"
            and mcp_op_ok.get("direction_basis") == "explicit"
        ), mcp_op_ok

        wire_ok = asyncio.run(
            ms._dispatch_with_ui_enrichment_inner(
                "tortoise_write_tool",
                {"name": "link_entities", "arguments": {
                    "relation": "serves", "from_id": prov, "target_ids": [cons]}},
            )
        )
        wire_ok_payload = getattr(wire_ok, "structured_content", wire_ok)
        assert isinstance(wire_ok_payload, dict) and wire_ok_payload.get("id"), wire_ok_payload
        assert wire_ok_payload.get("direction") == "->", wire_ok_payload
        assert wire_ok_payload.get("direction_basis") == "semantics", wire_ok_payload

        for bad_wire_dir in ("bidirectional", ""):
            wire_bad = asyncio.run(
                ms._dispatch_with_ui_enrichment_inner(
                    "tortoise_write_tool",
                    {"name": "link_entities", "arguments": {
                        "relation": "serves",
                        "from_id": prov,
                        "target_ids": [cons],
                        "direction": bad_wire_dir,
                    }},
                )
            )
            wire_bad_payload = getattr(wire_bad, "structured_content", wire_bad)
            assert "pins direction to '->'" in str(wire_bad_payload), (
                bad_wire_dir,
                wire_bad_payload,
            )
            if bad_wire_dir == "":
                assert "got direction=''" in str(wire_bad_payload), wire_bad_payload

        # Finding 5: positive omitted-direction and explicit None controls for
        # label-only IMPL and NAND carrying label='serves'.
        nand_prov = sdk._create_object("Dir NAND Prov", "product-strategy:component")["id"]
        nand_cons = sdk._create_object("Dir NAND Cons", "product-strategy:component")["id"]
        for op_kind, p_id, c_id in (("IMPL", prov, cons), ("NAND", nand_prov, nand_cons)):
            for dir_arg in ("omit", None):
                kwargs_dir = {} if dir_arg == "omit" else {"direction": None}
                lbl_res = sdk._create_operator(
                    op_kind, p_id, [c_id], label="serves", **kwargs_dir
                )
                assert (
                    lbl_res.get("is_operator") is True
                    and lbl_res.get("label") == "serves"
                    and lbl_res.get("direction") == "->"
                ), (op_kind, dir_arg, lbl_res)

        # Finding 3: conflicting semantic meanings cannot override serves' '->'.
        for bad_call in (
            lambda: sdk.link_entities("mutuallySupportive", prov, cons, label="serves"),
            lambda: sdk.link_entities("mutuallyExclusive", prov, cons, label="serves"),
            lambda: sdk._create_operator(
                "coherence", prov, [cons], label="serves", semantics="produces"
            ),
            lambda: sdk._create_operator(
                "coherence", prov, [cons], label="serves", semantics="related"
            ),
            lambda: sdk._create_operator(
                "coherence", prov, [cons], label="serves", semantics="opposes"
            ),
        ):
            with pytest.raises(ValueError, match="pins direction to '->'"):
                bad_call()
        for bad_wire_args in (
            {"relation": "mutuallySupportive", "from_id": prov, "target_ids": [cons], "label": "serves"},
            {
                "relation": "coherence",
                "from_id": prov,
                "target_ids": [cons],
                "label": "serves",
                "semantics": "produces",
            },
        ):
            bad_sem_wire = asyncio.run(
                ms._dispatch_with_ui_enrichment_inner(
                    "tortoise_write_tool",
                    {"name": "link_entities", "arguments": bad_wire_args},
                )
            )
            bad_sem_payload = getattr(bad_sem_wire, "structured_content", bad_sem_wire)
            assert "pins direction to '->'" in str(bad_sem_payload), (
                bad_wire_args,
                bad_sem_payload,
            )
    finally:
        ms._transport_mode.reset(token)
        sdk.close()

    # PR #17128 Findings 1 & 2: Phase-1 ingest validation rejects invalid serves
    # before writing entities, and reified IMPL + label='serves' dedups on retry.
    from tortoise.exceptions import BundleValidationError

    ing_sdk = sdk_factory()
    try:
        for bad_conn_extra, expected_msg in (
            ({"operator": "coherence", "label": "serves", "direction": "<->"}, "pins direction to '->'"),
            ({"operator": "coherence", "label": "serves", "direction": "bidirectional"}, "pins direction to '->'"),
            ({"operator": "coherence", "semantics": "serves", "label": "providesPlatform"}, "requires label='serves'"),
            ({"operator": "coherence", "label": "serves", "semantics": "produces"}, "conflicting with semantics='produces'"),
            ({"operator": "coherence", "label": "serves", "semantics": "opposes"}, "conflicting with semantics='opposes'"),
            ({"operator": "IMPL", "reify": True, "label": "serves", "semantics": " produces "}, "conflicting with semantics=' produces '"),
            ({"operator": "IMPL", "reify": True, "label": "serves", "semantics": " opposes "}, "conflicting with semantics=' opposes '"),
        ):
            bad_bundle = {
                "entities": [
                    {"ref": "alpha", "type": "object", "name": "Ing Alpha", "objectKind": "product-strategy:component"},
                    {"ref": "beta", "type": "object", "name": "Ing Beta", "objectKind": "product-strategy:component"},
                ],
                "connections": [
                    {"from": "alpha", "to": "beta", **bad_conn_extra}
                ],
            }
            viols = ing_sdk._validate_bundle(bad_bundle)
            assert any(expected_msg in str(v.get("message", "")) for v in viols), (
                bad_conn_extra,
                expected_msg,
                viols,
            )
            with pytest.raises(BundleValidationError):
                ing_sdk._ingest(bad_bundle)
            g_ing = ing_sdk._get_proj().g
            assert g_ing.ro_query("MATCH (n:Object) RETURN count(n)").result_set[0][0] == 0
            assert g_ing.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0

        dedup_bundle = {
            "entities": [
                {"ref": "alpha", "type": "object", "name": "Dedup Alpha", "objectKind": "product-strategy:component"},
                {"ref": "beta", "type": "object", "name": "Dedup Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {
                    "from": "alpha",
                    "to": "beta",
                    "operator": "IMPL",
                    "reify": True,
                    "label": "serves",
                }
            ],
        }
        r1 = ing_sdk._ingest(dedup_bundle)
        assert r1["created"]["connections"] == 1 and r1["deduped"]["connections"] == 0, r1
        op_id_1 = r1["ids"]["connections"][0]
        alpha_id = r1["ids"]["refs"]["alpha"]
        beta_id = r1["ids"]["refs"]["beta"]
        g_ing = ing_sdk._get_proj().g
        op_props = g_ing.ro_query(
            "MATCH (o:Point {id: $oid}) RETURN o.label, o.direction",
            params={"oid": op_id_1},
        ).result_set
        assert op_props == [["serves", "->"]], op_props

        r2 = ing_sdk._ingest(dedup_bundle)
        assert r2["created"]["connections"] == 0 and r2["deduped"]["connections"] == 1, r2
        assert r2["ids"]["connections"][0] == op_id_1, (r1, r2)
        assert g_ing.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 1

        # PR #17128 R2 Finding 1: reversed serves (B -> A) must NOT dedup onto A -> B,
        # and partial-absorb must require the same idx=0 provider slot.
        rev_bundle = {
            "entities": [
                {"ref": "alpha", "type": "object", "name": "Dedup Alpha", "objectKind": "product-strategy:component"},
                {"ref": "beta", "type": "object", "name": "Dedup Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {
                    "from": "beta",
                    "to": "alpha",
                    "operator": "IMPL",
                    "reify": True,
                    "label": "serves",
                }
            ],
        }
        r_rev = ing_sdk._ingest(rev_bundle)
        assert r_rev["created"]["connections"] == 1 and r_rev["deduped"]["connections"] == 0, r_rev
        op_id_rev = r_rev["ids"]["connections"][0]
        assert op_id_rev != op_id_1, (r1, r_rev)
        assert g_ing.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 2
        src_1 = g_ing.ro_query(
            "MATCH (o:Point {id: $oid})-[:IMPL {idx: 0}]->(t) RETURN t.id",
            params={"oid": op_id_1},
        ).result_set
        src_rev = g_ing.ro_query(
            "MATCH (o:Point {id: $oid})-[:IMPL {idx: 0}]->(t) RETURN t.id",
            params={"oid": op_id_rev},
        ).result_set
        assert src_1 == [[alpha_id]], src_1
        assert src_rev == [[beta_id]], src_rev

        p_alpha = ing_sdk._create_object("Partial Alpha", "product-strategy:component")["id"]
        p_beta = ing_sdk._create_object("Partial Beta", "product-strategy:component")["id"]
        p_gamma = ing_sdk._create_object("Partial Gamma", "product-strategy:component")["id"]
        g_ing.query(
            "MATCH (a:Object {id: $aid}) "
            "CREATE (o:Point {id: 'op-partial-serves', is_operator: true, op_type: 'IMPL', "
            "label: 'serves', direction: '->', status: 'draft'})-[:IMPL {idx: 0}]->(a), "
            "(a)-[:INPUT {idx: 0}]->(o)",
            params={"aid": p_alpha},
        )
        assert (
            ing_sdk._find_operator("IMPL", [p_beta, p_alpha, p_gamma], label="serves", direction=None)
            is None
        )
        same_prov_partial = ing_sdk._find_operator(
            "IMPL", [p_alpha, p_beta, p_gamma], label="serves", direction=None
        )
        assert (
            isinstance(same_prov_partial, dict)
            and same_prov_partial.get("kind") == "partial"
            and same_prov_partial.get("id") == "op-partial-serves"
        ), same_prov_partial

        # PR #17128 R2 Finding 2: semantics-only serves in ingest propagates label/semantics
        # and deduplicates cleanly on retry.
        sem_bundle = {
            "entities": [
                {"ref": "sem_alpha", "type": "object", "name": "Sem Alpha", "objectKind": "product-strategy:component"},
                {"ref": "sem_beta", "type": "object", "name": "Sem Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {
                    "from": "sem_alpha",
                    "to": "sem_beta",
                    "operator": "IMPL",
                    "reify": True,
                    "semantics": "serves",
                }
            ],
        }
        rs1 = ing_sdk._ingest(sem_bundle)
        assert rs1["created"]["connections"] == 1 and rs1["deduped"]["connections"] == 0, rs1
        sem_op_id = rs1["ids"]["connections"][0]
        sem_props = g_ing.ro_query(
            "MATCH (o:Point {id: $oid}) RETURN o.label, o.direction, o.direction_basis",
            params={"oid": sem_op_id},
        ).result_set
        assert sem_props == [["serves", "->", "semantics"]], sem_props

        rs2 = ing_sdk._ingest(sem_bundle)
        assert rs2["created"]["connections"] == 0 and rs2["deduped"]["connections"] == 1, rs2
        assert rs2["ids"]["connections"][0] == sem_op_id, (rs1, rs2)
    finally:
        ing_sdk.close()

    # PR #17128 R3 Finding 2: same-bundle duplicate and reversed-pair validation
    # uses canonicalized serves label/direction parity with Phase-2 ingest.
    sb_sdk = sdk_factory()
    try:
        g_sb = sb_sdk._get_proj().g
        rev_same_bundle = {
            "entities": [
                {"ref": "sb_a", "type": "object", "name": "SB Alpha", "objectKind": "product-strategy:component"},
                {"ref": "sb_b", "type": "object", "name": "SB Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {"from": "sb_a", "to": "sb_b", "operator": "IMPL", "reify": True, "label": "serves"},
                {"from": "sb_b", "to": "sb_a", "operator": "IMPL", "reify": True, "label": "serves"},
            ],
        }
        assert sb_sdk._validate_bundle(rev_same_bundle) == []
        rsb = sb_sdk._ingest(rev_same_bundle)
        assert rsb["created"]["connections"] == 2 and rsb["deduped"]["connections"] == 0, rsb
        op_sb_1, op_sb_2 = rsb["ids"]["connections"]
        assert op_sb_1 != op_sb_2
        sb_a_id = rsb["ids"]["refs"]["sb_a"]
        sb_b_id = rsb["ids"]["refs"]["sb_b"]
        sb_dir_rows = g_sb.ro_query(
            "MATCH (o:Point {id: $oid})-[:IMPL {idx: 0}]->(t) RETURN o.direction, t.id",
            params={"oid": op_sb_1},
        ).result_set
        sb_dir_rows_2 = g_sb.ro_query(
            "MATCH (o:Point {id: $oid})-[:IMPL {idx: 0}]->(t) RETURN o.direction, t.id",
            params={"oid": op_sb_2},
        ).result_set
        assert sb_dir_rows == [["->", sb_a_id]], sb_dir_rows
        assert sb_dir_rows_2 == [["->", sb_b_id]], sb_dir_rows_2

        equiv_bundle = {
            "entities": [
                {"ref": "eq_a", "type": "object", "name": "EQ Alpha", "objectKind": "product-strategy:component"},
                {"ref": "eq_b", "type": "object", "name": "EQ Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {"from": "eq_a", "to": "eq_b", "operator": "IMPL", "reify": True, "label": "serves"},
                {"from": "eq_a", "to": "eq_b", "operator": "IMPL", "reify": True, "label": "serves", "direction": "->"},
                {"from": "eq_a", "to": "eq_b", "operator": "IMPL", "reify": True, "label": "serves", "direction": "unidirectional"},
                {"from": "eq_a", "to": "eq_b", "operator": "IMPL", "reify": True, "semantics": "serves"},
            ],
        }
        assert sb_sdk._validate_bundle(equiv_bundle) == []
        req = sb_sdk._ingest(equiv_bundle)
        assert req["created"]["connections"] == 1 and req["deduped"]["connections"] == 3, req

        conflict_unlabeled_bundle = {
            "entities": [
                {"ref": "cu_a", "type": "object", "name": "CU Alpha", "objectKind": "product-strategy:component"},
                {"ref": "cu_b", "type": "object", "name": "CU Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {"from": "cu_a", "to": "cu_b", "operator": "IMPL", "reify": True, "semantics": "serves"},
                {"from": "cu_a", "to": "cu_b", "operator": "IMPL", "reify": True},
            ],
        }
        cu_viols = sb_sdk._validate_bundle(conflict_unlabeled_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in cu_viols), cu_viols
        with pytest.raises(BundleValidationError):
            sb_sdk._ingest(conflict_unlabeled_bundle)

        conflict_blank_mit_bundle = {
            "entities": [
                {"ref": "cm_a", "type": "object", "name": "CM Alpha", "objectKind": "product-strategy:component"},
                {"ref": "cm_b", "type": "object", "name": "CM Beta", "objectKind": "product-strategy:component"},
            ],
            "connections": [
                {
                    "from": "cm_a",
                    "to": "cm_b",
                    "operator": "IMPL",
                    "reify": True,
                    "semantics": "serves",
                    "label": "",
                    "mitigation": {"strength": 0.5, "reason": "first"},
                },
                {
                    "from": "cm_a",
                    "to": "cm_b",
                    "operator": "IMPL",
                    "reify": True,
                    "semantics": "serves",
                    "label": " ",
                    "mitigation": {"strength": 0.5, "reason": "second"},
                },
            ],
        }
        cm_viols = sb_sdk._validate_bundle(conflict_blank_mit_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in cm_viols), cm_viols
        with pytest.raises(BundleValidationError):
            sb_sdk._ingest(conflict_blank_mit_bundle)
    finally:
        sb_sdk.close()

    # PR #17128 R4 Finding 1: blank label supplied alongside semantics='serves'
    # must never fall back to matching an unrelated blank-labelled operator.
    r4_c_blank = {
        "from": "r4_a",
        "to": "r4_b",
        "operator": "coherence",
        "label": " ",
        "mitigation": {"strength": 0.5, "reason": "first"},
    }
    r4_c_serves = {
        "from": "r4_a",
        "to": "r4_b",
        "operator": "coherence",
        "label": " ",
        "semantics": "serves",
        "mitigation": {"strength": 0.5, "reason": "second"},
    }
    for ordered_conns in ([r4_c_blank, r4_c_serves], [r4_c_serves, r4_c_blank]):
        r4_sdk = sdk_factory()
        try:
            r4_bundle = {
                "entities": [
                    {"ref": "r4_a", "type": "object", "name": "R4 Alpha", "objectKind": "product-strategy:component"},
                    {"ref": "r4_b", "type": "object", "name": "R4 Beta", "objectKind": "product-strategy:component"},
                ],
                "connections": ordered_conns,
            }
            assert r4_sdk._validate_bundle(r4_bundle) == []
            r4_res = r4_sdk._ingest(r4_bundle)
            assert r4_res["created"]["connections"] == 2 and r4_res["deduped"]["connections"] == 0, r4_res
            r4_oids = r4_res["ids"]["connections"]
            assert len(set(r4_oids)) == 2, r4_oids
            g_r4 = r4_sdk._get_proj().g
            rows = g_r4.ro_query(
                "MATCH (o:Point {is_operator: true})-[:mitigated_by]->(m:Point) "
                "RETURN o.label, o.direction, m.content ORDER BY o.label"
            ).result_set
            assert len(rows) == 2, rows
            assert rows[0][0] == " " and rows[0][2] == "[MITIGATION] first", rows
            assert rows[1] == ["serves", "->", "[MITIGATION] second"], rows
            assert (
                g_r4.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0]
                == 2
            )
        finally:
            r4_sdk.close()

    # PR #17128 R4 Finding 2: normalize scalar, singleton-list, repeated, and
    # reordered target lists before duplicate and reversed-pair validation.
    r4_f2_sdk = sdk_factory()
    try:
        g_r4_f2 = r4_f2_sdk._get_proj().g
        r4_entities = [
            {"ref": "t_a", "type": "object", "name": "T Alpha", "objectKind": "product-strategy:component"},
            {"ref": "t_b", "type": "object", "name": "T Beta", "objectKind": "product-strategy:component"},
            {"ref": "t_c", "type": "object", "name": "T Gamma", "objectKind": "product-strategy:component"},
        ]
        for to_a, to_b in (
            ("t_b", ["t_b"]),
            ("t_b", ["t_b", "t_b"]),
            (["t_b", "t_c"], ["t_c", "t_b"]),
        ):
            ca = {
                "from": "t_a",
                "to": to_a,
                "operator": "IMPL",
                "reify": True,
                "semantics": "serves",
                "label": "",
                "mitigation": {"strength": 0.5, "reason": "first"},
            }
            cb = {
                "from": "t_a",
                "to": to_b,
                "operator": "IMPL",
                "reify": True,
                "semantics": "serves",
                "label": " ",
                "mitigation": {"strength": 0.5, "reason": "second"},
            }
            for pair in ([ca, cb], [cb, ca]):
                dup_bundle = {"entities": r4_entities, "connections": pair}
                viols = r4_f2_sdk._validate_bundle(dup_bundle)
                assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                    pair,
                    viols,
                )
                with pytest.raises(BundleValidationError):
                    r4_f2_sdk._ingest(dup_bundle)
                assert g_r4_f2.ro_query("MATCH (n:Object) RETURN count(n)").result_set[0][0] == 0
                assert (
                    g_r4_f2.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0]
                    == 0
                )

        rev_bi_singleton = {
            "entities": r4_entities[:2],
            "connections": [
                {"from": "t_a", "to": "t_b", "operator": "IMPL", "reify": True},
                {"from": "t_b", "to": ["t_a"], "operator": "IMPL", "reify": True},
            ],
        }
        rbi_viols = r4_f2_sdk._validate_bundle(rev_bi_singleton)
        assert any("reversed-pair" in str(v.get("message", "")) for v in rbi_viols), rbi_viols
        with pytest.raises(BundleValidationError):
            r4_f2_sdk._ingest(rev_bi_singleton)
        assert g_r4_f2.ro_query("MATCH (n:Object) RETURN count(n)").result_set[0][0] == 0
        assert g_r4_f2.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0

        rev_serves_singleton = {
            "entities": r4_entities[:2],
            "connections": [
                {"from": "t_a", "to": "t_b", "operator": "IMPL", "reify": True, "label": "serves"},
                {"from": "t_b", "to": ["t_a"], "operator": "IMPL", "reify": True, "label": "serves"},
            ],
        }
        assert r4_f2_sdk._validate_bundle(rev_serves_singleton) == []
        rss = r4_f2_sdk._ingest(rev_serves_singleton)
        assert rss["created"]["connections"] == 2 and rss["deduped"]["connections"] == 0, rss
        assert len(set(rss["ids"]["connections"])) == 2, rss
    finally:
        r4_f2_sdk.close()

    # PR #17128 R5 Finding 1: resolve aliased point/entity/existing-id refs
    # before Phase-1 duplicate comparison so conflicting connections never
    # bypass validation and overwrite each other in Phase 2.
    r5_f1_cases = [
        (
            "points_alias_targets",
            [
                {"ref": "a", "kind": "statement", "content": "one"},
                {"ref": "b", "kind": "statement", "content": "two"},
                {"ref": "c", "kind": "statement", "content": "two"},
            ],
            [],
            {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": "  ",
             "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "a", "to": ["b", "c"], "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": " ",
             "mitigation": {"strength": 0.5, "reason": "why"}},
        ),
        (
            "points_alias_sources",
            [
                {"ref": "a1", "kind": "statement", "content": "one"},
                {"ref": "a2", "kind": "statement", "content": "one"},
                {"ref": "b", "kind": "statement", "content": "two"},
            ],
            [],
            {"from": "a1", "to": "b", "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": "  ",
             "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "a2", "to": "b", "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": " ",
             "mitigation": {"strength": 0.5, "reason": "why"}},
        ),
        (
            "entities_alias_targets",
            [],
            [
                {"ref": "ea", "type": "object", "name": "R5 Alpha", "objectKind": "product-strategy:component"},
                {"ref": "eb", "type": "object", "name": "R5 Beta", "objectKind": "product-strategy:component"},
                {"ref": "ec", "type": "object", "name": "R5 Beta", "objectKind": "product-strategy:component"},
            ],
            {"from": "ea", "to": "eb", "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": "  ",
             "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "ea", "to": ["eb", "ec"], "operator": "IMPL", "reify": True,
             "semantics": "serves", "label": " ",
             "mitigation": {"strength": 0.5, "reason": "why"}},
        ),
    ]
    for case_name, pts, ents, c1, c2 in r5_f1_cases:
        for pair in ([c1, c2], [c2, c1]):
            r5_sdk = sdk_factory()
            try:
                bundle = {"connections": pair}
                if pts:
                    bundle["points"] = pts
                if ents:
                    bundle["entities"] = ents
                viols = r5_sdk._validate_bundle(bundle)
                assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                    case_name, pair, viols,
                )
                with pytest.raises(BundleValidationError):
                    r5_sdk._ingest(bundle)
                g_r5 = r5_sdk._get_proj().g
                assert g_r5.ro_query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0
                assert g_r5.ro_query("MATCH (o:Object) RETURN count(o)").result_set[0][0] == 0
            finally:
                r5_sdk.close()

    for reverse_order in (False, True):
        r5_ex_sdk = sdk_factory()
        try:
            existing_b_id = r5_ex_sdk._create_point("statement", "two", status="live")["id"]
            c_id = {
                "from": "a", "to": existing_b_id, "operator": "IMPL", "reify": True,
                "semantics": "serves", "label": "  ",
                "mitigation": {"strength": 0.2, "reason": "why"},
            }
            c_ref = {
                "from": "a", "to": "b", "operator": "IMPL", "reify": True,
                "semantics": "serves", "label": " ",
                "mitigation": {"strength": 0.5, "reason": "why"},
            }
            bundle = {
                "points": [
                    {"ref": "a", "kind": "statement", "content": "one"},
                    {"ref": "b", "kind": "statement", "content": "two"},
                ],
                "connections": [c_ref, c_id] if reverse_order else [c_id, c_ref],
            }
            viols = r5_ex_sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
            with pytest.raises(BundleValidationError):
                r5_ex_sdk._ingest(bundle)
            g_ex = r5_ex_sdk._get_proj().g
            assert g_ex.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0
        finally:
            r5_ex_sdk.close()

    # PR #17128 R5 Finding 2: a complete smaller operator must never be absorbed
    # as an interrupted larger write within the same bundle or against a
    # sibling connection, while genuine interrupted partials still absorb.
    r5_f2_entities = [
        {"ref": "oa", "type": "object", "name": "R5F2 Alpha", "objectKind": "product-strategy:component"},
        {"ref": "ob", "type": "object", "name": "R5F2 Beta", "objectKind": "product-strategy:component"},
        {"ref": "oc", "type": "object", "name": "R5F2 Gamma", "objectKind": "product-strategy:component"},
    ]
    r5_c_small = {
        "from": "oa", "to": "ob", "operator": "IMPL", "reify": True,
        "semantics": "serves", "label": "  ",
        "mitigation": {"strength": 0.2, "reason": "why"},
    }
    r5_c_large = {
        "from": "oa", "to": ["ob", "oc"], "operator": "IMPL", "reify": True,
        "semantics": "serves", "label": " ",
        "mitigation": {"strength": 0.5, "reason": "why"},
    }
    for ordered in ([r5_c_small, r5_c_large], [r5_c_large, r5_c_small]):
        r5_f2_sdk = sdk_factory()
        try:
            b = {"entities": r5_f2_entities, "connections": ordered}
            assert r5_f2_sdk._validate_bundle(b) == []
            res1 = r5_f2_sdk._ingest(b)
            assert res1["created"]["connections"] == 2 and res1["deduped"]["connections"] == 0, res1
            first_ids = list(res1["ids"]["connections"])
            assert len(set(first_ids)) == 2, first_ids

            res2 = r5_f2_sdk._ingest(b)
            res3 = r5_f2_sdk._ingest(b)
            assert res2["created"]["connections"] == 0 and res2["deduped"]["connections"] == 2, res2
            assert res3["created"]["connections"] == 0 and res3["deduped"]["connections"] == 2, res3
            assert res2["ids"]["connections"] == first_ids
            assert res3["ids"]["connections"] == first_ids

            g_f2 = r5_f2_sdk._get_proj().g
            rows = g_f2.ro_query(
                "MATCH (o:Point {is_operator: true})-[:mitigated_by]->(m:Point) "
                "OPTIONAL MATCH (o)-[:IMPL]->(t) "
                "RETURN o.id, m.mitigation_strength, count(DISTINCT t.id) "
                "ORDER BY count(DISTINCT t.id)"
            ).result_set
            assert len(rows) == 2, rows
            assert rows[0][1] == pytest.approx(0.2) and rows[0][2] == 2, rows
            assert rows[1][1] == pytest.approx(0.5) and rows[1][2] == 3, rows
        finally:
            r5_f2_sdk.close()

    # Pre-existing complete smaller operator is NOT absorbed by larger sibling
    r5_pre_sdk = sdk_factory()
    try:
        pre_res = r5_pre_sdk._ingest({"entities": r5_f2_entities[:2], "connections": [r5_c_small]})
        pre_small_id = pre_res["ids"]["connections"][0]
        both_res = r5_pre_sdk._ingest(
            {"entities": r5_f2_entities, "connections": [r5_c_large, r5_c_small]}
        )
        assert both_res["created"]["connections"] == 1 and both_res["deduped"]["connections"] == 1, both_res
        large_id, dedup_small_id = both_res["ids"]["connections"]
        assert dedup_small_id == pre_small_id
        assert large_id != pre_small_id
    finally:
        r5_pre_sdk.close()

    # Genuine interrupted partial (single idx=0 edge, no sibling smaller connection) still absorbs
    r5_part_sdk = sdk_factory()
    try:
        pa = r5_part_sdk._create_object("Part Alpha", "product-strategy:component")["id"]
        pb = r5_part_sdk._create_object("Part Beta", "product-strategy:component")["id"]
        pc = r5_part_sdk._create_object("Part Gamma", "product-strategy:component")["id"]
        g_part = r5_part_sdk._get_proj().g
        g_part.query(
            "MATCH (a:Object {id: $aid}) "
            "CREATE (o:Point {id: 'op-genuine-partial-serves', is_operator: true, op_type: 'IMPL', "
            "label: 'serves', direction: '->', status: 'draft'})-[:IMPL {idx: 0}]->(a), "
            "(a)-[:INPUT {idx: 0}]->(o)",
            params={"aid": pa},
        )
        part_res = r5_part_sdk._ingest({
            "connections": [
                {"from": pa, "to": [pb, pc], "operator": "IMPL", "reify": True, "semantics": "serves"}
            ]
        })
        assert part_res["created"]["connections"] == 0 and part_res["deduped"]["connections"] == 1, part_res
        assert part_res["ids"]["connections"] == ["op-genuine-partial-serves"], part_res
        assert any("operator_absorb_completed:op-genuine-partial-serves:" in w for w in part_res["warnings"]), part_res
    finally:
        r5_part_sdk.close()

    # PR #17128 R6 Finding 1: replay point key/content resolution in bundle
    # order (including keys acquired earlier in the bundle and key adoption onto
    # keyless content hits) before accepting a pre-bundle content landing.
    for key_style in ("top", "nested"):
        for reverse_pair in (False, True):
            r6_k_sdk = sdk_factory()
            try:
                old_id = r6_k_sdk._create_point("statement", "old", status="live")["id"]
                b_item = {"ref": "b", "kind": "statement", "content": "two"}
                c_item = {"ref": "c", "kind": "statement", "content": "old"}
                if key_style == "top":
                    b_item["key"] = "K"
                    c_item["key"] = "K"
                else:
                    b_item["props"] = {"key": "K"}
                    c_item["props"] = {"key": "K"}
                conns_conflict = [
                    {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ]
                if reverse_pair:
                    conns_conflict.reverse()
                conflict_bundle = {
                    "points": [
                        {"ref": "a", "kind": "statement", "content": "one"},
                        b_item,
                        c_item,
                    ],
                    "connections": conns_conflict,
                }
                viols = r6_k_sdk._validate_bundle(conflict_bundle)
                assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                    key_style, reverse_pair, viols,
                )
                with pytest.raises(BundleValidationError):
                    r6_k_sdk._ingest(conflict_bundle)
                g_k = r6_k_sdk._get_proj().g
                assert g_k.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0

                distinct_bundle = {
                    "points": [
                        {"ref": "a", "kind": "statement", "content": "one"},
                        b_item,
                        c_item,
                    ],
                    "connections": [
                        {"from": "a", "to": old_id, "operator": "IMPL", "reify": True,
                         "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                        {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                         "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                    ],
                }
                assert r6_k_sdk._validate_bundle(distinct_bundle) == []
                dres = r6_k_sdk._ingest(distinct_bundle)
                assert dres["created"]["connections"] == 2 and dres["deduped"]["connections"] == 0, dres
                assert len(set(dres["ids"]["connections"])) == 2, dres
            finally:
                r6_k_sdk.close()

    # Key adoption onto a keyless existing content hit
    r6_adopt_sdk = sdk_factory()
    try:
        old_keyless_id = r6_adopt_sdk._create_point("statement", "old", status="live")["id"]
        adopt_pts = [
            {"ref": "a", "kind": "statement", "content": "one"},
            {"ref": "b", "kind": "statement", "content": "old", "key": "K"},
            {"ref": "c", "kind": "statement", "content": "fresh", "key": "K"},
        ]
        for other_target in (old_keyless_id, "b"):
            adopt_bundle = {
                "points": adopt_pts,
                "connections": [
                    {"from": "a", "to": other_target, "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            av = r6_adopt_sdk._validate_bundle(adopt_bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in av), (
                other_target, av,
            )
            with pytest.raises(BundleValidationError):
                r6_adopt_sdk._ingest(adopt_bundle)
        g_ad = r6_adopt_sdk._get_proj().g
        assert g_ad.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0
    finally:
        r6_adopt_sdk.close()

    # PR #17128 R6 Finding 2: a completed smaller operator from an earlier
    # batch must not be absorbed by a separate larger bundle.
    for op_spec in ({"operator": "coherence"}, {"operator": "IMPL", "reify": True}):
        r6_b_sdk = sdk_factory()
        try:
            b1 = {
                "entities": [
                    {"ref": "ba", "type": "object", "name": "R6B Alpha", "objectKind": "product-strategy:component"},
                    {"ref": "bb", "type": "object", "name": "R6B Beta", "objectKind": "product-strategy:component"},
                    {"ref": "bc", "type": "object", "name": "R6B Gamma", "objectKind": "product-strategy:component"},
                ],
                "connections": [
                    {"from": "ba", "to": "bb", **op_spec,
                     "label": "serves", "semantics": "serves", "direction": "->",
                     "mitigation": {"strength": 0.2, "reason": "why"}},
                ],
            }
            res_b1 = r6_b_sdk._ingest(b1)
            assert res_b1["created"]["connections"] == 1, res_b1
            op_1 = res_b1["ids"]["connections"][0]

            b2 = {
                "entities": b1["entities"],
                "connections": [
                    {"from": "ba", "to": ["bb", "bc"], **op_spec,
                     "label": "serves", "semantics": "serves",
                     "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            res_b2 = r6_b_sdk._ingest(b2)
            assert res_b2["created"]["connections"] == 1 and res_b2["deduped"]["connections"] == 0, res_b2
            assert not any("operator_absorb_completed" in w for w in res_b2["warnings"]), res_b2
            op_2 = res_b2["ids"]["connections"][0]
            assert op_2 != op_1

            g_b = r6_b_sdk._get_proj().g
            b_rows = g_b.ro_query(
                "MATCH (o:Point {is_operator: true})-[:mitigated_by]->(m:Point) "
                "OPTIONAL MATCH (o)-[:IMPL]->(t) "
                "RETURN o.id, m.mitigation_strength, count(DISTINCT t.id)"
            ).result_set
            by_id = {r[0]: (r[1], r[2]) for r in b_rows}
            assert by_id[op_1][0] == pytest.approx(0.2) and by_id[op_1][1] == 2, by_id
            assert by_id[op_2][0] == pytest.approx(0.5) and by_id[op_2][1] == 3, by_id

            for _ in range(2):
                res_rep = r6_b_sdk._ingest(b2)
                assert res_rep["created"]["connections"] == 0 and res_rep["deduped"]["connections"] == 1, res_rep
                assert res_rep["ids"]["connections"] == [op_2], res_rep
        finally:
            r6_b_sdk.close()

    # PR #17128 R6 Finding 3: unhashable label values must not crash sibling
    # lookup key construction after Phase-1 returns [].
    for bad_label in ([], {}):
        r6_l_sdk = sdk_factory()
        try:
            lbl_bundle = {
                "points": [
                    {"ref": "la", "kind": "statement", "content": "one"},
                    {"ref": "lb", "kind": "statement", "content": "two"},
                ],
                "connections": [
                    {"from": "la", "to": "lb", "operator": "IMPL", "reify": True, "label": bad_label}
                ],
            }
            assert r6_l_sdk._validate_bundle(lbl_bundle) == []
            lres = r6_l_sdk._ingest(lbl_bundle)
            assert lres["created"]["connections"] == 1, lres
        finally:
            r6_l_sdk.close()

    # PR #17128 R7 Finding 1: whitespace-only stored keys block key adoption
    # (both in-bundle and pre-existing), and an explicit empty key on a content
    # fold clears the stored key in replay state.
    for r7_f1_mode in ("in_bundle_ws", "existing_ws", "empty_key_clear"):
        r7_k_sdk = sdk_factory()
        try:
            if r7_f1_mode == "in_bundle_ws":
                pts = [
                    {"ref": "a", "content": "one"},
                    {"content": "old", "key": "  "},
                    {"ref": "b", "content": "old", "key": "K"},
                    {"ref": "c", "content": "new", "key": "K"},
                    {"ref": "d", "content": "new"},
                ]
            elif r7_f1_mode == "existing_ws":
                r7_k_sdk._create_point("statement", "old", key="  ", status="live")
                pts = [
                    {"ref": "a", "content": "one"},
                    {"ref": "b", "content": "old", "key": "K"},
                    {"ref": "c", "content": "new", "key": "K"},
                    {"ref": "d", "content": "new"},
                ]
            else:
                pts = [
                    {"ref": "a", "content": "one"},
                    {"ref": "b", "content": "old", "key": "K"},
                    {"content": "old", "key": ""},
                    {"ref": "c", "content": "new", "key": "K"},
                    {"ref": "d", "content": "new"},
                ]
            r7_f1_bundle = {
                "points": pts,
                "connections": [
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "d", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = r7_k_sdk._validate_bundle(r7_f1_bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                r7_f1_mode, viols,
            )
            with pytest.raises(BundleValidationError):
                r7_k_sdk._ingest(r7_f1_bundle)
            g_r7k = r7_k_sdk._get_proj().g
            assert g_r7k.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0
        finally:
            r7_k_sdk.close()

    # PR #17128 R7 Finding 2: content-fold pointKind mutation migrates key and
    # content ownership, and non-string pointKind preserves the None sentinel.
    r7_pk_sdk = sdk_factory()
    try:
        r7_pk_conflict = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K"},
                {"content": "old", **_on_fold(pointKind="observation")},
                {"ref": "c", "content": "new", "kind": "observation", "key": "K"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        pk_viols = r7_pk_sdk._validate_bundle(r7_pk_conflict)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in pk_viols), pk_viols
        with pytest.raises(BundleValidationError):
            r7_pk_sdk._ingest(r7_pk_conflict)
        g_pk = r7_pk_sdk._get_proj().g
        assert g_pk.ro_query("MATCH (o:Point {is_operator: true}) RETURN count(o)").result_set[0][0] == 0

        r7_non_str_pk = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K", "pointKind": 42},
                {"ref": "c", "content": "new", "key": "K"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert r7_pk_sdk._validate_bundle(r7_non_str_pk) == []
        ns_res = r7_pk_sdk._ingest(r7_non_str_pk)
        assert ns_res["created"]["connections"] == 2 and ns_res["deduped"]["connections"] == 0, ns_res
        assert len(set(ns_res["ids"]["connections"])) == 2, ns_res
    finally:
        r7_pk_sdk.close()

    # PR #17128 R7 Finding 3: anonymous mint tokens never collide with caller refs.
    r7_anon_sdk = sdk_factory()
    try:
        r7_anon_bundle = {
            "points": [
                {"ref": "a", "content": "one"},
                {"content": "new"},
                {"ref": "__anon_pt_1", "content": "old", "key": "K"},
                {"ref": "c", "content": "new"},
            ],
            "connections": [
                {"from": "a", "to": "__anon_pt_1", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert r7_anon_sdk._validate_bundle(r7_anon_bundle) == []
        an_res = r7_anon_sdk._ingest(r7_anon_bundle)
        assert an_res["created"]["connections"] == 2 and an_res["deduped"]["connections"] == 0, an_res
        assert len(set(an_res["ids"]["connections"])) == 2, an_res
    finally:
        r7_anon_sdk.close()

    # PR #17128 R8 Finding 1: point_kind aliases (top-level, nested, and
    # intervening content/key folds) normalize via the writer's own pipeline.
    r8_f1_cases = [
        (
            "override_lookup",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "kind": "observation", "content": "old", "key": "K"},
                {"ref": "c", "content": "new", "key": "K", "props": {"pointKind": "observation"}},
            ],
        ),
        (
            "top_mint",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K", "point_kind": "observation"},
                {"ref": "c", "content": "new", "key": "K", "kind": "observation"},
            ],
        ),
        (
            "nested_mint",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K", "props": {"point_kind": "observation"}},
                {"ref": "c", "content": "new", "key": "K", "kind": "observation"},
            ],
        ),
        (
            "content_fold",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K"},
                {"content": "old", **_on_fold(point_kind="observation")},
                {"ref": "c", "content": "new", "key": "K", "kind": "observation"},
            ],
        ),
        (
            "key_fold",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "content": "old", "key": "K"},
                {"content": "other", "key": "K", **_on_fold(point_kind="observation")},
                {"ref": "c", "content": "new", "key": "K", "kind": "observation"},
            ],
        ),
    ]
    for mode, pts in r8_f1_cases:
        r8_pk_sdk = sdk_factory()
        try:
            b = {
                "points": pts,
                "connections": [
                    {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = r8_pk_sdk._validate_bundle(b)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                mode, viols,
            )
            with pytest.raises(BundleValidationError):
                r8_pk_sdk._ingest(b)
            assert r8_pk_sdk._get_proj().g.ro_query(
                "MATCH (o:Point {is_operator: true}) RETURN count(o)"
            ).result_set[0][0] == 0
        finally:
            r8_pk_sdk.close()

    # PR #17128 R8 Finding 2: ownership migration preserves surviving holders
    # while leaving both-holders-remain inverse order intact.
    for mode, pts, expect_conflict in (
        (
            "key_migration",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "kind": "observation", "content": "old", "key": "K"},
                {"ref": "x", "content": "second", "key": "K"},
                {"content": "second", **_on_fold(pointKind="observation")},
                {"kind": "observation", "content": "old", **_on_fold(pointKind="statement")},
                {"ref": "c", "kind": "observation", "content": "new", "key": "K"},
            ],
            True,
        ),
        (
            "key_both_remain",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "kind": "observation", "content": "old", "key": "K"},
                {"ref": "x", "content": "second", "key": "K"},
                {"content": "second", **_on_fold(pointKind="observation")},
                {"ref": "c", "kind": "observation", "content": "new", "key": "K"},
            ],
            False,
        ),
        (
            "content_migration",
            [
                {"ref": "a", "content": "one"},
                {"ref": "b", "kind": "observation", "content": "same"},
                {"ref": "x", "content": "same"},
                {"content": "same", **_on_fold(pointKind="observation")},
                {"kind": "observation", "content": "same", **_on_fold(pointKind="statement")},
                {"ref": "c", "kind": "observation", "content": "same"},
            ],
            True,
        ),
    ):
        r8_h_sdk = sdk_factory()
        try:
            b = {
                "points": pts,
                "connections": [
                    {"from": "a", "to": "x", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = r8_h_sdk._validate_bundle(b)
            if expect_conflict:
                assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                    mode, viols,
                )
                with pytest.raises(BundleValidationError):
                    r8_h_sdk._ingest(b)
                assert r8_h_sdk._get_proj().g.ro_query(
                    "MATCH (o:Point {is_operator: true}) RETURN count(o)"
                ).result_set[0][0] == 0
            else:
                assert viols == [], (mode, viols)
                res_inv = r8_h_sdk._ingest(b)
                assert res_inv["created"]["connections"] == 2 and res_inv["deduped"]["connections"] == 0, res_inv
                assert len(set(res_inv["ids"]["connections"])) == 2, res_inv
        finally:
            r8_h_sdk.close()

    # PR #17128 R8 Finding 3: journal kinds never deduplicate in replay.
    for jkind in ("diary", "assessment"):
        r8_j_sdk = sdk_factory()
        try:
            jb = {
                "points": [
                    {"ref": "a", "content": "one"},
                    {"ref": "b", "kind": jkind, "content": "same"},
                    {"ref": "c", "kind": jkind, "content": "same"},
                ],
                "connections": [
                    {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            assert r8_j_sdk._validate_bundle(jb) == []
            jres = r8_j_sdk._ingest(jb)
            assert jres["created"]["connections"] == 2 and jres["deduped"]["connections"] == 0, (
                jkind, jres,
            )
            assert len(set(jres["ids"]["connections"])) == 2, (jkind, jres)
            g_j = r8_j_sdk._get_proj().g
            assert g_j.ro_query(
                "MATCH (o:Point {is_operator: true}) RETURN count(o)"
            ).result_set[0][0] == 2
            strengths = sorted(
                r[0] for r in g_j.ro_query(
                    "MATCH (o:Point {is_operator: true})-[:mitigated_by]->(m:Point) "
                    "RETURN m.mitigation_strength"
                ).result_set
            )
            assert strengths == [pytest.approx(0.2), pytest.approx(0.5)], (jkind, strengths)
        finally:
            r8_j_sdk.close()

    # R11-F2: canonical _operator_descriptor rules on JSONL deduplication
    ev_log = tmp_path / "r11_descriptor.jsonl"
    rec_sdk = TortoiseSDK(db_path=str(tmp_path / "r11_desc.db"), event_log_path=str(ev_log))
    try:
        a = rec_sdk._create_object("Desc A", "product-strategy:component")["id"]
        b = rec_sdk._create_object("Desc B", "product-strategy:component")["id"]
        idx = {
            "Desc A": [(a, "product-strategy:component")],
            "Desc B": [(b, "product-strategy:component")],
        }
        monkeypatch.setattr(rec_sdk, "_has_unprojected_jsonl_writes", lambda: True)

        # Flat PointPromoted must NOT synthesize edges or fake written=1
        ev_log.write_text(
            json.dumps({
                "type": "PointPromoted",
                "point": {
                    "id": "op-flat-pt-promo",
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "inputs": [a, b],
                },
            }) + "\n",
            encoding="utf-8",
        )
        assert rec_sdk._find_live_binary_operator(
            "coherence", a, b, label="serves", direction="->", semantics="serves"
        ) is None
        receipt_new = apply_relation_edges(
            rec_sdk, [{"src": "Desc A", "dst": "Desc B", "predicate": "serves"}], idx
        )
        assert receipt_new["written"] == 1
        assert receipt_new["edges"][0]["operator_id"] != "op-flat-pt-promo"
        assert receipt_new["edges"][0]["created"] is True

        # Retry reusing real live operator reports created=False (R11-F3)
        receipt_reuse = apply_relation_edges(
            rec_sdk, [{"src": "Desc A", "dst": "Desc B", "predicate": "serves"}], idx
        )
        assert receipt_reuse["edges"][0]["operator_id"] == receipt_new["edges"][0]["operator_id"]
        assert receipt_reuse["edges"][0]["created"] is False

        # Empty cache tests for incomplete OperatorAdded and OperatorPromoted(operator=None) vs flat OperatorPromoted
        a2 = rec_sdk._create_object("Desc A2", "product-strategy:component")["id"]
        b2 = rec_sdk._create_object("Desc B2", "product-strategy:component")["id"]
        ev_log.write_text(
            json.dumps({
                "type": "OperatorAdded",
                "point": {
                    "id": "op-missing-desc-type",
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "operator": {"inputs": [a2, b2]},
                },
            }) + "\n",
            encoding="utf-8",
        )
        assert rec_sdk._find_live_binary_operator(
            "coherence", a2, b2, label="serves", direction="->", semantics="serves"
        ) is None

        ev_log.write_text(
            json.dumps({
                "type": "OperatorPromoted",
                "point": {
                    "id": "op-promo-null-key",
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "operator": None,
                    "inputs": [a2, b2],
                },
            }) + "\n",
            encoding="utf-8",
        )
        assert rec_sdk._find_live_binary_operator(
            "coherence", a2, b2, label="serves", direction="->", semantics="serves"
        ) is None

        ev_log.write_text(
            json.dumps({
                "type": "OperatorPromoted",
                "point": {
                    "id": "op-promo-flat-synth",
                    "is_operator": True,
                    "op_type": "coherence",
                    "label": "serves",
                    "direction": "->",
                    "status": "live",
                    "inputs": [a2, b2],
                },
            }) + "\n",
            encoding="utf-8",
        )
        assert rec_sdk._find_live_binary_operator(
            "coherence", a2, b2, label="serves", direction="->", semantics="serves"
        ) == "op-promo-flat-synth"
    finally:
        rec_sdk.close()

    # R11-F3: capture assembly appends newly minted serves operator_id once and ignores reused operators
    cap_sdk = sdk_factory()
    try:
        cap_out = {
            "payload": {
                "entities": [
                    {"name": "Cap Prov", "kind": "product-strategy:component"},
                    {"name": "Cap Cons", "kind": "product-strategy:component"},
                ],
                "points": [],
                "events": [],
                "operators": [],
            },
            "relations": [
                {"src": "Cap Prov", "dst": "Cap Cons", "predicate": "serves"},
                {"src": "Cap Prov", "dst": "Cap Cons", "predicate": "related"},
            ],
            "errors": [],
            "warnings": [],
            "stats": {},
        }
        conv = [{"role": "user", "content": "Cap Prov serves Cap Cons"}]
        with patch("tortoise.extractor_v2.extract_session_v2", return_value=cap_out):
            _pts1, meta1 = cap_sdk._extract_session_v2(
                conv, "sess-r11-1", "2026-12-23T00:00:00Z", model_override=object()
            )
            _pts2, meta2 = cap_sdk._extract_session_v2(
                conv, "sess-r11-2", "2026-12-23T00:01:00Z", model_override=object()
            )
        rw1 = meta1["relation_write"]["edges"][0]
        assert rw1["created"] is True
        assert meta1["operator_ids"] == [rw1["operator_id"]], meta1
        rw2 = meta2["relation_write"]["edges"][0]
        assert rw2["operator_id"] == rw1["operator_id"]
        assert rw2["created"] is False
        assert meta2["operator_ids"] == [], meta2
    finally:
        cap_sdk.close()


def test_r9f1_surviving_content_holder_and_hash_tiering(sdk_factory):
    """PR #17128 R9-F1: content lookup loads surviving holders and preserves hash tiering."""
    from tortoise.exceptions import BundleValidationError

    # Case 1: two hash-bearing pre-existing holders; migrating the winner exposes survivor.
    sdk1 = sdk_factory()
    try:
        p_a = sdk1._create_point("observation", "same", id="r9f1_a", dedup=False)
        p_b = sdk1._create_point("observation", "same", id="r9f1_b", dedup=False)
        assert p_a["id"] == "r9f1_a" and p_b["id"] == "r9f1_b"
        assert sdk1._find_point_by_content("same", pointKind="observation") == "r9f1_a"
        assert sdk1._find_point_by_content("same", pointKind="observation", _all=True) == (
            ["r9f1_a", "r9f1_b"],
            [],
        )
        bundle = {
            "points": [
                {"ref": "a", "content": "one"},
                {"kind": "observation", "content": "same", **_on_fold(pointKind="statement")},
                {"ref": "c", "kind": "observation", "content": "same"},
            ],
            "connections": [
                {"from": "a", "to": "r9f1_b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk1._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk1._ingest(bundle)
        assert sdk1._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk1.close()

    # Case 2: hash-bearing r9f1_z outranks hash-less r9f1_a until r9f1_z migrates away.
    sdk2 = sdk_factory()
    try:
        sdk2._create_point("observation", "same-tier", id="r9f1_z", dedup=False)
        sdk2._create_point("observation", "same-tier", id="r9f1_a", dedup=False)
        sdk2._get_proj().g.query(
            "MATCH (n:Point {id:'r9f1_a'}) REMOVE n.content_hash"
        )
        assert sdk2._find_point_by_content("same-tier", pointKind="observation") == "r9f1_z"
        assert sdk2._find_point_by_content("same-tier", pointKind="observation", _all=True) == (
            ["r9f1_z"],
            ["r9f1_a"],
        )

        # Before migration: hash-bearing r9f1_z wins despite r9f1_a < r9f1_z.
        pre_mig_conflict = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "c", "kind": "observation", "content": "same-tier"},
            ],
            "connections": [
                {"from": "a", "to": "r9f1_z", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_pre = sdk2._validate_bundle(pre_mig_conflict)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_pre), (
            viols_pre,
        )

        pre_mig_distinct = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "c", "kind": "observation", "content": "same-tier"},
            ],
            "connections": [
                {"from": "a", "to": "r9f1_a", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk2._validate_bundle(pre_mig_distinct) == []

        # After migrating r9f1_z to statement: hash-less r9f1_a becomes the fallback winner.
        post_mig_conflict = {
            "points": [
                {"ref": "a", "content": "one"},
                {"kind": "observation", "content": "same-tier", **_on_fold(pointKind="statement")},
                {"ref": "c", "kind": "observation", "content": "same-tier"},
            ],
            "connections": [
                {"from": "a", "to": "r9f1_a", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_post = sdk2._validate_bundle(post_mig_conflict)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_post), (
            viols_post,
        )
        with pytest.raises(BundleValidationError):
            sdk2._ingest(post_mig_conflict)
        assert sdk2._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk2.close()


@pytest.mark.parametrize(
    ("b_id", "y_id", "winner_id", "loser_id"),
    [
        ("r9f2_a", "r9f2_z", "r9f2_a", "r9f2_z"),
        ("r9f2_z", "r9f2_a", "r9f2_a", "r9f2_z"),
    ],
)
def test_r9f2_discovery_order_independence(sdk_factory, b_id, y_id, winner_id, loser_id):
    """PR #17128 R9-F2: holder selection follows n.id ASC regardless of discovery order."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "migrate-me", id=y_id, key="K", dedup=False)
        sdk._create_point("observation", "stay", id=b_id, key="K", dedup=False)

        pts = [
            {"ref": "a", "content": "one"},
            {"kind": "statement", "content": "migrate-me", **_on_fold(pointKind="observation")},
            {"ref": "c", "kind": "observation", "content": "new", "key": "K"},
        ]
        conflict_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": winner_id, "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(conflict_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(conflict_bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0

        distinct_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": loser_id, "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk._validate_bundle(distinct_bundle) == []
        res = sdk._ingest(distinct_bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk.close()


def test_r9f3_same_value_update_stability(sdk_factory):
    """PR #17128 R9-F3: same-value pointKind/key reassertion never flips winning holder."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point("observation", "same", id="r9f3_a", key="K", dedup=False)
        sdk._create_point("observation", "same", id="r9f3_b", key="K", dedup=False)

        pts = [
            {"ref": "a", "content": "one"},
            {"kind": "observation", "content": "same", "key": "K", "pointKind": "observation"},
            {"ref": "c", "kind": "observation", "content": "same", "key": "K"},
        ]
        conflict_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": "r9f3_a", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(conflict_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(conflict_bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0

        distinct_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": "r9f3_b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk._validate_bundle(distinct_bundle) == []
        res = sdk._ingest(distinct_bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
        assert res["ids"]["refs"]["c"] == "r9f3_a", res
    finally:
        sdk.close()


def test_r9_monotonic_ulid_and_custom_id_order(sdk_factory):
    """PR #17128 R9: ulid() is strictly monotonic and matches replay vs custom IDs."""
    import re

    from tortoise.exceptions import BundleValidationError
    from tortoise.ids import ulid

    pat = re.compile(r"^[0-9a-f]+-[0-9a-f]{12}$")
    prev = ulid()
    draws = [ulid() for _ in range(64)]
    assert prev < draws[0]
    assert all(pat.match(u) for u in [prev, *draws])
    assert all(draws[i] < draws[i + 1] for i in range(len(draws) - 1))

    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "move-custom", id="pt_r9_custom", key="K", dedup=False)
        pts = [
            {"ref": "a", "content": "one"},
            {"ref": "m", "kind": "observation", "content": "fresh-obs", "key": "K"},
            {"kind": "statement", "content": "move-custom", **_on_fold(pointKind="observation")},
            {"ref": "c", "kind": "observation", "content": "lookup-k", "key": "K"},
        ]
        conflict_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": "m", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(conflict_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(conflict_bundle)

        distinct_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": "pt_r9_custom", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk._validate_bundle(distinct_bundle) == []
        res = sdk._ingest(distinct_bundle)
        assert res["ids"]["refs"]["m"] < "pt_r9_custom"
        assert res["ids"]["refs"]["c"] == res["ids"]["refs"]["m"]
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk.close()


def test_r10f1_reserved_mint_id_survives_clock_advance(sdk_factory, monkeypatch):
    """PR #17128 R10-F1: Phase 2 reuses Phase-1 reserved mint IDs even after clock advances."""
    from tortoise import ids as ids_mod
    from tortoise.exceptions import BundleValidationError

    orig_ms, orig_rand = ids_mod._ULID_LAST_MS, ids_mod._ULID_LAST_RAND
    clock = [1_800_000_000.0]
    existing_id = f"{int(clock[0] * 1000) + 1:x}-ffffffffffff"
    monkeypatch.setattr(ids_mod.time, "time", lambda: clock[0])
    ids_mod._ULID_LAST_MS = -1
    ids_mod._ULID_LAST_RAND = -1
    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "move-existing", id=existing_id, key="K", dedup=False)
        pts = [
            {"ref": "a", "content": "one"},
            {"ref": "m", "kind": "observation", "content": "fresh-obs", "key": "K"},
            {"kind": "statement", "content": "move-existing", **_on_fold(pointKind="observation")},
            {"ref": "c", "kind": "observation", "content": "lookup-k", "key": "K"},
        ]
        conflict_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": "m", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(conflict_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(conflict_bundle)

        distinct_bundle = {
            "points": pts,
            "connections": [
                {"from": "a", "to": existing_id, "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        real_validate = sdk._validate_bundle

        def _validate_then_tick(*args, **kwargs):
            out = real_validate(*args, **kwargs)
            # Advance clock past existing_id before Phase 2 creates points.
            clock[0] += 0.005
            return out

        monkeypatch.setattr(sdk, "_validate_bundle", _validate_then_tick)
        res = sdk._ingest(distinct_bundle)
        assert res["ids"]["refs"]["m"] < existing_id
        assert res["ids"]["refs"]["c"] == res["ids"]["refs"]["m"]
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk.close()
        ids_mod._ULID_LAST_MS = orig_ms
        ids_mod._ULID_LAST_RAND = orig_rand


def test_r10f2_duplicate_explicit_mint_id_rejected_and_fold_allowed(sdk_factory):
    """PR #17128 R10-F2: colliding explicit mint IDs are refused; idempotent folds succeed."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point("observation", "old", id="dual", key="K", dedup=False)
        colliding_graph = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "id": "dual", "content": "new", "key": "L"},
                {"content": "new", "pointKind": "decision"},
                {"ref": "c", "kind": "decision", "content": "fresh", "key": "K"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(colliding_graph)
        assert any("explicit id" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(colliding_graph)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0

        colliding_in_bundle = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "id": "dup_local", "content": "first"},
                {"ref": "c", "id": "dup_local", "content": "second"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_local = sdk._validate_bundle(colliding_in_bundle)
        assert any("explicit id" in str(v.get("message", "")) for v in viols_local), viols_local
        with pytest.raises(BundleValidationError):
            sdk._ingest(colliding_in_bundle)

        # Legitimate idempotent fold onto the existing node carrying explicit id="dual" passes.
        fold_ok = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "kind": "observation", "id": "dual", "content": "old", "key": "K"},
                {"ref": "c", "content": "other"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk._validate_bundle(fold_ok) == []
        res = sdk._ingest(fold_ok)
        assert res["ids"]["refs"]["b"] == "dual"
    finally:
        sdk.close()


def test_r10f3_replay_lookup_errors_propagate_fail_closed(sdk_factory, monkeypatch):
    """PR #17128 R10-F3: graph query failures inside replay never silently return []."""
    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "same", id="old_pt")
        bundle = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "c", "content": "same"},
            ],
            "connections": [
                {"from": "a", "to": "old_pt", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        proj = sdk._get_proj()
        real_query = type(proj.g).query

        def _boom(self, q, **kwargs):
            if "RETURN ID(n), n.id, n.pointKind, n.key, n.content_hash, n.content" in q:
                raise TimeoutError("simulated lookup timeout")
            return real_query(self, q, **kwargs)

        monkeypatch.setattr(type(proj.g), "query", _boom)
        with pytest.raises(TimeoutError, match="simulated lookup timeout"):
            sdk._validate_bundle(bundle)
    finally:
        sdk.close()


def test_r10f4_padded_keys_match_writer_with_and_without_key_index(sdk_factory):
    """PR #17128 R10-F4: padded-key matching mirrors index presence in both phases."""
    from tortoise.exceptions import BundleValidationError

    bundle = {
        "points": [
            {"ref": "a", "content": "one"},
            {"ref": "b", "content": "old"},
            {"ref": "x", "content": "extra", "key": " K "},
            {"ref": "c", "content": "old", "key": "K"},
        ],
        "connections": [
            {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
        ],
    }

    # With operational Point(key) index: " K " matches "K" so c folds onto x (distinct from b).
    sdk_idx = sdk_factory()
    try:
        assert sdk_idx._validate_bundle(bundle) == []
        res = sdk_idx._ingest(bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk_idx.close()

    # Without Point(key) index: label scan misses " K " so c folds onto b by content (conflict).
    sdk_noidx = sdk_factory()
    try:
        sdk_noidx._get_proj().g.query("DROP INDEX ON :Point(key)")
        viols = sdk_noidx._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk_noidx._ingest(bundle)
        assert sdk_noidx._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk_noidx.close()


def test_r10f5_connection_bearing_bundle_query_count_is_o1(sdk_factory):
    """PR #17128 R10-F5/R11: _validate_bundle query count stays O(1) with late refs."""
    from unittest.mock import patch

    sdk = sdk_factory()
    try:
        def _count(bundle, names=None):
            # Other SDKs can initialize indexes while validation runs. Count
            # only calls on the graph whose bundle size we are varying.
            graph = sdk._get_proj().g
            calls = 0

            def observe(method):
                def count(self, *args, **kwargs):
                    nonlocal calls
                    if self is graph:
                        calls += 1
                    return method(self, *args, **kwargs)
                return count

            cls = type(graph)
            with patch.object(cls, "query", observe(cls.query)), patch.object(
                cls, "ro_query", observe(cls.ro_query)
            ):
                if names is None:
                    assert sdk._validate_bundle(bundle) == []
                else:
                    sdk._bundle_endpoint_identities(bundle, names)
            return calls

        conns = [
            {"from": "r0", "to": "r1", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "r0", "to": "r2", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
        ]
        b3 = {
            "points": [{"ref": f"r{i}", "content": f"pt-{i}"} for i in range(3)],
            "connections": conns,
        }
        b200_early = {
            "points": (
                [{"ref": f"r{i}", "content": f"pt-{i}"} for i in range(3)]
                + [{"content": f"pad-{i}"} for i in range(197)]
            ),
            "connections": conns,
        }
        b200_late = {
            "points": (
                [{"content": f"pad-{i}"} for i in range(197)]
                + [{"ref": f"r{i}", "content": f"pt-{i}"} for i in range(3)]
            ),
            "connections": conns,
        }
        q3 = _count(b3)
        q200_early = _count(b200_early)
        q200_late = _count(b200_late)
        assert q3 > 0
        assert q200_early == q3, (q3, q200_early)
        assert q200_late == q3, (q3, q200_late)

        ent_conns = [
            {"from": "e0", "to": "e1", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "e0", "to": "e2", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
        ]
        e3 = {
            "entities": [
                {"ref": f"e{i}", "type": "object", "name": f"Obj Ref {i}"}
                for i in range(3)
            ],
            "connections": ent_conns,
        }
        e50_late = {
            "entities": (
                [{"type": "object", "name": f"Unref Obj {i}"} for i in range(50)]
                + [
                    {"ref": f"e{i}", "type": "object", "name": f"Obj Ref {i}"}
                    for i in range(3)
                ]
            ),
            "connections": ent_conns,
        }

        qe3 = _count(e3, {"e0", "e1", "e2"})
        qe50_late = _count(e50_late, {"e0", "e1", "e2"})
        assert qe3 > 0
        assert qe50_late == qe3, (qe3, qe50_late)
    finally:
        sdk.close()


def test_r10f6_identical_aliased_self_loop_dedups_cleanly(sdk_factory):
    """PR #17128 R10-F6: identical aliased self-loops are not reversed-pair contradictions."""
    sdk = sdk_factory()
    try:
        bundle = {
            "points": [
                {"ref": "x", "content": "same"},
                {"ref": "y", "content": "same"},
            ],
            "connections": [
                {"from": "x", "to": "y", "operator": "IMPL", "reify": True},
                {"from": "x", "to": "y", "operator": "IMPL", "reify": True},
            ],
        }
        assert sdk._validate_bundle(bundle) == []
        res = sdk._ingest(bundle)
        assert len(res["ids"]["connections"]) == 2
        assert res["ids"]["connections"][0] == res["ids"]["connections"][1]
    finally:
        sdk.close()


def test_r10f7_ulid_fork_safety(monkeypatch):
    """PR #17128 R10-F7: ulid() resets lock and generator state in forked children."""
    import os
    import signal
    import threading

    from tortoise import ids as ids_mod

    if not hasattr(os, "fork"):
        pytest.skip("os.fork unavailable")

    orig_ms, orig_rand = ids_mod._ULID_LAST_MS, ids_mod._ULID_LAST_RAND
    monkeypatch.setattr(ids_mod.time, "time", lambda: 1_900_000_000.0)
    try:
        _ = ids_mod.ulid()
        r_fd, w_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r_fd)
            try:
                child_id = ids_mod.ulid()
                os.write(w_fd, child_id.encode("ascii"))
                os.close(w_fd)
                os._exit(0)
            except BaseException:
                os._exit(1)
        os.close(w_fd)
        parent_id = ids_mod.ulid()
        child_id = os.read(r_fd, 128).decode("ascii")
        os.close(r_fd)
        _, status = os.waitpid(pid, 0)
        assert status == 0
        assert child_id and parent_id != child_id

        locked = threading.Event()
        release = threading.Event()

        def _hold_lock():
            with ids_mod._ULID_LOCK:
                locked.set()
                release.wait(timeout=5)

        t = threading.Thread(target=_hold_lock)
        t.start()
        assert locked.wait(timeout=2)
        r_fd2, w_fd2 = os.pipe()
        pid2 = os.fork()
        if pid2 == 0:
            os.close(r_fd2)
            signal.alarm(2)
            try:
                cid = ids_mod.ulid()
                os.write(w_fd2, cid.encode("ascii"))
                os.close(w_fd2)
                os._exit(0)
            except BaseException:
                os._exit(1)
        os.close(w_fd2)
        release.set()
        t.join(timeout=5)
        cid2 = os.read(r_fd2, 128).decode("ascii")
        os.close(r_fd2)
        _, status2 = os.waitpid(pid2, 0)
        assert status2 == 0
        assert cid2
    finally:
        ids_mod._ULID_LAST_MS = orig_ms
        ids_mod._ULID_LAST_RAND = orig_rand


def test_r11f1_reserved_id_refused_across_all_doors(sdk_factory, monkeypatch):
    """PR #17128 R11-F1: _reserved_id is refused across MCP, public SDK, and nested bundles."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        monkeypatch.setattr(ms, "_get_org_sdk", lambda: sdk)

        # MCP point-creation door refuses _reserved_id and writes nothing.
        mcp_res = ms.tortoise_create_entity(
            "point", "forged via mcp", props={"_reserved_id": "forged_mcp_id"}
        )
        assert "error" in mcp_res, mcp_res
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point {id: 'forged_mcp_id'}) RETURN count(n)"
        ).result_set[0][0] == 0

        # Public SDK create_entity door refuses _reserved_id.
        with pytest.raises(ValueError, match="_reserved_id"):
            sdk.create_entity("point", "forged via sdk", _reserved_id="forged_sdk_id")
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point {id: 'forged_sdk_id'}) RETURN count(n)"
        ).result_set[0][0] == 0

        # Bundle top-level, nested props, and double-nested props all fail Phase 1.
        for label, item in (
            ("top", {"content": "b1", "_reserved_id": "forged_b1"}),
            ("nested", {"content": "b2", "props": {"_reserved_id": "forged_b2"}}),
            (
                "double_nested",
                {"content": "b3", "props": {"props": {"_reserved_id": "forged_b3"}}},
            ),
        ):
            bundle = {"points": [item]}
            viols = sdk._validate_bundle(bundle)
            assert any("_reserved_id" in str(v.get("message", "")) for v in viols), (
                label, viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point) WHERE n.content IN ['b1','b2','b3'] RETURN count(n)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r11f2_explicit_id_collision_validated_across_whole_bundle(sdk_factory):
    """PR #17128 R11-F2: explicit-ID collisions are caught regardless of conn count."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        # 2 connections + unreferenced 4th point colliding with b's explicit id.
        b_two = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "id": "dup", "content": "two"},
                {"ref": "c", "content": "three"},
                {"id": "dup", "content": "four"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        v_two = sdk._validate_bundle(b_two)
        assert any("explicit id" in str(v.get("message", "")) for v in v_two), v_two
        with pytest.raises(BundleValidationError):
            sdk._ingest(b_two)
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point {id: 'dup'}) RETURN count(n)"
        ).result_set[0][0] == 0

        # 1 connection + colliding explicit IDs.
        b_one = {
            "points": [
                {"ref": "a", "content": "one"},
                {"ref": "b", "id": "dup1", "content": "two"},
                {"id": "dup1", "content": "three"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves"},
            ],
        }
        v_one = sdk._validate_bundle(b_one)
        assert any("explicit id" in str(v.get("message", "")) for v in v_one), v_one
        with pytest.raises(BundleValidationError):
            sdk._ingest(b_one)

        # 0 connections + colliding explicit ID against pre-existing graph node.
        sdk._create_point("statement", "existing-zero", id="existing_zero", dedup=False)
        b_zero_collide = {
            "points": [{"id": "existing_zero", "content": "brand-new-content"}],
        }
        v_zero = sdk._validate_bundle(b_zero_collide)
        assert any("explicit id" in str(v.get("message", "")) for v in v_zero), v_zero
        with pytest.raises(BundleValidationError):
            sdk._ingest(b_zero_collide)

        # 0 connections + legitimate idempotent explicit-ID fold succeeds.
        b_zero_fold = {
            "points": [{"id": "existing_zero", "content": "existing-zero"}],
        }
        assert sdk._validate_bundle(b_zero_fold) == []
        res = sdk._ingest(b_zero_fold)
        assert res["ids"]["points"] == ["existing_zero"]
    finally:
        sdk.close()


def test_r11f3_physical_sibling_fanout_loads_unseen_siblings(sdk_factory):
    """PR #17128 R11-F3: unseen physical siblings sharing a folded id update in replay."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "statement content", id="dual", dedup=False)
        sdk._create_point("observation", "unmentioned", id="dual", dedup=False)
        bundle = {
            "points": [
                {"ref": "a", "content": "anchor"},
                {"ref": "b", "kind": "statement", "content": "statement content", "key": "K"},
                {"ref": "c", "kind": "observation", "content": "new", "key": "K"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r11f4_paraphrase_folds_caught_in_connection_conflict_detection(sdk_factory):
    """PR #17128 R11-F4: authored paraphrase folds are reflected before conflict checks."""
    from tortoise.exceptions import BundleValidationError

    text_b = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    text_c = "The 31,000 pound cash buffer is committed to March supplier payments."

    sdk = sdk_factory()
    try:
        conflict_bundle = {
            "points": [
                {"ref": "a", "content": "anchor"},
                {"ref": "b", "content": text_b},
                {"ref": "c", "content": text_c},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(conflict_bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(conflict_bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0

        # Explicit-ID exclusion preserves distinct points (writer never paraphrases explicit IDs).
        explicit_bundle = {
            "points": [
                {"ref": "a", "content": "anchor"},
                {"ref": "b", "content": text_b},
                {"ref": "c", "id": "explicit_no_paraphrase", "content": text_c},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        assert sdk._validate_bundle(explicit_bundle) == []
        res = sdk._ingest(explicit_bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk.close()


def test_r11f5_standalone_serves_operator_preserved_against_partial_absorb(sdk_factory):
    """PR #17128 R11-F5: completed standalone serves operators are never partially absorbed."""
    for targets in (["cc", "bb"], ["bb", "cc"]):
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
            sdk._create_point("statement", "Beta node", id="bb", dedup=False)
            sdk._create_point("statement", "Gamma node", id="cc", dedup=False)
            linked = sdk.link_entities("serves", "aa", "bb")
            orig_oid = linked["id"]
            g = sdk._get_proj().g
            orig_before = sorted(
                (r[0], r[1])
                for r in g.ro_query(
                    "MATCH (o:Point {id: $oid})-[r]->(t) "
                    "WHERE type(r) <> 'mitigated_by' "
                    "RETURN r.idx, t.id",
                    params={"oid": orig_oid},
                ).result_set
            )
            assert orig_before == [(0, "aa"), (1, "bb")], orig_before

            res = sdk._ingest({
                "connections": [{
                    "from": "aa",
                    "to": targets,
                    "operator": "coherence",
                    "semantics": "serves",
                }],
            })
            assert res["created"]["connections"] == 1 and res["deduped"]["connections"] == 0, (
                targets, res,
            )
            new_oid = res["ids"]["connections"][0]
            assert new_oid != orig_oid

            orig_after = sorted(
                (r[0], r[1])
                for r in g.ro_query(
                    "MATCH (o:Point {id: $oid})-[r]->(t) "
                    "WHERE type(r) <> 'mitigated_by' "
                    "RETURN r.idx, t.id",
                    params={"oid": orig_oid},
                ).result_set
            )
            assert orig_after == [(0, "aa"), (1, "bb")], (targets, orig_after)

            new_edges = sorted(
                (r[0], r[1])
                for r in g.ro_query(
                    "MATCH (o:Point {id: $oid})-[r]->(t) "
                    "WHERE type(r) <> 'mitigated_by' "
                    "RETURN r.idx, t.id",
                    params={"oid": new_oid},
                ).result_set
            )
            assert new_edges == [(0, "aa"), (1, targets[0]), (2, targets[1])], (
                targets, new_edges,
            )
        finally:
            sdk.close()


def test_r11f6_non_string_explicit_ids_rejected_cleanly_at_phase1(sdk_factory):
    """PR #17128 R11-F6: non-string explicit point IDs fail aggregated Phase-1 validation."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        for label, item in (
            ("list", {"ref": "b", "id": [], "content": "x"}),
            ("dict", {"ref": "b", "id": {}, "content": "x"}),
            ("int", {"ref": "b", "id": 3, "content": "x"}),
            ("nested_int", {"ref": "b", "content": "x", "props": {"id": 3}}),
        ):
            bundle = {
                "points": [
                    {"ref": "a", "content": "anchor"},
                    item,
                    {"ref": "c", "content": "other"},
                ],
                "connections": [
                    {"from": "a", "to": ["b"], "operator": "IMPL", "reify": True,
                     "semantics": "serves"},
                    {"from": "a", "to": ["c"], "operator": "IMPL", "reify": True,
                     "semantics": "serves"},
                ],
            }
            viols = sdk._validate_bundle(bundle)
            assert any("id must be a string" in str(v.get("message", "")) for v in viols), (
                label, viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (n:Point) WHERE n.content IN ['anchor','x','other'] RETURN count(n)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r12f1_serves_partial_absorb_uses_committed_inputs(sdk_factory):
    """PR #17128 R12-F1: serves partial-absorb uses committed OperatorAdded inputs."""
    from unittest.mock import patch

    # (a) Interrupted auto-promotion serves(A -> [B, C]) before idx=2 is absorbed on retry.
    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
        sdk._create_point("statement", "Beta node", id="bb", dedup=False)
        sdk._create_point("statement", "Gamma node", id="cc", dedup=False)
        bundle = {
            "connections": [{
                "from": "aa",
                "to": ["bb", "cc"],
                "operator": "coherence",
                "label": "serves",
            }],
        }
        g = sdk._get_proj().g
        real_q = type(g).query

        def _interrupt_idx2(self, q, **kwargs):
            params = kwargs.get("params") or {}
            if "CREATE (o)-[" in q and params.get("i") == 2:
                raise RuntimeError("simulated crash before idx=2")
            return real_q(self, q, **kwargs)

        with (
            patch.object(type(g), "query", _interrupt_idx2),
            pytest.raises(RuntimeError, match="simulated crash before idx=2"),
        ):
            sdk._ingest(bundle, promotion_policy="auto")

        partial_rows = g.ro_query(
            "MATCH (o:Point {is_operator: true, op_type: 'coherence', label: 'serves'}) "
            "RETURN o.id, o.status, o.batch_id"
        ).result_set
        assert len(partial_rows) == 1
        partial_oid, partial_status, partial_bid = partial_rows[0]
        assert partial_status == "live" and partial_bid is None, partial_rows

        res = sdk._ingest(bundle, promotion_policy="auto")
        assert res["ids"]["connections"] == [partial_oid], res
        ops_after = g.ro_query(
            "MATCH (o:Point {is_operator: true, op_type: 'coherence', label: 'serves'}) "
            "RETURN o.id"
        ).result_set
        assert [r[0] for r in ops_after] == [partial_oid], ops_after
        edges_after = sorted(
            (r[0], r[1])
            for r in g.ro_query(
                "MATCH (o:Point {id: $oid})-[r]->(t) "
                "WHERE type(r) <> 'mitigated_by' RETURN r.idx, t.id",
                params={"oid": partial_oid},
            ).result_set
        )
        assert edges_after == [(0, "aa"), (1, "bb"), (2, "cc")], edges_after
    finally:
        sdk.close()

    # (b) Standalone serves(A, B) with status removed is never expanded by serves(A, [B, C]).
    sdk2 = sdk_factory()
    try:
        sdk2._create_point("statement", "Alpha node", id="aa", dedup=False)
        sdk2._create_point("statement", "Beta node", id="bb", dedup=False)
        sdk2._create_point("statement", "Gamma node", id="cc", dedup=False)
        linked = sdk2.link_entities("serves", "aa", "bb")
        orig_oid = linked["id"]
        g2 = sdk2._get_proj().g
        g2.query("MATCH (o:Point {id: $oid}) REMOVE o.status", params={"oid": orig_oid})

        res2 = sdk2._ingest({
            "connections": [{
                "from": "aa",
                "to": ["bb", "cc"],
                "operator": "coherence",
                "semantics": "serves",
            }],
        })
        assert res2["created"]["connections"] == 1 and res2["deduped"]["connections"] == 0, res2
        new_oid = res2["ids"]["connections"][0]
        assert new_oid != orig_oid
        orig_edges = sorted(
            (r[0], r[1])
            for r in g2.ro_query(
                "MATCH (o:Point {id: $oid})-[r]->(t) "
                "WHERE type(r) <> 'mitigated_by' RETURN r.idx, t.id",
                params={"oid": orig_oid},
            ).result_set
        )
        assert orig_edges == [(0, "aa"), (1, "bb")], orig_edges
        new_edges = sorted(
            (r[0], r[1])
            for r in g2.ro_query(
                "MATCH (o:Point {id: $oid})-[r]->(t) "
                "WHERE type(r) <> 'mitigated_by' RETURN r.idx, t.id",
                params={"oid": new_oid},
            ).result_set
        )
        assert new_edges == [(0, "aa"), (1, "bb"), (2, "cc")], new_edges
    finally:
        sdk2.close()


def test_r12f2_physical_sibling_primary_key_parity_both_orders(sdk_factory):
    """PR #17128 R12-F2: replay matches _get_point's primary physical sibling key."""
    from tortoise.exceptions import BundleValidationError

    bundle = {
        "points": [
            {"ref": "a", "content": "anchor0"},
            {"ref": "b", "content": "beta0", "key": "K0"},
            {"ref": "c", "kind": "observation", "content": "gamma0", "key": "K0"},
        ],
        "connections": [
            {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
        ],
    }

    # Primary physical sibling has no key -> K0 lands -> c folds onto dual0 -> conflict.
    sdk1 = sdk_factory()
    try:
        sdk1._create_point("observation", "alpha0", id="dual0", dedup=False)
        sdk1._create_point("statement", "beta0", id="dual0", key="OLD0", dedup=False)
        viols = sdk1._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk1._ingest(bundle)
        assert sdk1._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk1.close()

    # OLD0 prevents a duplicate pair, but the operator still needs a unique physical target.
    sdk2 = sdk_factory()
    try:
        sdk2._create_point("statement", "beta0", id="dual0", key="OLD0", dedup=False)
        sdk2._create_point("observation", "alpha0", id="dual0", dedup=False)
        violations = sdk2._validate_bundle(bundle)
        assert len(violations) == 1 and "ambiguous physical address" in violations[0]["message"]
        with pytest.raises(BundleValidationError):
            sdk2._ingest(bundle)
        graph = sdk2._get_proj().g
        assert graph.ro_query("MATCH (p:Point) RETURN count(p)").result_set == [[2]]
        # With a distinct id for the other sibling the original two pairs must land.
        graph.query("MATCH (p:Point {content:'alpha0'}) SET p.id = 'other0'")
        assert sdk2._validate_bundle(bundle) == []
        res = sdk2._ingest(bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
        assert len(set(res["ids"]["connections"])) == 2, res
    finally:
        sdk2.close()


def test_r12f3_paraphrase_window_survives_kind_migration(sdk_factory):
    """PR #17128 R12-F3: kind migration bringing an older claim into window is caught."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement",
            "Our cash buffer is 31,000 pounds and is committed to the March payments.",
            id="prior",
            dedup=False,
        )
        sdk._get_proj().g.query(
            "MATCH (n:Point {id: 'prior'}) SET n.updatedAt = '2020-01-01T00:00:00+00:00'"
        )
        for i in range(1, 121):
            sdk._create_point("statement", f"noise{i}", dedup=False)
        bundle = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noise1", **_on_fold(pointKind="observation")},
                {
                    "ref": "c",
                    "content": "The 31,000 pound cash buffer is committed to March supplier payments.",
                },
            ],
            "connections": [
                {"from": "a", "to": "prior", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r12f4_reserved_generated_id_never_collides_with_explicit_id(sdk_factory, monkeypatch):
    """PR #17128 R12-F4: generated point IDs never collide with explicit bundle IDs."""
    import tortoise.ids as ids_mod

    monkeypatch.setattr(ids_mod.time, "time", lambda: 1735000000.0)
    for use_conns in (False, True):
        for explicit_first in (False, True):
            sdk = sdk_factory()
            try:
                prev = ids_mod.ulid()
                ms_hex, suffix = prev.split("-")
                next_id = f"{ms_hex}-{int(suffix, 16) + 1:012x}"
                pts = (
                    [
                        {"ref": "y", "content": f"machine-{use_conns}-{explicit_first}", "id": next_id},
                        {"ref": "x", "content": f"human-{use_conns}-{explicit_first}"},
                    ]
                    if explicit_first
                    else [
                        {"ref": "x", "content": f"human-{use_conns}-{explicit_first}"},
                        {"ref": "y", "content": f"machine-{use_conns}-{explicit_first}", "id": next_id},
                    ]
                )
                bundle = {"points": pts}
                if use_conns:
                    bundle["connections"] = [
                        {"from": "x", "to": "y", "operator": "IMPL", "reify": True,
                         "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                        {"from": "y", "to": "x", "operator": "IMPL", "reify": True,
                         "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                    ]
                assert sdk._validate_bundle(bundle) == []
                res = sdk._ingest(bundle)
                got_ids = res["ids"]["points"]
                assert len(set(got_ids)) == 2, (use_conns, explicit_first, got_ids)
                assert next_id in got_ids, (use_conns, explicit_first, next_id, got_ids)
                phys_ids = [
                    r[0]
                    for r in sdk._get_proj().g.ro_query(
                        "MATCH (n:Point) WHERE n.content STARTS WITH 'human-' "
                        "OR n.content STARTS WITH 'machine-' RETURN n.id"
                    ).result_set
                ]
                assert len(phys_ids) == 2 and len(set(phys_ids)) == 2, phys_ids
            finally:
                sdk.close()


def test_r12f5_entity_aliases_introduced_in_bundle_caught_at_phase1(sdk_factory):
    """PR #17128 R12-F5: aliases introduced earlier in the bundle resolve later entities."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        bundle = {
            "points": [{"ref": "a", "content": "anchor"}],
            "entities": [
                {"ref": "b", "type": "object", "name": "Tooling", "aliases": ["hammer"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r12f6_historical_retracted_entity_does_not_hide_live_landing(sdk_factory):
    """PR #17128 R12-F6: terminal entity incarnations do not hide the single live holder."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._get_proj().g.query(
            "CREATE (:Object {id:'old', name:'Acme', status:'retracted'}), "
            "       (:Object {id:'live', name:'Acme', status:'live'})"
        )
        bundle = {
            "points": [{"ref": "a", "content": "anchor"}],
            "entities": [{"ref": "b", "type": "object", "name": "Acme"}],
            "connections": [
                {"from": "a", "to": "b", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "live", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r12f7_entity_identity_query_count_is_o1_with_referenced_names(sdk_factory):
    """PR #17128 R12-F7: _bundle_endpoint_identities entity lookup is O(1) across N names."""
    from unittest.mock import patch

    sdk = sdk_factory()
    try:
        counts = {}
        for n in (3, 10, 50):
            bundle = {
                "entities": [
                    {"ref": f"e{i}", "type": "object", "name": f"Distinct Obj {i}"}
                    for i in range(n)
                ],
                "connections": [],
            }
            names = {f"e{i}" for i in range(n)}
            proj = sdk._get_proj()
            calls = []
            real_q = type(proj.g).query
            real_ro = type(proj.g).ro_query

            def _spy_q(self, q, _calls=calls, _real_q=real_q, **kwargs):
                _calls.append(("query", q))
                return _real_q(self, q, **kwargs)

            def _spy_ro(self, q, _calls=calls, _real_ro=real_ro, **kwargs):
                _calls.append(("ro_query", q))
                return _real_ro(self, q, **kwargs)

            with patch.object(type(proj.g), "query", _spy_q), patch.object(
                type(proj.g), "ro_query", _spy_ro
            ):
                resolved = sdk._bundle_endpoint_identities(bundle, names)
            assert len(resolved) == n
            counts[n] = len(calls)
        assert counts[3] == counts[10] == counts[50], counts
    finally:
        sdk.close()


def test_r12f8_paraphrase_query_count_is_o1_with_distinct_point_kinds(sdk_factory):
    """PR #17128 R12-F8: paraphrase preload stays O(1) regardless of distinct point kinds."""
    from unittest.mock import patch

    sdk = sdk_factory()
    try:
        for i in range(121):
            sdk._create_point("k0", f"seed-k0-{i}", dedup=False)
        counts = {}
        for n in (3, 10, 50):
            bundle = {
                "points": [
                    {"ref": f"p{i}", "kind": f"k{i}", "content": f"fresh-{n}-{i}"}
                    for i in range(n)
                ],
                "connections": [],
            }
            names = {f"p{i}" for i in range(n)}
            proj = sdk._get_proj()
            calls = []
            real_q = type(proj.g).query
            real_ro = type(proj.g).ro_query

            def _spy_q(self, q, _calls=calls, _real_q=real_q, **kwargs):
                _calls.append(("query", q))
                return _real_q(self, q, **kwargs)

            def _spy_ro(self, q, _calls=calls, _real_ro=real_ro, **kwargs):
                _calls.append(("ro_query", q))
                return _real_ro(self, q, **kwargs)

            with patch.object(type(proj.g), "query", _spy_q), patch.object(
                type(proj.g), "ro_query", _spy_ro
            ):
                resolved = sdk._bundle_endpoint_identities(bundle, names)
            assert len(resolved) == n
            counts[n] = len(calls)
        assert counts[3] == counts[10] == counts[50], counts
    finally:
        sdk.close()


def test_r13f1_interrupted_serves_and_sibling_preserves_durable_topology(sdk_factory):
    """PR #17128 R13-F1: interrupted 3-input serves + binary sibling keep exact topology."""
    from unittest.mock import patch

    for ternary_first in (True, False):
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
            sdk._create_point("statement", "Beta node", id="bb", dedup=False)
            sdk._create_point("statement", "Gamma node", id="cc", dedup=False)

            conns = [
                {
                    "from": "aa",
                    "to": ["bb", "cc"],
                    "operator": "coherence",
                    "semantics": "serves",
                },
                {
                    "from": "aa",
                    "to": "bb",
                    "operator": "coherence",
                    "semantics": "serves",
                },
            ]
            if not ternary_first:
                conns.reverse()
            bundle = {"connections": conns}

            proj = sdk._get_proj()
            real_create_op = sdk._create_operator
            interrupted_oids: list[str] = []

            def _interrupt_first(op_type, source_id, target_ids, *args, _rc=real_create_op, _seen=interrupted_oids, _proj=proj, **kwargs):
                res = _rc(op_type, source_id, target_ids, *args, **kwargs)
                if not _seen and list(target_ids) == ["bb", "cc"]:
                    oid = res["id"]
                    _seen.append(oid)
                    _proj.g.query(
                        "MATCH (o:Point {id: $oid})-[r]->(t) WHERE r.idx = 2 DELETE r",
                        params={"oid": oid},
                    )
                    _proj.g.query(
                        "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) WHERE r.idx = 2 DELETE r",
                        params={"oid": oid},
                    )
                    raise RuntimeError("simulated interruption before slot 2")
                return res

            with (
                patch.object(sdk, "_create_operator", side_effect=_interrupt_first),
                pytest.raises(RuntimeError, match="simulated interruption"),
            ):
                sdk._ingest(bundle)
            assert len(interrupted_oids) == 1
            interrupted_oid = interrupted_oids[0]

            res = sdk._ingest(bundle)
            expected_created = 1 if ternary_first else 0
            expected_deduped = 1 if ternary_first else 2
            assert (
                res["created"]["connections"] == expected_created
                and res["deduped"]["connections"] == expected_deduped
            ), (ternary_first, res)
            all_ops = proj.g.ro_query(
                "MATCH (o:Point {is_operator: true}) RETURN o.id ORDER BY o.id"
            ).result_set
            assert len(all_ops) == 2, (ternary_first, all_ops)
            topologies = {}
            for (oid,) in all_ops:
                edges = sorted(
                    (r[0], r[1])
                    for r in proj.g.ro_query(
                        "MATCH (o:Point {id: $oid})-[r:IMPL]->(t) RETURN r.idx, t.id",
                        params={"oid": oid},
                    ).result_set
                )
                topologies[oid] = edges
            assert topologies[interrupted_oid] == [(0, "aa"), (1, "bb"), (2, "cc")], (
                ternary_first, topologies,
            )
            other_oid = next(oid for oid in topologies if oid != interrupted_oid)
            assert topologies[other_oid] == [(0, "aa"), (1, "bb")], (ternary_first, topologies)
            # Exact-arm check: binary lookup skips interrupted 3-input op even if lower ID.
            exact_bin = sdk._find_operator("coherence", ["aa", "bb"], label="serves")
            assert exact_bin is not None and exact_bin["id"] == other_oid, exact_bin
        finally:
            sdk.close()

    # Exact-arm order check: interrupted 3-input op with lower ID < complete binary op.
    sdk_ord = sdk_factory()
    try:
        sdk_ord._create_point("statement", "Alpha node", id="aa", dedup=False)
        sdk_ord._create_point("statement", "Beta node", id="bb", dedup=False)
        sdk_ord._create_point("statement", "Gamma node", id="cc", dedup=False)
        op_low = sdk_ord._create_operator(
            "coherence", "aa", ["bb", "cc"], label="serves", direction="->",
        )["id"]
        op_high = sdk_ord._create_operator(
            "coherence", "aa", ["bb"], label="serves", direction="->",
        )["id"]
        assert op_low < op_high, (op_low, op_high)
        g_ord = sdk_ord._get_proj().g
        g_ord.query(
            "MATCH (o:Point {id: $oid})-[r]->(t) WHERE r.idx = 2 DELETE r",
            params={"oid": op_low},
        )
        g_ord.query(
            "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) WHERE r.idx = 2 DELETE r",
            params={"oid": op_low},
        )
        hit = sdk_ord._find_operator("coherence", ["aa", "bb"], label="serves", direction="->")
        assert hit is not None and hit["kind"] == "exact" and hit["id"] == op_high, hit
    finally:
        sdk_ord.close()


def test_r13f2_committed_operator_inputs_survives_more_than_ten_later_references(sdk_factory):
    """PR #17128 R13-F2: _committed_operator_inputs scans past >10 later referencing events."""
    sdk = sdk_factory()
    try:
        sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
        sdk._create_point("statement", "Beta node", id="bb", dedup=False)
        sdk._create_point("statement", "Gamma node", id="cc", dedup=False)
        op_res = sdk._create_operator(
            "coherence", "aa", ["bb", "cc"], label="serves", direction="->",
        )
        oid = op_res["id"]
        proj = sdk._get_proj()
        proj.g.query(
            "MATCH (o:Point {id: $oid})-[r]->(t) WHERE r.idx = 2 DELETE r",
            params={"oid": oid},
        )
        proj.g.query(
            "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) WHERE r.idx = 2 DELETE r",
            params={"oid": oid},
        )
        for i in range(12):
            sdk._create_point("statement", f"Later {i}", id=f"lt-{i}", dedup=False)
            sdk._create_operator(
                "coherence", oid, [f"lt-{i}"], label="serves", direction="->",
            )
        assert sdk._event_log_path is None
        committed = sdk._committed_operator_inputs(proj, oid, "IMPL")
        assert committed == ["aa", "bb", "cc"], committed

        res = sdk._ingest({
            "connections": [{
                "from": "aa",
                "to": ["bb", "cc"],
                "operator": "coherence",
                "semantics": "serves",
            }],
        })
        assert res["created"]["connections"] == 0 and res["deduped"]["connections"] == 1, res
        assert res["ids"]["connections"] == [oid], res
        edges = sorted(
            (r[0], r[1])
            for r in proj.g.ro_query(
                "MATCH (o:Point {id: $oid})-[r:IMPL]->(t) RETURN r.idx, t.id",
                params={"oid": oid},
            ).result_set
        )
        assert edges == [(0, "aa"), (1, "bb"), (2, "cc")], edges
    finally:
        sdk.close()


def test_r13f3_reordered_targets_complete_original_committed_slots(sdk_factory):
    """PR #17128 R13-F3: retrying with reordered targets completes committed slot order."""
    for drop_from_idx in (1, 2):
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
            sdk._create_point("statement", "Beta node", id="bb", dedup=False)
            sdk._create_point("statement", "Gamma node", id="cc", dedup=False)
            oid = sdk._create_operator(
                "coherence", "aa", ["bb", "cc"], label="serves", direction="->",
            )["id"]
            g = sdk._get_proj().g
            g.query(
                "MATCH (o:Point {id: $oid})-[r]->(t) WHERE r.idx >= $idx DELETE r",
                params={"oid": oid, "idx": drop_from_idx},
            )
            g.query(
                "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) WHERE r.idx >= $idx DELETE r",
                params={"oid": oid, "idx": drop_from_idx},
            )
            reordered = {
                "connections": [{
                    "from": "aa",
                    "to": ["cc", "bb"],
                    "operator": "coherence",
                    "semantics": "serves",
                }],
            }
            res1 = sdk._ingest(reordered)
            assert res1["created"]["connections"] == 0 and res1["deduped"]["connections"] == 1, (
                drop_from_idx, res1,
            )
            assert res1["ids"]["connections"] == [oid], (drop_from_idx, res1)
            edges = sorted(
                (r[0], r[1])
                for r in g.ro_query(
                    "MATCH (o:Point {id: $oid})-[r:IMPL]->(t) RETURN r.idx, t.id",
                    params={"oid": oid},
                ).result_set
            )
            assert edges == [(0, "aa"), (1, "bb"), (2, "cc")], (drop_from_idx, edges)
            in_edges = sorted(
                (r[0], r[1])
                for r in g.ro_query(
                    "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) RETURN r.idx, t.id",
                    params={"oid": oid},
                ).result_set
            )
            assert in_edges == [(0, "aa"), (1, "bb"), (2, "cc")], (drop_from_idx, in_edges)
            # Third retry stays idempotent.
            res2 = sdk._ingest(reordered)
            assert res2["created"]["connections"] == 0 and res2["deduped"]["connections"] == 1, (
                drop_from_idx, res2,
            )
            assert res2["ids"]["connections"] == [oid], (drop_from_idx, res2)
        finally:
            sdk.close()


def test_r13f4_paraphrase_replay_sorts_null_updated_at_first(sdk_factory):
    """PR #17128 R13-F4: NULL updatedAt sorts first in paraphrase replay matching FalkorDB."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._create_point(
            "statement",
            "Our cash buffer is 31,000 pounds and is committed to the March payments.",
            id="prior",
            dedup=False,
        )
        sdk._get_proj().g.query("MATCH (n:Point {id: 'prior'}) REMOVE n.updatedAt")
        for i in range(1, 122):
            sdk._create_point("statement", f"noise{i}", dedup=False)
        bundle = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noise1", **_on_fold(pointKind="observation")},
                {
                    "ref": "c",
                    "content": "The 31,000 pound cash buffer is committed to March supplier payments.",
                },
            ],
            "connections": [
                {"from": "a", "to": "prior", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {is_operator: true}) RETURN count(o)"
        ).result_set[0][0] == 0
    finally:
        sdk.close()


def test_r13f5_generated_point_id_never_collides_with_existing_graph_id(sdk_factory, monkeypatch):
    """PR #17128 R13-F5: generated IDs are verified against existing graph Point IDs."""
    import tortoise.ids as ids_mod

    monkeypatch.setattr(ids_mod.time, "time", lambda: 1735000000.0)
    for bundle_builder in (
        lambda: {
            "points": [
                {"ref": "fresh", "content": "fresh-statement"},
                {"ref": "other", "content": "explicit-other", "id": "some-other-id"},
            ],
        },
        lambda: {
            "points": [
                {"ref": "fresh", "content": "fresh-statement-solo"},
            ],
        },
    ):
        sdk = sdk_factory()
        try:
            base = ids_mod.ulid()
            ms_hex, suffix = base.split("-")
            target_val = int(suffix, 16) + 12
            target_id = f"{ms_hex}-{target_val:012x}"
            sdk._create_point("observation", "existing-obs", id=target_id, dedup=False)
            # Advance real ulid() under the frozen clock until the next call returns target_id.
            cur = ids_mod.ulid()
            while int(cur.split("-")[1], 16) < target_val - 1:
                cur = ids_mod.ulid()
            assert int(cur.split("-")[1], 16) == target_val - 1, (cur, target_id)

            bundle = bundle_builder()
            assert sdk._validate_bundle(bundle) == []
            res = sdk._ingest(bundle)
            assert target_id not in res["ids"]["points"], res
            rows = sdk._get_proj().g.ro_query(
                "MATCH (n:Point {id: $id}) RETURN n.content",
                params={"id": target_id},
            ).result_set
            assert rows == [["existing-obs"]], rows
        finally:
            sdk.close()


def _r13_entity_conflict_bundle(entities: list[dict], *, to_a: str, to_b: str) -> dict:
    return {
        "points": [{"ref": "a", "content": "anchor"}],
        "entities": entities,
        "connections": [
            {"from": "a", "to": to_a, "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
            {"from": "a", "to": to_b, "operator": "IMPL", "reify": True,
             "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
        ],
    }


def test_r13f6_entity_preload_respects_is_closed_and_terminal_pipeline_slot(sdk_factory):
    """PR #17128 R13-F6: entity live preload excludes isClosed and terminal pipelineSlot."""
    from tortoise.exceptions import BundleValidationError

    for cypher_seed, label in (
        ("CREATE (:Object {id:'closed', name:'Acme', isClosed:true}), (:Object {id:'open', name:'Acme'})", "isClosed"),
        ("CREATE (:Object {id:'closed', name:'Acme', pipelineSlot:'terminal'}), (:Object {id:'open', name:'Acme'})", "pipelineSlot"),
        ("CREATE (:Object {id:'carrier', name:'Acme', resolved_from:'dead'}), (:Object {id:'dead', name:'DeadAcme', isClosed:true}), (:Object {id:'open', name:'Acme'})", "resolved_from_isClosed"),
    ):
        sdk = sdk_factory()
        try:
            sdk._get_proj().g.query(cypher_seed)
            bundle = _r13_entity_conflict_bundle(
                [{"ref": "b", "type": "object", "name": "Acme"}],
                to_a="b",
                to_b="open",
            )
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (label, viols)
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Terminal bundle-minted entity (isClosed=True / pipelineSlot='terminal') stays invisible.
    for extra_props in ({"isClosed": True}, {"pipelineSlot": "terminal"}):
        sdk_t = sdk_factory()
        try:
            bundle = _r13_entity_conflict_bundle(
                [
                    {"ref": "b", "type": "object", "name": "TempEnt", **extra_props},
                    {"ref": "c", "type": "object", "name": "TempEnt"},
                ],
                to_a="b",
                to_b="c",
            )
            assert sdk_t._validate_bundle(bundle) == [], extra_props
        finally:
            sdk_t.close()


def test_r13f7_resolved_from_follows_chains_longer_than_16_hops_and_cycles(sdk_factory):
    """PR #17128 R13-F7: resolved_from traversal handles 18-hop chains and cycles."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        for i in range(18):
            nxt = f"e{i + 1}" if i < 17 else None
            if nxt:
                g.query(
                    "CREATE (:Object {id: $id, name: $name, resolved_from: $nxt})",
                    params={"id": f"e{i}", "name": f"n{i}", "nxt": nxt},
                )
            else:
                g.query(
                    "CREATE (:Object {id: $id, name: $name})",
                    params={"id": f"e{i}", "name": f"n{i}"},
                )
        bundle = _r13_entity_conflict_bundle(
            [{"ref": "b", "type": "object", "name": "n0"}],
            to_a="b",
            to_b="e17",
        )
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()

    # Cycle termination without hanging.
    sdk_c = sdk_factory()
    try:
        g_c = sdk_c._get_proj().g
        g_c.query(
            "CREATE (:Object {id:'cyc0', name:'cycA', resolved_from:'cyc1'}), "
            "       (:Object {id:'cyc1', name:'cycB', resolved_from:'cyc0'})"
        )
        bundle_c = _r13_entity_conflict_bundle(
            [{"ref": "b", "type": "object", "name": "cycA"}],
            to_a="b",
            to_b="cyc1",
        )
        assert isinstance(sdk_c._validate_bundle(bundle_c), list)
    finally:
        sdk_c.close()


def test_r13f8_repeated_adoption_of_idless_entity_shares_identity(sdk_factory):
    """PR #17128 R13-F8: adopting an id-less holder twice yields one simulated identity."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._get_proj().g.query("CREATE (:Object {name:'Tooling'})")
        bundle = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "Tooling"},
                {"ref": "c", "type": "object", "name": "Tooling"},
            ],
            to_a="b",
            to_b="c",
        )
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()


def test_r13f9_entity_canonical_name_fill_only_both_directions(sdk_factory):
    """PR #17128 R13-F9: canonical_name is filled only when absent, never overwritten."""
    from tortoise.exceptions import BundleValidationError

    # Missing canonical_name gets filled on first mention -> second folded mention collides.
    sdk1 = sdk_factory()
    try:
        sdk1._get_proj().g.query("CREATE (:Object {id:'open', name:'Acme Tools'})")
        bundle1 = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "Acme Tools"},
                {"ref": "c", "type": "object", "name": "acme tools"},
            ],
            to_a="b",
            to_b="c",
        )
        viols1 = sdk1._validate_bundle(bundle1)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols1), viols1
        with pytest.raises(BundleValidationError):
            sdk1._ingest(bundle1)
    finally:
        sdk1.close()

    # Populated canonical_name is NOT overwritten by a caller-supplied differing canonical_name.
    sdk2 = sdk_factory()
    try:
        sdk2._get_proj().g.query(
            "CREATE (:Object {id:'open', name:'Acme Tools', canonical_name:'acme tools'})"
        )
        bundle2 = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "Acme Tools", "canonical_name": "other name"},
                {"ref": "c", "type": "object", "name": "other name"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk2._validate_bundle(bundle2) == []
        res2 = sdk2._ingest(bundle2)
        assert res2["created"]["connections"] == 2 and res2["deduped"]["connections"] == 0, res2
    finally:
        sdk2.close()


def test_r13f10_entity_alias_replay_drops_removed_aliases_and_keeps_on_empty_union(sdk_factory):
    """PR #17128 R13-F10: alias replay matches union_entity_aliases removal and empty-union rules."""
    from tortoise.exceptions import BundleValidationError

    # Forward case: 'hammer' is removed when it becomes the incoming canonical spelling.
    sdk1 = sdk_factory()
    try:
        bundle1 = _r13_entity_conflict_bundle(
            [
                {"ref": "b0", "type": "object", "name": "Tooling", "aliases": ["hammer"]},
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk1._validate_bundle(bundle1) == []
        res1 = sdk1._ingest(bundle1)
        assert res1["created"]["connections"] == 2 and res1["deduped"]["connections"] == 0, res1
    finally:
        sdk1.close()

    # Inverse empty-union case: union returns [] -> stored aliases stay untouched -> 'c' still hits.
    sdk2 = sdk_factory()
    try:
        bundle2 = _r13_entity_conflict_bundle(
            [
                {"ref": "b0", "type": "object", "name": "Tooling", "aliases": ["hammer"]},
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["hammer"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        viols2 = sdk2._validate_bundle(bundle2)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols2), viols2
        with pytest.raises(BundleValidationError):
            sdk2._ingest(bundle2)
    finally:
        sdk2.close()


def test_r13f11_merged_carrier_aliases_do_not_consume_survivor_alias_cap(sdk_factory):
    """PR #17128 R13-F11: carrier aliases never consume the survivor's 16-alias cap."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        carrier_aliases = [f"alpha{i}" for i in range(16)]
        sdk._get_proj().g.query(
            "CREATE (:Object {id:'old', name:'OldName', aliases:$als, resolved_from:'surv'}), "
            "       (:Object {id:'surv', name:'Tooling'})",
            params={"als": carrier_aliases},
        )
        bundle = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "OldName", "aliases": ["hammer"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()

    # Carrier alias still resolves after survivor's own alias list is replaced.
    sdk2 = sdk_factory()
    try:
        sdk2._get_proj().g.query(
            "CREATE (:Object {id:'old', name:'OldName', aliases:['legacyalias'], resolved_from:'surv'}), "
            "       (:Object {id:'surv', name:'Tooling', aliases:['hammer']})"
        )
        bundle2 = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                {"ref": "c", "type": "object", "name": "legacyalias"},
            ],
            to_a="b",
            to_b="c",
        )
        viols2 = sdk2._validate_bundle(bundle2)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols2), viols2
        with pytest.raises(BundleValidationError):
            sdk2._ingest(bundle2)
    finally:
        sdk2.close()


def test_r14f1_outdated_merge_survivor_does_not_contaminate_direct_lookup(sdk_factory):
    """PR #17128 R14-F1: outdated merge survivors stay ineligible for direct lookup."""
    from tortoise.exceptions import BundleValidationError

    for surv_props, label in (
        ("outdated:true", "outdated_flag"),
        ("status:'outdated'", "status_outdated"),
    ):
        sdk = sdk_factory()
        try:
            sdk._get_proj().g.query(
                "CREATE (:Object {id:'old', name:'OldName', resolved_from:'surv'}), "
                f"      (:Object {{id:'surv', name:'Tooling', {surv_props}}}), "
                "       (:Object {id:'open', name:'Tooling'})"
            )
            bundle = _r13_entity_conflict_bundle(
                [
                    {"ref": "b", "type": "object", "name": "OldName"},
                    {"ref": "c", "type": "object", "name": "Tooling"},
                ],
                to_a="open",
                to_b="c",
            )
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                label, viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Alias added via carrier onto an outdated survivor must not pollute direct alias lookup.
    sdk_al = sdk_factory()
    try:
        sdk_al._get_proj().g.query(
            "CREATE (:Object {id:'old', name:'OldName', resolved_from:'surv'}), "
            "       (:Object {id:'surv', name:'Tooling', outdated:true}), "
            "       (:Object {id:'open', name:'Tooling'})"
        )
        bundle_al = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "OldName", "aliases": ["hammer"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk_al._validate_bundle(bundle_al) == []
        res_al = sdk_al._ingest(bundle_al)
        assert res_al["created"]["connections"] == 2 and res_al["deduped"]["connections"] == 0, (
            res_al,
        )
        assert len(set(res_al["ids"]["connections"])) == 2, res_al
    finally:
        sdk_al.close()


def test_r14f2_paraphrase_window_tie_break_and_null_demotion_parity(sdk_factory):
    """PR #17128 R14-F2: paraphrase windows break timestamp ties deterministically and survive demotion."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    # Exact Codex reproduction: p0..p130 with NULL updatedAt, claim on p119, noise2 updated.
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Point {id:'older', pointKind:'statement', "
            "content:'old', updatedAt:'2000-01-01'})"
        )
        g.query(
            "UNWIND range(0,130) AS i "
            "CREATE (:Point {"
            "  id:'p'+tostring(i), pointKind:'statement', "
            "  content:CASE WHEN i=119 THEN $c ELSE 'noise'+tostring(i) END"
            "})",
            params={"c": claim_text},
        )
        bundle = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noise2", "key": "updated-key"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "p119", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()

    # Demotion headroom: rank-121 NULL-updatedAt node enters top-120 after rank-1 gets updatedAt.
    ordered_ids = sorted((f"p{i}" for i in range(131)), reverse=True)
    top_id = ordered_ids[0]
    rank_121_id = ordered_ids[120]
    sdk2 = sdk_factory()
    try:
        g2 = sdk2._get_proj().g
        g2.query(
            "CREATE (:Point {id:'older', pointKind:'statement', "
            "content:'old', updatedAt:'2000-01-01'})"
        )
        g2.query(
            "UNWIND range(0,130) AS i "
            "CREATE (:Point {"
            "  id:'p'+tostring(i), pointKind:'statement', "
            "  content:CASE WHEN ('p'+tostring(i))=$cid THEN $c ELSE 'noise'+tostring(i) END"
            "})",
            params={"cid": rank_121_id, "c": claim_text},
        )
        top_content = g2.ro_query(
            "MATCH (n:Point {id: $id}) RETURN n.content",
            params={"id": top_id},
        ).result_set[0][0]
        bundle2 = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": top_content, "key": "updated-key"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": rank_121_id, "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols2 = sdk2._validate_bundle(bundle2)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols2), (
            top_id, rank_121_id, viols2,
        )
        with pytest.raises(BundleValidationError):
            sdk2._ingest(bundle2)
    finally:
        sdk2.close()


def test_r14f3_resolved_from_cycles_match_writer_pass2_endpoint(sdk_factory):
    """PR #17128 R14-F3: cycles mirror resolve_or_mint's two-pass resolved_from walk."""
    from tortoise.exceptions import BundleValidationError

    for n_nodes, expected_id in ((2, "e0"), (3, "e1"), (19, "e17")):
        sdk = sdk_factory()
        try:
            g = sdk._get_proj().g
            for i in range(n_nodes):
                nxt = f"e{(i + 1) % n_nodes}"
                g.query(
                    "CREATE (:Object {id: $id, name: $name, resolved_from: $nxt})",
                    params={"id": f"e{i}", "name": f"Name{i}", "nxt": nxt},
                )
            bundle = _r13_entity_conflict_bundle(
                [{"ref": "c", "type": "object", "name": "Name0"}],
                to_a=expected_id,
                to_b="c",
            )
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                n_nodes, expected_id, viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Two references into a 2-cycle (Name0 -> e0, Name1 -> e1) must not falsely conflict.
    sdk_pair = sdk_factory()
    try:
        sdk_pair._get_proj().g.query(
            "CREATE (:Object {id:'e0', name:'Name0', resolved_from:'e1'}), "
            "       (:Object {id:'e1', name:'Name1', resolved_from:'e0'})"
        )
        bundle_pair = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "Name0"},
                {"ref": "c", "type": "object", "name": "Name1"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk_pair._validate_bundle(bundle_pair) == []
        res_pair = sdk_pair._ingest(bundle_pair)
        assert res_pair["created"]["connections"] == 2 and res_pair["deduped"]["connections"] == 0, (
            res_pair,
        )
    finally:
        sdk_pair.close()


def _canonical_connection_cases():
    for canonical, declared in [
        ("hammer", "hammer"),
        ("a hammer", "a-hammer"),
        ("the hammer", "the-hammer"),
        ("an hammer", "AN-HAMMER"),
        ("a hammer", "A.Hammer"),
        ("a hammer", "A/Hammer"),
        ("a hammer", "A—Hammer"),
        ("A-Hammer", "A-Hammer"),  # Literal spelling differs from its fold.
    ]:
        yield canonical, declared, "Tooling", True
        yield canonical, declared, "other name", True
        if declared != "hammer":
            yield canonical, declared, "hammer", True
    for canonical, declared in [
        ("HAMMER", "hammer"),
        ("Hammer", "hammer"),
        ("the hammer", "hammer"),
        ("A-Hammer", "a hammer"),
        ("a-hammer", "a hammer"),
        ("the-hammer", "the hammer"),
    ]:
        yield canonical, declared, "Tooling", False
        yield canonical, declared, "other name", False


def _seed_canonical_holder(g, holder, name, canonical, aliases, label):
    props = {"name": name, "canonical_name": canonical, "aliases": aliases}
    if holder != "idless":
        props["id"] = "t1"
    if holder == "resolved_from":
        props["resolved_from"] = "survivor"
        g.query(f"CREATE (:{label} {{id:'survivor', name:'Live', canonical_name:'live'}})")
    g.query(f"CREATE (n:{label}) SET n = $props", params={"props": props})


@pytest.mark.parametrize("holder", ["idless", "registered", "resolved_from"])
@pytest.mark.parametrize("aliases", [[], ["hammer"]], ids=["no-alias", "alias"])
@pytest.mark.parametrize(
    "canonical, declared, second_name, direct", list(_canonical_connection_cases())
)
def test_stored_canonical_fold_bundle_connections(
    sdk_factory, holder, aliases, canonical, declared, second_name, direct
):
    # An alias alone can resolve a registered ID but cannot adopt an id-less row.
    reused = direct or (bool(aliases) and holder != "idless")
    if second_name == "hammer":
        conflict = bool(aliases)
    else:
        conflict = second_name == ("Tooling" if reused else "other name")
    _check_canonical_connections(
        sdk_factory, holder, "Tooling", canonical, aliases, declared, second_name, conflict
    )


@pytest.mark.parametrize("holder", ["idless", "registered", "resolved_from"])
@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize(
    "declared, second_name, conflict",
    [
        ("c++", "the C++", True),
        # A fresh mint under "the C++" cannot match "c++" by literal name.
        ("the C++", "c++", True),
        ("c", "C++", False),
    ],
)
def test_stale_canonical_key_bundle_connections(
    sdk_factory, holder, label, declared, second_name, conflict
):
    _check_canonical_connections(
        sdk_factory, holder, "C++", "c", [], declared, second_name, conflict, label
    )


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("aliases", [[], ["hammer"]])
@pytest.mark.parametrize("holder", ["idless", "registered", "resolved_from"])
@pytest.mark.parametrize(
    "stored, canonical, declared, second_name",
    [
        ("List++", "list", "The A List++", "list++"),
        ("C++", "c", "the the C++", "c++"),
        ("C++", "c", "c++", "the the C++"),
    ],
)
def test_stale_key_requires_declarations_own_legacy_fold(
    sdk_factory, holder, stored, canonical, declared, second_name, label, aliases
):
    # Only id-less adoption upgrades the key for a later declaration.
    conflict = holder == "idless" and declared == "c++"
    _check_canonical_connections(
        sdk_factory, holder, stored, canonical, aliases, declared, second_name, conflict, label
    )


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("aliases", [[], ["hammer"]])
@pytest.mark.parametrize(
    "stored, canonical, declared, second_name",
    [("c++", "the c", "the the C++", "the-c"), ("list++", "a list", "The A List++", "a-list")],
)
def test_adoption_retires_old_canonical_key(
    sdk_factory, label, aliases, stored, canonical, declared, second_name
):
    _check_canonical_connections(
        sdk_factory, "idless", stored, canonical, aliases, declared, second_name, False, label
    )


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize(
    "holder, first, canonical, second, conflict",
    [
        ("idless", "c++", "other name", "the the C++", True),
        ("registered", "c++", "other name", "the the C++", True),
        ("resolved_from", "c++", "other name", "the the C++", True),
        ("fresh", "C++", "c", "c++", True),
        ("fresh", "C++", "c", "c", False),
    ],
)
def test_legacy_candidate_bundle(sdk_factory, label, holder, first, canonical, second, conflict):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        fresh = holder == "fresh"
        if not fresh:
            _seed_canonical_holder(g, holder, "the the C++", "c", [], label)
        bundle = _r13_entity_conflict_bundle(
            [
                {
                    "ref": "first_entity",
                    "type": label.lower(),
                    "name": first,
                    "canonical_name": canonical,
                },
                {
                    "ref": "second_entity",
                    "type": label.lower(),
                    "name": second,
                },
            ],
            to_a="first_entity",
            to_b="second_entity",
        )
        if not conflict:
            assert sdk._validate_bundle(bundle) == []
            result = sdk._ingest(bundle)
            assert (result["created"]["connections"], result["deduped"]["connections"]) == (2, 0)
            return
        assert any("conflicting duplicates" in v["message"] for v in sdk._validate_bundle(bundle))
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
        bundle["connections"][1]["mitigation"]["strength"] = 0.2
        assert sdk._validate_bundle(bundle) == []
        result = sdk._ingest(bundle)
        assert (result["created"]["connections"], result["deduped"]["connections"]) == (1, 1)
        rows = g.query(
            f"MATCH (n:{label}) WHERE n.name IN ['the the C++', 'c++', 'C++'] "
            "RETURN n.name, n.canonical_name, n.id IS NOT NULL"
        ).result_set
        assert rows == [
            ["C++" if fresh else "the the C++", "c++" if holder == "idless" else "c", True]
        ]
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("holder", ["idless", "registered", "resolved_from", "fresh"])
def test_article_key_conflicting_connections(sdk_factory, label, holder):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        if holder != "fresh":
            _seed_canonical_holder(sdk._get_proj().g, holder, "Tooling", "the hammer", [], label)
        bundle = _r13_entity_conflict_bundle(
            [
                {
                    "ref": "b",
                    "type": label.lower(),
                    "name": "Tooling",
                    "canonical_name": "the hammer",
                },
                {"ref": "c", "type": label.lower(), "name": "the the Hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        assert any("conflicting duplicates" in v["message"] for v in sdk._validate_bundle(bundle))
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_literal_adoption_repairs_key_before_next_declaration(sdk_factory, label):
    _check_canonical_connections(
        sdk_factory,
        "idless",
        "the the Hammer",
        "the hammer",
        [],
        "the hammer",
        "hammer",
        True,
        label,
    )


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize(
    "stored, canonical, declared",
    [
        ("Tooling", "the hammer", "the the Hammer"),
        ("Tooling", "a hammer", "The A Hammer"),
        ("the the Hammer", "the hammer", "the hammer"),
    ],
)
def test_article_key_repeated_adoption(sdk_factory, label, stored, canonical, declared):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_canonical_holder(g, "idless", stored, canonical, [], label)
        bundle = _r13_entity_conflict_bundle(
            [
                {
                    "ref": "b",
                    "type": label.lower(),
                    "name": declared,
                    "canonical_name": "other name",
                },
                {"ref": "c", "type": label.lower(), "name": declared},
            ],
            to_a="b",
            to_b="c",
        )
        bundle["connections"][1]["mitigation"]["strength"] = 0.2
        assert sdk._validate_bundle(bundle) == []
        result = sdk._ingest(bundle)
        assert (result["created"]["connections"], result["deduped"]["connections"]) == (1, 1)
        rows = g.query(
            f"MATCH (n:{label}) WHERE n.name IN $names RETURN n.name, n.canonical_name, n.id IS NOT NULL",
            params={"names": [stored, declared]},
        ).result_set
        assert rows == [[stored, "hammer", True]]
    finally:
        sdk.close()


def _check_canonical_connections(
    sdk_factory, holder, stored, canonical, aliases, declared, second_name, conflict, label="Object"
):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        _seed_canonical_holder(sdk._get_proj().g, holder, stored, canonical, aliases, label)
        bundle = _r13_entity_conflict_bundle(
            [
                {
                    "ref": "b",
                    "type": label.lower(),
                    "name": declared,
                    "canonical_name": "other name",
                },
                {"ref": "c", "type": label.lower(), "name": second_name},
            ],
            to_a="b",
            to_b="c",
        )
        violations = sdk._validate_bundle(bundle)
        if conflict:
            assert any("conflicting duplicates" in v["message"] for v in violations), violations
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
            return
        assert violations == []
        result = sdk._ingest(bundle)
        assert (result["created"]["connections"], result["deduped"]["connections"]) == (2, 0)
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize(
    "stored, canonical, second, connections",
    [
        ("Tooling", None, "hammer", 2),
        ("Hammer", "other name", "hammer", 2),
        ("Hammer", "other name", "other name", 2),
        ("Tooling", None, "hammer", 1),
        ("Tooling", None, "hammer", 0),
    ],
)
def test_predicted_alias_ambiguity_refuses_before_writes(
    sdk_factory, label, stored, canonical, second, connections
):
    _check_alias_refusal(sdk_factory, label, stored, canonical, second, connections)


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("connections", [0, 2])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("caller_id", [None, "explicit"])
def test_caller_id_does_not_bypass_alias_validation(
    sdk_factory, label, connections, position, caller_id
):
    _check_alias_refusal(
        sdk_factory, label, "Tooling", None, "hammer", connections, position, caller_id
    )


def _check_alias_refusal(
    sdk_factory, label, stored, canonical, second, connections, position=None, caller_id=None
):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_canonical_holder(g, "idless", stored, canonical, ["hammer"], label)
        entities = [
            {"ref": "b", "type": label.lower(), "name": "hammer", "canonical_name": "other name"},
            {"ref": "c", "type": label.lower(), "name": second},
        ]
        if position is not None:
            entities[position]["id"] = caller_id
        bundle = {"entities": entities}
        if connections:
            bundle = _r13_entity_conflict_bundle(entities, to_a="b", to_b="c")
            bundle["connections"][1]["mitigation"]["strength"] = 0.2
            del bundle["connections"][connections:]

        violations = sdk._validate_bundle(bundle)
        expected = [("entities", 1)]
        if position is not None:
            expected.insert(0, ("entities", position))
            assert "'id' is server-managed" in violations[0]["message"]
        assert [(v["section"], v["index"]) for v in violations] == expected
        assert "2 LIVE entities" in violations[-1]["message"]
        if stored == "Tooling":
            assert "1 stored, 1 from earlier declarations" in violations[-1]["message"]
        with pytest.raises(BundleValidationError) as exc:
            sdk._ingest(bundle)
        assert exc.value.violations == violations
        assert g.query("MATCH (p:Point) RETURN count(p)").result_set == [[0]]
        rows = g.query(
            f"MATCH (n:{label}) RETURN n.name, n.canonical_name, n.aliases, n.id"
        ).result_set
        assert rows == [[stored, canonical, ["hammer"], None]]
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize(
    "fields",
    [
        {"id": None},
        {"id": "explicit"},
        {"props": {"id": "nested"}},
        {"credibility": 1},
        {"ep_alpha": 1},
        {"sourcePath": "/etc/passwd"},
        {"props": {"credibility": 1}},
        {"props": {"props": {"ep_alpha": 1}}},
    ],
)
def test_entity_props_refused_before_distinct_mint_on_retry(sdk_factory, label, fields):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_canonical_holder(g, "idless", "Tooling", None, ["hammer"], label)
        entities = [
            {"type": label.lower(), "name": "hammer", "canonical_name": "other name"},
            {"type": label.lower(), "name": "Mallet", **fields},
        ]
        for items in (entities[1:], entities):
            bundle = {"entities": items}
            violations = sdk._validate_bundle(bundle)
            assert [(v["section"], v["index"]) for v in violations] == [
                ("entities", len(items) - 1)
            ]
            for _ in range(2):
                with pytest.raises(BundleValidationError) as exc:
                    sdk._ingest(bundle)
                if "id" in fields or "id" in fields.get("props", {}):
                    assert "'id' is server-managed" in str(exc.value)
                assert isinstance(exc.value, ValueError)
                assert exc.value.violations == violations
                assert g.query(
                    f"MATCH (n:{label}) RETURN n.name, n.canonical_name, n.aliases, n.id"
                ).result_set == [["Tooling", None, ["hammer"], None]]
    finally:
        sdk.close()


def test_entity_sanitizer_stops_at_writer_depth(sdk_factory):
    sdk = sdk_factory()
    try:
        nested = {"props": {"props": {"credibility": 1}}}
        entities = [
            {"type": "object", "name": "Sledge", "props": nested},
            {"type": "subject", "name": "Mallet", "props": nested},
            {"type": "document", "name": "Manual", "documentKind": "guide", **nested},
            {
                "type": "event",
                "name": "Meeting",
                "eventKind": "sessionCaptured",
                "props": nested,
                "event": {"discarded": 2**65},
            },
        ]
        assert sdk._validate_bundle({"entities": entities}) == []
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Object", "Subject"])
@pytest.mark.parametrize("stored", [0, 1])
def test_bundle_aliases_on_registered_entities_are_predicted(sdk_factory, label, stored):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        aliases = ["hammer"] if stored else []
        g.query(
            f"CREATE (:{label} {{id:'s', name:'Sledge', aliases:$aliases}}), "
            f"(:{label} {{id:'m', name:'Mallet', aliases:[]}})",
            params={"aliases": aliases},
        )
        entities = [
            {"type": label.lower(), "name": "Sledge", "aliases": ["hammer"]},
            {"type": label.lower(), "name": "Mallet", "aliases": ["hammer"]},
            {"type": label.lower(), "name": "hammer"},
        ]
        with pytest.raises(BundleValidationError) as exc:
            sdk._ingest({"entities": entities})
        message = str(exc.value)
        assert f"{stored} stored, {2 - stored} from earlier declarations in this bundle" in message
        assert (
            "already hold" not in message and "committed" not in message and "retire" not in message
        )
        assert g.query(
            f"MATCH (n:{label}) RETURN n.name, n.aliases ORDER BY n.name"
        ).result_set == [["Mallet", []], ["Sledge", aliases]]
    finally:
        sdk.close()


def test_ambiguity_from_two_bundle_mints_is_predicted(sdk_factory):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        bundle = {
            "entities": [
                {"type": "object", "name": "Sledge", "aliases": ["hammer"]},
                {"type": "object", "name": "Mallet", "aliases": ["hammer"]},
                {"type": "object", "name": "hammer"},
            ]
        }
        with pytest.raises(BundleValidationError, match="2 LIVE entities") as exc:
            sdk._ingest(bundle)
        message = str(exc.value)
        assert "0 stored" in message and "2 from earlier declarations" in message
        assert "already hold" not in message and "committed" not in message
        assert sdk._get_proj().g.query("MATCH (n:Object) RETURN count(n)").result_set == [[0]]
    finally:
        sdk.close()


def test_r14f4_alias_only_idless_holder_mints_with_explicit_canonical_name(sdk_factory):
    """PR #17128 R14-F4: alias-only id-less holder is not adopted and new mint keeps canonical_name."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._get_proj().g.query("CREATE (:Object {name:'Tooling', aliases:['hammer']})")
        bundle = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "canonical_name": "other name"},
                {"ref": "c", "type": "object", "name": "other name"},
            ],
            to_a="b",
            to_b="c",
        )
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()

    # Subsequent reference to 'Tooling' adopts the untouched id-less node separately from 'b'.
    sdk2 = sdk_factory()
    try:
        sdk2._get_proj().g.query("CREATE (:Object {name:'Tooling', aliases:['hammer']})")
        bundle2 = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "canonical_name": "other name"},
                {"ref": "c", "type": "object", "name": "Tooling"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk2._validate_bundle(bundle2) == []
        res2 = sdk2._ingest(bundle2)
        assert res2["created"]["connections"] == 2 and res2["deduped"]["connections"] == 0, res2
        rows = (
            sdk2._get_proj()
            .g.query(
                "MATCH (o:Object) WHERE o.name IN ['hammer', 'Tooling'] "
                "RETURN o.name, o.canonical_name, o.id ORDER BY o.name"
            )
            .result_set
        )
        assert [(name, key) for name, key, _ in rows] == [
            ("Tooling", "tooling"),
            ("hammer", "other name"),
        ]
        assert all(row[2] for row in rows) and rows[0][2] != rows[1][2]
    finally:
        sdk2.close()


def test_r14f5_exact_serves_lookup_batches_graphevent_queries_o1(sdk_factory):
    """PR #17128 R14-F5: exact serves lookup issues one batched GraphEvent query regardless of N."""
    from unittest.mock import patch

    counts: dict[int, int] = {}
    for n in (1, 4, 12):
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "Alpha node", id="aa", dedup=False)
            sdk._create_point("statement", "Beta node", id="bb", dedup=False)
            g = sdk._get_proj().g
            for i in range(n):
                cid = f"cc-{i}"
                sdk._create_point("statement", f"Gamma {i}", id=cid, dedup=False)
                oid = sdk._create_operator(
                    "coherence", "aa", ["bb", cid], label="serves", direction="->",
                )["id"]
                g.query(
                    "MATCH (o:Point {id: $oid})-[r]->(t) WHERE r.idx = 2 DELETE r",
                    params={"oid": oid},
                )
                g.query(
                    "MATCH (t)-[r:INPUT]->(o:Point {id: $oid}) WHERE r.idx = 2 DELETE r",
                    params={"oid": oid},
                )
            ge_calls: list[str] = []
            real_ro = type(g).ro_query

            def _spy_ro(self, q, _ge=ge_calls, _real_ro=real_ro, **kwargs):
                if "GraphEvent" in q:
                    _ge.append(q)
                return _real_ro(self, q, **kwargs)

            with patch.object(type(g), "ro_query", _spy_ro):
                hit = sdk._find_operator("coherence", ["aa", "bb"], label="serves")
            assert hit is None, (n, hit)
            counts[n] = len(ge_calls)

            # With an extra complete binary operator, exact hit still uses 1 GraphEvent query.
            bin_oid = sdk._create_operator(
                "coherence", "aa", ["bb"], label="serves", direction="->",
            )["id"]
            ge_calls.clear()
            with patch.object(type(g), "ro_query", _spy_ro):
                hit2 = sdk._find_operator("coherence", ["aa", "bb"], label="serves")
            assert hit2 is not None and hit2["id"] == bin_oid and hit2["kind"] == "exact", (n, hit2)
            assert len(ge_calls) == 1, (n, ge_calls)
        finally:
            sdk.close()
    assert counts[1] == counts[4] == counts[12] == 1, counts


def test_r15f1_physical_sibling_fanout_in_paraphrase_demotion(sdk_factory):
    """PR #17128 R15-F1: one fold updating 6 physical siblings keeps promoted goal in window."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "UNWIND range(1, 6) AS i "
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})"
        )
        g.query(
            "UNWIND range(1, 117) AS i "
            "CREATE (:Point {id:'p'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
        )
        g.query(
            "CREATE (:Point {id:'goal', pointKind:'statement', content:$c})",
            params={"c": claim_text},
        )
        bundle = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noiseZ", "key": "updated-key"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()


def test_r15f2_explicit_mint_updated_at_and_numeric_timestamp_ordering(sdk_factory):
    """PR #17128 R15-F2: replay honors explicit mint updatedAt and FalkorDB value-type ordering."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    # Subcase A: explicit mint updatedAt older than goal's updatedAt keeps goal in top-120.
    sdk_a = sdk_factory()
    try:
        g_a = sdk_a._get_proj().g
        g_a.query(
            "UNWIND range(1, 119) AS i "
            "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
        )
        g_a.query(
            "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:'2001-01-01'})",
            params={"c": claim_text},
        )
        bundle_a = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "Random novel mint", "updatedAt": "2000-01-01"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_a = sdk_a._validate_bundle(bundle_a)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_a), viols_a
        with pytest.raises(BundleValidationError):
            sdk_a._ingest(bundle_a)
    finally:
        sdk_a.close()

    # Subcase B: numeric updatedAt 10 > 9 (string ordering would invert them).
    sdk_b = sdk_factory()
    try:
        g_b = sdk_b._get_proj().g
        g_b.query(
            "UNWIND range(1, 119) AS i "
            "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
        )
        g_b.query(
            "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:10})",
            params={"c": claim_text},
        )
        g_b.query(
            "CREATE (:Point {id:'low_num', pointKind:'statement', content:'low numeric', updatedAt:9})"
        )
        bundle_b = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_b = sdk_b._validate_bundle(bundle_b)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_b), viols_b
        with pytest.raises(BundleValidationError):
            sdk_b._ingest(bundle_b)
    finally:
        sdk_b.close()


def test_r15f3_uppercase_stored_survivor_status_remains_directly_eligible(sdk_factory):
    """PR #17128 R15-F3: stored status eligibility is case-sensitive, matching Cypher."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._get_proj().g.query(
            "CREATE (:Object {id:'old', name:'OldName', resolved_from:'surv'}), "
            "       (:Object {id:'surv', name:'Tooling', status:'OUTDATED'})"
        )
        bundle = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "OldName", "aliases": ["hammer"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        viols = sdk._validate_bundle(bundle)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), viols
        with pytest.raises(BundleValidationError):
            sdk._ingest(bundle)
    finally:
        sdk.close()


def test_r15f4_cycle_alias_removal_updates_carrier_lookup(sdk_factory):
    """PR #17128 R15-F4: cycle alias replacement removes stale alias and indexes new alias."""
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        sdk._get_proj().g.query(
            "CREATE (:Object {id:'e0', name:'Name0', canonical_name:'name0', "
            "                 aliases:['hammer'], resolved_from:'e1'}), "
            "       (:Object {id:'e1', name:'Name1', canonical_name:'name1', "
            "                 resolved_from:'e0'})"
        )
        bundle = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                {"ref": "c", "type": "object", "name": "hammer"},
            ],
            to_a="b",
            to_b="c",
        )
        assert sdk._validate_bundle(bundle) == []
        res = sdk._ingest(bundle)
        assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, res
    finally:
        sdk.close()

    # Third mention using the newly added alias 'mallet' resolves back to 'e0' and conflicts.
    sdk2 = sdk_factory()
    try:
        sdk2._get_proj().g.query(
            "CREATE (:Object {id:'e0', name:'Name0', canonical_name:'name0', "
            "                 aliases:['hammer'], resolved_from:'e1'}), "
            "       (:Object {id:'e1', name:'Name1', canonical_name:'name1', "
            "                 resolved_from:'e0'})"
        )
        bundle2 = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                {"ref": "d", "type": "object", "name": "mallet"},
            ],
            to_a="b",
            to_b="d",
        )
        viols2 = sdk2._validate_bundle(bundle2)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols2), viols2
        with pytest.raises(BundleValidationError):
            sdk2._ingest(bundle2)
    finally:
        sdk2.close()


def test_r16f1_large_integer_updated_at_precision_preserved(sdk_factory):
    """PR #17128 R16-F1: _cypher_order_key preserves exact int precision above 2^53."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    for goal_ts, z_ts in (
        (9007199254740993, 9007199254740992),
        ((1 << 62) + 8, (1 << 62) + 7),
        (10.5, 10),
    ):
        sdk = sdk_factory()
        try:
            g = sdk._get_proj().g
            g.query(
                "UNWIND range(1, 119) AS i "
                "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
            )
            g.query(
                "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:$ts})",
                params={"ts": z_ts},
            )
            g.query(
                "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:$ts})",
                params={"c": claim_text, "ts": goal_ts},
            )
            bundle = {
                "points": [
                    {"ref": "a", "kind": "observation", "content": "anchor"},
                    {"content": "noiseZ", "status": "draft"},
                    {"ref": "c", "content": paraphrase_text},
                ],
                "connections": [
                    {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                goal_ts,
                z_ts,
                viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Mixed int vs float above 2^53: FalkorDB casts int64_t to double so
    # a0.updatedAt (17592186044416001 int) ties goal.updatedAt (17592186044416000.0 float),
    # and tie-break by descending id ranks 'goal' ahead of 'a0'.
    sdk_mix = sdk_factory()
    try:
        gm = sdk_mix._get_proj().g
        gm.query(
            "UNWIND range(1, 119) AS i "
            "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
        )
        gm.query(
            "CREATE (:Point {id:'a0', pointKind:'statement', content:'noiseZ', updatedAt:17592186044416001})"
        )
        gm.query(
            "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:toFloat('17592186044416000')})",
            params={"c": claim_text},
        )
        bundle_mix = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noiseZ", "status": "draft"},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_mix = sdk_mix._validate_bundle(bundle_mix)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_mix), viols_mix
        with pytest.raises(BundleValidationError):
            sdk_mix._ingest(bundle_mix)
    finally:
        sdk_mix.close()


def test_r16f2_credibility_only_fold_advances_replay_timestamp(sdk_factory):
    """PR #17128 R16-F2: replay mirrors _create_point _word_applied timestamp advancement."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    # Advancing cases: all updatedAt=NULL; applying credibility bumps z and promotes goal into top-120.
    advancing_cases = [
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})",
            {"content": "noiseZ", "credibility": "high"},
        ),
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})",
            {"content": "noiseZ", "credibility": True},
        ),
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})",
            {"content": "noiseZ", "credibility": False},
        ),
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})",
            {"content": "noiseZ", "credibility": None, "props": {"credibility": "high"}},
        ),
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', "
            "baseline_set:true, baseline_system_default:true})",
            {"content": "noiseZ", "credibility": "high"},
        ),
        (
            "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', "
            "baseline_set:true, baseline_source:'inherited-from-source'})",
            {"content": "noiseZ", "credibility": "high"},
        ),
    ]
    for z_cypher, fold_item in advancing_cases:
        sdk = sdk_factory()
        try:
            g = sdk._get_proj().g
            g.query(
                "UNWIND range(1, 119) AS i "
                "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
            )
            g.query(z_cypher)
            g.query(
                "CREATE (:Point {id:'goal', pointKind:'statement', content:$c})",
                params={"c": claim_text},
            )
            bundle = {
                "points": [
                    {"ref": "a", "kind": "observation", "content": "anchor"},
                    fold_item,
                    {"ref": "c", "content": paraphrase_text},
                ],
                "connections": [
                    {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                z_cypher,
                fold_item,
                viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Non-advancing cases: z already has an authored or manual baseline, so updatedAt stays 2000-01-01
    # and goal (2001-01-01) stays in top-120.
    non_advancing_z = [
        "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01', "
        "credibility:'low', baseline_set:true})",
        "CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01', "
        "baseline_set:true, baseline_source:'manual'})",
    ]
    for z_cypher in non_advancing_z:
        sdk = sdk_factory()
        try:
            g = sdk._get_proj().g
            g.query(
                "UNWIND range(1, 119) AS i "
                "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
            )
            g.query(z_cypher)
            g.query(
                "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:'2001-01-01'})",
                params={"c": claim_text},
            )
            bundle = {
                "points": [
                    {"ref": "a", "kind": "observation", "content": "anchor"},
                    {"content": "noiseZ", "credibility": "high"},
                    {"ref": "c", "content": paraphrase_text},
                ],
                "connections": [
                    {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                z_cypher,
                viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Unhashable credibility values ([], {}) must not raise TypeError during Phase-1 validation.
    for bad_cred in ([], {}):
        sdk_bad = sdk_factory()
        try:
            bundle_bad = {
                "points": [
                    {"ref": "a", "kind": "observation", "content": "anchor", "credibility": bad_cred},
                    {"ref": "c", "kind": "statement", "content": "target claim"},
                ],
                "connections": [
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols_bad = sdk_bad._validate_bundle(bundle_bad)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_bad), (
                bad_cred,
                viols_bad,
            )
            with pytest.raises(BundleValidationError):
                sdk_bad._ingest(bundle_bad)
        finally:
            sdk_bad.close()


def test_r16f3_discarded_fold_props_do_not_advance_replay_timestamp(sdk_factory):
    """PR #17128 R16-F3: discarded/no-op fold props do not bump z.updatedAt in replay."""
    from tortoise.exceptions import BundleValidationError

    claim_text = "Our cash buffer is 31,000 pounds and is committed to the March payments."
    paraphrase_text = "The 31,000 pound cash buffer is committed to March supplier payments."

    discarded_cases = [
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "mentions": None}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "mentions": []}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "goalState": None}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01', tags:[]})",
         {"content": "noiseZ", "tags": []}),
        ("CREATE (z:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01', tags:['alpha']})"
         "-[:TAGGED]->(:Concept {id:'c_alpha', prefLabel:'alpha'})",
         {"content": "noiseZ", "tags": ["alpha"]}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "amountMinor": None}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "search_keys": []}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "owner": "alice"}),
        ("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ', updatedAt:'2000-01-01'})",
         {"content": "noiseZ", "kindConceptId": None}),
    ]
    for z_cypher, fold_item in discarded_cases:
        sdk = sdk_factory()
        try:
            g = sdk._get_proj().g
            g.query(
                "UNWIND range(1, 119) AS i "
                "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
            )
            g.query(z_cypher)
            g.query(
                "CREATE (:Point {id:'goal', pointKind:'statement', content:$c, updatedAt:'2001-01-01'})",
                params={"c": claim_text},
            )
            bundle = {
                "points": [
                    {"ref": "a", "kind": "observation", "content": "anchor"},
                    fold_item,
                    {"ref": "c", "content": paraphrase_text},
                ],
                "connections": [
                    {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                    {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                     "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
                ],
            }
            viols = sdk._validate_bundle(bundle)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols), (
                fold_item,
                viols,
            )
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
        finally:
            sdk.close()

    # Positive control: tags=[] when z.tags is unset (None) IS a real update and promotes goal into top-120.
    sdk_pos = sdk_factory()
    try:
        g_pos = sdk_pos._get_proj().g
        g_pos.query(
            "UNWIND range(1, 119) AS i "
            "CREATE (:Point {id:'n'+tostring(i), pointKind:'statement', content:'noise'+tostring(i)})"
        )
        g_pos.query("CREATE (:Point {id:'z', pointKind:'statement', content:'noiseZ'})")
        g_pos.query(
            "CREATE (:Point {id:'goal', pointKind:'statement', content:$c})",
            params={"c": claim_text},
        )
        bundle_pos = {
            "points": [
                {"ref": "a", "kind": "observation", "content": "anchor"},
                {"content": "noiseZ", "tags": []},
                {"ref": "c", "content": paraphrase_text},
            ],
            "connections": [
                {"from": "a", "to": "goal", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.2, "reason": "why"}},
                {"from": "a", "to": "c", "operator": "IMPL", "reify": True,
                 "semantics": "serves", "mitigation": {"strength": 0.5, "reason": "why"}},
            ],
        }
        viols_pos = sdk_pos._validate_bundle(bundle_pos)
        assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_pos), viols_pos
        with pytest.raises(BundleValidationError):
            sdk_pos._ingest(bundle_pos)
    finally:
        sdk_pos.close()


def test_r16f4_longer_merge_cycles_new_alias_and_terminal_hop(sdk_factory):
    """PR #17128 R16-F4: 3/4/5-node merge cycles register newly reachable lookup_tok without KeyError."""
    from tortoise.exceptions import BundleValidationError

    for n_nodes in (3, 4, 5):
        node_clauses = []
        for i in range(n_nodes):
            nxt = (i + 1) % n_nodes
            alias_clause = ", aliases:['hammer']" if i == 0 else ", aliases:[]"
            node_clauses.append(
                f"(:Object {{id:'e{i}', name:'Name{i}', canonical_name:'name{i}'"
                f"{alias_clause}, resolved_from:'e{nxt}'}})"
            )
        seed_cypher = "CREATE " + ", ".join(node_clauses)

        sdk = sdk_factory()
        try:
            sdk._get_proj().g.query(seed_cypher)
            bundle = _r13_entity_conflict_bundle(
                [
                    {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                    {"ref": "c", "type": "object", "name": "mallet"},
                ],
                to_a="b",
                to_b="c",
            )
            expected_b = f"e{(n_nodes - 2) % n_nodes}"
            expected_c = f"e{(n_nodes - 4) % n_nodes}"
            ident = sdk._bundle_endpoint_identities(bundle, {"b", "c"})
            assert ident["b"] == ("id", expected_b), (n_nodes, ident)
            assert ident["c"] == ("id", expected_c), (n_nodes, ident)
            assert sdk._validate_bundle(bundle) == [], n_nodes
            res = sdk._ingest(bundle)
            assert res["ids"]["entities"][0] == expected_b, (n_nodes, res["ids"]["entities"])
            assert res["ids"]["entities"][1] == expected_c, (n_nodes, res["ids"]["entities"])
            assert res["created"]["connections"] == 2 and res["deduped"]["connections"] == 0, (
                n_nodes,
                res,
            )
        finally:
            sdk.close()

        # On a 3/4/5-cycle, 'mallet' lands on e1 (lookup_tok e0) so 'c' resolves to e2.
        # A third mention 'd' with name='hammer' still matches e0's alias and resolves back to e1,
        # conflicting with 'b'.
        sdk_c = sdk_factory()
        try:
            sdk_c._get_proj().g.query(seed_cypher)
            bundle_c = _r13_entity_conflict_bundle(
                [
                    {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                    {"ref": "c", "type": "object", "name": "mallet"},
                    {"ref": "d", "type": "object", "name": "hammer"},
                ],
                to_a="b",
                to_b="d",
            )
            viols_c = sdk_c._validate_bundle(bundle_c)
            assert any("conflicting duplicates" in str(v.get("message", "")) for v in viols_c), (
                n_nodes,
                viols_c,
            )
            with pytest.raises(BundleValidationError):
                sdk_c._ingest(bundle_c)
        finally:
            sdk_c.close()

    # 4-node cycle e0 -> e3(superseded) -> e1 -> e2 -> e0: e1's Pass-1 survivor is terminal e3,
    # so lookup_tok is None, no KeyError occurs, and c(name='mallet') mints fresh instead of colliding.
    sdk_term = sdk_factory()
    try:
        sdk_term._get_proj().g.query(
            "CREATE (:Object {id:'e0', name:'Name0', canonical_name:'name0', "
            "                 aliases:['hammer'], resolved_from:'e3'}), "
            "       (:Object {id:'e3', name:'Name3', canonical_name:'name3', "
            "                 aliases:[], status:'superseded', resolved_from:'e1'}), "
            "       (:Object {id:'e1', name:'Name1', canonical_name:'name1', "
            "                 aliases:[], resolved_from:'e2'}), "
            "       (:Object {id:'e2', name:'Name2', canonical_name:'name2', "
            "                 aliases:[], resolved_from:'e0'})"
        )
        bundle_term = _r13_entity_conflict_bundle(
            [
                {"ref": "b", "type": "object", "name": "hammer", "aliases": ["mallet"]},
                {"ref": "c", "type": "object", "name": "mallet"},
            ],
            to_a="b",
            to_b="c",
        )
        ident_term = sdk_term._bundle_endpoint_identities(bundle_term, {"b", "c"})
        assert ident_term["b"] == ("id", "e1"), ident_term
        assert ident_term["c"][0] == "entity_mint", ident_term
        assert sdk_term._validate_bundle(bundle_term) == []
        res_term = sdk_term._ingest(bundle_term)
        assert res_term["ids"]["entities"][0] == "e1", res_term["ids"]["entities"]
        assert res_term["ids"]["entities"][1] not in ("e0", "e1", "e2", "e3"), res_term["ids"]["entities"]
    finally:
        sdk_term.close()


def _entity_graph_snapshot(g):
    return (
        g.query("MATCH (n) RETURN id(n), labels(n), properties(n) ORDER BY id(n)").result_set,
        g.query(
            "MATCH (a)-[r]->(b) RETURN id(a), type(r), id(b), properties(r) ORDER BY id(r)"
        ).result_set,
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "subject", "name": 123, "credibility": 0.9},
        {"type": "object", "intent": 2**65},
        {"type": "subject", "intent": 2**65},
        {"type": "event", "eventKind": 2**65},
        {"type": "document", "documentKind": 2**65},
        {"type": "subject", "subjectKind": "core:tool", "roleHolder": 2**65},
        {"type": "subject", "subjectKind": "core:tool", "role_holder": 2**65},
        {"type": "subject", "subjectKind": "naturalPerson", "roleHolder": "Ann"},
        {"type": "subject", "subjectKind": "role", "roleHolder": "Missing"},
        {"type": "subject", "subjectKind": "role", "roleHolder": ["Ann"]},
        {"type": "event", "eventKind": "sessionCaptured", "aboutObject": 2**65},
        {"type": "event", "eventKind": "sessionCaptured", "props": {"eventKind": "other"}},
    ],
)
def test_writer_preflight_refuses_before_any_mint_on_retry(sdk_factory, fields):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_canonical_holder(g, "idless", "Tooling", None, ["hammer"], "Object")
        bundle = {
            "entities": [
                {"type": "object", "name": "hammer", "canonical_name": "other name"},
                {"name": "Wrench", **fields},
            ]
        }
        before = _entity_graph_snapshot(g)
        violations = sdk._validate_bundle(bundle)
        assert [(v["section"], v["index"]) for v in violations] == [("entities", 1)]
        if "eventKind" in fields.get("props", {}):
            with pytest.raises(TypeError, match=r"multiple values.*eventKind") as duplicate:
                sdk._create_event("Wrench", fields["eventKind"], props=fields["props"])
            assert violations[0]["message"] == f"ingest: entities[1] {duplicate.value}"
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest(bundle)
            assert exc.value.violations == violations
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("layer", ["subject", "object"])
@pytest.mark.parametrize("field", ["as_declared", "ordinary", "kind"])
def test_explicit_writer_argument_wins_over_nested_value(sdk_factory, layer, field):
    sdk = sdk_factory()
    try:
        key = layer + "Kind" if field == "kind" else "intent"
        kind = "naturalPerson" if layer == "subject" else "tool"
        value = kind if field == "kind" else field
        item = {"type": layer, "name": "Example", key: value, "props": {key: 2**65}}
        for _ in range(2):
            sdk._ingest({"entities": [item]})
            rows = (
                sdk._get_proj()
                .g.query(f"MATCH (n:{layer.title()} {{name:'Example'}}) RETURN n.{key}")
                .result_set
            )
            assert rows == [[None if field == "as_declared" else value]]
    finally:
        sdk.close()


@pytest.mark.parametrize("adopt", [False, True])
def test_writer_preflight_resolves_earlier_subject(sdk_factory, adopt):
    sdk = sdk_factory()
    try:
        if adopt:
            _seed_canonical_holder(sdk._get_proj().g, "idless", "Ann", None, [], "Subject")
        holder = {"type": "subject", "name": "Ann", "subjectKind": "naturalPerson"}
        role = {"type": "subject", "name": "Chair", "subjectKind": "role", "roleHolder": "Ann"}
        for _ in range(2):
            sdk._ingest({"entities": [holder, role]})
            assert sdk._get_proj().g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.name, r.name"
            ).result_set == [["Ann", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("case", ["self", "ambiguous", "forward"])
def test_writer_preflight_refuses_invalid_role_edges_on_retry(sdk_factory, case):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        holder = {"type": "subject", "name": "Ann", "aliases": ["annie"]}
        role = {"type": "subject", "subjectKind": "role", "name": "Chair", "role_holder": "annie"}
        entities = [holder, role]
        if case == "self":
            role["name"] = "Ann"
        elif case == "ambiguous":
            _seed_canonical_holder(g, "registered", "Annie", "annie", [], "Subject")
        else:
            entities.reverse()
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest({"entities": entities})
            assert [v["index"] for v in exc.value.violations] == [entities.index(role)]
            assert {
                "self": "cannot hold itself",
                "ambiguous": "2 live carriers",
                "forward": "matches no live",
            }[case] in str(exc.value)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


def test_event_about_values_refused_before_direct_write(sdk_factory):
    sdk = sdk_factory()
    try:
        for rel, value in (
            ("aboutSubject", ["Ann"]),
            ("aboutObject", 2**65),
            ("aboutPoint", {"id": "p"}),
            ("aboutDocument", True),
        ):
            with pytest.raises(ValueError, match=f"{rel} must be a str"):
                sdk.create_entity("event", "Next", eventKind="sessionCaptured", **{rel: value})
        assert sdk._get_proj().g.query("MATCH (e:Event) RETURN count(e)").result_set == [[0]]
    finally:
        sdk.close()


def _hammer_prefix(g):
    _seed_canonical_holder(g, "idless", "Tooling", None, ["hammer"], "Object")
    return [{"type": "object", "name": "hammer", "canonical_name": "other name"}]


@pytest.mark.parametrize("collision", [{"aliases": ["ann"]}, {"canonical_name": "ann"}])
@pytest.mark.parametrize("prefix", [False, True])
def test_role_collision_keeps_resolved_holder(sdk_factory, collision, prefix):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        entities = _hammer_prefix(g) if prefix else []
        entities.extend(
            [
                {"type": "subject", "name": "Ann", "subjectKind": "naturalPerson"},
                {
                    "type": "subject",
                    "name": "Chair",
                    "subjectKind": "role",
                    "roleHolder": "Ann",
                    **collision,
                },
            ]
        )
        sdk._ingest({"entities": entities})
        assert g.query("MATCH (s:Subject) RETURN s.name ORDER BY s.name").result_set == [
            ["Ann"],
            ["Chair"],
        ]
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.name, r.name"
        ).result_set == [["Ann", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("label", ["Subject", "Object"])
@pytest.mark.parametrize("origin", ["registered", "idless", "bundle", "single"])
def test_goal_remention_refuses_before_mutation(sdk_factory, label, origin):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        entities = [] if origin == "single" else _hammer_prefix(g)
        target = {"type": label.lower(), "name": "Finish"}
        if origin == "bundle":
            entities.append(target)
        else:
            _seed_canonical_holder(g, origin, "Finish", "finish", [], label)
        ending = dict(target, status="archived", goalState="abandoned")
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest({"entities": [*entities, ending]})
            assert any(
                v["index"] == len(entities) and "RE-MENTION" in v["message"]
                for v in exc.value.violations
            )
            assert _entity_graph_snapshot(g) == before
        sdk._ingest({"entities": [*entities, target]})
        assert g.query(f"MATCH (n:{label} {{name:'Finish'}}) RETURN n.id").result_set[0][0]
    finally:
        sdk.close()


@pytest.mark.parametrize("layer", ["subject", "object"])
def test_goal_remention_already_ended(sdk_factory, layer):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        # An outdated survivor can still be reached through a live merged carrier.
        g.query(
            f"CREATE (:{layer.title()} {{name:'Finish', id:'old', resolved_from:'ended'}}), "
            f"(:{layer.title()} {{name:'Finished', id:'ended', status:'outdated'}})"
        )
        ending = {"type": layer, "name": "Finish", "status": "archived", "goalState": "abandoned"}
        sdk._ingest({"entities": [ending]})
        assert g.query(
            f"MATCH (n:{layer.title()}) RETURN n.id, n.status, n.goalState ORDER BY n.id"
        ).result_set == [["ended", "outdated", "abandoned"], ["old", None, None]]
    finally:
        sdk.close()


@pytest.mark.parametrize("stored", [False, True])
def test_ordered_guard_abstains_on_alias_ambiguity(sdk_factory, stored):
    sdk = sdk_factory()
    try:
        objects = [
            {"type": "object", "name": name, "aliases": ["issue daniel ospina tortoise#12060"]}
            for name in ("Alpha", "Beta")
        ]
        if stored:
            sdk._ingest({"entities": [objects.pop(0)]})
        issue = "issue:daniel-ospina/tortoise#12060"
        sdk._ingest({"entities": [*objects, {"type": "subject", "name": issue}]})
        g = sdk._get_proj().g
        assert g.query("MATCH (o:Object) RETURN o.name ORDER BY o.name").result_set == [
            ["Alpha"],
            ["Beta"],
        ]
        assert g.query("MATCH (s:Subject) RETURN s.name").result_set == [[issue]]
    finally:
        sdk.close()


def test_goal_remention_concurrent_adoption_refuses_before_write(sdk_factory, monkeypatch):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        entities = _hammer_prefix(g)
        _seed_canonical_holder(g, "idless", "Finish", "finish", [], "Object")
        entities.append(
            {"type": "object", "name": "Finish", "status": "archived", "goalState": "abandoned"}
        )
        check = sdk._check_entity_writer_preflight

        def adopt_then_check(*args):
            g.query("MATCH (o:Object {name:'Finish'}) SET o.id='other-writer'")
            return check(*args)

        monkeypatch.setattr(sdk, "_check_entity_writer_preflight", adopt_then_check)
        with pytest.raises(BundleValidationError) as exc:
            sdk._ingest({"entities": entities})
        assert [v["index"] for v in exc.value.violations] == [1]
        assert g.query(
            "MATCH (o:Object) RETURN o.name, o.id, o.goalState ORDER BY o.name"
        ).result_set == [
            ["Finish", "other-writer", None],
            ["Tooling", None, None],
        ]
    finally:
        sdk.close()


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("alias_only", [False, True])
@pytest.mark.parametrize("collision", [{"aliases": ["ann"]}, {"canonical_name": "ann"}, None])
def test_idless_role_holder_refused_before_writes(sdk_factory, prefix, alias_only, collision):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        entities = _hammer_prefix(g) if prefix else []
        name, aliases = ("Anna", ["ann"]) if alias_only else ("Ann", [])
        _seed_canonical_holder(g, "idless", name, None, aliases, "Subject")
        if collision:
            entities.append(
                dict(type="subject", name="Amy", subjectKind="naturalPerson", **collision)
            )
        entities.append(dict(type="subject", name="Chair", subjectKind="role", roleHolder="Ann"))
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest({"entities": entities})
            assert [v["index"] for v in exc.value.violations] == [len(entities) - 1]
            assert ("2 live carriers" if collision else "matches no live") in str(exc.value)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("holder", ["Ann", "annie", "literal"])
def test_idless_role_holder_adoption_and_id_precedence(sdk_factory, holder):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_canonical_holder(g, "idless", "Ann", None, ["annie", "literal"], "Subject")
        g.query("CREATE (:Subject {id:'literal', name:'Lee'})")
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Ann", subjectKind="naturalPerson"),
                    dict(type="subject", name="Chair", subjectKind="role", roleHolder=holder),
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.name, r.name"
        ).result_set == [["Lee" if holder == "literal" else "Ann", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("route", ["direct", "bundle", "prefix"])
@pytest.mark.parametrize("collision", [{}, {"aliases": ["ann"]}, {"canonical_name": "ann"}])
@pytest.mark.parametrize("name", ["Chair", "Bee"])
def test_cyclic_role_holder_uses_validated_id(sdk_factory, route, collision, name):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {name:'Ann', id:'a', resolved_from:'b'}), "
            "(:Subject {name:'Bee', id:'b', resolved_from:'a', subjectKind:'naturalPerson'})"
        )
        if name == "Bee":
            assert sdk._entity_identity_for("Subject", name) == "b"
        if route == "direct":
            sdk._create_subject(name, "role", roleHolder="Ann", **collision)
        else:
            entities = _hammer_prefix(g) if route == "prefix" else []
            entities.append(
                dict(type="subject", name=name, subjectKind="role", roleHolder="Ann", **collision)
            )
            sdk._ingest({"entities": entities})
        edges = g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id, r.id, r.name, r.subjectKind"
        ).result_set
        assert [(sid, role, kind) for sid, _, role, kind in edges] == [("a", name, "role")]
        if name == "Bee":
            assert edges[0][1] == "b"
    finally:
        sdk.close()


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("collision", [{"aliases": ["ann"]}, {"canonical_name": "ann"}, None])
def test_empty_id_role_holder(sdk_factory, prefix, collision):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query("CREATE (:Subject {name:'Ann', id:''})")
        entities = _hammer_prefix(g) if prefix else []
        if collision:
            entities.append(dict(type="subject", name="Amy", **collision))
        entities.append(dict(type="subject", name="Chair", subjectKind="role", roleHolder="Ann"))
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest({"entities": entities})
            assert [v["index"] for v in exc.value.violations] == [len(entities) - 1]
            assert ("2 live carriers" if collision else "matches no live") in str(exc.value)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


def _seed_role_chain(g, chain):
    g.query("CREATE (:Subject {name:'Ann', id:'a', resolved_from:'b'})")
    g.query("CREATE (:Subject {name:'Bee', id:'b', subjectKind:'naturalPerson'})")
    if chain == 2:
        g.query("MATCH (b:Subject {id:'b'}) SET b.resolved_from='a'")
    elif chain == 3:
        g.query(
            "MATCH (b:Subject {id:'b'}) SET b.resolved_from='c' CREATE (:Subject {name:'Cee', id:'c', resolved_from:'a'})"
        )


@pytest.mark.parametrize("spelling", [{"aliases": ["annie"]}, {"canonical_name": "annie"}])
@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("chain", [1, 2, 3])
@pytest.mark.parametrize("ambiguous", [True, False])
def test_replayed_role_holder(sdk_factory, spelling, prefix, chain, ambiguous):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_role_chain(g, chain)
        entities = _hammer_prefix(g) if prefix else []
        entities.append(dict(type="subject", name="Ann", subjectKind="naturalPerson", **spelling))
        if ambiguous:
            entities.append(dict(type="subject", name="Amy", aliases=["annie"]))
        entities.append(dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"))
        if ambiguous:
            before = _entity_graph_snapshot(g)
            for _ in range(2):
                with pytest.raises(BundleValidationError, match="2 live carriers") as exc:
                    sdk._ingest({"entities": entities})
                assert [v["index"] for v in exc.value.violations] == [len(entities) - 1]
                assert _entity_graph_snapshot(g) == before
        else:
            sdk._ingest({"entities": entities})
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id, r.name"
            ).result_set == [[{1: "b", 2: "a", 3: "c"}[chain], "Chair"]]
    finally:
        sdk.close()


def test_cyclic_role_fallback(sdk_factory):
    from tortoise.sdk import _EntityPreflight

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_role_chain(g, 2)
        _EntityPreflight().check_holder(sdk, "Ann", "Bee")
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Ann", aliases=["annie"]),
                    dict(type="subject", name="Bee", subjectKind="role", roleHolder="Annie"),
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id, r.id"
        ).result_set == [["a", "b"]]
    finally:
        sdk.close()


def _seed_pointer_entity(g, sid, pointer, archived=False, shared=False, label="Subject"):
    props = {"name": "Ann", "id": sid, "status": "archived" if archived else "live"}
    props["resolved_from"] = pointer if pointer in (None, "") else "b"
    g.query(f"CREATE (s:{label}) SET s = $props", params={"props": props})
    if pointer == "missing":
        return
    bee = {"name": "Bee", "id": "b", "status": "live"}
    if shared:
        bee["aliases"] = ["annie"]
    if pointer == "archived":
        bee["status"] = "archived"
    if pointer in (2, 3):
        bee["resolved_from"] = "c"
        g.query(
            f"CREATE (:{label} {{name:'Cee', id:'c', resolved_from:$next}})",
            params={"next": "b" if pointer == 2 else "d"},
        )
        if pointer == 3:
            g.query(f"CREATE (:{label} {{name:'Dee', id:'d', resolved_from:'b'}})")
    g.query(f"CREATE (s:{label}) SET s = $props", params={"props": bee})


@pytest.mark.parametrize("sid", [None, "", "a"])
@pytest.mark.parametrize("pointer", [None, "", "live", 2, 3, "missing", "archived"])
@pytest.mark.parametrize("archived", [False, True])
def test_role_pointer_matrix(sdk_factory, sid, pointer, archived):
    from tortoise.entity_identity import AmbiguousEntityName
    from tortoise.entity_resolver import resolve_role_holder

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, sid, pointer, archived)
        ann = dict(type="subject", name="Ann", aliases=["annie"])
        role = dict(type="subject", name="Bee", subjectKind="role", roleHolder="Annie")
        before = _entity_graph_snapshot(g)
        errors = sdk._validate_bundle({"entities": [ann, role]})
        assert _entity_graph_snapshot(g) == before
        if sid == "" and not archived:
            with pytest.raises(AmbiguousEntityName):
                sdk._create_subject("Ann", aliases=["annie"])
            assert any(v["index"] == 0 for v in errors)
            return
        sdk._create_subject("Ann", aliases=["annie"])
        try:
            holder = resolve_role_holder(sdk, "Annie")
        except ValueError as exc:
            assert "matches no live" in str(exc)
            assert any(v["index"] == 1 and "matches no live" in v["message"] for v in errors)
        else:
            if holder == sdk._entity_identity_for("Subject", "Bee"):
                assert any(v["index"] == 1 and "cannot hold itself" in v["message"] for v in errors)
            else:
                assert not errors
    finally:
        sdk.close()


@pytest.mark.parametrize("layer", ["subject", "object"])
@pytest.mark.parametrize("prefix", [False, True])
def test_empty_declaration_refuses_before_write(sdk_factory, layer, prefix):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(f"CREATE (:{layer.capitalize()} {{name:'Ann', id:''}})")
        entities = _hammer_prefix(g) if prefix else [dict(type=layer, name="Amy", aliases=["ann"])]
        entities.append(dict(type=layer, name="Ann", aliases=["annie"]))
        if layer == "subject":
            entities.append(dict(type=layer, name="Chair", subjectKind="role", roleHolder="Annie"))
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError) as exc:
                sdk._ingest({"entities": entities})
            assert any(v["index"] == 1 for v in exc.value.violations)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("pointer", ["live", 2, 3, "missing", "archived"])
@pytest.mark.parametrize("role", ["Bee", "Chair"])
def test_role_pointer_adoption(sdk_factory, prefix, pointer, role):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, None, pointer, shared=role == "Chair")
        entities = _hammer_prefix(g) if prefix else []
        entities.extend(
            [
                dict(type="subject", name="Ann", aliases=["annie"]),
                dict(type="subject", name=role, subjectKind="role", roleHolder="Annie"),
            ]
        )
        before = _entity_graph_snapshot(g)
        if role == "Bee" or pointer in ("missing", "archived"):
            reason = (
                "matches no live" if pointer in ("missing", "archived") else "cannot hold itself"
            )
            for _ in range(2):
                with pytest.raises(BundleValidationError, match=reason):
                    sdk._ingest({"entities": entities})
                assert _entity_graph_snapshot(g) == before
        else:
            sdk._ingest({"entities": entities})
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["c" if pointer == 3 else "b", "Chair"]]
            assert g.query("MATCH (s:Subject {name:'Ann'}) RETURN s.id").result_set[0][0] not in (
                None,
                "",
                "b",
                "c",
                "d",
            )
    finally:
        sdk.close()


@pytest.mark.parametrize("terminal", [False, True])
def test_replay_pointer_guards(sdk_factory, terminal):
    from tortoise.sdk import _EntityPreflight

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, "a", 3)
        if terminal:
            g.query("MATCH (b:Subject {id:'b'}) SET b.status='archived'")
        bundle = {"entities": [dict(type="subject", name="Ann", ref="ref")]}
        replay = _EntityPreflight() if terminal else None
        assert sdk._bundle_endpoint_identities(bundle, {"ref"}, _entity_replay=replay)["ref"] == (
            "id",
            "c",
        )
    finally:
        sdk.close()


@pytest.mark.parametrize("holder", ["Ann", "Annie"])
@pytest.mark.parametrize("pointer", ["live", "missing"])
def test_replay_pointer_stored_spellings(sdk_factory, holder, pointer):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, None, pointer, shared=True)
        g.query("MATCH (s:Subject {name:'Ann'}) SET s.aliases=['annie']")
        bundle = {
            "entities": [
                dict(type="subject", name="Ann", ref="adopt"),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder=holder),
            ]
        }
        if pointer == "missing":
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="matches no live"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
            return
        lookup = {
            "entities": [bundle["entities"][0], dict(type="subject", name=holder, ref="again")]
        }
        refs = sdk._bundle_endpoint_identities(lookup, {"adopt", "again"})
        assert refs["again"] == ("id", "b") != refs["adopt"]
        sdk._ingest(bundle)
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
        ).result_set == [["b", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("sid", [None, "", "a"])
@pytest.mark.parametrize("pointer", [None, "", "live", 2, 3, "missing", "archived"])
@pytest.mark.parametrize("archived", [False, True])
def test_object_pointer_matrix(sdk_factory, sid, pointer, archived):
    from tortoise.entity_identity import AmbiguousEntityName

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, sid, pointer, archived, label="Object")
        bundle = {
            "entities": [
                dict(type="object", name="Ann", ref="first", aliases=["annie"]),
                dict(type="object", name="Annie", ref="second"),
            ]
        }
        errors = []
        refs = sdk._bundle_endpoint_identities(bundle, {"first", "second"}, violations=errors)
        if sid == "" and not archived:
            with pytest.raises(AmbiguousEntityName):
                sdk._create_object("Ann", aliases=["annie"])
            assert any(v["index"] == 0 for v in errors)
            return
        assert not errors
        first = sdk._create_object("Ann", aliases=["annie"])["id"]
        second = sdk._create_object("Annie")["id"]
        assert (refs["first"] == refs["second"]) == (first == second)
        for key, value in (("first", first), ("second", second)):
            if value in {"a", "b", "c", "d"}:
                assert refs[key] == ("id", value)
    finally:
        sdk.close()


@pytest.mark.parametrize("duplicate", [False, True])
def test_replay_pointer_shared_survivor(sdk_factory, duplicate):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {name:'Ann', aliases:['annie'], resolved_from:'b'}), "
            "(:Subject {name:'Amy', aliases:['annie'], resolved_from:'b'}), "
            "(:Subject {name:'Bee', id:'b'})"
        )
        if duplicate:
            g.query("CREATE (:Subject {name:'Other', id:'b'})")
        bundle = {
            "entities": [
                dict(type="subject", name="Ann"),
                dict(type="subject", name="Amy"),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        }
        if duplicate:
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="2 live carriers"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
        else:
            sdk._ingest(bundle)
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["b", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("archived_first", [True, False])
def test_replay_pointer_mixed_survivors(sdk_factory, archived_first):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {name:'Ann', resolved_from:'b'}), (:Subject {name:'Amy', id:'m', aliases:['annie']})"
        )
        for archived in (archived_first, not archived_first):
            g.query(
                "CREATE (:Subject {id:'b',name:$name,status:$status})",
                params={
                    "name": "Other" if archived else "Bee",
                    "status": "archived" if archived else "live",
                },
            )
        before = _entity_graph_snapshot(g)
        with pytest.raises(BundleValidationError, match="2 live carriers"):
            sdk._ingest(
                {
                    "entities": [
                        dict(type="subject", name="Ann", aliases=["annie"]),
                        dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
                    ]
                }
            )
        assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("props", [{"isClosed": True}, {"pipelineSlot": "terminal"}])
@pytest.mark.parametrize("order", ["before", "after", "direct"])
@pytest.mark.parametrize("prefix", [False, True])
def test_holder_lifecycle_adoption(sdk_factory, props, order, prefix):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_pointer_entity(g, None, "live", shared=order != "direct")
        entities = _hammer_prefix(g) if prefix else []
        ann = dict(type="subject", name="Ann", aliases=["annie"])
        bee = dict(type="subject", name="Bee", **props)
        if order == "direct":
            entities.append(dict(ann, **props))
        else:
            entities.extend([bee, ann] if order == "before" else [ann, bee])
        entities.append(dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"))
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            with pytest.raises(BundleValidationError, match="matches no live") as exc:
                sdk._ingest({"entities": entities})
            assert [v["index"] for v in exc.value.violations] == [len(entities) - 1]
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("origin", ["fresh", "existing", "adopt", "remint", "cycle2", "cycle3"])
@pytest.mark.parametrize(
    "props",
    [
        {"isClosed": True},
        {"pipelineSlot": "terminal"},
        {"isClosed": False},
        {"pipelineSlot": "working"},
        {"status": "archived"},
        {"status": "active"},
        {"archived": True},
        {"archived": False},
        {"outdated": True},
    ],
)
def test_holder_lifecycle_matrix(sdk_factory, origin, props):
    from tortoise.entity_resolver import resolve_role_holder

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        if origin in ("existing", "adopt"):
            _seed_canonical_holder(
                g,
                "idless" if origin == "adopt" else "registered",
                "Ann",
                None,
                ["annie"],
                "Subject",
            )
        if origin.startswith("cycle"):
            _seed_pointer_entity(g, "a", int(origin[-1]))
        declarations = [{"name": "Ann", "aliases": ["annie"], **props}]
        if origin == "remint":
            declarations.insert(0, {"name": "Ann", "aliases": ["annie"]})
        entities = [dict(type="subject", **item) for item in declarations]
        entities.append(dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"))
        errors = sdk._validate_bundle({"entities": entities})
        if "outdated" in props or props.get("status") == "active":
            assert any(v["index"] == len(entities) - 2 for v in errors)
            with pytest.raises(ValueError):
                sdk._create_subject(**declarations[-1])
            return
        for item in declarations:
            sdk._create_subject(**item)
        try:
            resolve_role_holder(sdk, "Annie")
        except ValueError as exc:
            assert "matches no live" in str(exc)
            assert any(
                v["index"] == len(entities) - 1 and "matches no live" in v["message"]
                for v in errors
            )
        else:
            assert not errors
    finally:
        sdk.close()


@pytest.mark.parametrize("case", ["literal", "survivor", "retained"])
def test_holder_recount_after_adoption(sdk_factory, case):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {name:'Ann', aliases:['annie'], resolved_from:'gone'}), (:Subject {name:'Bee', id:'b', aliases:['annie']})"
        )
        if case == "literal":
            g.query(
                "CREATE (:Subject {name:'First', id:'Annie'}), (:Subject {name:'Second', id:'Annie'})"
            )
        if case == "survivor":
            g.query("CREATE (:Subject {name:'Other', id:'b'})")
        bundle = {
            "entities": [
                dict(type="subject", name="Ann"),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        }
        if case == "retained":
            sdk._ingest(bundle)
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["b", "Chair"]]
        else:
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="2 live carriers"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


def test_first_claimant_pointer(sdk_factory):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {name:'Ann',resolved_from:'b'}), (:Subject {name:'Bee',id:'b',status:'archived',resolved_from:'c'}), (:Subject {name:'Other',id:'b',resolved_from:'d'}), (:Subject {name:'Cee',id:'c',aliases:['annie']}), (:Subject {name:'Dee',id:'d'})"
        )
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Ann", aliases=["annie"]),
                    dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
        ).result_set == [["c", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize(
    "update",
    [
        {"isClosed": False},
        {"pipelineSlot": "working"},
        {"isClosed": False, "pipelineSlot": "working"},
    ],
)
def test_holder_lifecycle_cycle_reopen(sdk_factory, initial, update):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_role_chain(g, 3)
        entities = []
        if initial:
            g.query("MATCH (b:Subject {id:'b'}) SET b.isClosed=true,b.pipelineSlot='terminal'")
        else:
            entities.append(
                dict(type="subject", name="Ann", isClosed=True, pipelineSlot="terminal")
            )
        entities.extend(
            [
                dict(type="subject", name="Ann", aliases=["annie"], **update),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        )
        if len(update) == 2:
            sdk._ingest({"entities": entities})
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["c", "Chair"]]
        else:
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="matches no live"):
                sdk._ingest({"entities": entities})
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("holder", ["Annie", "b"])
def test_holder_lifecycle_new_carrier_after_close(sdk_factory, holder):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query("CREATE (:Subject {id:'b',name:'Bee',aliases:['annie']})")
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Bee", isClosed=True),
                    dict(type="subject", name="Bee", isClosed=False, aliases=["annie"]),
                    dict(type="subject", name="Chair", subjectKind="role", roleHolder=holder),
                ]
            }
        )
        rows = g.query("MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name").result_set
        assert len(rows) == 1 and rows[0][1] == "Chair"
        assert (rows[0][0] == "b") == (holder == "b")
    finally:
        sdk.close()


@pytest.mark.parametrize("spelling", ["Annie", "the Annie"])
@pytest.mark.parametrize("key", ["roleHolder", "role_holder"])
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_holder_lifecycle_resolves_remaining_stored_alias(sdk_factory, spelling, key, depth):
    holder = {key: spelling}
    for _ in range(depth):
        holder = {"props": holder}
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'a', name:'Ann', aliases:['annie']}), "
            "(:Subject {id:'b', name:'Bee', aliases:['annie']})"
        )
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Ann", pipelineSlot="terminal"),
                    dict(type="subject", name="Chair", subjectKind="role", **holder),
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id, r.name"
        ).result_set == [["b", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("closed_first", [True, False])
@pytest.mark.parametrize("shared", [True, False])
def test_holder_lifecycle_duplicate_positions(sdk_factory, closed_first, shared):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'a',name:'Ann'}), (:Subject {id:'c',name:'Cee',aliases:['annie']})"
        )
        for closed in (closed_first, not closed_first):
            g.query(
                "CREATE (:Subject {id:'b',name:$name,isClosed:$closed,aliases:$aliases})",
                params={
                    "name": "Bee" if closed else "Other",
                    "closed": closed,
                    "aliases": ["annie"] if closed or shared else [],
                },
            )
        bundle = {
            "entities": [
                dict(type="subject", name="Ann", isClosed=True),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        }
        if shared:
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="2 live carriers"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
        else:
            sdk._ingest(bundle)
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["c", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("first", ["gone", "d"])
def test_holder_lifecycle_claimant_pointer(sdk_factory, first):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'a',name:'Ann'}), "
            "(:Subject {id:'b',name:'First',status:'archived',resolved_from:$first}), "
            "(:Subject {id:'b',name:'Bee',aliases:['annie'],resolved_from:$second}), "
            "(:Subject {id:'d',name:'Dee'})",
            params={"first": first, "second": "d" if first == "gone" else "gone"},
        )
        bundle = {
            "entities": [
                dict(type="subject", name="Ann", isClosed=True),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        }
        if first == "gone":
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="matches no live"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
        else:
            sdk._ingest(bundle)
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["d", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("cap", [False, True])
def test_removed_holder_alias(sdk_factory, prefix, cap):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        aliases = [f"other{i}" for i in range(16)] if cap else []
        g.query(
            "CREATE (:Subject {id:'a',name:'Ann',canonical_name:'ann',aliases:$aliases})",
            params={"aliases": [*aliases, "annie"]},
        )
        entities = _hammer_prefix(g) if prefix else []
        entities.extend(
            [
                dict(type="subject", name="Ann" if cap else "Annie", aliases=["newalias"]),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
            ]
        )
        bundle = {"entities": entities}
        before = _entity_graph_snapshot(g)
        for _ in range(2):
            assert [v["index"] for v in sdk._validate_bundle(bundle)] == [len(entities) - 1]
            with pytest.raises(BundleValidationError, match="matches no live"):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("size", [2, 3])
@pytest.mark.parametrize("route", ["direct", "alone", "closure"])
def test_duplicate_final_holder(sdk_factory, size, route):
    from tortoise.entity_identity import AmbiguousEntityName
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'a',name:'Ann'}), "
            "(:Subject {id:'b',name:'Former',status:'archived',resolved_from:'c'}), "
            "(:Subject {id:'b',name:'Bee',aliases:['annie'],resolved_from:'gone'}), "
            "(:Subject {id:'c',name:'Cee',resolved_from:$target})",
            params={"target": "b" if size == 2 else "d"},
        )
        if size == 3:
            # Two cycle-guarded traversals from b end at c via d.
            g.query(
                "CREATE (:Subject {id:'d',name:'Dee',resolved_from:'b'}), "
                "(:Subject {id:'c',name:'Other'})"
            )
        before = _entity_graph_snapshot(g)
        if route == "direct":
            with pytest.raises(AmbiguousEntityName):
                sdk.create_entity("subject", "Chair", subjectKind="role", roleHolder="Annie")
        else:
            entities = (
                [dict(type="subject", name="Ann", isClosed=True)] if route == "closure" else []
            )
            entities.append(
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie")
            )
            bundle = {"entities": entities}
            assert [v["index"] for v in sdk._validate_bundle(bundle)] == [len(entities) - 1]
            with pytest.raises(BundleValidationError, match="2 live carriers"):
                sdk._ingest(bundle)
        assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


def test_reopened_physical_holder(sdk_factory):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_role_chain(g, 3)
        g.query("MATCH (b:Subject {id:'b'}) SET b.isClosed=true,b.aliases=['annie']")
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Ann", isClosed=False),
                    dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
        ).result_set == [["c", "Chair"]]
    finally:
        sdk.close()


def test_pointerless_claimant_holder(sdk_factory):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'b',name:'First',status:'archived',resolved_from:'c'}), "
            "(:Subject {id:'b',name:'Bee',aliases:['annie']}), (:Subject {id:'c',name:'Cee'})"
        )
        sdk._ingest(
            {
                "entities": [
                    dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie")
                ]
            }
        )
        assert g.query(
            "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
        ).result_set == [["c", "Chair"]]
    finally:
        sdk.close()


@pytest.mark.parametrize("stored", [None, "", "Ann"])
def test_holder_name_fill_after_alias_removal(sdk_factory, stored):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:'a',name:$name,canonical_name:'ann',aliases:['annie']})",
            params={"name": stored},
        )
        entities = [
            dict(type="object", name="Prefix"),
            dict(type="subject", name="Annie", aliases=["newalias"]),
            dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
        ]
        if stored is None:
            sdk._ingest({"entities": entities})
            assert g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) RETURN s.id,r.name"
            ).result_set == [["a", "Chair"]]
        else:
            before = _entity_graph_snapshot(g)
            with pytest.raises(BundleValidationError, match="matches no live"):
                sdk._ingest({"entities": entities})
            assert _entity_graph_snapshot(g) == before
            sdk._ingest({"entities": entities[:2]})
        assert g.query("MATCH (s:Subject {id:'a'}) RETURN s.name,s.aliases").result_set == [
            ["Annie" if stored is None else stored, ["newalias"]]
        ]
    finally:
        sdk.close()


def test_duplicate_intermediate_holder(sdk_factory):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        _seed_role_chain(g, 2)
        g.query("CREATE (:Subject {id:'b',name:'Former',status:'archived'})")
        bundle = {
            "entities": [
                dict(type="object", name="Prefix"),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder="Ann"),
            ]
        }
        before = _entity_graph_snapshot(g)
        assert [v["index"] for v in sdk._validate_bundle(bundle)] == [1]
        with pytest.raises(BundleValidationError, match="2 live carriers"):
            sdk._ingest(bundle)
        assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()


@pytest.mark.parametrize("sid, canonical", [("a", "c"), (None, "c++"), (None, "c")])
@pytest.mark.parametrize("holder", ["c++", "C"])
def test_name_fill_canonical_holder(sdk_factory, sid, canonical, holder):
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        g.query(
            "CREATE (:Subject {id:$sid,canonical_name:$canonical,aliases:['c++']})",
            params={"sid": sid, "canonical": canonical},
        )
        bundle = {
            "entities": [
                dict(type="object", name="Prefix"),
                dict(type="subject", name="C++", aliases=["newalias"]),
                dict(type="subject", name="Chair", subjectKind="role", roleHolder=holder),
            ]
        }
        before = _entity_graph_snapshot(g)
        violations = sdk._validate_bundle(bundle)
        # A NULL-ID row matching only by alias cannot be adopted.
        alias_only = sid is None and canonical == "c"
        if holder == "C" or alias_only:
            assert [v["index"] for v in violations] == [2]
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
            assert _entity_graph_snapshot(g) == before
        else:
            assert violations == []
            sdk._ingest(bundle)
            rows = g.query(
                "MATCH (s:Subject)-[:holdsRole]->(r:Subject) "
                "RETURN s.id,s.name,s.canonical_name,s.aliases,r.name"
            ).result_set
            assert len(rows) == 1
            actual_id = rows[0][0]
            assert actual_id and (sid is None or actual_id == sid)
            assert rows == [[actual_id, "C++", canonical, ["newalias"], "Chair"]]
    finally:
        sdk.close()


def test_bundle_inline_source_kind_refused_before_prefix(sdk_factory, monkeypatch):
    entity = dict(
        type="event",
        name="Reading",
        eventKind="occurrence",
        source={"url": "https://example.test/reading", "sourceKind": "blocked:kind"},
    )
    _assert_blocked_bundle_kind(sdk_factory, monkeypatch, entity, "sourceKind")


@pytest.mark.parametrize(
    "layer, prop",
    [
        ("object", "objectKind"),
        ("subject", "subjectKind"),
        ("event", "eventKind"),
        ("document", "documentKind"),
    ],
)
def test_bundle_property_kind_refused_before_prefix(sdk_factory, monkeypatch, layer, prop):
    entity = {"type": layer, "name": "Blocked", prop: "blocked:kind"}
    _assert_blocked_bundle_kind(sdk_factory, monkeypatch, entity, prop)


def test_bundle_undeclared_object_kind_refused_before_prefix(sdk_factory, monkeypatch):
    # An installed namespace alone does not make the kind valid.
    entity = dict(type="object", name="Unknown", objectKind="dev:undeclared")
    _assert_blocked_bundle_kind(sdk_factory, monkeypatch, entity, "dev:undeclared")


def _assert_blocked_bundle_kind(sdk_factory, monkeypatch, entity, prop):
    from tortoise import pack_state
    from tortoise.exceptions import BundleValidationError

    sdk = sdk_factory()
    try:
        pack_state.set_graph_packs(
            sdk, packs=[{"namespace": "dev"}], expected_revision=0, updated_by="test"
        )
        g = sdk._get_proj().g
        scans = []
        scan = pack_state.graph_kind_namespaces

        def count_scan(graph):
            scans.append(1)
            return scan(graph)

        monkeypatch.setattr(pack_state, "graph_kind_namespaces", count_scan)
        bundle = {
            "entities": [
                dict(type="object", name="Prefix", objectKind="dev:code"),
                entity,
            ]
        }
        before = _entity_graph_snapshot(g)
        with pytest.raises(BundleValidationError) as exc:
            sdk._ingest(bundle)
        assert [v["index"] for v in exc.value.violations] == [1]
        assert prop in str(exc.value)
        assert len(scans) == 1
        assert _entity_graph_snapshot(g) == before
    finally:
        sdk.close()
