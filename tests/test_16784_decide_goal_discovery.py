"""#16784 — Graph-First Goal Cascade & org criteria discovery in tortoise-decide.

Deterministic behavioral coverage over a real embedded FalkorDB fixture:

1. seeded active Goal Cascades + indicators + rules/standards/strategies/priorities
   are discovered for a matching decision and wired as entity criteria;
2. an unrelated decision abstains cleanly (zero irrelevant goals attached);
3. the soft opt-out (`include_org_criteria=False`) bypasses org criteria with
   explicit disclosure;
4. re-running discovery/wiring is idempotent (no duplicate operators, #6671/#9631);
5. both decide entry points (`graph-scripts/decide.py::file_decision` and
   `tortoise decide` via `tortoise/__main__.py::_cmd_decide`) honour the same
   contract against a real embedded FalkorDB.

The eval cases live in `evals/decision-seam/goal_criteria_cases.json`.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FIXTURE = _REPO_ROOT / "evals" / "decision-seam" / "goal_criteria_cases.json"


def _load_fixture() -> dict:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _load_decide_script():
    path = _REPO_ROOT / "graph-scripts" / "decide.py"
    spec = importlib.util.spec_from_file_location("decide_script_16784", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_graph(sdk, seed: dict) -> dict[str, str]:
    ids: dict[str, str] = {}
    for ent in seed.get("entities") or []:
        created = sdk.create_entity(
            "object", ent["name"], objectKind=ent["kind"]
        )
        node = created.get("node") if isinstance(created, dict) else None
        ids[ent["key"]] = (node or created)["id"]
    for link in seed.get("links") or []:
        sdk.link_entities(
            link["relation"], ids[link["from"]], ids[link["to"]]
        )
    return ids


def _goal_key_by_id(fixture: dict, seed_name: str, ids: dict[str, str]) -> dict[str, str]:
    seed = fixture["seeds"][seed_name]
    key_by_id = {ids[e["key"]]: e["key"] for e in seed.get("entities") or []
                 if e.get("kind", "").endswith("goal")}
    return key_by_id


def _operators_from(sdk, source_ids: set[str], target_ids: set[str] | None = None) -> list[dict]:
    query = (
        "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[:IMPL]->(t) "
        "WHERE op.op_type = 'IMPL' AND op.label IS NULL AND s.id IN $ids "
    )
    params = {"ids": sorted(source_ids)}
    if target_ids is not None:
        query += "AND t.id IN $tids "
        params["tids"] = sorted(target_ids)
    query += "RETURN op.id, op.direction, s.id, t.id"
    rows = sdk._get_proj().g.ro_query(query, params=params).result_set
    return [
        {"id": r[0], "direction": r[1], "source": r[2], "target": r[3]}
        for r in (rows or ())
    ]


@pytest.mark.parametrize(
    "case",
    _load_fixture()["cases"],
    ids=[c["id"] for c in _load_fixture()["cases"]],
)
def test_goal_criteria_eval_cases(case, sdk_factory):
    from tortoise.decide_wiring import discover_goal_criteria, wire_goal_criteria

    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"][case["seed"]])
        key_by_id = _goal_key_by_id(fixture, case["seed"], ids)
        decision = case["decision"]
        include = case.get("include_org_criteria", True)
        result = discover_goal_criteria(
            sdk,
            decision["title"],
            context=decision.get("context", ""),
            include_org_criteria=include,
        )

        expect = case["expect"]
        assert result["opted_out"] is expect["opted_out"]
        assert result["abstained"] is expect["abstained"]
        if expect["opted_out"]:
            assert result["candidates"] == []
            assert "include_org_criteria=False" in (result["disclosure"] or "")
            assert "NOT consulted" in (result["disclosure"] or "")
            return

        found_keys = [key_by_id[c["id"]] for c in result["candidates"]
                      if c["id"] in key_by_id]
        for required in expect["must_include_goals"]:
            assert required in found_keys, (required, found_keys, result)
        for forbidden in expect["must_exclude_goals"]:
            assert forbidden not in found_keys, (forbidden, found_keys, result)
        if expect["abstained"]:
            assert result["candidates"] == []
            assert result["goals_examined"] >= 1
            return

        by_key = {key_by_id[c["id"]]: c for c in result["candidates"]
                  if c["id"] in key_by_id}
        for key in expect.get("require_ancestry_for", []):
            assert by_key[key]["cascade_ancestry"], (
                f"{key} missing cascade ancestry: {by_key[key]}"
            )
        union_linked = set()
        for cand in result["candidates"]:
            for bucket, items in (cand.get("linked") or {}).items():
                if items:
                    union_linked.add(bucket)
        for bucket in expect.get("require_linked_buckets", []):
            assert bucket in union_linked, (bucket, union_linked)

        option = sdk.create_entity(
            "object", "Canary rollout", objectKind="WorkItem", status="live"
        )["node"]["id"]
        goal_ids = [c["id"] for c in result["candidates"]]
        first = wire_goal_criteria(sdk, sdk._get_proj(), goal_ids, [option])
        assert first["created"] == len(goal_ids)
        assert first["reused"] == 0
        wired = _operators_from(sdk, set(goal_ids), {option})
        assert len(wired) == len(goal_ids)
        assert all(row["direction"] == "->" for row in wired)
        assert all(row["target"] == option for row in wired)

        # Re-running discovery + wiring is idempotent: same operator ids, no twins.
        again = discover_goal_criteria(
            sdk, decision["title"],
            context=decision.get("context", ""),
            include_org_criteria=include,
        )
        assert [c["id"] for c in again["candidates"]] == goal_ids
        second = wire_goal_criteria(sdk, sdk._get_proj(), goal_ids, [option])
        assert second["created"] == 0
        assert second["reused"] == len(goal_ids)
        assert second["operator_ids"] == first["operator_ids"]
        assert len(_operators_from(sdk, set(goal_ids), {option})) == len(goal_ids)
    finally:
        sdk.close()


def test_file_decision_auto_discovers_wires_and_is_idempotent(sdk_factory):
    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        goal_ids = {ids[k] for k in ("parent_goal", "child_goal")}
        decide = _load_decide_script()
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {
                "opt:a": {"text": "Canary rollout", "status": "live"},
                "opt:b": {"text": "Big-bang rollout", "status": "live"},
            },
            "criteria": {},
            "findings": {},
            "edges": [],
            "decision": {"selected": "opt:a", "status": "live"},
        }
        before_points = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) WHERE coalesce(p.is_operator, false) = false "
            "RETURN count(p)"
        ).result_set[0][0]

        run1 = decide.file_decision(sdk, data)
        assert run1["criteria_discovery"]["candidates"], run1
        discovered = {c["id"] for c in run1["criteria_discovery"]["candidates"]}
        assert goal_ids <= discovered
        assert run1["criteria_discovery"]["opted_out"] is False
        option_ids = {
            row[0] for row in sdk._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.name IN "
                "['Canary rollout', 'Big-bang rollout'] RETURN o.id"
            ).result_set
        }
        wired = _operators_from(sdk, goal_ids, option_ids)
        assert {row["source"] for row in wired} == goal_ids
        assert {row["target"] for row in wired} == option_ids
        assert len(wired) == len(goal_ids) * len(option_ids)
        assert all(row["direction"] == "->" for row in wired)
        # Existing Goal entities were used as criteria: no shadow statement Points.
        after_points = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) WHERE coalesce(p.is_operator, false) = false "
            "RETURN count(p)"
        ).result_set[0][0]
        assert after_points == before_points

        op_count = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {is_operator:true}) RETURN count(op)"
        ).result_set[0][0]
        run2 = decide.file_decision(sdk, data)
        assert run2["criteria_discovery"]["candidates"]
        op_count2 = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {is_operator:true}) RETURN count(op)"
        ).result_set[0][0]
        assert op_count2 == op_count, "re-running file_decision duplicated operators"
        assert len(_operators_from(sdk, goal_ids, option_ids)) == len(wired)
    finally:
        sdk.close()


def test_file_decision_opt_out_and_negative_control_attach_no_goals(sdk_factory):
    fixture = _load_fixture()
    decide = _load_decide_script()

    # Soft opt-out: matching decision, explicit bypass, zero goal operators.
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        goal_ids = {ids["parent_goal"], ids["child_goal"], ids["unrelated_goal"]}
        data = {
            "context": "hypothetical release reliability scenario",
            "title": "Choose rollout strategy for a hypothetical scenario",
            "include_org_criteria": False,
            "options": {"opt:a": {"text": "Option A", "status": "live"}},
            "criteria": {},
            "findings": {},
            "edges": [],
        }
        run = decide.file_decision(sdk, data)
        assert run["criteria_discovery"]["opted_out"] is True
        assert run["criteria_discovery"]["candidates"] == []
        assert "include_org_criteria=False" in (
            run["criteria_discovery"]["disclosure"] or ""
        )
        assert _operators_from(sdk, goal_ids) == []
    finally:
        sdk.close()

    # Negative control: unrelated decision abstains, zero goals attached.
    sdk2 = sdk_factory()
    try:
        ids2 = _seed_graph(sdk2, fixture["seeds"]["unrelated_org"])
        goal_ids2 = {ids2["goal_a"], ids2["goal_b"]}
        data2 = {
            "context": "catering menu and dietary options",
            "title": "Pick lunch catering vendor for quarterly offsite",
            "options": {"opt:a": {"text": "Vendor A", "status": "live"}},
            "criteria": {},
            "findings": {},
            "edges": [],
        }
        run2 = decide.file_decision(sdk2, data2)
        assert run2["criteria_discovery"]["abstained"] is True
        assert run2["criteria_discovery"]["candidates"] == []
        assert goal_ids2.isdisjoint({
            c["id"] for c in run2["criteria_discovery"].get("candidates") or []
        })
        assert _operators_from(sdk2, goal_ids2) == []
    finally:
        sdk2.close()


def test_cmd_decide_real_graph_discovers_and_opt_out(tmp_path, monkeypatch, capsys):
    from tortoise import __main__ as m
    from tortoise.sdk import TortoiseSDK

    fixture = _load_fixture()
    real_sdk_cls = TortoiseSDK

    def _run_cli(db_name: str, data: dict, extra_args: list[str]):
        db_path = tmp_path / db_name
        sdk = real_sdk_cls(str(db_path))
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        proj = sdk._get_proj()
        monkeypatch.setattr("tortoise.sdk.TortoiseSDK", lambda *a, **kw: sdk)
        monkeypatch.setattr(m, "_projection_for", lambda target: proj)
        input_file = tmp_path / f"{db_name}.json"
        input_file.write_text(json.dumps(data), encoding="utf-8")
        rc = m.main(["decide", "--input", str(input_file), "--db", str(db_path),
                     *extra_args])
        return rc, ids, sdk, db_path

    data = {
        "context": "release reliability rollout strategy",
        "title": "Choose rollout strategy for zero-downtime releases",
        "options": {"opt:a": "Canary rollout", "opt:b": "Big-bang rollout"},
        "criteria": {},
        "findings": {},
        "edges": [],
    }
    rc, ids, sdk, db_path = _run_cli("cmd_discover.db", data, [])
    assert rc == 0
    goal_ids = {ids[k] for k in ("parent_goal", "child_goal")}
    sdk.close()
    sdk2 = real_sdk_cls(str(db_path))
    try:
        option_ids = {
            row[0] for row in sdk2._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.name IN "
                "['Canary rollout', 'Big-bang rollout'] RETURN o.id"
            ).result_set
        }
        wired = _operators_from(sdk2, goal_ids, option_ids)
        assert {row["source"] for row in wired} == goal_ids
        assert {row["target"] for row in wired} == option_ids
        assert all(row["direction"] == "->" for row in wired)
    finally:
        sdk2.close()

    rc2, ids2, sdk_opt, db_path2 = _run_cli(
        "cmd_optout.db", data, ["--no-org-criteria"]
    )
    assert rc2 == 0
    out = capsys.readouterr().out
    assert "include_org_criteria=False" in out
    assert "NOT consulted" in out
    goal_ids2 = {ids2[k] for k in ("parent_goal", "child_goal")}
    sdk_opt.close()
    sdk3 = real_sdk_cls(str(db_path2))
    try:
        assert _operators_from(sdk3, goal_ids2) == []
    finally:
        sdk3.close()


def test_explicit_caller_edge_is_not_overridden_by_auto_wiring(sdk_factory):
    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        decide = _load_decide_script()
        child = ids["child_goal"]
        parent = ids["parent_goal"]
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {
                "opt:a": {"text": "Canary rollout", "status": "live"},
                "opt:b": {"text": "Big-bang rollout", "status": "live"},
            },
            "criteria": {},
            "findings": {},
            "edges": [[child, "NAND", "opt:b"]],
        }
        decide.file_decision(sdk, data)
        option_ids = {
            row[0] for row in sdk._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.name IN "
                "['Canary rollout', 'Big-bang rollout'] RETURN o.id"
            ).result_set
        }
        opt_a = next(oid for oid in option_ids if sdk._get_entity(oid)["name"] == "Canary rollout")
        opt_b = next(oid for oid in option_ids if sdk._get_entity(oid)["name"] == "Big-bang rollout")
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
            "WHERE s.id IN $goals AND t.id IN $opts "
            "RETURN op.op_type, s.id, t.id",
            params={"goals": [child, parent], "opts": [opt_a, opt_b]},
        ).result_set
        pairs = {(row[0], row[1], row[2]) for row in rows or ()}
        assert ("NAND", child, opt_b) in pairs
        assert ("IMPL", child, opt_b) not in pairs, "auto-wiring overrode caller NAND edge"
        assert ("IMPL", child, opt_a) in pairs
        assert ("IMPL", parent, opt_a) in pairs
        assert ("IMPL", parent, opt_b) in pairs
    finally:
        sdk.close()


def test_predeclared_goal_criterion_still_auto_wires_remaining_pairs(sdk_factory):
    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        decide = _load_decide_script()
        child = ids["child_goal"]
        parent = ids["parent_goal"]
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {
                "opt:a": {"text": "Canary rollout", "status": "live"},
                "opt:b": {"text": "Big-bang rollout", "status": "live"},
            },
            "criteria": {"g": {"id": child}},
            "findings": {},
            "edges": [[child, "NAND", "opt:b"]],
        }
        decide.file_decision(sdk, data)
        option_ids = {
            row[0] for row in sdk._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.name IN "
                "['Canary rollout', 'Big-bang rollout'] RETURN o.id"
            ).result_set
        }
        opt_a = next(oid for oid in option_ids if sdk._get_entity(oid)["name"] == "Canary rollout")
        opt_b = next(oid for oid in option_ids if sdk._get_entity(oid)["name"] == "Big-bang rollout")
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
            "WHERE s.id IN $goals AND t.id IN $opts "
            "RETURN op.op_type, s.id, t.id",
            params={"goals": [child, parent], "opts": [opt_a, opt_b]},
        ).result_set
        pairs = {(row[0], row[1], row[2]) for row in rows or ()}
        assert ("IMPL", child, opt_a) in pairs, "predeclared goal criterion was not auto-wired"
        assert ("NAND", child, opt_b) in pairs
        assert ("IMPL", child, opt_b) not in pairs
        assert ("IMPL", parent, opt_a) in pairs and ("IMPL", parent, opt_b) in pairs
    finally:
        sdk.close()


def test_goal_cascade_is_usable_as_an_option_without_self_wiring(sdk_factory):
    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        decide = _load_decide_script()
        goal_option = ids["child_goal"]
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {
                "opt:g": {"id": goal_option},
                "opt:a": {"text": "Canary rollout", "status": "live"},
            },
            "criteria": {},
            "findings": {},
            "edges": [],
            "decision": {"selected": goal_option, "status": "live"},
        }
        run = decide.file_decision(sdk, data)
        assert run["criteria_discovery"]["candidates"]
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[:IMPL]->(t) "
            "WHERE s.id IN $goals AND t.id = s.id RETURN count(op)",
            params={"goals": [goal_option]},
        ).result_set
        assert int(rows[0][0]) == 0, "goal option entity received a self-loop IMPL"
        opt_rows = sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.name = 'Canary rollout' RETURN o.id"
        ).result_set
        assert opt_rows
        other_option = opt_rows[0][0]
        attached = sdk._get_proj().g.ro_query(
            "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
            "WHERE s.id = $g AND t.id IN $opts RETURN count(op)",
            params={"g": goal_option, "opts": [goal_option, other_option]},
        ).result_set
        assert int(attached[0][0]) == 0, (
            "goal option entity was injected as a criterion and wired to options"
        )
        selected = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id: $g})-[:selectedIn]->(d:Event {eventKind: 'decision'}) "
            "RETURN count(*)",
            params={"g": goal_option},
        ).result_set
        assert int(selected[0][0]) >= 1, "goal option was not selectable as the chosen option"
    finally:
        sdk.close()


def test_discovery_read_failure_is_not_reported_as_abstention(
    sdk_factory, monkeypatch, capsys
):
    import tortoise.decide_wiring as dw

    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        decide = _load_decide_script()
        monkeypatch.setattr(
            dw, "_list_active_goals",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("graph read failed")),
        )
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {"opt:a": {"text": "Canary rollout", "status": "live"}},
            "criteria": {},
            "findings": {},
            "edges": [],
        }
        run = decide.file_decision(sdk, data)
        disc = run["criteria_discovery"]
        assert disc["failed"] is True
        assert disc["abstained"] is False
        assert "graph read failed" in disc["reason"]
        out = capsys.readouterr().out
        assert "org criteria discovery failed" in out
        assert "no active Goal Cascade matched (abstained)" not in out
    finally:
        sdk.close()


def test_neighbor_read_failure_is_a_failed_discovery_not_abstention(
    sdk_factory, monkeypatch, capsys
):
    import tortoise.decide_wiring as dw

    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        decide = _load_decide_script()
        monkeypatch.setattr(
            dw, "_goal_neighbor_context",
            lambda g, ids, **kw: ({gid: {} for gid in ids},
                                  ["neighbor query failed: boom"]),
        )
        data = {
            "context": "release reliability rollout strategy",
            "title": "Choose rollout strategy for zero-downtime releases",
            "options": {"opt:a": {"text": "Canary rollout", "status": "live"}},
            "criteria": {},
            "findings": {},
            "edges": [],
        }
        run = decide.file_decision(sdk, data)
        disc = run["criteria_discovery"]
        assert disc["failed"] is True
        assert disc["abstained"] is False
        assert "neighbor query failed" in disc["reason"]
        out = capsys.readouterr().out
        assert "org criteria discovery failed" in out
        assert "no active Goal Cascade matched (abstained)" not in out
    finally:
        sdk.close()
