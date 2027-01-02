"""Epic #888 W2 — write/revise tool consolidation tests.

Covers the consolidated write surface (PR #912 design):
  create_entity(type=subject|object|event|document) + about* edge wiring
  update(id)  — Point lifecycle semantics vs plain entity update
  delete(id)  — Point or entity
  supersede(old, new, transfer_edges=) — full transfer vs invalidate behavior
  operator_action(action=mitigate|annotate)
  create_edge(relation, from, to) — typed structural edge, operator-less
  write nudges — {node, nudges} with top related candidates (nudge, don't enforce)

Includes the LLM-judged proxy: precise structural assertions that the event
about* edges point at the SEMANTICALLY RIGHT targets (right edge type → right
target id), with decoys proving no accidental wiring — the deterministic proxy
for an LLM judging semantic correctness (epic instruction: when no LLM harness
is available, assert structural correctness precisely).

Runnable with: ../tortoise/.venv/bin/python -m pytest tests/test_write_consolidation.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK


def _corrects_into(sdk, point_id: str) -> list:
    """CORRECTS edges pointing FROM `point_id`, read directly.

    `sdk.traverse(...)` was deleted by #4282 and these pins only ever used it as
    a READER, so the same query is inlined rather than the coverage dropped.
    """
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id})-[r:CORRECTS]->(m:Point) RETURN m.id",
        params={"id": point_id},
    ).result_set
    return [{"id": r[0]} for r in rows]

@pytest.fixture
def sdk():
    """SDK with temp embedded DB. Closed after test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_w2_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def _make_point(sdk: TortoiseSDK, **kw):
    return sdk._create_point(kw.pop("kind", "statement"),
                            kw.pop("content", "test content"), **kw)


def _about_targets(sdk, source_id: str, rel: str) -> list[str]:
    """Target ids of (source)-[rel]->(target) edges, by node id or eventId."""
    rows = sdk._get_proj().g.query(
        "MATCH (s)-[r]->(t) WHERE type(r) = $rel AND s.id = $sid "
        "RETURN coalesce(t.id, t.eventId)",
        params={"rel": rel, "sid": source_id},
    ).result_set
    return sorted(row[0] for row in rows if row[0])


# ── create_entity ───────────────────────────────────────────────────

class TestCreateEntity:
    def test_routes_subject(self, sdk):
        r = sdk.create_entity("subject", "Acme Corp", subjectKind="company")
        assert "node" in r and "nudges" in r  # write surface returns nudges
        node = r["node"]
        assert node.get("subjectKind") == "company"
        # #9974 R1: a status-less birth stores NO status (absent READS live).
        assert node.get("status") is None, node
        assert sdk.get_entity(node["id"])["name"] == "Acme Corp"

    def test_routes_object(self, sdk):
        node = sdk.create_entity("object", "Widget", objectKind="product")["node"]
        assert node.get("objectKind") == "product"
        assert node.get("status") is None, node

    def test_routes_document(self, sdk):
        node = sdk.create_entity("document", "Q3 Plan", documentKind="planDoc")["node"]
        assert node.get("documentKind") == "planDoc"
        # D10 (ONTOLOGY v3.15 §4.4): doc_status is retired — liveness is a read
        # of the extracted entities, never a stored field on the document Source.
        assert node.get("doc_status") is None

    def test_routes_event_requires_eventkind(self, sdk):
        with pytest.raises(ValueError, match="eventKind"):
            sdk.create_entity("event", "review")

    def test_type_case_insensitive(self, sdk):
        node = sdk.create_entity("SUBJECT", "Case Team", subjectKind="team")["node"]
        assert node.get("subjectKind") == "team"
        node2 = sdk.create_entity(" Object ", "Trim", objectKind="component")["node"]
        assert node2.get("objectKind") == "component"

    def test_unknown_type_raises(self, sdk):
        with pytest.raises(ValueError, match="unknown type"):
            sdk.create_entity("widget", "x")

    def test_aliases_are_thin_and_consistent(self, sdk):
        """Legacy create_* methods return the bare node (no nudges key) with
        identical field semantics to create_entity."""
        a = sdk._create_subject("Alpha", "company")
        b = sdk.create_entity("subject", "Beta", subjectKind="company")["node"]
        assert a.get("subjectKind") == b.get("subjectKind") == "company"
        assert a.get("status") == b.get("status"), (a, b)
        assert a.get("status") is None, a
        assert "nudges" not in a  # legacy contract: node only
        ev = sdk._create_event("review", "meeting")
        assert ev.get("eventKind") == "meeting"
        # #13100: the ingest marker, not a lifecycle word (`pending` -> `indexed`)
        assert ev.get("eventStatus") == "pending"

    def test_event_preserves_about_edges(self, sdk):
        """CRITICAL (#888 W2): create_entity(type='event') wires about* edges
        exactly like the legacy create_event — extracted from props, stored as
        edges, NOT as string properties."""
        subj = sdk.create_entity("subject", "CS Team", subjectKind="team")["node"]
        obj = sdk.create_entity("object", "Onboarding", objectKind="workflow")["node"]
        point = _make_point(sdk, content="customers churn in 30 days")
        doc = sdk.create_entity("document", "Q3 Report", documentKind="report")["node"]
        ev = sdk.create_entity(
            "event", "churn review", eventKind="meeting",
            aboutSubject=subj["id"], aboutObject=obj["id"],
            aboutPoint=point["id"], aboutDocument=doc["id"],
        )["node"]
        eid = ev["eventId"]
        assert _about_targets(sdk, eid, "aboutSubject") == [subj["id"]]
        assert _about_targets(sdk, eid, "aboutObject") == [obj["id"]]
        assert _about_targets(sdk, eid, "aboutPoint") == [point["id"]]
        assert _about_targets(sdk, eid, "aboutDocument") == [doc["id"]]
        # about* refs must NOT leak into node properties
        for prop in ("aboutSubject", "aboutObject", "aboutPoint", "aboutDocument"):
            assert prop not in ev, f"{prop} stored as property, not edge"

    def test_event_about_name_resolution(self, sdk):
        """Legacy behavior: a non-ULID aboutObject is name-resolved (or stubbed)
        by _create_about_edges — the consolidated path preserves it."""
        sdk.create_entity("object", "Known Object", objectKind="product")
        ev = sdk.create_entity("event", "demo", eventKind="launch",
                               aboutObject="Known Object")["node"]
        targets = _about_targets(sdk, ev["eventId"], "aboutObject")
        assert len(targets) == 1  # resolved to the existing Object by name

    def test_nested_props_coercion(self, sdk):
        """MCP-style props={'...'} dict is flattened (#218 convention)."""
        node = sdk.create_entity("object", "Coerced", props={
            "objectKind": "component", "tier": "gold"})["node"]
        assert node.get("objectKind") == "component"
        assert node.get("tier") == "gold"


# ── update ──────────────────────────────────────────────────────────

class TestUpdate:
    def test_update_point_promotes_draft_to_live(self, sdk):
        # Draft is explicit since #1088 (a no-status create is LIVE).
        p = _make_point(sdk, content="draft claim", status="draft")
        assert sdk._get_point(p["id"]).get("status") == "draft"
        r = sdk._update(p["id"], status="live")
        assert r["status"] == "live"

    def test_update_point_object_increments_version(self, sdk):
        """Point:Object nodes get version increment on every update."""
        p = _make_point(sdk, content="versioned claim")
        proj = sdk._get_proj()
        proj.g.query("MATCH (n:Point {id:$id}) SET n:Object", params={"id": p["id"]})
        r1 = sdk._update(p["id"], note="first")
        assert r1["version"] == 1
        r2 = sdk._update(p["id"], note="second")
        assert r2["version"] == 2

    def test_update_plain_entity_sets_props(self, sdk):
        obj = sdk.create_entity("object", "Plain Entity", objectKind="component")["node"]
        r = sdk._update(obj["id"], tier="enterprise", sla="99.9")
        assert r.get("tier") == "enterprise"
        assert r.get("sla") == "99.9"

    def test_update_rejects_context_on_point(self, sdk):
        """Point-lifecycle semantics: context is removed (#49) — still rejected."""
        p = _make_point(sdk, content="ctx claim")
        with pytest.raises(TypeError, match="context"):
            sdk._update(p["id"], context="x")

    def test_update_validates_status(self, sdk):
        p = _make_point(sdk, content="status claim")
        # ⛔ #11824 S0: the refusal text is the ONE vocabulary door's three-part
        # answer (it names the word, the vocabulary and the repair), not the
        # retired per-door "Invalid status" line. The claim is unchanged — an
        # unknown word is refused, and refuses by WORD rather than silently
        # storing.
        with pytest.raises(ValueError, match="was refused"):
            sdk._update(p["id"], status="bogus")

    def test_update_only_promotes_draft_to_live(self, sdk):
        p = _make_point(sdk, content="promote claim")
        sdk._update(p["id"], status="live")
        with pytest.raises(ValueError, match="only promotes"):
            sdk._update(p["id"], status="retracted")  # lifecycle via retract/supersede

    def test_update_unknown_id_returns_empty(self, sdk):
        assert sdk._update("000000000000-000000000000", tier="x") == {}

    def test_update_tags_sync(self, sdk):
        p = _make_point(sdk, content="tagged claim")
        sdk._update(p["id"], tags=["gamma"])
        assert [r["id"] for r in sdk._query_points_by_tag("gamma")] == [p["id"]]

    def test_update_entity_via_legacy_alias(self, sdk):
        obj = sdk.create_entity("object", "Alias Entity", objectKind="component")["node"]
        r = sdk.update_knowledge(obj["id"], tier="pro")
        assert r.get("tier") == "pro"


# ── delete ──────────────────────────────────────────────────────────

class TestDelete:
    def test_delete_point(self, sdk):
        p = _make_point(sdk, content="doomed point")
        assert sdk._delete(p["id"]) is True
        assert sdk._get_point(p["id"]) == {}
        assert sdk._delete(p["id"]) is False  # idempotent False on re-delete

    def test_delete_entity(self, sdk):
        obj = sdk.create_entity("object", "Doomed Entity", objectKind="component")["node"]
        assert sdk._delete(obj["id"]) is True
        assert sdk.get_entity(obj["id"]) == {}

    def test_delete_unknown_false(self, sdk):
        assert sdk._delete("000000000000-000000000000") is False

    def test_delete_event_by_eventid(self, sdk):
        ev = sdk.create_entity("event", "doomed event", eventKind="meeting")["node"]
        assert sdk._delete(ev["eventId"]) is True


# ── supersede / transfer_edges ──────────────────────────────────────

class TestSupersede:
    def _old_new(self, sdk, text_old="old claim xyz", text_new="new claim xyz"):
        old = _make_point(sdk, content=text_old)
        new = _make_point(sdk, content=text_new)
        return old, new


    def test_default_is_full_supersede(self, sdk):
        old, new = self._old_new(sdk)
        r = sdk.supersede_knowledge(old["id"], new["id"])
        assert r["invalidated"] is True
        assert r.get("edges_transferred") == 0  # nothing to transfer, still full path
        assert sdk._get_point(old["id"])["status"] == "superseded"

    def test_legacy_alias_parity(self, sdk):
        """invalidate_point ≡ supersede(transfer_edges=False);
        supersede_point ≡ supersede(transfer_edges=True)."""
        old, new = self._old_new(sdk, "old alpha", "new alpha")
        r_legacy = sdk._invalidate_point(old["id"], new["id"])
        old2, new2 = self._old_new(sdk, "old beta", "new beta")
        r_new = sdk.supersede_knowledge(old2["id"], new2["id"], transfer_edges=False)
        assert r_legacy["invalidated"] == r_new["invalidated"] is True
        assert sdk._get_point(old["id"]).get("outdated") is True
        assert sdk._get_point(old2["id"]).get("outdated") is True

    def test_guards_preserved(self, sdk):
        """Missing/self endpoints still raise through the consolidated entry."""
        p = _make_point(sdk, content="guard point")
        with pytest.raises(ValueError, match="No point"):
            sdk.supersede_knowledge("missing-old", p["id"])
        with pytest.raises(ValueError, match="cannot be the point itself"):
            sdk.supersede_knowledge(p["id"], p["id"], transfer_edges=False)

    def test_transfer_true_transfers_edges(self, sdk):
        old, new = self._old_new(sdk)
        obj = sdk.create_entity("object", "Sup Target", objectKind="product")["node"]
        sdk._create_edge("aboutObject", old["id"], obj["id"])
        r = sdk.supersede_knowledge(old["id"], new["id"], transfer_edges=True)
        assert r["invalidated"] is True
        assert r["edges_transferred"] >= 1
        assert _about_targets(sdk, old["id"], "aboutObject") == []  # moved off
        assert _about_targets(sdk, new["id"], "aboutObject") == [obj["id"]]
        assert sdk._get_point(old["id"])["status"] == "superseded"
        assert len(_corrects_into(sdk, new["id"])) == 1

    def test_transfer_false_matches_invalidate(self, sdk):
        """transfer_edges=False = invalidate behavior: CORRECTS + outdated,
        NO edge transfer."""
        old, new = self._old_new(sdk)
        obj = sdk.create_entity("object", "Inv Target", objectKind="product")["node"]
        sdk._create_edge("aboutObject", old["id"], obj["id"])
        r = sdk.supersede_knowledge(old["id"], new["id"], transfer_edges=False)
        assert r["invalidated"] is True
        assert "edges_transferred" not in r
        assert _about_targets(sdk, old["id"], "aboutObject") == [obj["id"]]  # stays
        assert _about_targets(sdk, new["id"], "aboutObject") == []  # not moved
        assert sdk._get_point(old["id"]).get("outdated") is True
        assert len(_corrects_into(sdk, new["id"])) == 1


# ── operator_action ─────────────────────────────────────────────────
# ── create_edge ─────────────────────────────────────────────────────

class TestCreateEdge:
    def test_typed_structural_edge(self, sdk):
        p = _make_point(sdk, content="produces claim")
        obj = sdk.create_entity("object", "Output", objectKind="Object")["node"]
        r = sdk._create_edge("produces", p["id"], obj["id"])
        assert r["created"] is True
        assert r["edge"] == {"relation": "produces", "from": p["id"], "to": obj["id"]}
        assert _about_targets(sdk, p["id"], "produces") == [obj["id"]]

    def test_about_edge_via_create_edge(self, sdk):
        subj = sdk.create_entity("subject", "Edge Team", subjectKind="team")["node"]
        p = _make_point(sdk, content="edge claim")
        assert sdk._create_edge("aboutSubject", p["id"], subj["id"])["created"] is True
        assert _about_targets(sdk, p["id"], "aboutSubject") == [subj["id"]]

    def test_related_and_depends_on(self, sdk):
        o1 = sdk.create_entity("object", "R1", objectKind="component")["node"]
        o2 = sdk.create_entity("object", "R2", objectKind="component")["node"]
        assert sdk._create_edge("related", o1["id"], o2["id"])["created"] is True
        assert sdk._create_edge("dependsOn", o1["id"], o2["id"])["created"] is True

    def test_unknown_relation_raises(self, sdk):
        p = _make_point(sdk, content="x")
        with pytest.raises(ValueError, match="Unknown predicate"):
            sdk._create_edge("FLIES", p["id"], p["id"])

    def test_operator_less_by_default(self, sdk):
        """Reification rule (v3.5 §8): structural edges carry NO operator."""
        p = _make_point(sdk, content="reify claim")
        obj = sdk.create_entity("object", "Reify", objectKind="Object")["node"]
        sdk._create_edge("uses", p["id"], obj["id"])
        ops = sdk._get_proj().g.query(
            "MATCH (n:Point {is_operator:true}) RETURN count(n)"
        ).result_set[0][0]
        assert ops == 0

    def test_missing_endpoint_returns_created_false(self, sdk):
        p = _make_point(sdk, content="orphan edge claim")
        r = sdk._create_edge("uses", p["id"], "000000000000-000000000000")
        assert r["created"] is False


# ── write nudges (nudge, don't enforce) ─────────────────────────────

class TestNudges:
    def test_nudges_suggest_impl(self, sdk):
        _make_point(sdk, content="the widget roadmap for q3 is planned")
        r = sdk.create_entity("object", "widget roadmap", objectKind="plan")
        assert len(r["nudges"]) == 1
        n = r["nudges"][0]
        assert n["suggested_relation"] == "IMPL"
        assert "candidate" in n and "reason" in n

    def test_nudges_suggest_nand_only_for_a_STATED_opposition(self, sdk):
        """`#15452` — a shared word nudged a NAND; a stated opposition still must.

        `"widgets contradict the rollout plan"` used to be nudged `NAND` against a
        stored `widget rollout` because the sentence CONTAINED the word
        "contradict" and shared one token — it asserts nothing about the candidate.
        Both halves are here because a fix that drops the first and the second has
        disabled the feature rather than corrected it.
        """
        # ⛔ The seed CARRIES THE MARKER, and shares real content tokens with the
        # probe. A fixture with no marker on either side passes on the pre-fix tree
        # as well (the deleted rule needed exactly one side marked) and one sharing
        # no 4+ character token is not even a candidate — both measured green at
        # `8af6e1845c` (the base), i.e. discriminating nothing.
        _make_point(sdk, content="the draft was not written to the staging ledger")
        probe = sdk.create_entity(
            "point",
            "Record durability probe: the draft must appear in the staging ledger record",
            pointKind="statement")
        assert not any(n["suggested_relation"] == "NAND" for n in probe["nudges"]), (
            f"a shared word is not a contradiction: {probe['nudges']}")

        _make_point(sdk, content="the retention policy is reversible by the admin")
        opposed = sdk.create_entity(
            "point", "the retention policy is not reversible by the admin",
            pointKind="statement")
        assert any(n["suggested_relation"] == "NAND" for n in opposed["nudges"]), (
            f"a stated opposition must still be a NAND nudge: {opposed['nudges']}")

    def test_nudges_suggest_mitigate_for_operator(self, sdk):
        a = _make_point(sdk, content="widgets are reliable")
        b = _make_point(sdk, content="widgets break often")
        sdk._create_operator("IMPL", a["id"], [b["id"]], label="widgets support plan")
        r = sdk.create_entity("object", "widgets plan", objectKind="plan")
        rels = [n["suggested_relation"] for n in r["nudges"]]
        assert "mitigate" in rels, f"operator candidate not nudged: {rels}"

    def test_a_mitigation_anchor_survives_the_candidate_window(self, sdk):
        """`#15452` — the anchor is the ONLY row that names an operator to use.

        `supports` carries anchors AND shared-term candidates and they share one
        `[:limit]` window, so higher-overlap candidates evicted the anchor (measured
        at the pre-fix base: an anchor scoring 1 against three candidates scoring 3
        vanished from `stored.supports` and from `nudges`). Reverting EITHER the
        partition in `_connection_report` OR the anchor-first sort in `_nudges_from`
        reds this — both were measured green-with-127-passed before this row existed.
        """
        a = _make_point(sdk, content="widgets are reliable")
        b = _make_point(sdk, content="widgets break often")
        sdk._create_operator("IMPL", a["id"], [b["id"]], label="anchor roadmap")
        for i in range(3):
            _make_point(sdk, content=f"widget roadmap detail line number {i}")
        r = sdk.create_entity("object", "widget roadmap detail", objectKind="plan")
        relations = [row["relation"]
                     for row in r["connections"]["stored"]["supports"]]
        assert "mitigate" in relations, (
            f"the mitigation anchor was evicted by higher-overlap candidates: {relations}")

        # …and the `nudges` VIEW must not re-sort it away. `supports` is already
        # truncated to `limit`, so the view's own sort only bites once anchors and
        # the contradiction rows compete for the same short window — asserted on the
        # view directly, with ids chosen so an id-only sort puts the anchor last.
        out = TortoiseSDK._nudges_from({"stored": {
            "supports": [
                {"candidate": "zz-anchor", "relation": "mitigate",
                 "score": 1, "reason": "an operator to mitigate through"},
                {"candidate": "aa-impl", "relation": "IMPL",
                 "score": 9, "reason": "shared term"},
            ],
            "contradicts": [
                {"candidate": "bb-nand", "relation": "NAND",
                 "score": 8, "reason": "stated opposition"},
                {"candidate": "cc-nand", "relation": "NAND",
                 "score": 7, "reason": "stated opposition"},
            ],
        }}, limit=2)
        assert out[0]["suggested_relation"] == "mitigate", (
            f"the anchor must survive the `nudges` window: {out}")
        assert out[1]["candidate"] == "bb-nand"

    def test_crowded_nudges_keep_an_anchor_and_a_stated_contradiction(self):
        from copy import deepcopy

        report = {"stored": {
            "supports": [
                {"candidate": name, "relation": "mitigate", "reason": "operator"}
                for name in ("a2", "a0", "a1")
            ],
            "contradicts": [
                {"candidate": "n", "relation": "NAND", "reason": "stated opposition"},
            ],
        }}
        original = deepcopy(report)
        nudges = TortoiseSDK._nudges_from(report)
        assert [row["candidate"] for row in nudges] == ["a0", "a1", "n"]
        assert report == original

    def test_nudges_from_survives_monkeypatched_module_class(
            self, monkeypatch):
        """`#18004` — instance call must not resolve the module global.

        `test_16784_decide_goal_discovery.py` replaces
        `tortoise.sdk.TortoiseSDK` with a factory lambda before driving the
        CLI, so a staticmethod naming the module global raised AttributeError
        on every write. The instance call must still bind the real class and
        keep the `#17950` anchor-plus-contradiction window intact.
        """
        from copy import deepcopy

        from tortoise import sdk as sdk_module

        report = {"stored": {
            "supports": [
                {"candidate": name, "relation": "mitigate", "reason": "operator"}
                for name in ("a2", "a0", "a1")
            ],
            "contradicts": [
                {"candidate": "n", "relation": "NAND", "reason": "stated opposition"},
            ],
        }}
        original = deepcopy(report)
        sdk_instance = TortoiseSDK.__new__(TortoiseSDK)
        monkeypatch.setattr(sdk_module, "TortoiseSDK", lambda *a, **kw: sdk_instance)

        nudges = sdk_instance._nudges_from(report)
        assert [row["candidate"] for row in nudges] == ["a0", "a1", "n"]
        assert [row["suggested_relation"] for row in nudges] == [
            "mitigate", "mitigate", "NAND"]
        assert report == original

    def test_edge_nudges_keep_an_anchor_and_a_stated_contradiction(self, sdk):
        """`#17950` — `_create_edge`'s flat view caps like `_nudges_from`.

        The relation itself is the text `_nudge_candidates` scans, so for the
        legal predicate `related` a stored point stating "not related" is a
        reachable stated opposition, alongside three operator anchors whose
        label shares that token. The edge reply has no structured report, so
        its `nudges` view must keep both an actionable anchor and the NAND
        within the default cap of three.
        """
        src = _make_point(sdk, content="the registry links alpha items")
        tgt = _make_point(sdk, content="the registry links beta items")
        for i in range(3):
            a = _make_point(sdk, content=f"claim alpha {i} holds")
            b = _make_point(sdk, content=f"claim beta {i} holds")
            sdk._create_operator("IMPL", a["id"], [b["id"]], label="related")
        opponent = _make_point(sdk, content="not related")

        edge = sdk._create_edge("related", src["id"], tgt["id"])
        assert edge["created"] is True
        nudges = edge["nudges"]
        assert len(nudges) == 3
        assert any(n["suggested_relation"] == "mitigate" for n in nudges), nudges
        assert any(
            n["candidate"] == opponent["id"]
            and n["suggested_relation"] == "NAND"
            for n in nudges
        ), f"the stated contradiction was hidden behind anchors: {nudges}"

    def test_edge_nudge_projection_keeps_anchor_contradiction_and_score_order(
            self, monkeypatch):
        """`#17950` — crowded anchors keep both kinds without re-sorting.

        Stubs the graph scan at the helper boundary (the issue's reproduction):
        three mitigation supports plus one NAND. The edge view must return an
        anchor and the contradiction, and keep the report's score-ranked order
        instead of `_nudges_from`'s candidate-id sort.
        """
        from copy import deepcopy

        report = {"stored": {
            "supports": [
                {"candidate": "z-high", "relation": "mitigate", "reason": "operator"},
                {"candidate": "a-low", "relation": "mitigate", "reason": "operator"},
                {"candidate": "m-mid", "relation": "mitigate", "reason": "operator"},
            ],
            "contradicts": [
                {"candidate": "bb-nand", "relation": "NAND", "reason": "stated opposition"},
            ],
        }}
        original = deepcopy(report)

        def stub(_self, texts, *, exclude_ids=None, limit=3):
            return report

        monkeypatch.setattr(TortoiseSDK, "_connection_candidates", stub, raising=True)
        sdk = TortoiseSDK.__new__(TortoiseSDK)
        nudges = sdk._nudge_candidates("related", exclude_ids=["from", "to"])
        assert [n["candidate"] for n in nudges] == ["z-high", "a-low", "bb-nand"]
        assert [n["suggested_relation"] for n in nudges] == [
            "mitigate", "mitigate", "NAND"]
        assert report == original

    @pytest.mark.parametrize(("limit", "expected"), [
        (0, []),
        (1, ["z"]),
        (2, ["z", "n1"]),
        (3, ["z", "a", "n1"]),
        (4, ["z", "a", "n1", "n2"]),
    ])
    def test_mixed_nudge_limits_and_ties(self, limit, expected):
        report = {"stored": {
            "supports": [
                {"candidate": "a", "relation": "IMPL", "reason": "shared term"},
                {"candidate": "z", "relation": "mitigate", "reason": "operator"},
            ],
            "contradicts": [
                {"candidate": name, "relation": "NAND", "score": 1, "reason": "opposed"}
                for name in ("n2", "n1")
            ],
            "supersedes": [{"candidate": "0", "relation": "supersede", "reason": "old"}],
        }}
        out = TortoiseSDK._nudges_from(report, limit=limit)
        assert [row["candidate"] for row in out] == expected

    def test_nudges_cap_at_three_and_exclude_self(self, sdk):
        for i in range(6):
            _make_point(sdk, content=f"widget roadmap item number {i}")
        r = sdk.create_entity("object", "widget roadmap", objectKind="plan")
        assert len(r["nudges"]) <= 3
        candidates = [n["candidate"] for n in r["nudges"]]
        assert len(set(candidates)) == len(candidates)  # no dupes

    def test_nudges_empty_when_no_candidates(self, sdk):
        r = sdk.create_entity("object", "lonely object", objectKind="component")
        assert r["nudges"] == []

    def test_nudges_not_enforced(self, sdk):
        """Nudges are advisory — no IMPL/NAND/mitigate edge is created."""
        _make_point(sdk, content="the widget roadmap for q3 is planned")
        r = sdk.create_entity("object", "widget roadmap", objectKind="plan")
        assert len(r["nudges"]) == 1
        edges = sdk._get_proj().g.query(
            "MATCH ()-[r]->() WHERE type(r) IN ['IMPL','NAND','mitigated_by'] "
            "RETURN count(r)"
        ).result_set[0][0]
        assert edges == 0


# ── LLM-judged proxy: semantic about* wiring ────────────────────────
# No LLM harness is available in the deterministic test environment, so this
# suite stands in for an LLM judge: it verifies NOT just that about* edges
# exist, but that each edge type points at the SEMANTICALLY RIGHT target —
# with decoy entities present to prove the wiring is precise, not accidental.
# (Epic #888 W2 instruction: assert structural correctness precisely when no
# LLM harness is available, and note it as the proxy.)

class TestEventAboutEdgesSemanticProxy:
    def test_about_edges_wire_to_semantically_right_targets(self, sdk):
        # Real targets the event is about
        subj = sdk.create_entity("subject", "Customer Success Team",
                                 subjectKind="team")["node"]
        obj = sdk.create_entity("object", "Onboarding Flow",
                                objectKind="workflow")["node"]
        point = _make_point(sdk, content="New customers churn within the first 30 days")
        doc = sdk.create_entity("document", "Q3 Onboarding Report",
                                documentKind="report")["node"]
        # Decoys the event is NOT about — must never be wired
        decoy_subj = sdk.create_entity("subject", "Legal Team",
                                       subjectKind="team")["node"]
        decoy_obj = sdk.create_entity("object", "Billing System",
                                      objectKind="component")["node"]

        ev = sdk.create_entity(
            "event", "customer churn review", eventKind="meeting",
            aboutSubject=subj["id"], aboutObject=obj["id"],
            aboutPoint=point["id"], aboutDocument=doc["id"],
        )["node"]
        eid = ev["eventId"]

        # Right edge TYPE → right target id (semantic precision)
        assert _about_targets(sdk, eid, "aboutSubject") == [subj["id"]]
        assert _about_targets(sdk, eid, "aboutObject") == [obj["id"]]
        assert _about_targets(sdk, eid, "aboutPoint") == [point["id"]]
        assert _about_targets(sdk, eid, "aboutDocument") == [doc["id"]]

        # Decoys untouched — no cross-wiring, no name-collision stubs
        for rel, decoy in (("aboutSubject", decoy_subj["id"]),
                           ("aboutObject", decoy_obj["id"])):
            assert decoy not in _about_targets(sdk, eid, rel), \
                f"decoy {decoy} wired via {rel}"

        # Exactly the four intended about edges — nothing extra
        total = sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid})-[r]->() "
            "WHERE type(r) STARTS WITH 'about' RETURN count(r)",
            params={"eid": eid},
        ).result_set[0][0]
        assert total == 4

    def test_about_name_resolution_picks_right_object(self, sdk):
        """Name resolution (legacy _create_about_edges) must resolve to the
        semantically right entity — not a decoy sharing tokens."""
        sdk.create_entity("object", "Onboarding Flow", objectKind="workflow")
        sdk.create_entity("object", "Onboarding Billing", objectKind="component")
        ev = sdk.create_entity("event", "flow demo", eventKind="demo",
                               aboutObject="Onboarding Flow")["node"]
        targets = sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid})-[:aboutObject]->(o) RETURN o.name",
            params={"eid": ev["eventId"]},
        ).result_set
        assert [r[0] for r in targets] == ["Onboarding Flow"]

    def test_about_edges_target_id_not_name_prop(self, sdk):
        """The edge target is the node identity — no stringified about* props."""
        subj = sdk.create_entity("subject", "Precise Team", subjectKind="team")["node"]
        ev = sdk.create_entity("event", "precise demo", eventKind="demo",
                               aboutSubject=subj["id"])["node"]
        raw = sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN properties(e)",
            params={"eid": ev["eventId"]},
        ).result_set[0][0]
        assert "aboutSubject" not in raw
        assert "aboutObject" not in raw


# ── MCP surface (epic #888 W2 handlers) ─────────────────────────────

@pytest.fixture(autouse=True)
def _transport_context():
    """MCP tools require an initialized transport mode (#236 auth gate)."""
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


@pytest.mark.timeout(600)  # Epic #1647 (PR #1684 CI-fix): MCP _get_sdk connect + the reaper kill-wait under CI load exceed the default 300s (2× observed). The handlers themselves run in <2s locally — the timeout is CI-contention headroom.
class TestMcpHandlers:
    def test_tortoise_create_entity_refuses_retired_object_kind(self):
        from tortoise.mcp_server import tortoise_create_entity

        result = tortoise_create_entity("object", "Unspecified design", props={
            "objectKind": "product-strategy:architecture",
        })
        assert "node" not in result
        assert "Choose objectKind by its definition" in result["error"]
        assert "product-strategy:component" in result["error"]
        assert "product-strategy:interface" in result["error"]

    def test_tortoise_create_entity_and_update_and_delete(self):
        from tortoise.mcp_server import (  # noqa: I001
            tortoise_create_entity, tortoise_delete, tortoise_update,
        )
        r = tortoise_create_entity("object", "Mcp Entity",
                                   props={"objectKind": "component"})
        assert "error" not in r, r
        assert "node" in r and "nudges" in r
        nid = r["node"]["id"]
        u = tortoise_update(nid, props={"tier": "gold"})
        assert "error" not in u and u.get("tier") == "gold"
        # #9660 (owner ruling): delete is preview-then-confirm. The first call
        # returns a token and CHANGES NOTHING; only the second call, carrying
        # that token, destroys the node. The protocol's own depth lives in
        # tests/test_deletion_confirmation.py — here it is exercised end to end
        # through the real handlers, so the round-trip cannot silently regress
        # to "deleted on the first call" (the pre-#9660 contract this test used
        # to assert) rather than relaxed to `d.get("deleted") is not None`.
        d = tortoise_delete(nid)
        assert "error" not in d, d
        assert d.get("dry_run") is True, d
        assert d.get("deleted") is not True, d
        assert d.get("id") == nid, d
        token = d.get("confirmation")
        assert token, d
        confirmed = tortoise_delete(nid, confirmation=token)
        assert confirmed.get("deleted") is True and confirmed.get("id") == nid

    def test_tortoise_operator_action_mitigate_requires_reason(self):
        from tortoise.mcp_server import tortoise_operator_action
        r = tortoise_operator_action("mitigate", id="whatever")
        assert "error" in r and "reason" in r["error"]

    def test_tortoise_operator_action_annotate_requires_dims(self):
        from tortoise.mcp_server import tortoise_operator_action
        r = tortoise_operator_action("annotate", id="whatever", bias=0.1)
        assert "error" in r and "bias, precision" in r["error"]

    def test_tortoise_operator_action_unknown(self):
        from tortoise.mcp_server import tortoise_operator_action
        r = tortoise_operator_action("dream", id="x")
        assert "error" in r and "unknown action" in r["error"]

    def test_tortoise_supersede_transfer_edges_param(self):
        from tortoise.mcp_server import (  # noqa: I001
            tortoise_create_point, tortoise_supersede,
        )
        a = tortoise_create_point("statement", "mcp old claim zz", dedup=False)
        b = tortoise_create_point("statement", "mcp new claim zz", dedup=False)
        if "error" in a or "error" in b:
            pytest.skip("FalkorDB not available")
        r = tortoise_supersede(a["id"], b["id"], transfer_edges=False)
        assert "error" not in r and r["invalidated"] is True

    def test_tortoise_create_edge_returns_rich_dict(self):
        from tortoise.mcp_server import (  # noqa: I001
            tortoise_create_edge, tortoise_create_entity, tortoise_create_point,
        )
        p = tortoise_create_point("statement", "mcp edge claim")
        if "error" in p:
            pytest.skip("FalkorDB not available")
        obj = tortoise_create_entity("object", "Mcp Edge Object",
                                     props={"objectKind": "Object"})
        if "error" in obj:
            pytest.skip("FalkorDB not available")
        r = tortoise_create_edge(p["id"], obj["node"]["id"], "uses")
        assert "edge" in r and "created" in r and "nudges" in r
        assert r["created"] is True
        # #15674: `uses` is an alias of `access(read)`; the stored edge and the
        # receipt name the canonical predicate, not a competing `:uses` edge.
        assert r["edge"]["relation"] == "access"


@pytest.fixture
def factory_patched_sdk(sdk, monkeypatch):
    monkeypatch.setattr("tortoise.sdk.TortoiseSDK", lambda *a, **kw: sdk)
    return sdk


def test_effective_direction_with_sdk_factory(factory_patched_sdk):
    assert factory_patched_sdk._effective_direction("IMPL", None, "related") == "-"


def test_get_entity_echo_with_sdk_factory(factory_patched_sdk, monkeypatch):
    sdk = factory_patched_sdk
    value = [{"key": "written"}]
    monkeypatch.setattr(sdk._get_proj(), "_resolve_entity", lambda *a, **kw: [
        {"label": "Source", "properties": {"id": "source", "chunks": value}},
    ])
    assert sdk._get_entity("source", _echo_written={"chunks": [{"key": "written"}]})["chunks"] == value


def test_source_noop_with_sdk_factory(factory_patched_sdk):
    sdk = factory_patched_sdk
    assert sdk._source_payload_is_noop({"topics": ["topic"]}, {"topics": ["topic"]})
    assert sdk._same_journal_value({"topics": ["topic"]}, {"topics": ["topic"]})


def test_poll_retention_with_sdk_factory(factory_patched_sdk, monkeypatch):
    from unittest.mock import Mock

    from tortoise import event_store, monitoring

    sdk = factory_patched_sdk
    purge_expired = Mock()
    purge_overflow = Mock()
    monkeypatch.setattr(type(sdk), "_EVENT_PURGE_LAST", float("-inf"))
    monkeypatch.setattr(monitoring, "event_retention_interval", lambda: float("inf"))
    monkeypatch.setattr(event_store, "purge_expired", purge_expired)
    monkeypatch.setattr(event_store, "purge_overflow", purge_overflow)

    class DerivedSDK(type(sdk)):
        pass

    DerivedSDK.__new__(DerivedSDK)._maybe_purge_events(None)
    purge_expired.assert_called_once()
    assert sdk.poll_events()["events"] == []
    type(sdk)._maybe_purge_events(object(), None)
    purge_expired.assert_called_once()
    purge_overflow.assert_called_once()


def test_sdk_methods_do_not_reference_module_class_attributes():
    import ast
    from pathlib import Path

    class ExecutableAttributes(ast.NodeVisitor):
        def __init__(self):
            self.references = []

        def visit_AnnAssign(self, node):
            self.visit(node.target)
            if node.value is not None:
                self.visit(node.value)

        def visit_FunctionDef(self, node):
            for expression in (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults):
                if expression is not None:
                    self.visit(expression)
            for statement in node.body:
                self.visit(statement)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Attribute(self, node):
            if isinstance(node.value, ast.Name) and node.value.id == "TortoiseSDK":
                self.references.append((node.lineno, node.attr))
            self.generic_visit(node)

    source = Path(__file__).resolve().parents[1] / "tortoise" / "sdk.py"
    sdk_class = next(
        node for node in ast.parse(source.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef) and node.name == "TortoiseSDK"
    )
    visitor = ExecutableAttributes()
    for method in sdk_class.body:
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visitor.visit(method)
    assert visitor.references == []
