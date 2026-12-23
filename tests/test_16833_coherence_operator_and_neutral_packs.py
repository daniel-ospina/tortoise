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

from tortoise import mcp_server as ms
from tortoise.ep import TortoiseEP
from tortoise.pack_registry import (
    CARRIABLE_PACK_MECHANISMS,
    PackRegistry,
    declared_mechanisms,
)
from tortoise.relation_write import RELATION_OPERATOR, apply_relation_edges
from tortoise.sdk import TortoiseSDK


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
        a = s_star.create_entity("object", "Star A", objectKind="product")["node"]["id"]
        b = s_star.create_entity("object", "Star B", objectKind="segment")["node"]["id"]
        c = s_star.create_entity("object", "Star C", objectKind="segment")["node"]["id"]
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
        b = s_impl.create_entity("object", "Impl B", objectKind="segment")["node"]["id"]
        c = s_impl.create_entity("object", "Impl C", objectKind="segment")["node"]["id"]
        s_impl._create_operator("IMPL", a, [b, c], direction="<->")
        assert measure_spine_connectedness(s_impl)["spine_edge_count"] == 2
        _objs, _claims, existing_pairs, _neighbors = _load_graph_snapshot(s_impl, max_nodes=50)
        assert (b, c) not in existing_pairs
    finally:
        s_impl.close()

    # 4. Legacy outdated=true with status='live' excludes the operator bridge
    s_out = sdk_factory()
    try:
        a = s_out.create_entity("object", "Out A", objectKind="product")["node"]["id"]
        b = s_out.create_entity("object", "Out B", objectKind="segment")["node"]["id"]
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
            TENANT_GUC_SQL,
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
                    if sql == TENANT_GUC_SQL:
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

            class _Conn:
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
            {"type": "OperatorAnnotated", "id": op_id, "direction": None},
            {"type": "PointRevised", "id": op_id, "is_operator": False},
            {"type": "OperatorAnnotated", "id": op_id, "is_operator": None},
        ):
            ev_log.write_text(json.dumps(clear_ev) + "\n", encoding="utf-8")
            assert sdk._find_live_binary_operator(
                "coherence", prov, cons, label="serves", direction="->", semantics="serves"
            ) is None, clear_ev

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
            {"type": "OperatorAnnotated", "id": partial_id, "direction": None},
            {"type": "PointRevised", "id": partial_id, "is_operator": False},
            {"type": "OperatorAnnotated", "id": partial_id, "is_operator": None},
        ):
            ev_log_j.write_text(
                json.dumps({"type": "OperatorAdded", "point": partial_pt}) + "\n"
                + json.dumps(clear_ev) + "\n",
                encoding="utf-8",
            )
            assert j_sdk._find_live_binary_operator(
                "coherence", j_prov, j_cons, label="serves", direction="->", semantics="serves"
            ) is None, clear_ev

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
        c = s_mix.create_entity("object", "Mix C", objectKind="segment")["node"]["id"]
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
        "coherence", "COHERENCE", " coherence ", "serves",
        "gatedBy", "blocks", "decomposesInto", "partOfSprint",
        "constrainedBy", "boundedBy", "contains",
    ):
        assert ms._link_entities_scalar_abuse_weight({"edge": 1}, (rel, "a", "b"), {}) == 1, rel
    for rel in ("IMPL", "NAND", "hasPart", "dependsOn", "realises", "performs", "ownedBy"):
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
    import json
    from unittest.mock import patch

    from tortoise import mcp_server as ms
    from tortoise.relation_write import apply_relation_edges

    # R11-F1: serves pins direction='->' across SDK and MCP operator dispatch
    sdk = sdk_factory()
    try:
        prov = sdk._create_object("Dir Prov", "product-strategy:component")["id"]
        cons = sdk._create_object("Dir Cons", "product-strategy:component")["id"]
        for bad_dir in ("<-", "<->", "-", "bidirectional"):
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk.link_entities("serves", prov, cons, direction=bad_dir)
        for bad_dir in ("<-", "<->", "-"):
            with pytest.raises(ValueError, match="pins direction to '->'"):
                sdk._create_operator("coherence", prov, [cons], semantics="serves", direction=bad_dir)
        with patch.object(ms, "_get_org_sdk", return_value=sdk):
            for bad_dir in ("<-", "<->", "-"):
                list_res = ms.tortoise_link_entities("serves", prov, [cons], direction=bad_dir)
                assert isinstance(list_res, dict) and "error" in list_res, (bad_dir, list_res)
                op_res = ms.tortoise_link_entities("serves", prov, cons, operator=True, direction=bad_dir)
                assert isinstance(op_res, dict) and "error" in op_res, (bad_dir, op_res)

        ok_res = sdk.link_entities("serves", prov, cons, direction="unidirectional")
        assert (
            ok_res.get("is_operator") is True
            and ok_res.get("direction") == "->"
            and ok_res.get("direction_basis") == "explicit"
        ), ok_res
    finally:
        sdk.close()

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
            "relations": [{"src": "Cap Prov", "dst": "Cap Cons", "predicate": "serves"}],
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
        assert rw1["operator_id"] in meta1["operator_ids"], meta1
        rw2 = meta2["relation_write"]["edges"][0]
        assert rw2["operator_id"] == rw1["operator_id"]
        assert rw2["created"] is False
        assert meta2["operator_ids"] == [], meta2
    finally:
        cap_sdk.close()
