"""#16784 — Graph-First Goal Cascade & org criteria discovery in tortoise-decide.

Deterministic behavioral coverage over a real embedded FalkorDB fixture:

1. seeded active Goal Cascades + indicators + rules/standards/strategies/priorities
   are discovered with provenance, independently of signed option judgments;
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
import types
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _allow_uncalibrated(monkeypatch):
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "0")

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
        if ent.get("historical"):
            # Historical stored kind: the public create door refuses undeclared
            # kinds, but discovery must still read rows written before it.
            entry_id = f"obj-historical-{ent['key']}"
            sdk._get_proj()._upsert_object({
                "id": entry_id,
                "name": ent["name"],
                "objectKind": ent["kind"],
                "object_kind": ent["kind"],
            })
            ids[ent["key"]] = entry_id
            continue
        created = sdk.create_entity(
            "object", ent["name"], objectKind=ent["kind"]
        )
        node = created.get("node") if isinstance(created, dict) else None
        ids[ent["key"]] = (node or created)["id"]
    for link in seed.get("links") or []:
        sdk.link_entities(
            link["relation"], ids[link["from"]], ids[link["to"]]
        )
    for op in seed.get("operators", []):
        ids[op["relation"]] = sdk._create_operator(
            op["relation"], ids[op["from"]], [ids[op["to"]]], direction="->",
        )["id"]
    return ids


def _goal_key_by_id(fixture: dict, seed_name: str, ids: dict[str, str]) -> dict[str, str]:
    seed = fixture["seeds"][seed_name]
    key_by_id = {ids[e["key"]]: e["key"] for e in seed.get("entities") or []
                 if e.get("kind", "").endswith("goal")}
    return key_by_id


def _operators_from(sdk, source_ids: set[str], target_ids: set[str] | None = None) -> list[dict]:
    query = (
        "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[:IMPL|NAND]->(t) "
        "WHERE s.id IN $ids "
    )
    params = {"ids": sorted(source_ids)}
    if target_ids is not None:
        query += "AND t.id IN $tids "
        params["tids"] = sorted(target_ids)
    query += "RETURN op.id, op.direction, s.id, t.id, op.op_type"
    rows = sdk._get_proj().g.ro_query(query, params=params).result_set
    return [
        {"id": r[0], "direction": r[1], "source": r[2], "target": r[3], "op_type": r[4]}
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
        if "trade_off" in expect:
            child, peer = (ids[k] for k in expect["trade_off"])
            parents = {ids[k] for k in expect["common_ancestors"]}
            links = by_key[expect["trade_off"][0]]["linked"]["goals"]
            assert {(n["operator_id"], n["negative"]) for n in links if n["operator_id"]} == {
                (ids["IMPL"], False), (ids["NAND"], True),
            }
            conflict, = result["trade_offs"]
            assert (conflict["from_id"], conflict["to_id"], conflict["operator_id"],
                    conflict["status"]) == (child, peer, ids["NAND"], "unresolved")
            assert {o["source"] for o in result["overlaps"]
                    if o["basis"] == "ancestor" and set(o["criteria"]) == {child, peer}} == parents
            assert any(o["basis"] == "evidence" and parents | {child} <= set(o["criteria"])
                       for o in result["overlaps"])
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
        assert all(c["status"] == "unresolved" and c["match_evidence"]
                   for c in result["candidates"])
        if "path" in expect:
            path = [ids[k] for k in expect["path"]]
            assert [c["id"] for c in result["candidates"]] == [path[0]]
            assert [e["path"] for e in result["candidates"][0]["match_evidence"]] == [path]
        assert not wire_goal_criteria(sdk, sdk._get_proj(), goal_ids, [option])["wired"]
        assert not _operators_from(sdk, set(goal_ids), {option})
        scores = {(ids[k], option): sign for k, sign in expect.get("judgments", {}).items()}
        first = wire_goal_criteria(sdk, sdk._get_proj(), goal_ids, [option], scores=scores)
        assert first["created"] == len(scores)
        again = discover_goal_criteria(sdk, decision["title"], context=decision.get("context", ""))
        assert [c["id"] for c in again["candidates"]] == goal_ids
        second = wire_goal_criteria(sdk, sdk._get_proj(), goal_ids, [option], scores=scores)
        assert second["created"] == 0
        assert second["reused"] == len(scores)
        assert second["operator_ids"] == first["operator_ids"]
        wired = _operators_from(sdk, set(goal_ids), {option})
        assert len(wired) == len(scores)
        assert {(r["source"], r["target"]): r["op_type"] for r in wired} == scores
        assert all(row["direction"] == "->" for row in wired)
    finally:
        sdk.close()


def test_file_decision_discovers_without_asserting_fit_and_is_idempotent(sdk_factory):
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
        assert len(option_ids) == 2
        assert _operators_from(sdk, discovered, option_ids) == []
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
        assert _operators_from(sdk, discovered, option_ids) == []
    finally:
        sdk.close()


def test_file_decision_opt_out_and_negative_control_attach_no_goals(
    sdk_factory, capsys
):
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
        assert "no matching active organizational criteria" in capsys.readouterr().out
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
        assert len(option_ids) == 2
        assert _operators_from(sdk2, goal_ids, option_ids) == []
        out = capsys.readouterr().out
        assert "unresolved org criterion" in out and ids["child_goal"] in out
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

    # --context supplies the decision text discovery matches against.
    rc3, ids3, sdk_ctx, _ = _run_cli(
        "cmd_context.db",
        {
            "options": {"opt:a": "Canary rollout", "opt:b": "Big-bang rollout"},
            "criteria": {},
            "findings": {},
            "edges": [],
        },
        ["--context", "release reliability rollout strategy"],
    )
    assert rc3 == 0
    out = capsys.readouterr().out
    assert "unresolved org criterion" in out and ids3["child_goal"] in out
    sdk_ctx.close()


def test_decide_script_cli_no_org_criteria_and_context(tmp_path):
    decide = _load_decide_script()
    input_path = tmp_path / "decision.json"
    input_path.write_text(json.dumps({
        "options": {"opt:a": "Option A"},
        "criteria": {},
        "findings": {},
        "edges": [],
    }), encoding="utf-8")

    def args(**over):
        base = {
            "input": None, "options": None, "criteria": None, "findings": None,
            "edges": None, "truth_edges": None, "relevance_edges": None,
            "decision": None, "context": None, "no_org_criteria": False,
        }
        base.update(over)
        return types.SimpleNamespace(**base)

    from_file = decide._load_input(
        args(input=str(input_path), no_org_criteria=True))
    assert from_file["include_org_criteria"] is False
    inline = decide._load_input(args(
        options=json.dumps({"opt:a": "Option A"}),
        context="hypothetical scenario", no_org_criteria=True))
    assert inline["include_org_criteria"] is False
    assert inline["context"] == "hypothetical scenario"


def test_weak_match_cannot_block_later_explicit_nand(sdk_factory):
    sdk = sdk_factory()
    try:
        decide = _load_decide_script()
        goal = sdk.create_entity("object", "Office plant watering roster", objectKind="core:goal")["node"]["id"]
        option = sdk.create_entity("object", "Choose vegetarian lunches", objectKind="WorkItem")["node"]["id"]
        data = {"context": "Office lunches", "options": {"a": {"id": option}}}
        result = decide.file_decision(sdk, data)
        candidate, = result["criteria_discovery"]["candidates"]
        assert candidate["matched_terms"] == ["office"]
        assert candidate["status"] == "unresolved"
        assert not _operators_from(sdk, {goal}, {option})
        data.update(criteria={"g": {"id": goal}}, edges=[["g", "NAND", "a"]])
        decide.file_decision(sdk, data)
        assert [r["op_type"] for r in _operators_from(sdk, {goal}, {option})] == ["NAND"]
    finally:
        sdk.close()


def test_explicit_caller_edge_is_not_overridden_by_auto_wiring(sdk_factory, monkeypatch):
    import tortoise.decide_wiring as dw

    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, _load_fixture()["seeds"]["seeded_org"])
        goal = ids["child_goal"]
        a, b = [sdk.create_entity("object", name, objectKind="WorkItem")["node"]["id"]
                for name in ("Canary rollout", "Big-bang rollout")]
        _load_decide_script().file_decision(sdk, {
            "context": "Enterprise reliability", "options": {"a": {"id": a}, "b": {"id": b}},
            "edges": [[goal, "NAND", "b"]],
        })
        calls = []
        writer = dw.resolve_or_create_operator

        def recording_writer(sdk, proj, op_type, source, target, *args, **kwargs):
            calls.append((op_type, source, target))
            return writer(sdk, proj, op_type, source, target, *args, **kwargs)

        monkeypatch.setattr(dw, "resolve_or_create_operator", recording_writer)
        dw.wire_goal_criteria(
            sdk, sdk._get_proj(), [goal], [a, b],
            scores={(goal, a): "IMPL", (goal, b): "IMPL"}, skip_pairs={(goal, b)},
        )
        assert calls == [("IMPL", goal, a)]
        assert {(r["op_type"], r["target"]) for r in _operators_from(sdk, {goal}, {a, b})} == {
            ("IMPL", a), ("NAND", b),
        }
    finally:
        sdk.close()


def test_goal_cascade_is_usable_as_an_option(sdk_factory):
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
        selected = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id: $g})-[:selectedIn]->(d:Event {eventKind: 'decision'}) "
            "RETURN count(*)",
            params={"g": goal_option},
        ).result_set
        assert int(selected[0][0]) >= 1, "goal option was not selectable as the chosen option"
    finally:
        sdk.close()


def test_wire_goal_criteria_refuses_a_self_pair(sdk_factory):
    import tortoise.decide_wiring as dw

    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Zero-downtime releases", objectKind="core:goal"
        )["node"]["id"]
        result = dw.wire_goal_criteria(
            sdk, sdk._get_proj(), [goal], [goal],
            scores={(goal, goal): "IMPL"}, report=lambda _line: None)
        assert result["wired"] == []
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[:IMPL]->(t) "
            "WHERE s.id = $g AND t.id = s.id RETURN count(op)",
            params={"g": goal},
        ).result_set
        assert int(rows[0][0]) == 0, "self pair wrote a self-loop operator"
    finally:
        sdk.close()


def test_text_option_resolving_to_a_goal_is_not_also_a_criterion(sdk_factory):
    import tortoise.decide_wiring as dw

    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        goal = ids["parent_goal"]
        data = {
            "title": "Choose rollout strategy for zero-downtime releases",
            "context": "release reliability rollout strategy",
            "options": {
                # Text-declared: `create_entity` resolves this onto the existing
                # Goal entity, so the Goal IS this option.
                "opt:g": {"text": "Zero-downtime releases", "status": "live"},
                "opt:a": {"text": "Big-bang release", "status": "live"},
            },
            "criteria": {},
            "findings": {},
            "edges": [],
        }
        criteria, discovery = dw.prepare_goal_criteria_discovery(sdk, data, {})
        assert criteria == {}, "discovery must attach nothing before options resolve"
        assert any(c["id"] != goal for c in discovery["candidates"]), discovery
        lines: list[str] = []
        id_by_key, option_ids, _ = dw.create_decision_nodes(
            sdk, data["options"], criteria, data["findings"],
            report=lines.append, discovery=discovery)
        assert goal in set(option_ids.values())
        # The option's own entity has exactly one key; non-option candidates
        # are attached as criteria and reachable for edge resolution.
        assert [k for k, v in id_by_key.items() if v == goal] == ["opt:g"]
        for cand in discovery["candidates"]:
            if cand["id"] != goal:
                assert cand["id"] in set(id_by_key.values()), cand
        assert any("already an option in this decision" in line for line in lines)
    finally:
        sdk.close()


def test_kind_routed_option_keeps_same_named_goal_as_criterion(
    sdk_factory, capsys
):
    fixture = _load_fixture()
    sdk = sdk_factory()
    try:
        ids = _seed_graph(sdk, fixture["seeds"]["seeded_org"])
        goal = ids["parent_goal"]
        decide = _load_decide_script()
        data = {
            "title": "Choose zero-downtime releases",
            "context": "zero-downtime releases",
            "options": {
                # core:organization routes to the Subject layer, so this option
                # is NOT the Object Goal that holds the same name.
                "opt:g": {
                    "text": "Zero-downtime releases",
                    "kind": "core:organization",
                    "status": "live",
                },
                "opt:a": {"text": "Big-bang release", "status": "live"},
            },
            "criteria": {},
            "findings": {},
            "edges": [],
            "decision": {"selected": "opt:g", "status": "live"},
        }
        decide.file_decision(sdk, data)
        subject = sdk._get_proj().g.ro_query(
            "MATCH (n:Subject) WHERE n.name = 'Zero-downtime releases' RETURN n.id"
        ).result_set
        assert subject and subject[0][0] != goal
        stored = sdk._get_proj().g.ro_query(
            "MATCH (n:Object {id: $g}) RETURN n.objectKind", params={"g": goal},
        ).result_set
        assert stored[0][0] == "core:goal"
        assert f"unresolved org criterion {goal}" in capsys.readouterr().out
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
            dw, "_list_active_governance",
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
        assert "no active organizational criterion matched (abstained)" not in out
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
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("neighbor query failed: boom")),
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
        assert "no active organizational criterion matched (abstained)" not in out
    finally:
        sdk.close()


@pytest.mark.anyio
async def test_hosted_discovery_model_visible_responses(sdk_factory, monkeypatch):
    from tortoise import mcp_server as server

    sdk = sdk_factory()
    token = server._transport_mode.set("stdio")
    monkeypatch.setattr(server, "sdk", sdk)
    monkeypatch.setattr(server, "_sdk", sdk)
    try:
        ids = _seed_graph(sdk, _load_fixture()["seeds"]["seeded_org"])
        async def dispatch(tool, **args):
            res = await server._wrapped_call_tool("tortoise_" + tool, args)
            assert not res.is_error and "error" not in res.structured_content
            return res.structured_content

        goals = await dispatch("search", entity_type="object", kind="core:goal")
        assert {r["id"] for r in goals["results"]} == {
            ids["parent_goal"], ids["child_goal"], ids["unrelated_goal"],
        }
        hits = await dispatch("search", entity_type="object", query="reliability")
        goal = next(r for r in hits["results"] if r["point_kind"] == "core:goal")
        assert goal["id"] == ids["child_goal"] and goal["status"] == "live"
        entity = await dispatch("get", id_or_url=goal["id"])
        assert entity["name"] == goal["content"]
        assert {"parent_contexts", "indicators", "nodes"}.isdisjoint(entity)
        links = await dispatch("explore", node_id_or_query=goal["id"], hops=1, include_content=True)
        indicator = next(r for r in links["results"] if r["predicate"] == "measuredBy")
        assert indicator["related_id"] == ids["indicator"] and indicator["direction"] == "outgoing"
        targets = await dispatch("explore", node_id_or_query=indicator["related_id"],
                                 hops=1, include_content=True)
        assert any(r["predicate"] == "hasTarget" and r["related_id"] == ids["target"]
                   for r in targets["results"])
        structure = await dispatch("read_tool", name="graph_overview", arguments={"section": "summary"})
        assert "total" in structure["structure"] and "result" not in structure
    finally:
        sdk.close()
        server._transport_mode.reset(token)


def test_canonical_fanout_and_hidden_operator(sdk_factory):
    from tortoise.decide_wiring import discover_goal_criteria

    sdk = sdk_factory()
    try:
        goal, sibling, source = [
            sdk.create_entity("object", title, objectKind=kind)["node"]["id"] for title, kind in (
                ("Distribution", "core:goal"), ("Treasury", "core:indicator"),
                ("Postage", "core:indicator"),
            )
        ]
        op = sdk._create_operator("IMPL", source, [goal, sibling], direction="->")["id"]
        visible = discover_goal_criteria(sdk, "Postage")
        candidate, = visible["candidates"]
        hit, = candidate["match_evidence"]
        assert (candidate["id"], hit["operator_id"], hit["from_id"], hit["to_id"]) == (
            goal, op, source, goal,
        )
        assert sibling not in {n["id"] for n in candidate["linked"]["indicators"]}
        assert discover_goal_criteria(sdk, "Treasury")["abstained"]

        class HideOperator:
            def allows_node(self, entity_id):
                return entity_id != op

        hidden = discover_goal_criteria(sdk, "Postage", visibility=HideOperator())
        assert hidden["abstained"] and hidden["candidates"] == []
        assert op not in json.dumps(hidden)
    finally:
        sdk.close()


def _mask_operator_ids(sdk, monkeypatch) -> set[str]:
    graph = sdk._get_proj().g
    read = type(graph).ro_query
    missing: set[str] = set()

    def read_with_missing_ids(*args, **kwargs):
        # Simulate legacy mediated rows without an id in BOTH projections.
        result = read(*args, **kwargs)
        for row in result.result_set:
            for i, value in enumerate(row):
                if isinstance(value, str) and value in missing:
                    row[i] = None
        return result

    monkeypatch.setattr(type(graph), "ro_query", read_with_missing_ids)
    return missing


def test_missing_operator_id_cannot_reenter_via_projected_measurements(sdk_factory, monkeypatch):
    from tortoise.decide_wiring import discover_goal_criteria

    class Visible:
        def allows_node(self, entity_id):
            return True

    sdk = sdk_factory()
    try:
        goal, indicator, target = [
            sdk.create_entity("object", title, objectKind=kind)["node"]["id"] for title, kind in (
                ("Fulfillment", "core:goal"), ("Throughput", "core:indicator"),
                ("Dispatch benchmark", "core:target"),
            )
        ]
        first = sdk._create_operator("IMPL", goal, [indicator], label="measuredBy", direction="->")["id"]
        second = sdk._create_operator("IMPL", indicator, [target], label="hasTarget", direction="->")["id"]
        missing = _mask_operator_ids(sdk, monkeypatch)

        def discover():
            result = discover_goal_criteria(sdk, "Fulfillment dispatch", visibility=Visible())
            candidate, = result["candidates"]
            return candidate

        assert discover()["linked"]["targets"][0]["operator_ids"] == [first, second]
        for op in (second, first):
            missing.clear()
            missing.add(op)
            candidate = discover()
            assert not candidate["linked"]["targets"]
            assert candidate["matched_terms"] == ["fulfillment"]
            if op == first:
                assert not candidate["linked"]["indicators"]
    finally:
        sdk.close()


def test_same_title_primary_criteria_retain_distinct_obligations(sdk_factory, monkeypatch):
    import tortoise.decide_wiring as dw

    sdk = sdk_factory()
    try:
        obligations = {
            sdk.create_entity("object", description, objectKind=kind,
                              description=description)["node"]["id"]: description
            for kind, description in (("core:rule", "Encrypt exports"), ("core:standard", "Audit changes"))
        }
        assert len(obligations) == 2
        # The SDK deduplicates new objects by name. Simulate two imported
        # records with the same display title at the projection boundary.
        listing = dw._list_active_governance

        def same_titles(*args, **kwargs):
            return [dict(n, title="Payroll controls") for n in listing(*args, **kwargs)]

        monkeypatch.setattr(dw, "_list_active_governance", same_titles)
        result = dw.discover_goal_criteria(sdk, "Payroll controls")
        assert {c["id"]: c["description"] for c in result["candidates"]} == obligations
        assert any(set(o["criteria"]) == set(obligations) for o in result["overlaps"])
    finally:
        sdk.close()


def test_equal_indicator_titles_report_overlap_without_merging_sources(sdk_factory, monkeypatch):
    import tortoise.decide_wiring as dw

    sdk = sdk_factory()
    try:
        sources = {}
        for name, description in (("Acquisition", "Monthly signups"), ("Retention", "Active accounts")):
            goal = sdk.create_entity("object", name, objectKind="core:goal")["node"]["id"]
            indicator = sdk.create_entity("object", description, objectKind="core:indicator",
                                          description=description)["node"]["id"]
            sdk.link_entities("measuredBy", goal, indicator)
            sources[goal] = indicator

        listing = dw._list_active_governance

        def same_titles(*args, **kwargs):
            return [dict(n, title="Growth rate") if n["id"] in sources.values() else n
                    for n in listing(*args, **kwargs)]

        monkeypatch.setattr(dw, "_list_active_governance", same_titles)
        result = dw.discover_goal_criteria(sdk, "Growth rate")
        assert {c["id"]: c["match_evidence"][0]["id"] for c in result["candidates"]} == sources
        assert any(o["source"] == "growth rate" and set(o["criteria"]) == set(sources)
                   for o in result["overlaps"])
    finally:
        sdk.close()


@pytest.mark.parametrize("entry", ["script", "cli"])
def test_discovered_key_preserves_caller_namespace_and_resolves_to_goal(tmp_path, entry):
    from tortoise import __main__ as cli
    from tortoise.sdk import TortoiseSDK

    db = str(tmp_path / "key-collision.db")
    sdk = TortoiseSDK(db)
    try:
        goal, option, criterion, finding = [
            sdk.create_entity("object", title, objectKind=kind)["node"]["id"]
            for title, kind in (
                ("Service reliability", "core:goal"), ("Canary rollout", "WorkItem"),
                ("Budget cap", "core:rule"), ("Runbook coverage", "core:standard"),
            )
        ]
        key = f"goal:{goal}"
        data = {
            "context": "Service reliability",
            "options": {key: {"id": option}},
            "criteria": {key + "_": {"id": criterion}},
            "findings": {key + "__": {"id": finding}},
            "edges": [
                [key + "_", "NAND", key],
                [key + "__", "IMPL", key],
                [key + "___", "IMPL", key],
            ],
        }
        if entry == "script":
            _load_decide_script().file_decision(sdk, data)
        else:
            sdk.close()
            path = tmp_path / "collision.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            assert cli.main(["decide", "--input", str(path), "--db", db]) == 0
            sdk = TortoiseSDK(db)
        # The operator also projects to its input. Inspect the option-facing edges.
        rows = _operators_from(sdk, {goal, criterion, finding}, {option})
        assert {(r["source"], r["op_type"], r["target"]) for r in rows} == {
            (criterion, "NAND", option), (finding, "IMPL", option), (goal, "IMPL", option),
        }
    finally:
        sdk.close()


def test_primary_match_credits_shared_indicator_before_limit(sdk_factory):
    from tortoise.decide_wiring import discover_goal_criteria

    sdk = sdk_factory()
    try:
        alpha, beta, zulu = [
            sdk.create_entity("object", name, objectKind="core:goal")["node"]["id"]
            for name in ("Alpha revenue", "Beta", "Zulu")
        ]
        growth, reach = [
            sdk.create_entity("object", name, objectKind="core:indicator")["node"]["id"]
            for name in ("Growth", "Reach")
        ]
        for goal, indicator in ((alpha, growth), (beta, growth), (zulu, reach)):
            sdk.link_entities("measuredBy", goal, indicator)

        result = discover_goal_criteria(sdk, "Revenue growth reach", limit=2)
        assert [c["id"] for c in result["candidates"]] == [alpha, zulu]
        assert any(o["source"] == "growth" and set(o["criteria"]) == {alpha, beta}
                   for o in result["overlaps"])
    finally:
        sdk.close()


@pytest.mark.parametrize("predicate", ["hasPart", "addresses"])
@pytest.mark.parametrize(
    "operator_id, without_policy, with_policy",
    [("valid-id", True, True), (None, True, False), ("", False, False), (0, False, False)],
    ids=["valid", "missing", "empty", "zero"],
)
def test_hierarchy_operator_id_admission_in_both_directions(
    sdk_factory, predicate, operator_id, without_policy, with_policy,
):
    from tortoise.decide_wiring import discover_goal_criteria

    class Visible:
        def allows_node(self, entity_id):
            return True

    sdk = sdk_factory()
    try:
        parent, child = [
            sdk.create_entity("object", name, objectKind="core:goal")["node"]["id"]
            for name in ("Reliability portfolio", "Reliability delivery")
        ]
        if predicate == "hasPart":
            op = sdk._create_operator("coherence", parent, [child], label=predicate, direction="<-")
        else:
            op = sdk._create_operator("IMPL", child, [parent], label=predicate, direction="->")
        # The SDK always mints a valid ID. Persist the legacy shapes it cannot write.
        rows = sdk._get_proj().g.query(
            "MATCH (op:Point {id: $original}) SET op.id = $replacement RETURN op.id",
            params={"original": op["id"], "replacement": operator_id},
        ).result_set
        assert rows == [[operator_id]]

        for visibility, admitted in ((None, without_policy), (Visible(), with_policy)):
            result = discover_goal_criteria(sdk, "Reliability", visibility=visibility)
            candidates = {c["id"]: c for c in result["candidates"]}
            descendants = [n["id"] for n in candidates[parent]["cascade_descendants"]]
            ancestors = [n["id"] for n in candidates[child]["cascade_ancestry"]]
            assert descendants == ([child] if admitted else [])
            assert ancestors == ([parent] if admitted else [])
    finally:
        sdk.close()
