"""#10998 — S5 Job 2: an incomplete against-the-stored-graph check HOLDS the item.

§4.4's S5-Job-2 policy is fail-closed: *"An item whose duplicate / lifecycle /
contradiction check did not complete is `HOLD`, not committed."* Before #10998
the code was the inverse — `execute_embed` committed a model-emitted entity,
event or point on a `partial`/`unresolved` lookup and only recorded
`found: None` — and a `classify_consolidation` raise lost the whole S5 payload
(`extract_session_v2`'s fail-open S5 catch installed `payload: None`).

This file pins the landed mechanism:
  * `failure_policy.against_graph_armed` / `owed_but_unrun` and the producer
    facts (`search_graph`'s `searchable` and `query_results.derived`);
  * the ADD-arm hold in entities, events and points — zero Point, zero entity,
    zero operator edge written for a held item;
  * per-item holds when the classifier raises at the point loop or the mint
    pre-pass, rather than losing the batch;
  * `stats.held_against_graph` and the three-way `candidate_dispositions`
    (`committed`, `held`, `discarded` — never one "skipped" number);
  * the boundaries: no-graph/unembedded doors stay unarmed, an underived
    candidate still commits, and a held point/entity is not resurrected by the
    mint pass or a 422ing reference set.

Hermetic: `sdk=None`, hand-built embed/search dicts, and a scripted fake model
for the `extract_session_v2` arms. No DB, no network, no real model.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import dedup_service  # noqa: E402, RUF100
from tortoise import extractor_v2 as v2  # noqa: E402, RUF100
from tortoise import failure_policy as fp  # noqa: E402, RUF100

_LEGS = ("object", "subject", "event", "point")


def _key(leg: str, text: str) -> str:
    return v2._query_key(leg, v2._candidate_query_text(leg, text))


def _counts(keys: list[str]) -> dict[str, int]:
    out = {leg: 0 for leg in _LEGS}
    for key in keys:
        leg = key.split(":", 1)[0]
        out[leg] = out.get(leg, 0) + 1
    return out


def _armed_lookup(
    *,
    derived: list[str],
    ran: list[str] | None = None,
    failed: list[str] | None = None,
    degraded: bool = False,
    reason: str | None = None,
    entities: list[dict] | None = None,
    points: list[dict] | None = None,
    events: list[dict] | None = None,
) -> dict:
    """A search_graph-shaped lookup on a SEARCHABLE graph."""
    ran = list(ran or [])
    failed = list(failed or [])
    return {
        "mode": "real",
        "degraded": degraded,
        "reason": reason,
        "searchable": True,
        "entities": list(entities or []),
        "points": list(points or []),
        "events": list(events or []),
        "queries_run": len(ran),
        "query_coverage": {
            "derived": _counts(derived),
            "ran": _counts(ran),
            "failed": _counts(failed),
        },
        "query_results": {
            "derived": list(derived),
            "ran": ran,
            "failed": failed,
        },
    }


def _embed(**sections) -> dict:
    out = {
        "entities": [],
        "events": [],
        "points": [],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }
    out.update(sections)
    return out


def _held_against_graph(result: dict) -> list[dict]:
    return [r for r in result.get("held", [])
            if r.get("kind") == fp.HOLD_AGAINST_GRAPH]


class TestFailurePolicyHelpers:
    def test_armed_only_for_a_searchable_non_resolved_lookup(self):
        key = _key("point", "the budget is 40k")
        resolved = _armed_lookup(derived=[key], ran=[key])
        assert fp.against_graph_armed(resolved) == (False, "")
        assert fp.against_graph_armed(
            _armed_lookup(derived=[key], ran=[]))[0] is True
        # No graph / not searchable: no against-graph check can be owed.
        for search in ({}, None, {"mode": "real", "searchable": False,
                                  "degraded": True, "reason": "no graph client"}):
            assert fp.against_graph_armed(search)[0] is False, search

    def test_owed_but_unrun_asks_about_this_candidates_derived_key(self):
        k1, k2 = _key("point", "one claim"), _key("point", "two claims")
        search = _armed_lookup(derived=[k1, k2], ran=[k1])
        assert fp.owed_but_unrun(search, k1) is False
        assert fp.owed_but_unrun(search, k2) is True
        assert fp.owed_but_unrun(search, _key("point", "never derived")) is False
        # A foreign dict with no derived key list cannot establish "owed".
        assert fp.owed_but_unrun(
            {"query_results": {"ran": [k1], "failed": []}}, k2) is False


class TestProducerFacts:
    def test_search_graph_reports_searchable_and_derived_keys(self, monkeypatch):
        monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        # sdk=None on a URI-configured box must still be UNSEARCHABLE.
        assert v2.search_graph(None, {"points": [{"content": "a claim"}]}, "") \
            ["searchable"] is False

        class _SDK:
            calls = 0

        sdk = _SDK()
        monkeypatch.setattr(v2, "_fts_rows",
                            lambda sdk, leg, q, limit=3, session_id=None: [])

        def _boom(sdk, leg, q, limit=3, session_id=None):
            raise RuntimeError("connection reset")
        monkeypatch.setattr(v2, "_fts_rows", _boom)
        degraded = v2.search_graph(sdk, {"points": [{"content": "a claim"}]}, "")
        assert degraded["degraded"] is True
        assert degraded["searchable"] is True
        assert degraded["query_results"]["derived"], degraded["query_results"]
        assert degraded["query_results"]["ran"] == []
        assert fp.owed_but_unrun(
            degraded, _key("point", "a claim")) is True

    def test_a_swallowed_failure_keeps_the_derived_key_list(self, monkeypatch):
        monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
        monkeypatch.setattr(v2, "_is_searchable_backend",
                            lambda mode, sdk=None: True)
        monkeypatch.setattr(v2, "_enrich_point_priors", lambda sdk, rows: None)

        class _SDK:
            calls = 0

        sdk = _SDK()

        def _fts(_sdk, leg, q, limit=3, session_id=None):
            sdk.calls += 1
            if sdk.calls == 2:
                raise RuntimeError("blip")
            return []
        monkeypatch.setattr(v2, "_fts_rows", _fts)
        out = v2.search_graph(
            sdk, {"entities": [{"name": "ACME"}, {"name": "Initech"}]}, "",
            max_queries=10)
        assert out["degraded"] is False
        assert out["searchable"] is True
        assert fp.lookup_state(out) == fp.LOOKUP_PARTIAL
        assert set(out["query_results"]["derived"]) == {
            _key("object", "ACME"), _key("object", "Initech")}
        assert _key("object", "Initech") not in out["query_results"]["ran"]


class TestAgainstGraphHold:
    def test_H1_a_point_whose_derived_query_did_not_run_is_held(self):
        content = "the budget is 40k"
        key = _key("point", content)
        search = _armed_lookup(derived=[key], ran=[])
        result = v2.execute_embed(
            _embed(points=[{"content": content, "pointKind": "statement"}]),
            search, session_id="s1")
        assert result["payload"]["points"] == []
        assert result["payload"]["entities"] == []
        assert result["payload"]["operators"] == []
        held = _held_against_graph(result)
        assert len(held) == 1, result["held"]
        rec = held[0]
        assert rec["content"] == content
        assert rec["section"] == "points"
        assert "derived query did not run" in rec["reason"]
        assert result["stats"]["held_against_graph"] == 1
        assert any("HELD" in w and "not committed" in w
                   for w in result["warnings"]), result["warnings"]

    def test_H2_non_vacuity_one_ran_commits_one_owed_is_held(self):
        a, b = "the first claim is durable", "the second claim is owed"
        ka, kb = _key("point", a), _key("point", b)
        search = _armed_lookup(derived=[ka, kb], ran=[ka])
        assert fp.lookup_state(search) == fp.LOOKUP_PARTIAL
        result = v2.execute_embed(
            _embed(points=[
                {"content": a, "pointKind": "statement"},
                {"content": b, "pointKind": "statement"},
            ]), search, session_id="s1")
        assert [p["content"] for p in result["payload"]["points"]] == [a]
        held = _held_against_graph(result)
        assert [r["content"] for r in held] == [b]
        assert result["stats"]["held_against_graph"] == 1

    def test_H3_not_armed_without_evidence(self):
        content = "the budget is 40k"
        # The no-graph door: {} (and an explicitly unsearchable lookup) commits.
        for search in (
            {},
            {"mode": "real", "degraded": True, "reason": "no graph client",
             "searchable": False,
             "query_coverage": {"derived": {"point": 1},
                                "ran": {"point": 0}, "failed": {"point": 1}},
             "query_results": {"derived": [_key("point", content)],
                               "ran": [], "failed": []}},
        ):
            result = v2.execute_embed(
                _embed(points=[{"content": content,
                                "pointKind": "statement"}]),
                search, session_id="s1")
            assert [p["content"] for p in result["payload"]["points"]] == [content]
            assert result["held"] == []
            assert result["stats"]["held_against_graph"] == 0

    def test_H4_owed_is_not_merely_uncovered(self):
        content = "the underived claim still commits"
        sibling = "a sibling claim whose query is owed"
        # An ARMED lookup (searchable, partial) with an owed sibling but NO
        # derived query for this candidate (the foreign/underived shape): the
        # gate must be armed and still not hold it — only an OWED key is held.
        search = _armed_lookup(derived=[_key("point", sibling)], ran=[])
        assert fp.lookup_state(search) == fp.LOOKUP_PARTIAL
        assert fp.against_graph_armed(search)[0] is True
        embed = _embed(points=[{"content": content, "pointKind": "statement"}])
        result = v2.execute_embed(embed, search, session_id="s1")
        assert [p["content"] for p in result["payload"]["points"]] == [content]
        assert result["held"] == []
        assert result["stats"]["held_against_graph"] == 0
        report = v2._identity_report(search, embed)
        assert report["unresolved"]["points"] >= 1, report
        assert report["state"] == fp.LOOKUP_PARTIAL

    def test_H5_resolved_covered_run_holds_nothing(self):
        entity = {"name": "ACME Corp", "kind": "core:org"}
        event = {"content": "the team shipped v4"}
        point = {"content": "the budget is 40k", "pointKind": "statement"}
        embed = _embed(entities=[entity], events=[event], points=[point])
        derived = [
            _key("object", "ACME Corp"),
            _key("event", "the team shipped v4"),
            _key("point", "the budget is 40k"),
        ]
        search = _armed_lookup(derived=derived, ran=derived)
        assert fp.lookup_state(search) == fp.LOOKUP_RESOLVED
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["held"] == []
        assert result["payload"]["entities"] and result["payload"]["events"]
        assert result["payload"]["points"]
        assert result["stats"]["held_against_graph"] == 0

    def test_H6_held_items_emit_no_create_record_but_a_fold_does(self):
        entity = {"name": "Held Entity", "kind": "core:org"}
        point = {"content": "held claim", "pointKind": "statement"}
        embed = _embed(entities=[entity], points=[point])
        search = _armed_lookup(
            derived=[_key("object", "Held Entity"), _key("point", "held claim")],
            ran=[])
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["link_before_create"] == [], result["link_before_create"]
        assert not result["payload"]["entities"]
        assert not result["payload"]["points"]

        # Non-vacuity: a real NOOP fold still reports found: True.
        folded = v2.execute_embed(
            _embed(points=[{"content": "existing fact",
                            "pointKind": "statement"}]),
            _armed_lookup(
                derived=[_key("point", "existing fact")],
                ran=[_key("point", "existing fact")],
                points=[{"id": "pt_existing", "content": "existing fact",
                         "kind": "statement"}]),
            session_id="s1")
        recs = folded["link_before_create"]
        assert any(r["found"] is True and "duplicate of existing" in r["note"]
                   for r in recs), recs

    def test_H7_an_operator_naming_a_held_point_wires_nothing(self):
        content = "the budget is 40k"
        committed_content = "the launch ships in Q3"
        op = {"src": content, "dst": committed_content,
              "op_type": "IMPL"}
        search = _armed_lookup(
            derived=[_key("point", content),
                     _key("point", committed_content)],
            ran=[_key("point", committed_content)])
        result = v2.execute_embed(
            _embed(points=[
                {"content": content, "pointKind": "statement"},
                {"content": committed_content, "pointKind": "statement"},
            ], operators=[op]),
            search, session_id="s1")
        assert [p["content"] for p in result["payload"]["points"]] == [
            committed_content]
        assert result["payload"]["operators"] == []
        # The held endpoint and its edge are preserved in `held` (#2552/I2).
        held = _held_against_graph(result)
        assert [r["content"] for r in held] == [content], result["held"]
        assert held[0].get("operator", {}).get("op_type") == "IMPL"
        assert held[0]["operators"][0]["dst"] == committed_content

    def test_H11_a_held_points_supersedes_ref_is_named_not_silently_dropped(self):
        content = "the new decision replaces the old one"
        search = _armed_lookup(derived=[_key("point", content)], ran=[])
        result = v2.execute_embed(
            _embed(points=[{
                "content": content, "pointKind": "statement",
                "supersedes": "old-decision", "supersedes_kind": "explicit_reversal",
            }]), search, session_id="s1")
        assert result["payload"]["points"] == []
        assert result["supersessions"] == []
        assert any("supersedes='old-decision'" in w
                   and "against-graph hold" in w
                   for w in result["warnings"]), result["warnings"]

    def test_H12_a_held_entity_strips_the_slot_and_warns_while_point_commits(self):
        entity = {"name": "HeldOrg", "kind": "core:org"}
        point = {
            "content": "a committed claim about HeldOrg",
            "pointKind": "statement",
            "about_entities": ["HeldOrg"],
            "slots": {"subject": [{"name": "HeldOrg", "kind": "core:org"}]},
        }
        embed = _embed(entities=[entity], points=[point])
        search = _armed_lookup(
            derived=[_key("object", "HeldOrg"),
                     _key("point", point["content"])],
            ran=[_key("point", point["content"])])
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["payload"]["entities"] == []
        assert [p["content"] for p in result["payload"]["points"]] == [point["content"]]
        committed = result["payload"]["points"][0]
        assert committed.get("slots") is None
        assert "HeldOrg" not in (committed.get("about_entities") or [])
        assert any("removed from about_entities/slots" in w
                   or "held entity" in w
                   for w in result["warnings"]), result["warnings"]

    def test_H13_control_all_three_classes_commit_on_a_resolved_run(self):
        embed = _embed(
            entities=[{"name": "ACME Corp", "kind": "core:org"}],
            events=[{"content": "the team shipped v4"}],
            points=[{"content": "the budget is 40k", "pointKind": "statement"}])
        derived = [
            _key("object", "ACME Corp"),
            _key("event", "the team shipped v4"),
            _key("point", "the budget is 40k"),
        ]
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=derived), session_id="s1")
        assert result["held"] == []
        assert result["stats"]["entities"] == 1
        assert result["stats"]["events"] == 1
        assert result["stats"]["points"] == 1
        assert v2._candidate_dispositions(result)["held"] == {
            "identity": 0, "against_graph": 0}


class TestReviewRegressions:
    """Regressions surfaced by the fresh-context review on PR #18015."""

    @staticmethod
    def _derived_keys(embed: dict) -> list[str]:
        queries = v2._derive_queries(embed, "")
        return [k for leg, qs in queries.items() for q in qs
                if (k := v2._query_key(leg, q))]

    def test_an_over_cap_point_still_uses_its_derived_query_key(self):
        content = "start " + "a" * 900 + " " + "x" * 300 + " end"
        assert len(content) > 1000
        embed = _embed(points=[{"content": content, "pointKind": "statement"}])
        derived = self._derived_keys(embed)
        assert derived
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=[]), session_id="s1")
        assert result["payload"]["points"] == []
        assert len(_held_against_graph(result)) == 1, result["held"]
        assert result["stats"]["held_against_graph"] == 1

    def test_an_over_cap_event_still_uses_its_derived_query_key(self):
        content = "event start " + "b" * 900 + " " + "y" * 300 + " event end"
        assert len(content) > 1000
        embed = _embed(events=[{"content": content}])
        derived = self._derived_keys(embed)
        assert derived
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=[]), session_id="s1")
        assert result["payload"]["events"] == []
        assert len(_held_against_graph(result)) == 1, result["held"]
        assert result["stats"]["held_against_graph"] == 1

    def test_a_case_variant_subject_kind_checks_the_leg_that_was_derived(self):
        embed = _embed(entities=[{"name": "Beta Team", "kind": "core:Team"}])
        derived = self._derived_keys(embed)
        assert derived
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=[]), session_id="s1")
        assert result["payload"]["entities"] == []
        assert len(_held_against_graph(result)) == 1, result["held"]
        assert result["stats"]["held_against_graph"] == 1

    def test_an_owed_update_point_is_held_not_committed(self):
        content = "gym at 5pm"
        embed = _embed(points=[{
            "content": content, "pointKind": "statement",
            "about_entities": ["gym"]}])
        derived = self._derived_keys(embed)
        search = _armed_lookup(
            derived=derived, ran=[],
            points=[{"id": "pt_prior", "content": "gym at 6pm",
                     "kind": "statement"}])
        result = v2.execute_embed(
            embed, search, session_id="s1", session_date="2026-06-16")
        assert result["payload"]["points"] == []
        assert result["supersessions"] == []
        assert len(_held_against_graph(result)) == 1, result["held"]
        assert result["stats"]["held_against_graph"] == 1

    def test_a_resolved_update_still_commits(self):
        content = "gym at 5pm"
        embed = _embed(points=[{
            "content": content, "pointKind": "statement",
            "about_entities": ["gym"]}])
        derived = self._derived_keys(embed)
        result = v2.execute_embed(
            embed,
            _armed_lookup(
                derived=derived, ran=derived,
                points=[{"id": "pt_prior", "content": "gym at 6pm",
                         "kind": "statement"}]),
            session_id="s1", session_date="2026-06-16")
        assert len(result["payload"]["points"]) == 1
        assert result["payload"]["points"][0]["reason"] == "REVISES"
        assert result["held"] == []

    def test_a_held_retained_point_cannot_be_minted_from_its_raw_ref(
            self, monkeypatch):
        """A retention rewrite changes `content`, not what the operator names."""
        original = dedup_service.classify_consolidation

        def _raise_for_retained(point, priors, **kwargs):
            if "lease grace period" in str(point.get("content") or ""):
                raise RuntimeError("classifier exploded")
            return original(point, priors, **kwargs)

        monkeypatch.setattr(dedup_service, "classify_consolidation",
                            _raise_for_retained)
        raw_content = "the lease grace period is policy"
        quote = "the lease grace period is sized to thirty seconds"
        embed = _embed(
            points=[{"content": raw_content, "pointKind": "statement",
                     "quote": quote}],
            operators=[{"src": raw_content, "dst": "the lease grace period is policy",
                        "op_type": "IMPL"}])
        derived = self._derived_keys(embed)
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=derived), session_id="s1")
        assert result["payload"]["points"] == []
        assert result["payload"]["operators"] == []
        assert result["stats"]["operator_endpoints_minted"] == 0
        held = _held_against_graph(result)
        assert len(held) == 1, result["held"]
        assert held[0].get("operator", {}).get("src") == raw_content

    def test_a_same_named_committed_sibling_keeps_its_references(self):
        embed = _embed(
            entities=[
                {"name": "Shared", "kind": "core:project"},
                {"name": "Shared", "kind": "core:team"},
            ],
            points=[{
                "content": "a claim about Shared",
                "pointKind": "statement",
                "about_entities": ["Shared"],
                "slots": {"subject": [{"name": "Shared",
                                       "kind": "core:team"}]},
            }],
            operators=[{"src": "Shared", "dst": "a claim about Shared",
                        "op_type": "IMPL"}])
        derived = self._derived_keys(embed)
        ran = [k for k in derived if k.startswith("subject:")
               or k.startswith("point:")]
        result = v2.execute_embed(
            embed, _armed_lookup(derived=derived, ran=ran), session_id="s1")
        assert [e["name"] for e in result["payload"]["entities"]] == ["Shared"]
        assert len(_held_against_graph(result)) == 1, result["held"]
        committed = result["payload"]["points"][0]
        assert committed["about_entities"] == ["Shared"], committed
        assert committed.get("slots"), committed
        assert result["stats"]["held_entity_refs_stripped"] == 0
        assert result["stats"]["held_entity_operators_dropped"] == 0


    def test_a_case_variant_survivor_keeps_the_payload_layer1_valid(self):
        """A held name whose norm survives under another spelling must not 422."""
        from tortoise import commit_schema

        content = "the shared budget is 40k"
        embed = _embed(
            entities=[
                {"name": "shared", "kind": "core:project"},
                {"name": "Shared", "kind": "core:team"},
            ],
            points=[{
                "content": content, "pointKind": "statement",
                "about_entities": ["shared"],
                "slots": {"subject": [{"name": "shared",
                                       "kind": "core:project"}]},
            }],
        )
        derived = self._derived_keys(embed)
        # Only the object leg ("shared") is owed; the subject leg and the point
        # ran, so "Shared" and the point commit while "shared" is held.
        search = _armed_lookup(
            derived=derived,
            ran=[k for k in derived if not k.startswith("object:")])
        result = v2.execute_embed(embed, search, session_id="s1")
        assert [e["name"] for e in result["payload"]["entities"]] == ["Shared"]
        assert len(_held_against_graph(result)) == 1, result["held"]
        pt = result["payload"]["points"][0]
        assert pt["about_entities"] == ["Shared"]
        assert not (pt.get("slots") or {}).get("subject"), pt.get("slots")
        l1, _payload = commit_schema.validate_payload_dict(result["payload"])
        assert l1.ok is True, l1.errors

    def test_against_graph_hold_reports_its_own_persistence_cause(self):
        class _Store:
            def hold(self, *a, **k):
                return {"path": "<mem>"}

            def summary(self):
                return {"path": "<mem>", "total": 0,
                        "by_state": {}, "by_kind": {}}

        content = "the budget is 40k"
        search = _armed_lookup(derived=[_key("point", content)], ran=[])
        for store in (None, _Store()):
            result = v2.execute_embed(
                _embed(points=[{"content": content, "pointKind": "statement"}]),
                search, session_id="s1", hold_store=store)
            warn = [w for w in result["warnings"] if "S3 HOLD (#10997)" in w]
            assert len(warn) == 1, result["warnings"]
            assert "against-graph HOLD(s) are NOT persisted" in warn[0], warn[0]
            assert "no hold store was supplied" not in warn[0], warn[0]


class TestPerItemClassifierRaise:
    def test_H10_point_loop_raise_holds_only_that_candidate(self, monkeypatch):
        original = dedup_service.classify_consolidation

        def _raise_for_poison(point, priors, **kwargs):
            if str(point.get("content") or "") == "poison claim":
                raise RuntimeError("classifier exploded")
            return original(point, priors, **kwargs)

        monkeypatch.setattr(dedup_service, "classify_consolidation",
                            _raise_for_poison)
        embed = _embed(points=[
            {"content": "sibling claim", "pointKind": "statement"},
            {"content": "poison claim", "pointKind": "statement"},
        ])
        search = _armed_lookup(derived=[], ran=[])
        result = v2.execute_embed(embed, search, session_id="s1")
        assert [p["content"] for p in result["payload"]["points"]] == [
            "sibling claim"]
        held = _held_against_graph(result)
        assert [r["content"] for r in held] == ["poison claim"]
        assert "classifier exploded" in held[0]["reason"]

    def test_H10_mint_raise_holds_the_endpoint_and_its_edge(self, monkeypatch):
        original = dedup_service.classify_consolidation

        def _raise_for_poison(point, priors, **kwargs):
            if str(point.get("content") or "") == "poison endpoint":
                raise RuntimeError("mint classifier exploded")
            return original(point, priors, **kwargs)

        monkeypatch.setattr(dedup_service, "classify_consolidation",
                            _raise_for_poison)
        embed = _embed(
            points=[{"content": "sibling claim", "pointKind": "statement"}],
            operators=[{"src": "poison endpoint", "dst": "sibling claim",
                        "op_type": "IMPL"}])
        result = v2.execute_embed(embed, _armed_lookup(derived=[], ran=[]),
                                  session_id="s1")
        assert [p["content"] for p in result["payload"]["points"]] == [
            "sibling claim"]
        assert result["payload"]["operators"] == []
        held = _held_against_graph(result)
        assert [r["content"] for r in held] == ["poison endpoint"]
        assert "mint classifier exploded" in held[0]["reason"]
        assert held[0].get("operator", {}).get("op_type") == "IMPL"


class _FakeModel:
    """Enough of the adapter for a full `extract_session_v2` run, no network."""

    last_finish_reason = None

    def complete(self, *, system, user, max_tokens=None):
        self.last_finish_reason = "stop"
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        if "GAP REVIEWER" in system:
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": [], "chain_notes": [], '
                    '"link_before_create": []}')
        return ('{"entities": [{"name": "ACME Corp", "kind": "core:org", '
                '"lifecycle": "created"}], "events": [], "operators": [], '
                '"points": [{"content": "the budget is 40k", '
                '"pointKind": "statement"}], "chain_notes": [], '
                '"link_before_create": []}')


def _conv():
    return [{"role": "user", "content": "the budget is 40k"},
            {"role": "assistant", "content": "noted"}]


class TestCandidateDispositions:
    def test_H8_three_distinct_counts_and_off_path_discarded_is_None(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_VET", "0")
        monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
        monkeypatch.delenv("TORTOISE_S2_DECISION_SEAM", raising=False)
        off = v2.extract_session_v2(_FakeModel(), _conv(), session_id="off")
        disp = off["candidate_dispositions"]
        assert set(disp["committed"]) >= {"entities", "events", "points",
                                          "operators"}
        assert set(disp["held"]) == {"identity", "against_graph"}
        assert disp["discarded"] is None
        assert disp["discarded_source"] is None
        assert isinstance(disp["held"]["against_graph"], int)

    def test_H8_vet_on_path_reports_an_int_discarded(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_VET", raising=False)
        monkeypatch.delenv("TORTOISE_VALUE_GATE", raising=False)
        monkeypatch.delenv("TORTOISE_S2_DECISION_SEAM", raising=False)
        on = v2.extract_session_v2(_FakeModel(), _conv(), session_id="on")
        disp = on["candidate_dispositions"]
        assert isinstance(disp["discarded"], int)
        assert not isinstance(disp["discarded"], bool)
        assert disp["discarded_source"] == "vet.s2+union"

    def test_H9_census_is_present_on_both_exits(self, monkeypatch):
        empty = v2.extract_session_v2(_FakeModel(), [], session_id="empty")
        assert "candidate_dispositions" in empty
        assert empty["candidate_dispositions"]["committed"] == {
            "entities": 0, "events": 0, "points": 0, "operators": 0}
        assert empty["candidate_dispositions"]["held"] == {
            "identity": 0, "against_graph": 0}
        assert empty["candidate_dispositions"]["discarded"] is None

        def _boom(*a, **k):
            raise RuntimeError("S5 exploded")
        monkeypatch.setattr(v2, "execute_embed", _boom)
        failed = v2.extract_session_v2(_FakeModel(), _conv(), session_id="fail")
        assert failed["payload"] is None
        assert "candidate_dispositions" in failed
        assert failed["candidate_dispositions"]["committed"] == {
            "entities": 0, "events": 0, "points": 0, "operators": 0}

    def test_discarded_uses_applied_removals_and_is_None_if_either_is_absent(self):
        both = v2._candidate_dispositions({
            "vet": {"s2": {"stats": {"discarded": 99}, "applied_discards": 2,
                           "restored_from_prior": 0},
                    "union": {"stats": {"discarded": 99},
                              "applied_discards": 1,
                              "restored_from_prior": 1}}})
        # The verdict count (99) is ignored; a prior-pass removal that the
        # later pass restored is subtracted (2 + 1 - 1).
        assert both["discarded"] == 2
        assert both["discarded_source"] == "vet.s2+union"
        for vet in (
            {"s2": {"applied_discards": 2}, "union": {}},
            {"s2": {}, "union": {"applied_discards": 1}},
            {"s2": {}, "union": {}},
            {"s2": {"stats": {"discarded": 2}}, "union": {"applied_discards": 1}},
        ):
            missing = v2._candidate_dispositions({"vet": vet})
            assert missing["discarded"] is None, vet
            assert missing["discarded_source"] is None, vet

    def test_a_held_against_graph_candidate_is_reflected_in_the_census(self):
        content = "held census point"
        result = v2.execute_embed(
            _embed(points=[{"content": content, "pointKind": "statement"}]),
            _armed_lookup(derived=[_key("point", content)], ran=[]),
            session_id="s1")
        disp = v2._candidate_dispositions(result)
        assert disp["committed"]["points"] == 0
        assert disp["held"]["against_graph"] == 1
        assert disp["held"]["identity"] == 0
