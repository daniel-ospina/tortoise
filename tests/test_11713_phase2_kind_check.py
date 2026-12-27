"""#11713 — phase-2 ER kind compatibility and SDK classification registration.

The phase-2 proposal is checked against the VERDICT band (`entity_verdict`,
kind_conflict) and a cross-kind bind is HELD, never merged. The other half is
the write door: the extractor legitimately retains two same-name / different-
kind payload entries (Layer-1 identity is `(name, kind)`, #11235), but the SDK
must not register BOTH classifications on ONE node id — it must not pick the
type by payload order, nor reclassify an existing same-name node. A conflicting
classification is HELD and the existing node + the claim evidence survive.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path

import pytest

from tortoise import extractor_v2 as v2
from tortoise.sdk import TortoiseSDK

# ── phase-2 / resolver unit coverage ─────────────────────────────────────


def _says(payload: dict):
    return lambda *a, **kw: json.dumps(payload)


def test_phase2_cross_kind_proposal_is_held_not_bound(monkeypatch):
    """The parsed phase-2 suggestion (id or spelling target) is refused when
    its kind conflicts with the candidate's — never a cross-kind `map` entry."""
    existing = {"entities": [{"id": "o1", "name": "Acme", "kind": "core:organization"}],
                "degraded": False}
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Acme", "resolves_to": "o1"}], "new": []}))
    res = v2.resolve_entities(
        [{"name": "Acme", "kind": "core:naturalPerson"}], existing, model=object())
    assert res["map"] == {}, res
    assert res["kind_map"] == {}, res
    assert res["records"] == [], res
    assert res["warnings"], res
    assert len(res["held"]) == 1, res
    hold = res["held"][0]
    assert hold["kind"] == "core:naturalPerson"
    assert hold["reason"] == v2.HOLD_VETOED
    assert "kind_conflict" in hold["vetoes"]

    # The spelling target takes the same path, and the Object family too.
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Licence", "resolves_to": "Licence"}], "new": []}))
    res2 = v2.resolve_entities(
        [{"name": "Licence", "kind": "core:standard"}],
        {"entities": [{"id": "r1", "name": "Licence", "kind": "core:rule"}],
         "degraded": False},
        model=object())
    assert res2["map"] == {} and res2["kind_map"] == {} and res2["records"] == []
    assert res2["held"][0]["reason"] == v2.HOLD_VETOED
    assert "kind_conflict" in res2["held"][0]["vetoes"]
    assert res2["warnings"]


def test_phase2_same_kind_alias_still_resolves(monkeypatch):
    """A kind-correct alias resolution is never rejected by the kind check."""
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Acme", "resolves_to": "p1"}], "new": []}))
    res = v2.resolve_entities(
        [{"name": "Acme", "kind": "core:naturalPerson"}],
        {"entities": [{"id": "p1", "name": "Acme Holdings",
                       "kind": "core:naturalPerson"}], "degraded": False},
        model=object())
    assert res["map"]["Acme"] == {"id": "p1", "name": "Acme Holdings"}, res
    assert res["held"] == []
    assert res["records"][0]["mode"] == "llm"
    assert res["records"][0]["band"] == "merge"

    # A bare/namespaced spelling pair is ONE kind (the namespace is emission-time).
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Acme", "resolves_to": "o1"}], "new": []}))
    bare = v2.resolve_entities(
        [{"name": "Acme", "kind": "core:organization"}],
        {"entities": [{"id": "o1", "name": "Acme Corp",
                       "kind": "organization"}], "degraded": False},
        model=object())
    assert bare["map"]["Acme"]["id"] == "o1" and bare["held"] == [], bare


@pytest.mark.parametrize(
    "candidates",
    [
        [{"name": "Acme", "kind": "core:organization"},
         {"name": "Acme", "kind": "core:naturalPerson"}],
        [{"name": "Acme", "kind": "core:naturalPerson"},
         {"name": "Acme", "kind": "core:organization"}],
    ],
)
def test_mixed_homonym_holds_cross_kind_candidate_in_both_orders(
        candidates, monkeypatch):
    """A same-name pair of different kinds keeps the same-kind match and holds
    the other one — order-independent, with a warning and 0 cross-kind binds."""
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Acme", "resolves_to": "Acme"}], "new": []}))
    res = v2.resolve_entities(
        candidates,
        {"entities": [{"id": "o1", "name": "Acme",
                       "kind": "core:organization"}], "degraded": False},
        model=object())
    assert res["map"] == {}, res
    assert set(res["kind_map"]) == {("Acme", "core:organization")}, res
    assert res["kind_map"][("Acme", "core:organization")]["id"] == "o1"
    assert res["records"] and all(r["resolves_to"] == "o1" for r in res["records"])
    held = [h for h in res["held"] if h["kind"] == "core:naturalPerson"]
    assert len(held) == 1 and held[0]["reason"] == v2.HOLD_VETOED
    assert "kind_conflict" in held[0]["vetoes"]
    assert any("VETOED" in w and "kind_conflict" in w for w in res["warnings"])


def test_extractor_assembly_holds_cross_kind_homonym(monkeypatch):
    """Resolve -> assemble: the same-kind org survives in the payload and the
    cross-kind person is held, never emitted as a second entity."""
    existing = [{"id": "o1", "name": "Acme", "kind": "core:organization"}]
    search = {"entities": existing, "points": [], "events": [], "degraded": False}
    monkeypatch.setattr(v2, "_complete", _says({
        "resolutions": [{"name": "Acme", "resolves_to": "Acme"}], "new": []}))
    res = v2.resolve_entities(
        [{"name": "Acme", "kind": "core:organization"},
         {"name": "Acme", "kind": "core:naturalPerson"}],
        search, model=object())
    assert set(res["kind_map"]) == {("Acme", "core:organization")}, res
    out = v2.execute_embed(
        {
            "entities": [
                {"name": "Acme", "kind": "core:organization"},
                {"name": "Acme", "kind": "core:naturalPerson"},
            ],
            "points": [{
                "content": "Acme is an organization.",
                "pointKind": "statement", "about_entities": ["Acme"],
            }],
        },
        search, session_id="s-mixed-assembly",
        held_entity_keys={("Acme", "core:naturalPerson"): v2.HOLD_VETOED},
    )
    assert [(e["name"], e["kind"]) for e in out["payload"]["entities"]] == [
        ("Acme", "core:organization")]
    assert any(h.get("reason") == v2.HOLD_VETOED for h in out["held"])


# ── SDK write-door integration (real embedded graph) ─────────────────────


@pytest.fixture
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "kind.db"),
                    namespace="tortoise_test_11713_kind",
                    event_log_path=str(events / "events.jsonl"))
    yield s
    s.close()


def _uniq(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:10]}"


def _capture_with_payload(sdk, monkeypatch, entities, *, point_content=None):
    """Drive the SDK capture write path with a crafted extractor result."""
    import tortoise.extractor_v2 as ev2

    session_id = _uniq("sess")
    point = {
        "id": "pt_" + uuid.uuid4().hex + "0" * 32,
        "content": point_content or _uniq("claim about the entity"),
        "pointKind": "statement",
        "confidence": 0.9,
        "status": "live",
        "about_entities": [entities[0]["name"]] if entities else [],
    }
    fake_out = {
        "payload": {
            "schema_version": "1", "session_id": session_id,
            "entities": entities, "points": [point],
            "events": [], "operators": [], "sources": [],
            "summary": "", "story_arc": "",
        },
        "errors": [], "warnings": [], "stats": {},
        "held": [], "resolution_held": [],
        "error_census": {}, "minted_kinds": [], "chain_notes": [],
        "supersessions": [], "noops": [], "deletions": [], "merges": [],
        "relations": [], "admission": {}, "connection_dispatch": {},
        "relation_grounding": {},
        "search": {"entities": [], "points": [], "events": []},
        "link_before_create": [],
    }
    monkeypatch.setattr(ev2, "extract_session_v2", lambda *a, **kw: fake_out)

    class _Model:
        max_tokens = None
        provider = "mock"

    extracted, meta = sdk._extract_session_v2(
        [{"role": "user", "content": "entity mention"}], session_id,
        "2026-12-27T00:00:00Z", model_override=_Model())
    return extracted, meta, session_id


def _subject_rows(sdk, name):
    return sdk._get_proj().g.query(
        "MATCH (s:Subject {name:$n}) RETURN s.id, s.subjectKind",
        params={"n": name}).result_set


def test_capture_does_not_reclassify_existing_node_on_a_new_person(
        sdk, monkeypatch):
    """A person mention the resolver declared `new` must not overwrite the
    existing organization node's kind; the competing classification is held
    and the claim (evidence) is still written."""
    name = _uniq("Acme")
    org = sdk.create_entity("subject", name, subjectKind="core:organization")
    org_id = org["identity"]["id"]
    content = _uniq("Acme person claim")
    extracted, meta, sid = _capture_with_payload(
        sdk, monkeypatch,
        [{"name": name, "kind": "core:naturalPerson", "passes_frequency_gate": True}],
        point_content=content)
    rows = _subject_rows(sdk, name)
    assert len(rows) == 1 and rows[0][0] == org_id
    assert rows[0][1] == "core:organization"
    assert len(meta["held"]) == 1
    hold = meta["held"][0]
    assert hold["vetoes"] == ["kind_conflict"]
    assert hold["conflict"]["kind"] == "core:naturalPerson"
    assert hold["conflict"]["existing"][0]["kind"] == "core:organization"
    assert hold["session_ref"] == sid
    assert any("HELD" in str(w) and "conflict" in str(w)
               for w in meta["warnings"])
    assert meta["stats"]["held_entities"] >= 1
    assert meta["stats"]["held_reasons"].get("vetoed", 0) >= 1
    assert meta["error_census"].get("entity_identity_held", 0) >= 1
    assert extracted and extracted[0]["text"] == content


def test_capture_holds_two_same_name_classifications_order_independently(
        sdk, monkeypatch):
    """With no prior node, two kinds for one spelling are HELD for every
    member — the surviving identity does not depend on payload order."""
    for order in (
        ["core:organization", "core:naturalPerson"],
        ["core:naturalPerson", "core:organization"],
    ):
        name = _uniq("Homonym")
        entities = [
            {"name": name, "kind": k, "passes_frequency_gate": True}
            for k in order
        ]
        extracted, meta, sid = _capture_with_payload(sdk, monkeypatch, entities)
        assert _subject_rows(sdk, name) == []
        holds = [h for h in meta["held"]
                 if h.get("ref") == name and h.get("vetoes") == ["kind_conflict"]]
        assert len(holds) == 2, meta["held"]
        assert {h["conflict"]["kind"] for h in holds} == set(order)
        assert all(h["session_ref"] == sid for h in holds)
        assert extracted, "evidence is preserved even when the entity is held"


def test_capture_keeps_distinct_person_name_as_separate_node(sdk, monkeypatch):
    org_name, person_name = _uniq("Org"), _uniq("Person")
    sdk.create_entity("subject", org_name, subjectKind="core:organization")
    _capture_with_payload(
        sdk, monkeypatch,
        [{"name": person_name, "kind": "core:naturalPerson",
          "passes_frequency_gate": True}])
    assert _subject_rows(sdk, org_name)[0][1] == "core:organization"
    person = _subject_rows(sdk, person_name)
    assert len(person) == 1 and person[0][1] == "core:naturalPerson"


def test_explicit_reclassification_through_create_entity_is_preserved(sdk):
    """#9572: the guard belongs to the CAPTURE classification path; an explicit
    caller-supplied kind on the identity door still updates the stored kind."""
    name = _uniq("Reclass")
    first = sdk.create_entity("subject", name, subjectKind="core:organization")
    second = sdk.create_entity("subject", name, subjectKind="core:naturalPerson")
    assert first["identity"]["id"] == second["identity"]["id"]
    assert second["node"]["subjectKind"] == "core:naturalPerson"


def test_kind_conflict_holds_unions_spellings_across_payload_orders(sdk):
    """A legacy raw-name holder must be found whichever spelling is first."""
    from tortoise.entity_identity import kind_conflict_holds

    name = _uniq("Legacy")
    upper = name.upper()
    g = sdk._get_proj().g
    g.query(
        "MERGE (s:Subject {id:$id}) SET s.name=$n, "
        "s.subjectKind='core:organization'",
        params={"id": uuid.uuid4().hex[:10], "n": upper})
    refs = [
        {"name": name, "kind": "core:naturalPerson", "label": "Subject"},
        {"name": upper, "kind": "core:naturalPerson", "label": "Subject"},
    ]
    fwd = kind_conflict_holds(g, refs)
    rev = kind_conflict_holds(g, list(reversed(refs)))
    assert set(fwd) == {0, 1}, fwd
    assert set(rev) == {0, 1}, rev


def test_kind_conflict_holds_matches_the_writer_survivor_vocabulary(sdk):
    """A live carrier hopping to a survivor is compared with the ENTITY
    terminal vocabulary the writer's merge-collapse uses: `outdated` is live
    there, `superseded` is terminal."""
    from tortoise.entity_identity import kind_conflict_holds

    g = sdk._get_proj().g
    for status, should_conflict in (("outdated", True), ("superseded", False)):
        name = _uniq(f"Hop{status}")
        surv_id = uuid.uuid4().hex[:10]
        g.query(
            "MERGE (n:Subject {id:$id}) SET n.name=$n, "
            "n.subjectKind='core:naturalPerson', n.status=$st",
            params={"id": surv_id, "n": name, "st": status})
        g.query(
            "MERGE (c:Subject {id:$id}) SET c.name=$n, "
            "c.subjectKind='core:naturalPerson', c.resolved_from=$rf",
            params={"id": uuid.uuid4().hex[:10], "n": name, "rf": surv_id})
        holds = kind_conflict_holds(g, [{
            "name": name, "kind": "core:organization", "label": "Subject"}])
        assert bool(holds) is should_conflict, (status, holds)


def test_kind_conflict_holds_unstated_payload_kind_cannot_overwrite(sdk):
    """A payload `other` must not overwrite a specific stored/sibling kind and
    must not make the specific one's survival depend on payload order."""
    from tortoise.entity_identity import kind_conflict_holds

    g = sdk._get_proj().g
    name = _uniq("Unstated")
    refs = [
        {"name": name, "kind": "core:standard", "label": "Object"},
        {"name": name, "kind": "other", "label": "Object"},
    ]
    fwd = kind_conflict_holds(g, refs)
    rev = kind_conflict_holds(g, list(reversed(refs)))
    assert set(fwd) == {1}, fwd
    assert set(rev) == {0}, rev
    # An existing specific holder is protected from a payload `other`.
    g.query(
        "MERGE (o:Object {id:$id}) SET o.name=$n, o.objectKind='core:standard'",
        params={"id": uuid.uuid4().hex[:10], "n": name})
    assert 0 in kind_conflict_holds(g, [
        {"name": name, "kind": "other", "label": "Object"}])


def test_early_capture_receipts_carry_held_keys(sdk):
    for conversation, session_id in (([[{"role": "user", "content": "x"}]], "   "),
                                     ([], "s-empty")):
        receipt = sdk._capture_session(conversation, session_id=session_id)
        assert "held" in receipt and "resolution_held" in receipt, receipt


# ── hosted commit write path (same shared guard) ─────────────────────────


def test_hosted_commit_holds_kind_conflict_without_reclassifying():
    import tortoise.hosted_api as ha_mod
    from tests._http_fixtures import patched_tortoise_sdk
    from tests._verdict import verdict_client
    from tests.test_commit_endpoint import _finalize, _raw_payload, _team_sdk
    from tortoise.hosted_api import app, get_current_org

    name = _uniq("Hosted")
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "test.db")
        app.dependency_overrides[get_current_org] = lambda: {
            "org_id": "team-001", "key_id": "test-key-001",
            "legacy_full_access": True, "tier": "free",
            "max_users": 1, "max_graphs": 1, "max_points": 10000,
            "max_api_keys": 2, "max_sessions": None,
        }
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (t:Team {id:'team-001'})")
            sdk = _team_sdk()
            existing = sdk.create_entity(
                "subject", name, subjectKind="core:organization")
            raw = _raw_payload(
                1,
                entities=[{"name": name, "kind": "core:naturalPerson",
                           "passes_frequency_gate": True}],
                points=[{
                    "id": "pt_" + "1" * 64,
                    "content": f"claim about {name}",
                    "pointKind": "statement", "reason": "NEW",
                    "confidence": 0.9, "c_cal": 0.8,
                    "about_entities": [name], "source_ref": "session.md",
                    "quote": "", "status": "live",
                }],
            )
            r = tc.post("/v1/sessions/commit", json=_finalize(raw))
            assert r.status_code == 200, r.text
            body = r.json()
            assert any(
                isinstance(w, dict) and w.get("code") == "entity_kind_conflict_held"
                for w in body.get("warnings", [])), body.get("warnings")
            # The held entity is never written, so it must not be counted as a
            # created node (only the one point was created).
            assert body["nodes_created"] == 1, body
            sess_rows = sdk._get_proj().g.query(
                "MATCH (s:Session {id:$sid}) RETURN s.value_nodes_created",
                params={"sid": raw["session_id"]}).result_set
            assert sess_rows and int(sess_rows[0][0]) == 1, sess_rows
            rows = sdk._get_proj().g.query(
                "MATCH (s:Subject {name:$n}) RETURN s.id, s.subjectKind",
                params={"n": name}).result_set
            assert rows == [[existing["identity"]["id"], "core:organization"]], rows
