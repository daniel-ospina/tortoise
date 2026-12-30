"""Task 1 tests (#15703): core auth-free sense-making read projections."""
from __future__ import annotations

import re
import subprocess
import sys
from operator import methodcaller

import pytest

from tortoise.goal_judgement import Target, judge_and_record


def _write_cypher(sdk, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


def _seed_calibrated_point(sdk, content: str, *, kind: str = "statement", status: str = "live",
                           alpha: float = 8.0, beta: float = 2.0, confidence: float | None = None,
                           extracted_from: str | None = None) -> str:
    kwargs: dict[str, object] = {"pointKind": kind, "status": status}
    if extracted_from is not None:
        kwargs["extractedFrom"] = extracted_from
    res = sdk.create_entity("point", content, **kwargs)
    pid = res["node"]["id"]
    if status == "live":
        sdk._set_point_baseline(pid, alpha, beta, source="set-by-author")
        if confidence is not None:
            _write_cypher(sdk, "MATCH (p:Point {id:$id}) SET p.confidence=$c", {"id": pid, "c": confidence})
    return pid


class _DenySetPolicy:
    """Test ReadVisibilityPolicy denying an explicit id set."""

    def __init__(self, denied: set[str], allowed_ids: frozenset[str] | None = None):
        self._denied = set(denied)
        self.allowed_ids = allowed_ids

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def test_core_read_modules_import_without_hosted_auth():
    code = (
        "import sys\n"
        "import tortoise.sense_making, tortoise.relation_candidates\n"
        "forbid = ('tortoise.hosted_api', 'tortoise.session_auth', "
        "'tortoise.mcp_auth', 'tortoise.supabase_control')\n"
        "loaded = [m for m in forbid if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_read_projections_work_when_write_query_is_disabled(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            business_model_blueprint,
            decision_argument_graph,
            entity_history_and_sources,
            entity_neighborhood_projection,
            goal_cascade_projection,
            model_kind_instances,
            search_entities,
        )

        goal = sdk.create_entity("object", "Read-only Goal", objectKind="core:goal")["node"]["id"]
        init = sdk.create_entity("object", "Read-only Initiative", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("addresses", init, goal, direction="->")
        svc = sdk.create_entity("object", "Billing Service", objectKind="dev:software")["node"]["id"]
        team = sdk.create_entity("subject", "Payments Team", subjectKind="core:Team")["node"]["id"]
        sdk.link_entities("ownedBy", svc, team)
        ind = sdk.create_entity("object", "Read-only Indicator", objectKind="dev:doraMetric")["node"]["id"]
        tgt = sdk.create_entity(
            "object", "Read-only Target", objectKind="core:target",
            comparator="<=", threshold=5.0, dwell=1,
        )["node"]["id"]
        sdk.link_entities("measuredBy", goal, ind, direction="->")
        sdk.link_entities("hasTarget", ind, tgt, direction="->")
        sdk.create_entity(
            "event", "Read-only reading", eventKind="measurement",
            aboutObject=ind, value=1.0, unit="%", startedAt="2026-12-15T10:00:00Z",
        )
        judge_and_record(
            sdk,
            goal_id=goal,
            indicator_id=ind,
            target=Target(target_id=tgt, comparator="<=", threshold=5.0, dwell=1),
        )
        dec = sdk.create_entity("event", "Read-only Decision", eventKind="decision")["node"]["id"]
        opt = sdk.create_entity("object", "Read-only Option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)
        claim = sdk.create_entity("point", "Read-only claim", status="live")["node"]["id"]

        from tortoise.projection import _GuardedGraph

        write_marker_re = re.compile(r"(?<![.\w])(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE)\s")
        orig_ro_query = _GuardedGraph.ro_query

        def _forbid_query(self, cypher, *a, **kw):
            raise AssertionError(f"read projection used the write query door: {str(cypher)[:80]}")

        def _guarded_ro(self, cypher, *a, **kw):
            upper = str(cypher).upper()
            if write_marker_re.search(upper):
                raise AssertionError(f"read projection attempted a write: {str(cypher)[:80]}")
            return orig_ro_query(self, cypher, *a, **kw)

        monkeypatch.setattr(_GuardedGraph, "query", _forbid_query)
        monkeypatch.setattr(_GuardedGraph, "ro_query", _guarded_ro)
        proj = goal_cascade_projection(sdk, goal)
        assert proj["root"]["id"] == goal
        assert len(proj["indicators"]) == 1
        assert proj["indicators"][0]["readings"], "indicator readings must survive read-only door"
        point_root = goal_cascade_projection(sdk, claim)
        assert point_root["root"]["id"] == claim
        assert (point_root["root"].get("why") or {}).get("supersession") is not None, (
            "why supersession must use ro_query"
        )
        assert decision_argument_graph(sdk, dec)["decision"]["id"] == dec
        assert any(i["id"] == goal for i in search_entities(sdk, "Read-only Goal")["items"])
        assert entity_history_and_sources(sdk, claim)["entity"]["id"] == claim
        assert business_model_blueprint(sdk)["total_entities"] >= 5
        assert any(n["id"] == svc for n in model_kind_instances(sdk, "dev:software")["instances"])
        nh = entity_neighborhood_projection(sdk, svc)
        assert nh["entity"]["id"] == svc and any(o["id"] == team for o in nh["owners"])
    finally:
        sdk.close()


def test_goal_cascade_projection_zoom_measurement_cycle_skos_and_decisions(sdk_factory, monkeypatch):
    monkeypatch.delenv("TORTOISE_DASHBOARD_URL", raising=False)
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection, list_sense_making_goals

        goal = sdk.create_entity("object", "Cut deploy failures", objectKind="core:goal",
                                 description="Reduce prod rollback rate")["node"]["id"]
        init_a = sdk.create_entity("object", "Canary auto-rollback", objectKind="core:Project")["node"]["id"]
        init_b = sdk.create_entity("object", "Schema migration gate", objectKind="core:WorkItem")["node"]["id"]
        sub_task = sdk.create_entity("object", "Add canary webhook", objectKind="dev:issue")["node"]["id"]
        related_obj = sdk.create_entity("object", "Q4 Hiring Plan", objectKind="core:Project")["node"]["id"]
        draft_init = sdk.create_entity("object", "Draft speculative item", objectKind="core:WorkItem", status="draft")["node"]["id"]

        # Cascade links: initiative addresses goal; sub_task decomposes init_a; cyclic link back from sub_task to goal
        sdk.link_entities("addresses", init_a, goal, direction="->")
        sdk.link_entities("IMPL", init_b, goal, operator=True, label="addresses", direction="->")
        sdk.link_entities("hasPart", init_a, sub_task)
        dep_child = sdk.create_entity("object", "Depends-on deploy step", objectKind="core:budget")["node"]["id"]
        sdk.link_entities("dependsOn", init_a, dep_child)
        sdk.link_entities("addresses", draft_init, goal, direction="->")
        sdk.link_entities("related", goal, related_obj)
        # Inject a cycle edge sub_task -> goal via hasPart to ensure cycle guard handles DAG loops cleanly
        _write_cypher(
            sdk,
            "MATCH (s:Object {id:$sid}), (g:Object {id:$gid}) MERGE (s)-[:hasPart]->(g)",
            {"sid": sub_task, "gid": goal},
        )

        # Indicator (dev:doraMetric subclass of core:indicator) + target + reading + judgement
        ind_id = sdk.create_entity(
            "object", "Change failure rate", objectKind="dev:doraMetric",
            sourceType="github", feedSlug="github-deployments",
        )["node"]["id"]
        tgt_id = sdk.create_entity(
            "object", "Max 2% CFR", objectKind="core:target",
            comparator="<=", threshold=2.0, dwell=1,
        )["node"]["id"]
        sdk.link_entities("measuredBy", goal, ind_id, direction="->")
        sdk.link_entities("hasTarget", ind_id, tgt_id, direction="->")
        sdk.create_entity(
            "event", "CFR reading 1.2%", eventKind="measurement",
            aboutObject=ind_id, value=1.2, unit="%", startedAt="2026-12-15T10:00:00Z",
        )
        judge_and_record(
            sdk,
            goal_id=goal,
            indicator_id=ind_id,
            target=Target(target_id=tgt_id, comparator="<=", threshold=2.0, dwell=1),
        )

        # Linked decision (:Event {eventKind: 'decision'}) and legacy eventId-only decision
        dec_res = sdk.create_entity("event", "Choose canary rollout engine", eventKind="decision")
        dec_id = dec_res["node"]["id"]
        sdk.link_entities("consideredIn", init_a, dec_id)
        # Legacy eventId-only decision directly touching goal
        _write_cypher(
            sdk,
            "CREATE (d:Event {eventId: 'ev_legacy_dec', name: 'Legacy approval', eventKind: 'decision', startedAt: '2026-12-15T08:00:00Z'})",
        )
        _write_cypher(
            sdk,
            "MATCH (g:Object {id:$gid}), (d:Event {eventId:'ev_legacy_dec'}) MERGE (g)-[:consideredIn]->(d)",
            {"gid": goal},
        )

        # SKOS #15705 nodes + edges + TAGGED :Tag — must NEVER leak into cascade nodes/edges
        _write_cypher(
            sdk,
            "MATCH (g:Object {id:$gid}) "
            "CREATE (cs:ConceptScheme {id:'cs_obj', slug:'core:objectTypes', prefLabel:'Object Types'}), "
            "(c:Concept {id:'cpt_goal', slug:'core:goal', prefLabel:'Goal'})-[:IN_SCHEME]->(cs), "
            "(g)-[:HAS_KIND]->(c), "
            "(tg:Tag {id:'tag_rel', name:'reliability'}), "
            "(g)-[:TAGGED]->(tg), "
            "(g)-[:HAS_GENRE]->(:Concept {id:'cpt_gen', slug:'core:ops', prefLabel:'Reliability Ops'})",
            {"gid": goal},
        )

        # 1. list_sense_making_goals excludes non-goal Objects and SKOS concepts
        goals_res = list_sense_making_goals(sdk)
        goal_ids = [g["id"] for g in goals_res["goals"]]
        assert goal in goal_ids
        assert init_a not in goal_ids
        assert "cpt_goal" not in goal_ids

        # 2. goal_cascade_projection depth=1 shows has_more_children on init_a & hides drafts by default
        shallow = goal_cascade_projection(sdk, goal, depth=1, include_related=True, include_drafts=False)
        assert shallow["root"]["id"] == goal
        assert shallow["root"]["kind_label"] == "Goal"
        child_ids = {n["id"] for n in shallow["nodes"]}
        assert init_a in child_ids and init_b in child_ids
        assert draft_init not in child_ids
        assert "cpt_goal" not in child_ids and "tag_rel" not in child_ids and "cpt_gen" not in child_ids
        init_a_node = next(n for n in shallow["nodes"] if n["id"] == init_a)
        assert init_a_node["has_more_children"] is True
        assert init_a_node["child_count"] >= 1

        # Embedded indicator + target + reading + judgement assessment
        assert len(shallow["indicators"]) == 1
        ind = shallow["indicators"][0]
        assert ind["id"] == ind_id
        assert ind["kind_label"] == "Dora Metric"
        assert ind["feed"]["source_type"] == "github"
        assert ind["feed"]["feed_slug"] == "github-deployments"
        assert len(ind["targets"]) == 1
        assert ind["targets"][0]["comparator"] == "<="
        assert ind["targets"][0]["threshold"] == 2.0
        assert len(ind["readings"]) == 1
        assert ind["readings"][0]["value"] == 1.2
        assert shallow["measurement_status"] == "met"

        # Related items isolated with epistemic=False; drafts toggled when requested
        assert [r["id"] for r in shallow["related_neighbors"]] == [related_obj]
        assert shallow["related_neighbors"][0]["epistemic"] is False
        assert sorted(shallow["topics"]) == ["Reliability Ops", "reliability"]
        rel_dec_ids = {d["decision_id"] for d in shallow["related_decisions"]}
        assert dec_id in rel_dec_ids
        assert "ev_legacy_dec" in rel_dec_ids

        # 3. Zooming into init_a pins parent goal context above
        zoomed = goal_cascade_projection(sdk, init_a, depth=2, include_drafts=False)
        assert zoomed["root"]["id"] == init_a
        assert [p["id"] for p in zoomed["parent_contexts"]] == [goal]
        assert zoomed["parent_contexts"][0]["measurement_status"] == "met"
        assert sub_task in {n["id"] for n in zoomed["nodes"]}
        assert any(d["decision_id"] == dec_id for d in zoomed["related_decisions"])
        # A dependsOn structural edge is walked upward too (parent context found)
        dep_zoomed = goal_cascade_projection(sdk, dep_child, depth=1)
        assert init_a in {p["id"] for p in dep_zoomed["parent_contexts"]}

        # include_drafts=True reveals draft initiative
        with_drafts = goal_cascade_projection(sdk, goal, depth=1, include_drafts=True)
        assert draft_init in {n["id"] for n in with_drafts["nodes"]}
    finally:
        sdk.close()


def test_ep_state_honesty_and_hybrid_source_redaction(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection, search_entities

        unmeasured_goal = sdk.create_entity("object", "Unmeasured Goal", objectKind="core:goal")["node"]["id"]
        draft_claim = sdk.create_entity("point", "Draft unmeasured premise", status="draft")["node"]["id"]
        baseline_claim = _seed_calibrated_point(sdk, "Baseline only premise", alpha=3.0, beta=1.0)
        measured_claim = _seed_calibrated_point(sdk, "Measured claim", alpha=8.0, beta=2.0, confidence=0.82)

        # Mark baseline_claim as baseline_set=True with no posterior_alpha to represent prior-only baseline
        _write_cypher(
            sdk,
            "MATCH (p:Point {id:$id}) REMOVE p.posterior_alpha, p.posterior_beta, p.confidence "
            "SET p.ep_alpha=3.0, p.ep_beta=1.0, p.baseline_set=true",
            {"id": baseline_claim},
        )
        _write_cypher(
            sdk,
            "MATCH (p:Point {id:$id}) SET p.posterior_alpha=8.0, p.posterior_beta=2.0, p.baseline_set=false",
            {"id": measured_claim},
        )
        # Hybrid (:Object:Source) node with secret raw text + persisted posterior (issue #14593)
        hybrid_id = "obj_hybrid_secret"
        _write_cypher(
            sdk,
            "CREATE (n:Object:Source {id:$id, name:'Public Wrapper', objectKind:'core:goal', "
            "url:'https://example.org/doc', text:'SECRET_RAW_BODY', content:'SECRET_RAW_BODY', "
            "posterior_alpha:9.0, posterior_beta:1.0, confidence:0.9, status:'live'})",
            {"id": hybrid_id},
        )

        # Unmeasured goal: NEVER fabricate 50%
        ug = goal_cascade_projection(sdk, unmeasured_goal)
        assert ug["root"]["ep_state"] == "absent"
        assert ug["root"]["belief"] is None
        assert ug["root"]["belief_label"] == "Unmeasured"

        # Unmeasured edge: never fabricate a 0.5 support weight
        unm_parent = sdk.create_entity("object", "Unmeasured parent", objectKind="core:goal")["node"]["id"]
        unm_child = sdk.create_entity("object", "Unmeasured child", objectKind="core:WorkItem")["node"]["id"]
        sdk.link_entities("addresses", unm_child, unm_parent, direction="->")
        unm_view = goal_cascade_projection(sdk, unm_parent, depth=1)
        assert unm_view["edges"]
        assert unm_view["edges"][0]["signal_label"] == "Works toward"
        assert unm_view["edges"][0]["signal_weight"] == 0.0

        # Hybrid Object:Source: ep_state reads RAW props before publishable_payload,
        # while SECRET_RAW_BODY never leaks in projection or search
        hg = goal_cascade_projection(sdk, hybrid_id)
        assert hg["root"]["ep_state"] == "measured"
        assert hg["root"]["belief"] == pytest.approx(0.9)
        assert "SECRET_RAW_BODY" not in str(hg)

        secret_search = search_entities(sdk, "SECRET_RAW_BODY", include_drafts=True)
        assert secret_search["items"] == []

        by_name = search_entities(sdk, "Public Wrapper", include_drafts=True)
        assert [i["id"] for i in by_name["items"]] == [hybrid_id]
        assert "SECRET_RAW_BODY" not in str(by_name)

        # Search checks ep_state honesty across draft (absent), baseline, measured
        all_pts = search_entities(sdk, "premise", include_drafts=True)
        by_id = {i["id"]: i for i in all_pts["items"]}
        assert by_id[draft_claim]["ep_state"] == "absent"
        assert by_id[draft_claim]["belief"] is None
        assert by_id[draft_claim]["belief_label"] == "Unmeasured"
        assert by_id[baseline_claim]["ep_state"] == "baseline"
        assert by_id[baseline_claim]["belief_label"] == "Starting estimate"

        meas_search = search_entities(sdk, "Measured claim")
        assert meas_search["items"][0]["ep_state"] == "measured"
        assert meas_search["items"][0]["belief_label"] == "82% confidence"
    finally:
        sdk.close()


def test_decision_argument_graph_and_list_with_mitigation_and_sources(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph, list_sense_making_decisions

        goal = sdk.create_entity("object", "Scale enterprise reliability", objectKind="core:goal")["node"]["id"]
        opt_a = sdk.create_entity("object", "Dual-region active-active", objectKind="core:Project")["node"]["id"]
        opt_b = sdk.create_entity("object", "Single-region + warm standby", objectKind="core:Project")["node"]["id"]
        dec_id = sdk.create_entity("event", "Pick HA architecture", eventKind="decision")["node"]["id"]

        sdk.link_entities("consideredIn", opt_a, dec_id)
        sdk.link_entities("consideredIn", opt_b, dec_id)
        sdk.link_entities("addresses", opt_a, goal, direction="->")

        src_url = "https://engineering.example.com/ha-postmortem"
        sdk.create_entity("document", src_url, documentKind="postmortem", title="HA Postmortem")
        sup_claim = _seed_calibrated_point(
            sdk, "Active-active eliminates single-AZ brownout", alpha=9.0, beta=1.0, extracted_from=src_url
        )
        ref_claim = _seed_calibrated_point(sdk, "Cross-region consensus doubles p99 write latency", alpha=7.0, beta=3.0)
        sdk.link_entities("references", src_url, opt_a, entity_label="Object")

        op_sup = sdk.link_entities("supports", sup_claim, opt_a, operator=True, direction="->")
        sdk.link_entities("refutes", ref_claim, opt_a, operator=True, direction="->")
        sdk.link_entities("supports", ref_claim, opt_b, operator=True, direction="->")
        sdk._mitigate_operator(
            op_sup["id"],
            "Regional failover drill only tested read replicas",
            charge="decrease",
            magnitude="strong",
            credibility="medium",
        )

        # Calibrate graph for EP scenario
        sdk._check_confidence(recompute=True)

        listed = list_sense_making_decisions(sdk)
        assert any(d["decision_id"] == dec_id for d in listed["decisions"])

        graph = decision_argument_graph(sdk, dec_id)
        assert graph["decision"]["id"] == dec_id
        assert len(graph["options"]) == 2
        assert graph["ranking_unavailable"] is False
        assert graph["options"][0]["basis"]["kind"] == "scenario"
        # Mitigations wired onto operator edge via weights ladder
        mitigated_edges = [e for e in graph["edges"] if e.get("mitigations")]
        assert len(mitigated_edges) == 1
        edge = mitigated_edges[0]
        assert edge["operator_id"] == op_sup["id"]
        assert edge["mitigations"][0]["charge"] == "decrease"
        assert edge["mitigations"][0]["magnitude"] == "strong"
        assert edge["mitigations"][0]["multiplier"] == pytest.approx(0.5)
        assert "strong" in edge["signal_label"].lower() or "mitigated" in edge["signal_label"].lower()
        # Sources & affected goals surfaced
        assert any(s.get("url") == src_url for s in graph["sources"])
        assert any(g["id"] == goal for g in graph["affected_goals"])
        assert all(
            e["display_label"] in {"Supports", "Refutes", "Contradicts", "Mutually supportive"}
            for e in graph["edges"] if e.get("edge_class") == "argument"
        )
        # Structural edges (addresses) are VISIBLE (#16673) but NOT argument evidence:
        # classified structural with zero argument weight.
        structural = [e for e in graph["edges"] if e.get("edge_class") == "structural"]
        assert any(e["predicate"] == "addresses" for e in structural)
        assert all(e["argument_weight"] == 0.0 and e["signal_weight"] == 0.0 for e in structural)

        # Unmeasured option degrades honestly, and CalibrationError falls back without crashing
        from tortoise.exceptions import CalibrationError

        dec2 = sdk.create_entity("event", "Uncalibrated decision", eventKind="decision")["node"]["id"]
        uncal_pt = sdk.create_entity("point", "Uncalibrated claim", status="live")["node"]["id"]
        sdk.link_entities("consideredIn", uncal_pt, dec2)
        unmeasured = decision_argument_graph(sdk, dec2)
        assert len(unmeasured["options"]) == 1
        assert unmeasured["options"][0]["ep_state"] == "absent"
        assert unmeasured["options"][0]["belief_label"] == "Unmeasured"

        orig_rank = sdk._rank_options
        sdk._rank_options = lambda _did: (_ for _ in ()).throw(CalibrationError("uncalibrated evidence"))
        try:
            degraded = decision_argument_graph(sdk, dec2)
            assert degraded["ranking_unavailable"] is True
            assert "uncalibrated" in (degraded["ranking_error"] or "")
            assert len(degraded["options"]) == 1
        finally:
            sdk._rank_options = orig_rank
    finally:
        sdk.close()


def test_entity_history_and_sources_and_workspace_url(sdk_factory, monkeypatch, tmp_path):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import build_workspace_url, entity_history_and_sources

        sdk.create_entity("document", "https://metrics.example.com/bench", documentKind="report", title="Bench Report")
        p1 = _seed_calibrated_point(sdk, "Initial latency claim: 120ms", alpha=6.0, beta=4.0)
        p2 = _seed_calibrated_point(
            sdk, "Updated latency claim: 85ms", alpha=8.0, beta=2.0, extracted_from="https://metrics.example.com/bench"
        )
        sdk.supersede_knowledge(p1, p2)

        hist = entity_history_and_sources(sdk, p2)
        assert hist["entity"]["id"] == p2
        assert any(s.get("url") == "https://metrics.example.com/bench" for s in hist["sources"])
        assert len(hist["revisions"]) >= 2
        assert hist["confidence_history_unavailable"] is True

        # When a JSONL journal is configured, ConfidenceChanged rows are served.
        from tortoise.log import EventLog

        journal = EventLog(tmp_path / "events.jsonl")
        journal.append({
            "event_id": "evt-cc-1",
            "ts": "2026-12-15T10:00:00Z",
            "type": "ConfidenceChanged",
            "id": p2,
            "confidence": 0.85,
        })
        monkeypatch.setattr(sdk, "_get_event_log", lambda: journal)
        hist_j = entity_history_and_sources(sdk, p2)
        assert hist_j["confidence_history_unavailable"] is False
        assert [e["event_id"] for e in hist_j["confidence_history"]] == ["evt-cc-1"]

        # build_workspace_url hosted vs self-host vs explicit override (Phase-1 canonical routes)
        monkeypatch.delenv("TORTOISE_DASHBOARD_URL", raising=False)
        assert build_workspace_url("goal", "obj_1", hosted=False) is None
        assert build_workspace_url("goal", "obj_1", graph_id="default", hosted=True) == "https://app.premiselabs.co/#/map/goals/obj_1"
        assert build_workspace_url("decision", "ev 1", graph_id="gr_custom", hosted=True) == "https://app.premiselabs.co/#/map/decisions/ev%201?graph=gr_custom"
        monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://local.tortoise.test/")
        assert build_workspace_url("entity", "pt_1", hosted=False) == "https://local.tortoise.test/#/map/entity/pt_1"
    finally:
        sdk.close()


def test_read_visibility_policy_omits_denied_items_and_fails_closed(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            SenseMakingNotFoundError,
            decision_argument_graph,
            entity_history_and_sources,
            goal_cascade_projection,
            list_sense_making_decisions,
            list_sense_making_goals,
            search_entities,
        )

        goal = sdk.create_entity("object", "Top Goal", objectKind="core:goal")["node"]["id"]
        visible_init = sdk.create_entity("object", "Visible Initiative", objectKind="core:Project")["node"]["id"]
        secret_init = sdk.create_entity("object", "Restricted Initiative", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("addresses", visible_init, goal, direction="->")
        sdk.link_entities("addresses", secret_init, goal, direction="->")

        dec_id = sdk.create_entity("event", "Arch Decision", eventKind="decision")["node"]["id"]
        sdk.link_entities("consideredIn", visible_init, dec_id)
        secret_claim = _seed_calibrated_point(sdk, "Restricted claim", alpha=8.0, beta=2.0)
        sdk.link_entities("supports", secret_claim, visible_init, operator=True, direction="->")

        policy = _DenySetPolicy({secret_init, secret_claim})

        # Search & lists omit denied items
        assert secret_init not in {i["id"] for i in search_entities(sdk, "Initiative", visibility=policy)["items"]}
        assert secret_claim not in {i["id"] for i in search_entities(sdk, "Restricted", visibility=policy)["items"]}

        # Cascade omits secret_init while keeping visible_init
        cascade = goal_cascade_projection(sdk, goal, depth=2, visibility=policy)
        assert visible_init in {n["id"] for n in cascade["nodes"]}
        assert secret_init not in {n["id"] for n in cascade["nodes"]}

        # Decision graph omits secret_claim
        dgraph = decision_argument_graph(sdk, dec_id, visibility=policy)
        assert secret_claim not in {n["id"] for n in dgraph["nodes"]}

        # Root lookup on denied entity fails closed
        with pytest.raises(SenseMakingNotFoundError):
            goal_cascade_projection(sdk, secret_init, visibility=policy)
        with pytest.raises(SenseMakingNotFoundError):
            entity_history_and_sources(sdk, secret_claim, visibility=policy)

        deny_dec = _DenySetPolicy({dec_id, goal})
        assert dec_id not in {d["decision_id"] for d in list_sense_making_decisions(sdk, visibility=deny_dec)["decisions"]}
        assert goal not in {g["id"] for g in list_sense_making_goals(sdk, visibility=deny_dec)["goals"]}
        with pytest.raises(SenseMakingNotFoundError):
            decision_argument_graph(sdk, dec_id, visibility=deny_dec)

        # P1-4: why block redaction + selected option visibility filter
        sdk.link_entities("selectedIn", secret_init, dec_id)
        dgraph_sel = decision_argument_graph(sdk, dec_id, visibility=policy)
        assert secret_init not in dgraph_sel["decision"]["selected"]
        assert dgraph_sel["decision"]["is_concluded"] is False
        listed_vis = list_sense_making_decisions(sdk, visibility=policy)
        dec_row = next(d for d in listed_vis["decisions"] if d["decision_id"] == dec_id)
        assert dec_row["selected_count"] == 0
        sdk.link_entities("supports", secret_claim, goal, operator=True, direction="->")
        goal_redacted = goal_cascade_projection(sdk, goal, depth=1, visibility=policy)
        assert secret_claim not in str(goal_redacted["root"].get("why") or "")

        # P1-3: coherence operator retains mechanism="coherence" & "Necessary condition" label
        coh_child = sdk.create_entity("object", "Mandatory dependency", objectKind="core:Project")["node"]["id"]
        sdk._create_operator("coherence", coh_child, [goal], direction="->")
        coh_view = goal_cascade_projection(sdk, goal, depth=1)
        coh_edges = [e for e in coh_view["edges"] if e["from_id"] == coh_child]
        assert coh_edges and coh_edges[0]["mechanism"] == "coherence"
        assert "Necessary condition" in coh_edges[0]["signal_label"]

        # The ranking seam filters its boundary ids through the same policy and
        # keeps the count honest about what it returned.
        ranked = sdk._rank_options(dec_id, visibility=policy)
        boundary = ranked.get("boundary") or {}
        assert isinstance(boundary.get("ids"), list)
        assert secret_init not in boundary["ids"] and secret_claim not in boundary["ids"]
        assert boundary.get("count") == len(boundary["ids"])
    finally:
        sdk.close()


def test_why_block_redacts_materialized_nands_and_preserves_readingless_assessment(sdk_factory):
    from tortoise.sense_making import _filter_why_block, goal_cascade_projection

    class _DenyPolicy:
        allowed_ids = None

        def __init__(self, denied: set[str]):
            self._denied = denied

        def allows_node(self, entity_id: str) -> bool:
            return entity_id not in self._denied

    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity("object", "Zero-downtime releases", objectKind="core:goal")["node"]["id"]

        sup_id = _seed_calibrated_point(sdk, "Automated rollback completes in 10s", alpha=9.0, beta=1.0)
        hid_nand_id = _seed_calibrated_point(sdk, "Shared DB schema breaks rollback", alpha=8.0, beta=2.0)
        sdk.link_entities("supports", sup_id, goal_id, operator=True, direction="->")
        sdk.link_entities("refutes", hid_nand_id, goal_id, operator=True, direction="->")

        # 1. Baseline unfiltered: why block carries materialized conflicts["nands"] with hid_nand_id
        full_proj = goal_cascade_projection(sdk, goal_id, depth=1)
        full_why = full_proj["root"]["why"]
        assert isinstance(full_why.get("conflicts"), dict)
        assert any(n.get("point_id") == hid_nand_id for n in (full_why["conflicts"].get("nands") or ()))

        # 2. Filtered via ReadVisibilityPolicy denying hid_nand_id: materialized conflicts.nands & dig_deeper omit it
        vis_deny_nand = _DenyPolicy({hid_nand_id})
        filtered_proj = goal_cascade_projection(sdk, goal_id, depth=1, visibility=vis_deny_nand)
        filtered_why = filtered_proj["root"]["why"]
        assert hid_nand_id not in str(filtered_why)
        if "conflicts" in filtered_why:
            assert isinstance(filtered_why["conflicts"], dict)
            assert filtered_why["conflicts"].get("nands") == []
        for hint in filtered_why.get("dig_deeper") or ():
            assert hint.get("target") != hid_nand_id

        # 3. Direct canonical why block check: readingless unknown assessment (reading=None, target=None)
        # survives allow-all visibility, while denied indicator/reading/target or materialized nands are pruned.
        synthetic_why = {
            "support_chain": [{"point_id": sup_id, "label": "Rollback fast"}],
            "conflicts": {"contested": True, "nands": [{"point_id": hid_nand_id, "label": "Hidden NAND"}]},
            "dig_deeper": [
                {"kind": "nand", "target": hid_nand_id, "label": "Inspect conflict"},
                {"kind": "sup", "target": goal_id, "label": "Inspect support"},
            ],
            "assessment": [
                {
                    "judgement_id": "jdg-open",
                    "indicator_id": "ind-open",
                    "reading": None,
                    "target": None,
                    "state": "unknown",
                },
                {
                    "judgement_id": "jdg-hidden-reading",
                    "indicator_id": "ind-open",
                    "reading": {"point_id": "read-hidden"},
                    "target": None,
                    "state": "met",
                },
            ],
        }
        allow_all = _DenyPolicy(set())
        preserved = _filter_why_block(synthetic_why, goal_id, allow_all)
        assert len(preserved["assessment"]) == 2
        assert isinstance(preserved["conflicts"], dict)

        partial_vis = _DenyPolicy({hid_nand_id, "read-hidden"})
        redacted = _filter_why_block(synthetic_why, goal_id, partial_vis)
        assert "conflicts" not in redacted
        assert [a["judgement_id"] for a in redacted["assessment"]] == ["jdg-open"]
        assert all(h.get("target") != hid_nand_id for h in redacted["dig_deeper"])
    finally:
        sdk.close()


def test_argument_graph_honours_flow_direction_for_signal(sdk_factory):
    """A `<-` operator edge's signal is weighed by its FLOW source (the `to` node).

    `live.direction_flows('<-')` transfers confidence target->source, so the
    stored `to` is the source and the stored `from` is the endpoint the signal
    is attributed to. A `->` edge keeps the historical `from`-node belief and
    credits the `to` node.
    """
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph, list_sense_making_decisions

        claim = _seed_calibrated_point(sdk, "Measured supporting claim", alpha=9.0, beta=1.0)
        # Forward: claim -> opt (confidence flows INTO the option).
        dec_fwd = sdk.create_entity("event", "Forward decision", eventKind="decision")["node"]["id"]
        opt_fwd = sdk.create_entity("object", "Forward option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_fwd, dec_fwd)
        sdk.link_entities("supports", claim, opt_fwd, operator=True, direction="->")
        # Reversed: stored from=claim, to=opt_rev, direction `<-` (confidence flows opt_rev -> claim).
        dec_rev = sdk.create_entity("event", "Reversed decision", eventKind="decision")["node"]["id"]
        opt_rev = sdk.create_entity("object", "Reversed option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_rev, dec_rev)
        sdk.link_entities("supports", claim, opt_rev, operator=True, direction="<-")
        sdk._check_confidence(recompute=True)

        assert any(d["decision_id"] == dec_fwd for d in list_sense_making_decisions(sdk)["decisions"])
        fwd = decision_argument_graph(sdk, dec_fwd)
        fwd_edge = next(e for e in fwd["edges"] if e["mechanism"] == "IMPL")
        assert fwd_edge["signal_weight"] > 0.7
        assert fwd["options"][0]["signal_label"] == "Strong support"

        rev = decision_argument_graph(sdk, dec_rev)
        rev_edge = next(e for e in rev["edges"] if e["mechanism"] == "IMPL")
        # Flow source is the option's prior, not the measured claim (>0.7)
        assert rev_edge["signal_weight"] < 0.7
        # ...and the flow target is the claim, so the option is NOT credited
        assert rev["options"][0]["signal_label"] == "No direct evidence yet"

        # A reversed edge whose FLOW SOURCE (the option) is measured carries a
        # non-zero signal weight, so the crediting rule is what the label tests:
        # the stored `to_id` is the flow SOURCE and must NOT be credited; only
        # the flow target (the stored `from_id`) receives the signal.
        dec_rev_m = sdk.create_entity("event", "Reversed measured decision", eventKind="decision")["node"]["id"]
        opt_rev_m = sdk.create_entity("object", "Reversed measured option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_rev_m, dec_rev_m)
        sdk.link_entities("supports", claim, opt_rev_m, operator=True, direction="<-")
        sdk._check_confidence(recompute=True)
        # Set the option's belief AFTER the EP pass so recompute cannot reset it:
        # the reversed edge's flow source is this option, so its signal weight is
        # now the option's own belief rather than an unmeasured 0.0.
        _write_cypher(
            sdk,
            "MATCH (o:Object {id:$id}) SET o.confidence=$c",
            {"id": opt_rev_m, "c": 0.9},
        )

        rev_m = decision_argument_graph(sdk, dec_rev_m)
        rev_m_edge = next(e for e in rev_m["edges"] if e["mechanism"] == "IMPL")
        # Non-vacuity: the edge really carries weight >= 0.7, so a stored-`to_id`
        # crediting rule would have labelled the option "Strong support".
        assert rev_m_edge["signal_weight"] >= 0.7
        assert rev_m["options"][0]["signal_label"] == "No direct evidence yet"
    finally:
        sdk.close()


def test_indicator_readings_visibility_filter_does_not_consume_limit(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection

        goal = sdk.create_entity("object", "Reading quota goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Reading quota indicator", objectKind="dev:doraMetric")["node"]["id"]
        sdk.link_entities("measuredBy", goal, ind, direction="->")
        rids = []
        for i in range(13):
            rid = sdk.create_entity(
                "event", f"Reading {i}", eventKind="measurement",
                aboutObject=ind, value=float(i), unit="%",
                startedAt=f"2026-12-15T10:{i:02d}:00Z",
            )["node"]["id"]
            rids.append(rid)
        policy = _DenySetPolicy(set(rids[1:]))
        proj = goal_cascade_projection(sdk, goal, visibility=policy)
        readings = proj["indicators"][0]["readings"]
        assert [r["reading_id"] for r in readings] == [rids[0]]
    finally:
        sdk.close()


def test_search_entities_paginates_past_visibility_denied_matches(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import search_entities

        ids = []
        for i in range(5):
            ids.append(
                sdk.create_entity("object", f"PageMatch item {i}", objectKind="core:WorkItem")["node"]["id"]
            )
        policy = _DenySetPolicy(set(ids[:4]))
        res = search_entities(sdk, "PageMatch", limit=1, visibility=policy)
        assert [it["id"] for it in res["items"]] == [ids[4]]
    finally:
        sdk.close()


def test_goal_cascade_omits_nested_operator_children(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection

        p1 = sdk.create_entity("point", "Nested source", status="live")["node"]["id"]
        p2 = sdk.create_entity("point", "Nested mid", status="live")["node"]["id"]
        p3 = sdk.create_entity("point", "Nested root", status="live")["node"]["id"]
        op1 = sdk._create_operator("IMPL", p1, [p2], direction="->")["id"]
        sdk._create_operator("IMPL", op1, [p3], direction="->")
        proj = goal_cascade_projection(sdk, p3, include_related=False)
        assert op1 not in {n["id"] for n in proj["nodes"]}
    finally:
        sdk.close()


def test_decision_argument_graph_omits_nested_operator_children(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph

        dec = sdk.create_entity("event", "Nested decision", eventKind="decision")["node"]["id"]
        opt = sdk.create_entity("object", "Nested option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)
        p1 = sdk.create_entity("point", "Nested arg source", status="live")["node"]["id"]
        p2 = sdk.create_entity("point", "Nested arg mid", status="live")["node"]["id"]
        op0 = sdk._create_operator("IMPL", p1, [p2], direction="->")["id"]
        sdk._create_operator("IMPL", op0, [opt], direction="->")
        graph = decision_argument_graph(sdk, dec)
        assert op0 not in {n["id"] for n in graph["nodes"]}
    finally:
        sdk.close()


def test_indicator_surface_excludes_operator_shaped_children(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection

        goal = sdk.create_entity("object", "Operator indicator goal", objectKind="core:goal")["node"]["id"]
        p1 = sdk.create_entity("point", "Op indicator a", status="live")["node"]["id"]
        p2 = sdk.create_entity("point", "Op indicator b", status="live")["node"]["id"]
        fake_ind = sdk._create_operator("IMPL", p1, [p2], direction="->")["id"]
        sdk._create_operator("IMPL", goal, [fake_ind], label="measuredBy", direction="->")
        proj = goal_cascade_projection(sdk, goal, include_related=False)
        assert fake_ind not in {i["id"] for i in proj["indicators"]}
    finally:
        sdk.close()


def test_entity_history_flags_unavailable_readings(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        from tortoise import sense_making

        ind = sdk.create_entity("object", "Unreadable indicator", objectKind="dev:doraMetric")["node"]["id"]

        def _boom(*_a, **_kw):
            raise RuntimeError("readings read failed")

        monkeypatch.setattr(sense_making, "latest_readings", _boom)
        hist = sense_making.entity_history_and_sources(sdk, ind)
        assert hist["readings_unavailable"] is True
    finally:
        sdk.close()


def test_cascade_excludes_mitigation_edges_from_operator_payloads(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection

        goal = sdk.create_entity("object", "Mitigation leak goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Mitigation leak indicator", objectKind="dev:doraMetric")["node"]["id"]
        op = sdk._create_operator("IMPL", goal, [ind], label="measuredBy", direction="->")["id"]
        sdk._mitigate_operator(op, "damp relevance", charge="decrease", magnitude="moderate")
        proj = goal_cascade_projection(sdk, goal, include_related=False)
        assert [i["id"] for i in proj["indicators"]] == [ind]
    finally:
        sdk.close()


def test_decision_affected_goals_honours_operator_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph

        dec = sdk.create_entity("event", "Visibility decision", eventKind="decision")["node"]["id"]
        opt = sdk.create_entity("object", "Visibility option", objectKind="core:Project")["node"]["id"]
        goal = sdk.create_entity("object", "Visibility goal", objectKind="core:goal")["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)
        op = sdk._create_operator("IMPL", opt, [goal], label="addresses", direction="->")["id"]
        graph = decision_argument_graph(sdk, dec, visibility=_DenySetPolicy({op}))
        assert goal not in {g["id"] for g in graph["affected_goals"]}
    finally:
        sdk.close()


def test_indicator_surface_requires_idx0_goal_input(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import goal_cascade_projection

        src = sdk.create_entity("point", "Sibling source", status="live")["node"]["id"]
        goal = sdk.create_entity("object", "Sibling goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Sibling indicator", objectKind="dev:doraMetric")["node"]["id"]
        sdk._create_operator("IMPL", src, [goal, ind], label="measuredBy", direction="->")
        proj = goal_cascade_projection(sdk, goal, include_related=False)
        assert proj["indicators"] == []
    finally:
        sdk.close()


def test_entity_history_flags_unreadable_boundary(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        from tortoise import sense_making

        ind = sdk.create_entity("object", "Boundary indicator", objectKind="dev:doraMetric")["node"]["id"]
        monkeypatch.setattr(
            sense_making, "definition_boundary",
            lambda _sdk, _eid: sense_making.BOUNDARY_UNREADABLE,
        )
        hist = sense_making.entity_history_and_sources(sdk, ind)
        assert hist["boundary_unreadable"] is True
        assert hist["readings_unavailable"] is True
    finally:
        sdk.close()


def test_legacy_event_reading_without_id_projects(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import entity_history_and_sources, goal_cascade_projection

        goal = sdk.create_entity("object", "Legacy reading goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Legacy reading indicator", objectKind="dev:doraMetric")["node"]["id"]
        sdk.link_entities("measuredBy", goal, ind, direction="->")
        sdk._get_proj().g.query(
            "CREATE (e:Event {eventId:'legacy_reading_1', eventKind:'measurement', value:1.5, unit:'%', startedAt:'2026-12-15T10:00:00Z'}) "
            "WITH e MATCH (i {id:$iid}) CREATE (e)-[:aboutObject]->(i)",
            params={"iid": ind},
        )
        proj = goal_cascade_projection(sdk, goal, include_related=False)
        assert [r["reading_id"] for r in proj["indicators"][0]["readings"]] == ["legacy_reading_1"]
        hist = entity_history_and_sources(sdk, ind)
        assert [r["reading_id"] for r in hist["readings"]] == ["legacy_reading_1"]
    finally:
        sdk.close()


def test_list_sense_making_goals_returns_inter_goal_edges_and_honours_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import list_sense_making_goals

        g1 = sdk.create_entity("object", "Goal Alpha", objectKind="core:goal")["node"]["id"]
        g2 = sdk.create_entity("object", "Goal Beta", objectKind="core:goal")["node"]["id"]
        g3 = sdk.create_entity("object", "Goal Gamma", objectKind="core:goal")["node"]["id"]
        op = sdk.link_entities("IMPL", g1, g2, direction="->", operator=True, label="addresses")
        sdk.link_entities("dependsOn", g2, g3)
        _write_cypher(sdk, "MATCH (a {id:$a}), (b {id:$b}) CREATE (a)-[:BROADER]->(b)", {"a": g1, "b": g3})

        res = list_sense_making_goals(sdk)
        assert [g["id"] for g in res["goals"]] == [g1, g2, g3]
        # A capped list says so: its edges only span the returned slice, so the UI
        # must not infer "unplaced" from an incomplete edge set.
        assert res["truncated"] is False
        capped = list_sense_making_goals(sdk, limit=2)
        assert capped["count"] == 2
        assert capped["truncated"] is True
        edges = res["edges"]
        assert any(e["from_id"] == g1 and e["to_id"] == g2 and e["epistemic"] is True for e in edges)
        assert any(e["from_id"] == g2 and e["to_id"] == g3 and e["epistemic"] is True for e in edges)
        assert not any(e["predicate"] == "BROADER" for e in edges)

        filtered = list_sense_making_goals(sdk, visibility=_DenySetPolicy({g2}))
        assert [g["id"] for g in filtered["goals"]] == [g1, g3]
        assert all(g2 not in (e["from_id"], e["to_id"]) for e in filtered["edges"])

        # Deny only the operator (both goals stay admitted): the operator-mediated
        # edge must be dropped while the direct inter-goal edge survives.
        op_hidden = list_sense_making_goals(sdk, visibility=_DenySetPolicy({op["id"]}))
        assert [g["id"] for g in op_hidden["goals"]] == [g1, g2, g3]
        assert not any(e["from_id"] == g1 and e["to_id"] == g2 for e in op_hidden["edges"])
        assert any(e["from_id"] == g2 and e["to_id"] == g3 for e in op_hidden["edges"])
    finally:
        sdk.close()


def test_list_sense_making_decisions_prioritizes_multi_option_decisions_and_counts_options(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import list_sense_making_decisions

        dec_with_opts = sdk.create_entity("event", "Older Optioned Decision", eventKind="decision")["node"]["id"]
        opt1 = sdk.create_entity("object", "Option One", objectKind="core:Project")["node"]["id"]
        opt2 = sdk.create_entity("object", "Option Two", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt1, dec_with_opts)
        sdk.link_entities("consideredIn", opt2, dec_with_opts)
        _write_cypher(sdk, "MATCH (e:Event {eventId:$did}) SET e.startedAt='2026-12-01T10:00:00Z'", {"did": dec_with_opts})

        dec_zero = sdk.create_entity("event", "Newer Recorded Decision", eventKind="decision")["node"]["id"]
        _write_cypher(sdk, "MATCH (e:Event {eventId:$did}) SET e.startedAt='2026-12-16T10:00:00Z'", {"did": dec_zero})

        default_res = list_sense_making_decisions(sdk)
        assert [d["decision_id"] for d in default_res["decisions"]] == [dec_with_opts]
        assert default_res["structured_count"] == 1
        assert default_res["logged_notes_count"] == 1
        assert default_res["decisions"][0]["structured"] is True
        assert default_res["decisions"][0]["option_count"] == 2

        listed = list_sense_making_decisions(sdk, include_logged_notes=True)["decisions"]
        assert [d["decision_id"] for d in listed] == [dec_with_opts, dec_zero]
        assert listed[0]["option_count"] == 2
        assert listed[0]["structured"] is True
        assert listed[1]["option_count"] == 0
        assert listed[1]["structured"] is False
    finally:
        sdk.close()


def test_selected_count_has_one_read_across_decision_doors(sdk_factory):
    """The state-table door and the list door must agree on the selection count (#16579 review P3).

    A selection on a node no door can address (no id/eventId/url) is counted by
    neither door: the count rule lives in one helper, so a door cannot spell its
    own answer differently from another.
    """
    sdk = sdk_factory()
    try:
        from tortoise.decision_lifecycle import selected_count
        from tortoise.sense_making import list_sense_making_decisions

        dec = sdk.create_entity("event", "Decision with an unaddressable option", eventKind="decision")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (e:Event {eventId:$did}) CREATE (o:Unaddressable)-[:selectedIn]->(e)",
            {"did": dec},
        )

        listed = list_sense_making_decisions(sdk, include_logged_notes=True)["decisions"]
        row = next(d for d in listed if d["decision_id"] == dec)
        assert row["selected_count"] == 0
        assert selected_count(sdk._get_proj().g, dec) == 0
    finally:
        sdk.close()


def test_decision_argument_graph_walks_direct_claims_and_sources_for_zero_option_decision(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph

        dec = sdk.create_entity("event", "Return None on invalid cursor", eventKind="decision")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (e:Event {eventId:$did}) SET e.content=$c",
            {"did": dec, "c": "Pagination helper returns None rather than raising ValueError."},
        )
        src = "src_review_999"
        _write_cypher(
            sdk,
            "CREATE (s:Source {id:$sid, title:'Design Review Note', url:'https://example.com/review'}) "
            "WITH s MATCH (e:Event {eventId:$did}) CREATE (e)-[:extractedFrom]->(s)",
            {"did": dec, "sid": src},
        )
        claim = _seed_calibrated_point(sdk, "Callers forget to wrap helper in try/except", alpha=7.0, beta=3.0)
        sdk.link_entities("refutes", claim, dec, operator=True, direction="->")

        graph = decision_argument_graph(sdk, dec)
        assert graph["options"] == []
        assert graph["decision"]["description"] == "Pagination helper returns None rather than raising ValueError."
        assert [n["id"] for n in graph["nodes"]] == [claim]
        assert any(e["from_id"] == claim and e["to_id"] == dec and e["mechanism"] == "NAND" for e in graph["edges"])
        assert any(s["id"] == src and dec in s["for_entity_ids"] for s in graph["sources"])
    finally:
        sdk.close()


def test_business_model_blueprint_multi_pack_roles_stewardship_empty_and_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import business_model_blueprint

        svc = sdk.create_entity("object", "Checkout API", objectKind="dev:software")["node"]["id"]
        mod = sdk.create_entity("object", "Payment Client", objectKind="product-strategy:component")["node"]["id"]
        db = sdk.create_entity("object", "Orders DB", objectKind="dev:database")["node"]["id"]
        bug = sdk.create_entity("object", "Checkout timeout bug", objectKind="dev:bug")["node"]["id"]
        incident = sdk.create_entity("object", "Checkout outage", objectKind="dev:incident")["node"]["id"]
        team = sdk.create_entity("subject", "Platform Team", subjectKind="core:Team")["node"]["id"]
        fund = sdk.create_entity("subject", "Growth Fund", subjectKind="core:organization")["node"]["id"]
        comp = sdk.create_entity("object", "Acme Spinout", objectKind="core:Object")["node"]["id"]
        # Historical fund-to-company holdings project as flow. The current
        # investment-to-Subject relation projects as stewardship.
        _write_cypher(
            sdk,
            "MATCH (fund:Subject {id:$fund}), (comp:Object {id:$comp}) "
            "SET fund.subjectKind = 'venture:fund', comp.objectKind = 'venture:company'",
            {"fund": fund, "comp": comp},
        )

        sdk.link_entities("hasPart", svc, mod)
        sdk.link_entities("dependsOn", svc, db)
        sdk.link_entities("ownedBy", svc, team)
        sdk.link_entities("holds", fund, comp, direction="<-")
        sdk.link_entities("causes", bug, incident)

        bp = business_model_blueprint(sdk)
        assert bp["total_objects"] == 6
        assert bp["total_subjects"] == 2
        assert bp["total_entities"] == 8
        assert bp["recommended_view"] == "instances"
        assert bp["empty_kind_count"] > 0

        kind_map = {k["canonical_kind"]: k for k in bp["kinds"]}
        assert kind_map["dev:software"]["family"] == "offering"
        assert kind_map["core:team"]["family"] == "actor"
        assert kind_map["venture:fund"]["family"] == "actor"
        assert kind_map["dev:bug"]["family"] == "problem"
        assert kind_map["venture:company"]["containment_parent"] is None

        by_pred = {(e["predicate"], e["from_kind"], e["to_kind"]): e for e in bp["edges"]}
        assert by_pred[("ownedBy", "dev:software", "core:team")]["visual_role"] == "stewardship"
        assert by_pred[("holds", "venture:fund", "venture:company")]["visual_role"] == "flow"
        assert by_pred[("dependsOn", "dev:software", "dev:database")]["visual_role"] == "gate"
        assert by_pred[("hasPart", "dev:software", "product-strategy:component")]["visual_role"] == "containment"
        assert by_pred[("causes", "dev:bug", "dev:incident")]["visual_role"] == "feedback"

        bp_with_empty = business_model_blueprint(sdk, include_empty=True)
        assert any(k["is_empty"] and k["count"] == 0 for k in bp_with_empty["kinds"])

        restricted = business_model_blueprint(sdk, visibility=_DenySetPolicy({team, comp}))
        assert restricted["total_entities"] == 6
        assert all("core:team" not in (e["from_kind"], e["to_kind"]) for e in restricted["edges"])
    finally:
        sdk.close()


def test_model_kind_instances_entity_neighborhood_and_search_groups(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            entity_neighborhood_projection,
            model_kind_instances,
            search_entities,
        )

        goal = sdk.create_entity("object", "Sub-second checkout", objectKind="core:goal")["node"]["id"]
        dec = sdk.create_entity("event", "Choose message bus", eventKind="decision")["node"]["id"]
        svc1 = sdk.create_entity("object", "Alpha Service", objectKind="dev:software")["node"]["id"]
        svc2 = sdk.create_entity("object", "Beta Service", objectKind="dev:software")["node"]["id"]
        svc3 = sdk.create_entity("object", "Gamma Draft Service", objectKind="dev:software", status="draft")["node"]["id"]
        db = sdk.create_entity("object", "Orders DB", objectKind="dev:database")["node"]["id"]
        team = sdk.create_entity("subject", "Checkout Team", subjectKind="core:Team")["node"]["id"]
        noise_evt = sdk.create_entity("event", "Auto tick measurement", eventKind="measurement")["node"]["id"]

        sdk.link_entities("ownedBy", svc1, team)
        sdk.link_entities("dependsOn", svc1, db)
        sdk.link_entities("related", svc1, goal)
        sdk.link_entities("consideredIn", svc1, dec)
        sdk.link_entities("aboutObject", noise_evt, svc1)

        page1 = model_kind_instances(sdk, "dev:software", limit=1, offset=0)
        assert page1["total_count"] == 2
        assert page1["has_more"] is True
        assert [n["id"] for n in page1["instances"]] == [svc1]
        assert page1["instances"][0]["owners"][0]["id"] == team
        page2 = model_kind_instances(sdk, "dev:software", limit=1, offset=1)
        assert page2["has_more"] is False
        assert [n["id"] for n in page2["instances"]] == [svc2]

        with_drafts = model_kind_instances(sdk, "all", include_drafts=True)
        assert svc3 in {n["id"] for n in with_drafts["instances"]}

        # Object focal hoists Subject to `owners` and keeps Canvas free of stewardship-only team + noise events
        nh_svc = entity_neighborhood_projection(sdk, svc1, limit=2)
        assert nh_svc["entity"]["id"] == svc1
        assert [o["id"] for o in nh_svc["owners"]] == [team]
        node_ids = {n["id"] for n in nh_svc["nodes"]}
        assert team not in node_ids
        assert noise_evt not in node_ids
        assert len(nh_svc["nodes"]) == 2
        assert nh_svc["truncated"] is True
        assert [g["id"] for g in nh_svc["linked_goals"]] == [goal]
        assert [d["decision_id"] for d in nh_svc["linked_decisions"]] == [dec]

        filtered_db = entity_neighborhood_projection(sdk, svc1, neighbor_kinds=["dev:database"])
        assert [n["id"] for n in filtered_db["nodes"]] == [db]

        # Subject focal keeps its owned Objects visible on canvas
        nh_team = entity_neighborhood_projection(sdk, team)
        assert svc1 in {n["id"] for n in nh_team["nodes"]}

        # Visibility policy drops denied nodes from neighborhood
        nh_denied = entity_neighborhood_projection(sdk, svc1, visibility=_DenySetPolicy({db}))
        assert db not in {n["id"] for n in nh_denied["nodes"]}

        # Search attaches search_group & family metadata
        hits = {it["id"]: it for it in search_entities(sdk, "e", limit=20)["items"]}
        assert hits[svc1]["search_group"] == "object"
        assert hits[svc1]["family"] == "offering"
        assert hits[team]["search_group"] == "subject"
        assert hits[team]["family"] == "actor"
        assert hits[goal]["search_group"] == "goal"
        assert hits[dec]["search_group"] == "decision"
    finally:
        sdk.close()


def test_decision_argument_graph_draft_option_scenario_confidence(sdk_factory):
    """#16674: draft options with scenario confidence display measured labels, unwired stay Unmeasured."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph

        dec_id = sdk.create_entity("event", "Choose deployment strategy", eventKind="decision")["node"]["id"]
        opt_a = sdk.create_entity("object", "Blue-green rollout", objectKind="core:Project", status="draft")["node"]["id"]
        opt_b = sdk.create_entity("object", "In-place rolling restart", objectKind="core:Project", status="draft")["node"]["id"]
        opt_unwired = sdk.create_entity("object", "Manual cutover", objectKind="core:Project", status="draft")["node"]["id"]

        for oid in (opt_a, opt_b, opt_unwired):
            sdk.link_entities("consideredIn", oid, dec_id)

        pro_claim = _seed_calibrated_point(
            sdk, "Instant traffic shift cuts rollback time under 30s", alpha=9.0, beta=1.0
        )
        con_claim = _seed_calibrated_point(
            sdk, "In-place schema migrations risk partial-version skew", alpha=8.0, beta=2.0
        )

        sdk.link_entities("supports", pro_claim, opt_a, operator=True, direction="->")
        sdk.link_entities("refutes", con_claim, opt_b, operator=True, direction="->")

        sdk._check_confidence(recompute=True)

        graph = decision_argument_graph(sdk, dec_id)
        assert graph["ranking_unavailable"] is False
        by_opt = {row["option_id"]: row for row in graph["options"]}
        assert set(by_opt) == {opt_a, opt_b, opt_unwired}

        for oid in (opt_a, opt_b):
            row = by_opt[oid]
            assert row["status"] == "draft"
            assert row["basis"]["node"] == "scenario"
            assert row["ep_state"] == "measured"
            assert row["confidence"] is not None
            assert row["rank"] is not None
            expected_label = f"{round(float(row['confidence']) * 100)}% scenario confidence"
            assert row["belief_label"] == expected_label

        assert by_opt[opt_a]["confidence"] > by_opt[opt_b]["confidence"]
        assert by_opt[opt_a]["rank"] < by_opt[opt_b]["rank"]

        unwired = by_opt[opt_unwired]
        assert unwired["status"] == "draft"
        assert unwired["basis"]["node"] in ("scenario-committed", "not-computed")
        assert unwired["ep_state"] == "absent"
        assert unwired["confidence"] is None
        assert unwired["belief_label"] == "Unmeasured"
    finally:
        sdk.close()


def test_investment_holds_subject_surfaces_stewardship_owner_chip(sdk_factory):
    """Wave 3D: `venture:investment holds Subject` (declared direction '<-')
    surfaces as stewardship so the owner chip is kept, not dropped."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import entity_neighborhood_projection

        inv = sdk.create_entity(
            "object", "Northwind Ventures", objectKind="venture:investment"
        )["node"]["id"]
        holder = sdk.create_entity(
            "subject", "Northwind Holdings", subjectKind="core:organization"
        )["node"]["id"]
        sdk.link_entities("holds", inv, holder, direction="<-")

        nh = entity_neighborhood_projection(sdk, inv)
        assert [o["id"] for o in nh["owners"]] == [holder]
        assert [o["id"] for o in nh["entity"]["owners"]] == [holder]
    finally:
        sdk.close()


def test_decision_grounding_counts_option_linked_goals_and_search_annotates_logged_notes(sdk_factory):
    """Decision grounding counts 2-hop Goals reached via considered/selected options
    and operator-carried links, and search_entities annotates Decision Events with
    option_count/decision_class and the same linked-goal count."""
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            decision_argument_graph,
            entity_history_and_sources,
            search_entities,
        )

        goal = sdk.create_entity("object", "Faster Onboarding", objectKind="core:goal")["node"]["id"]
        opt_a = sdk.create_entity("object", "Website Seed Opt", objectKind="core:WorkItem", status="draft")["node"]["id"]
        dec_struct = sdk.create_entity("event", "Choose Onboarding Path", eventKind="decision")["node"]["id"]
        dec_note = sdk.create_entity("event", "Fix ro_query timeout", eventKind="decision")["node"]["id"]

        sdk.link_entities("consideredIn", opt_a, dec_struct)
        sdk.link_entities("addresses", opt_a, goal)

        hist = entity_history_and_sources(sdk, dec_struct)
        assert hist["grounding"]["goal_links"] == 1

        # Also verify visibility filtering hides the 2-hop goal link when the option is invisible.
        restricted = _DenySetPolicy({opt_a}, allowed_ids=frozenset({dec_struct, goal}))
        hist_restricted = entity_history_and_sources(sdk, dec_struct, visibility=restricted)
        assert hist_restricted["grounding"]["goal_links"] == 0

        # Direct + 2-hop link to the same Goal must deduplicate to 1.
        sdk.link_entities("addresses", dec_struct, goal)
        hist_dedup = entity_history_and_sources(sdk, dec_struct)
        assert hist_dedup["grounding"]["goal_links"] == 1

        # Operator-carried links count on both the decision and its options, and
        # the Argument Graph Goal pill and search linked_goal_count agree.
        goal_op = sdk.create_entity("object", "Faster Checkout", objectKind="core:goal")["node"]["id"]
        dec_op = sdk.create_entity("event", "Choose Rollout Carrier", eventKind="decision")["node"]["id"]
        sdk.link_entities("IMPL", dec_op, goal_op, operator=True, label="addresses", direction="->")
        assert entity_history_and_sources(sdk, dec_op)["grounding"]["goal_links"] == 1
        assert [g["id"] for g in decision_argument_graph(sdk, dec_op)["affected_goals"]] == [goal_op]

        goal_opt_op = sdk.create_entity("object", "Cut p95 Latency", objectKind="core:goal")["node"]["id"]
        dec_opt_op = sdk.create_entity("event", "Choose Edge Cache", eventKind="decision")["node"]["id"]
        opt_worker = sdk.create_entity("object", "Edge Cache Option", objectKind="core:WorkItem", status="draft")["node"]["id"]
        sdk.link_entities("consideredIn", opt_worker, dec_opt_op)
        sdk.link_entities("supports", opt_worker, goal_opt_op, operator=True, direction="->")
        assert entity_history_and_sources(sdk, dec_opt_op)["grounding"]["goal_links"] == 1
        hits_opt_op = {it["id"]: it for it in search_entities(sdk, "Choose Edge Cache")["items"]}
        assert hits_opt_op[dec_opt_op]["linked_goal_count"] == 1

        # search_entities annotates structured decision vs 0-option logged note.
        hits = {it["id"]: it for it in search_entities(sdk, "Onboarding Path")["items"]}
        assert hits[dec_struct]["option_count"] == 1
        assert hits[dec_struct]["structured"] is True
        assert hits[dec_struct]["decision_class"] == "structured"
        assert hits[dec_struct]["linked_goal_count"] == 1

        note_hits = {it["id"]: it for it in search_entities(sdk, "ro_query")["items"]}
        assert note_hits[dec_note]["option_count"] == 0
        assert note_hits[dec_note]["structured"] is False
        assert note_hits[dec_note]["decision_class"] == "logged_note"

        # hasPart links count on every surface, matching the Argument Graph.
        goal_hp = sdk.create_entity("object", "Faster Reports", objectKind="core:goal")["node"]["id"]
        dec_hp = sdk.create_entity("event", "Choose Report Pipeline", eventKind="decision")["node"]["id"]
        opt_hp = sdk.create_entity("object", "Batch Report Opt", objectKind="product-strategy:planningCycle", status="draft")["node"]["id"]
        sdk.link_entities("consideredIn", opt_hp, dec_hp)
        sdk.link_entities("hasPart", opt_hp, goal_hp)
        assert entity_history_and_sources(sdk, dec_hp)["grounding"]["goal_links"] == 1
        hp_hits = {it["id"]: it for it in search_entities(sdk, "Choose Report Pipeline")["items"]}
        assert hp_hits[dec_hp]["linked_goal_count"] == 1
        assert [g["id"] for g in decision_argument_graph(sdk, dec_hp)["affected_goals"]] == [goal_hp]

        # A Goal reachable only through a Claim attached to an option is not a
        # linked goal on any surface (the shared definition governs all three).
        goal_claim = sdk.create_entity("object", "Faster Billing", objectKind="core:goal")["node"]["id"]
        dec_claim = sdk.create_entity("event", "Choose Billing Path", eventKind="decision")["node"]["id"]
        opt_claim = sdk.create_entity("object", "Billing Option", objectKind="core:WorkItem", status="draft")["node"]["id"]
        claim = sdk.create_entity("point", "Billing claim", pointKind="statement", status="live")["node"]["id"]
        sdk.link_entities("consideredIn", opt_claim, dec_claim)
        sdk.link_entities("supports", claim, opt_claim, operator=True, direction="->")
        sdk.link_entities("addresses", claim, goal_claim, direction="->")
        assert entity_history_and_sources(sdk, dec_claim)["grounding"]["goal_links"] == 0
        claim_hits = {it["id"]: it for it in search_entities(sdk, "Choose Billing Path")["items"]}
        assert claim_hits[dec_claim]["linked_goal_count"] == 0
        assert decision_argument_graph(sdk, dec_claim)["affected_goals"] == []

        # A retracted direct Goal link is excluded on every surface too.
        goal_ret = sdk.create_entity("object", "Retired Goal", objectKind="core:goal")["node"]["id"]
        dec_ret = sdk.create_entity("event", "Choose Retired Path", eventKind="decision")["node"]["id"]
        sdk.link_entities("addresses", dec_ret, goal_ret, direction="->")
        sdk._update_entity(goal_ret, status="retracted")
        assert entity_history_and_sources(sdk, dec_ret)["grounding"]["goal_links"] == 0
        ret_hits = {it["id"]: it for it in search_entities(sdk, "Choose Retired Path")["items"]}
        assert ret_hits[dec_ret]["linked_goal_count"] == 0
        assert decision_argument_graph(sdk, dec_ret)["affected_goals"] == []

        # Reverse direct Goal -> Option link counts on every surface too.
        goal_rev = sdk.create_entity("object", "Improve Reliability", objectKind="core:goal")["node"]["id"]
        dec_rev = sdk.create_entity("event", "Choose Reliability Option", eventKind="decision")["node"]["id"]
        opt_rev = sdk.create_entity("object", "Circuit Breaker Option", objectKind="core:Project", status="draft")["node"]["id"]
        sdk.link_entities("consideredIn", opt_rev, dec_rev)
        sdk.link_entities("IMPL", goal_rev, opt_rev, direction="->")
        assert entity_history_and_sources(sdk, dec_rev)["grounding"]["goal_links"] == 1
        rev_hits = {it["id"]: it for it in search_entities(sdk, "Choose Reliability Option")["items"]}
        assert rev_hits[dec_rev]["linked_goal_count"] == 1
        assert [g["id"] for g in decision_argument_graph(sdk, dec_rev)["affected_goals"]] == [goal_rev]

        # A completed/closed option keeps its goal link (ended options are still options).
        goal_done = sdk.create_entity("object", "Stable Releases", objectKind="core:goal")["node"]["id"]
        dec_done = sdk.create_entity("event", "Choose Done Option", eventKind="decision")["node"]["id"]
        opt_done = sdk.create_entity("object", "Shipped Option", objectKind="core:Project", status="draft")["node"]["id"]
        sdk.link_entities("consideredIn", opt_done, dec_done)
        sdk.link_entities("addresses", opt_done, goal_done, direction="->")
        sdk._update_entity(opt_done, isClosed=True)
        assert entity_history_and_sources(sdk, dec_done)["grounding"]["goal_links"] == 1
        assert [g["id"] for g in decision_argument_graph(sdk, dec_done)["affected_goals"]] == [goal_done]

        # A URL-only option is addressable by its url and must still obey caller
        # visibility (an option with no resolvable identity fails closed).
        goal_url = sdk.create_entity("object", "URL Option Goal", objectKind="core:goal")["node"]["id"]
        dec_url = sdk.create_entity("event", "Choose URL Option", eventKind="decision")["node"]["id"]
        url_opt = "https://example.com/options/url-only"
        _write_cypher(
            sdk,
            "MATCH (e:Event {eventId:$did}) "
            "CREATE (o:Object {url:$url, name:'URL-only option'})-[:consideredIn]->(e)",
            {"did": dec_url, "url": url_opt},
        )
        _write_cypher(
            sdk,
            "MATCH (o:Object {url:$url}), (g {id:$gid}) CREATE (o)-[:addresses]->(g)",
            {"url": url_opt, "gid": goal_url},
        )
        assert entity_history_and_sources(sdk, dec_url)["grounding"]["goal_links"] == 1
        url_restricted = _DenySetPolicy({url_opt}, allowed_ids=frozenset({dec_url, goal_url}))
        assert entity_history_and_sources(sdk, dec_url, visibility=url_restricted)["grounding"]["goal_links"] == 0

        # An option with no identity at all is never counted, matching
        # decision_participation_counts' fail-closed identity rule.
        goal_anon = sdk.create_entity("object", "Anonymous Option Goal", objectKind="core:goal")["node"]["id"]
        dec_anon = sdk.create_entity("event", "Choose Anonymous Option", eventKind="decision")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (e:Event {eventId:$did}), (g {id:$gid}) "
            "CREATE (o:Unaddressable)-[:consideredIn]->(e), (o)-[:addresses]->(g)",
            {"did": dec_anon, "gid": goal_anon},
        )
        assert entity_history_and_sources(sdk, dec_anon)["grounding"]["goal_links"] == 0
    finally:
        sdk.close()
