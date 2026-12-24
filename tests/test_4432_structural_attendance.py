"""#4432 structural attendance slice — ``Subject -[:participatesIn]-> Event``.

The shared offline fixture's confirmed-attendance cases supply an explicit
``participatesIn`` relation naming a meeting that lives in ``events[]``. Before
this slice that relation was dropped (the endpoint resolver only accepted
``entities[]``), and even an entity-resolved relation had no Event id to point
at. These tests cover both v2 paths (session and document), the typed endpoint
resolution, replay, ambiguity, and the negative controls: slots/subject/mentions
never become attendance, and invitation/disputed cases keep their sourced
points and warnings with no participation edge.

Runs offline over embedded test graphs only (no model key, no hosted graph).
"""
from __future__ import annotations

import json

import pytest

from tortoise.extractor_v2 import _assemble_relations
from tortoise.sdk import TortoiseSDK


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    for key in (
        "TORTOISE_DB_URI",
        "TORTOISE_API_URL",
        "TORTOISE_CLASSIFY_LATER",
        "TORTOISE_S2_DECISION_SEAM",
        "TORTOISE_REFERENTIALITY",
        "TORTOISE_EXTRACTOR_PROMPT",
        "TORTOISE_DOCUMENT_FINGERPRINT",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TORTOISE_TEST_MODE", "1")
    monkeypatch.setenv("TORTOISE_TEST_CARVE_OUT", "1")
    monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
    monkeypatch.setenv("TORTOISE_FAST_ATEXIT", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "0")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_JEV", "0")


class FixtureModel:
    """Deterministic S1/S2/S4 responses; no provider key or network call."""

    last_prompt_tokens = 0
    last_completion_tokens = 0

    def __init__(self, s2: dict, story: str):
        self.s2 = s2
        self.story = story

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        if "STORY SUMMARIZER" in system:
            return self.story
        if "GRAPH MAPPER" in system:
            return json.dumps(self.s2)
        if "GAP REVIEWER" in system:
            return json.dumps({
                "entities": [], "events": [], "points": [], "operators": [],
                "chain_notes": [], "link_before_create": [],
            })
        raise AssertionError(f"unexpected prompt: {system[:80]}")


def _person(name: str) -> dict:
    return {"name": name, "kind": "core:naturalPerson",
            "lifecycle": "created", "supersedes": None, "note": None}


def _confirmed_s2(person: str, meeting: str, text: str, *,
                  duplicate_point: bool) -> dict:
    ev = {
        "content": meeting, "eventKind": "core:meeting",
        "about_entities": [person], "startedAt": "2026-12-10",
        "slots": {"subject": [{"name": person, "kind": "core:naturalPerson",
                               "confidence": 0.9}]},
    }
    points = []
    if duplicate_point:
        points.append({
            "content": f"{person} attended {meeting}",
            "pointKind": "statement",
            "about_entities": [person],
            "quote": text,
        })
    return {
        "entities": [_person(person)],
        "events": [ev],
        "points": points,
        "relations": [{"src": person, "dst": meeting,
                       "predicate": "participatesIn"}],
        "operators": [], "chain_notes": [], "link_before_create": [],
    }


def _invitation_s2(person: str, meeting: str, text: str, *,
                   slots: bool) -> dict:
    ev = {
        "content": meeting, "eventKind": "core:meeting",
        "about_entities": [person], "startedAt": "2026-12-10",
    }
    if slots:
        ev["slots"] = {"subject": [{"name": person,
                                    "kind": "core:naturalPerson",
                                    "confidence": 0.8}]}
    return {
        "entities": [_person(person)],
        "events": [ev],
        "points": [{
            "content": text.rstrip("."), "pointKind": "statement",
            "about_entities": [person], "quote": text,
        }],
        "relations": [], "operators": [], "chain_notes": [],
        "link_before_create": [],
    }


def _dispute_s2(person: str, meeting: str, text: str,
                assert_text: str, counter_text: str) -> dict:
    return {
        "entities": [_person(person)],
        "events": [{
            "content": meeting, "eventKind": "core:meeting",
            "about_entities": [person], "startedAt": "2026-12-10",
            "slots": {"subject": [{"name": person,
                                   "kind": "core:naturalPerson",
                                   "confidence": 0.5}]},
        }],
        "points": [
            {"content": assert_text, "pointKind": "statement",
             "about_entities": [person], "quote": text},
            {"content": counter_text, "pointKind": "statement",
             "about_entities": [person], "quote": text},
        ],
        "operators": [{"src": counter_text, "dst": assert_text,
                       "op_type": "NAND"}],
        "relations": [], "chain_notes": [], "link_before_create": [],
    }


ATT1 = "Priya attended the Launch Review A1 on 2026-12-10."
ATT2 = "Marco joined Pricing Sync A2 on 2026-12-11 and presented the pilot results."
ATT3 = ("Elena was present at Board Meeting A3 on 2026-12-12; "
        "the minutes record her vote.")
INV1 = "Nadia was invited to Launch Review I1 on 2026-12-10 but has not responded."
INV2 = ("Tariq received a calendar invitation for Pricing Sync I2 on 2026-12-11; "
        "he has not accepted.")
INV3 = ("Leila is on the invite list for Board Meeting I3 on 2026-12-12; "
        "the minutes do not record her attendance.")
DIS1 = ("Sofia says she attended Launch Review D1 on 2026-12-10, "
        "but the minutes say she was absent.")
DIS2 = ("The host says Daniel attended Pricing Sync D2, "
        "but Daniel says he did not attend it.")
DIS3 = ("Maya's calendar shows Board Meeting D3 on 2026-12-12, "
        "but the minutes say she was absent and Maya disputes the record.")


def _cases() -> list[dict]:
    return [
        {"id": "ATT-1", "text": ATT1,
         "s2": _confirmed_s2("Priya", "Launch Review A1", ATT1,
                             duplicate_point=True),
         "edge": ("Priya", "Launch Review A1"),
         "quotes": [("Priya attended Launch Review A1", ATT1)]},
        {"id": "ATT-2", "text": ATT2,
         "s2": _confirmed_s2("Marco", "Pricing Sync A2", ATT2,
                             duplicate_point=False),
         "edge": ("Marco", "Pricing Sync A2"),
         "quotes": []},
        {"id": "ATT-3", "text": ATT3,
         "s2": _confirmed_s2("Elena", "Board Meeting A3", ATT3,
                             duplicate_point=True),
         "edge": ("Elena", "Board Meeting A3"),
         "quotes": [("Elena attended Board Meeting A3", ATT3)]},
        {"id": "INV-1", "text": INV1,
         "s2": _invitation_s2("Nadia", "Launch Review I1", INV1, slots=True),
         "edge": None,
         "quotes": [(INV1.rstrip("."), INV1)]},
        {"id": "INV-2", "text": INV2,
         "s2": _invitation_s2("Tariq", "Pricing Sync I2", INV2, slots=True),
         "edge": None,
         "quotes": [(INV2.rstrip("."), INV2)]},
        {"id": "INV-3", "text": INV3,
         "s2": _invitation_s2("Leila", "Board Meeting I3", INV3, slots=False),
         "edge": None,
         "quotes": [(INV3.rstrip("."), INV3)]},
        {"id": "DIS-1", "text": DIS1,
         "s2": _dispute_s2(
             "Sofia", "Launch Review D1", DIS1,
             "Sofia attended Launch Review D1",
             "The minutes say Sofia was absent from Launch Review D1"),
         "edge": None,
         "quotes": [
             ("Sofia attended Launch Review D1", DIS1),
             ("The minutes say Sofia was absent from Launch Review D1", DIS1),
         ]},
        {"id": "DIS-2", "text": DIS2,
         "s2": _dispute_s2(
             "Daniel", "Pricing Sync D2", DIS2,
             "Daniel attended Pricing Sync D2",
             "Daniel says he did not attend Pricing Sync D2"),
         "edge": None,
         "quotes": [
             ("Daniel attended Pricing Sync D2", DIS2),
             ("Daniel says he did not attend Pricing Sync D2", DIS2),
         ]},
        {"id": "DIS-3", "text": DIS3,
         "s2": _dispute_s2(
             "Maya", "Board Meeting D3", DIS3,
             "Maya attended Board Meeting D3",
             "The minutes say Maya was absent from Board Meeting D3"),
         "edge": None,
         "quotes": [
             ("Maya attended Board Meeting D3", DIS3),
             ("The minutes say Maya was absent from Board Meeting D3", DIS3),
         ]},
    ]


def _snapshot(proj) -> dict:
    q = proj.g.ro_query
    return {
        "participatesIn": sorted(
            tuple(row) for row in q(
                "MATCH (s:Subject)-[r:participatesIn]->(e:Event) "
                "RETURN s.id, s.name, e.id, coalesce(e.eventId,e.id), e.content"
            ).result_set),
        "performs": q(
            "MATCH (:Subject)-[r:performs]->(:Event) RETURN count(r)"
        ).result_set[0][0],
        "objects": q(
            "MATCH (o:Object) RETURN count(o)"
        ).result_set[0][0],
        "events": sorted(
            tuple(row) for row in q(
                "MATCH (e:Event) RETURN e.id, coalesce(e.eventId,e.id), "
                "e.eventKind, e.content"
            ).result_set),
        "subjects": sorted(
            tuple(row) for row in q(
                "MATCH (s:Subject) RETURN s.id, s.name, s.subjectKind"
            ).result_set),
        "points": sorted(
            tuple(row) for row in q(
                "MATCH (p:Point) RETURN p.id, p.content, p.quote, p.pointKind"
            ).result_set),
    }


def _extract(sdk: TortoiseSDK, case: dict, mode: str) -> tuple[list, dict]:
    kwargs = {} if mode == "session" else {
        "extract_mode": "document", "piece_chars": 2500}
    return sdk._extract_session_v2(
        [{"role": "user", "content": case["text"]}],
        f"test-4432-{case['id']}-{mode}",
        "2026-12-10T00:00:00Z",
        model_override=FixtureModel(case["s2"], case["text"]),
        **kwargs,
    )


@pytest.mark.parametrize("mode", ["session", "document"])
def test_confirmed_attendance_persists_and_replays_in_both_v2_modes(
        tmp_path, mode):
    tmp_path.mkdir(exist_ok=True)
    db = str(tmp_path / f"attendance-{mode}.db")
    journal = str(tmp_path / f"attendance-{mode}.jsonl")
    namespace = f"test_4432_attendance_{mode}"

    cases = _cases()
    # Exercise both orientations for Subject subtypes outside the core list.
    for person, kind, reverse in (
        ("Dana", "product-strategy:customer", False),
        ("Len", "product-strategy:competitor", True),
    ):
        meeting = f"Workshop with {person}"
        text = f"{person} attended {meeting}."
        s2 = _confirmed_s2(person, meeting, text, duplicate_point=False)
        s2["entities"][0]["kind"] = kind
        s2["events"][0].pop("slots")
        if reverse:
            s2["relations"][0].update(src=meeting, dst=person)
        cases.append({"id": person, "s2": s2, "text": text,
                      "edge": (person, meeting), "quotes": []})
    warnings_by_case: dict[str, list[str]] = {}
    sdk = TortoiseSDK(db, namespace=namespace, event_log_path=journal)
    try:
        sdk._test_guard()
        for case in cases:
            _extracted, meta = _extract(sdk, case, mode)
            assert meta["errors"] == [], (case["id"], meta["errors"])
            warnings_by_case[case["id"]] = list(meta.get("warnings") or [])
        live = _snapshot(sdk._get_proj())
    finally:
        sdk.close()

    edges = {(name, content) for _sid, name, _eid, _evid, content
             in live["participatesIn"]}
    expected_edges = {c["edge"] for c in cases if c["edge"] is not None}
    assert edges == expected_edges, live["participatesIn"]
    assert len(live["participatesIn"]) == len(expected_edges), (
        "a duplicate participation edge was written")
    assert live["performs"] == 0, (
        "attendance leaked into the performer edge; slots/subject must not "
        "populate attendance")
    assert live["objects"] == 0, (
        "the meeting was duplicated as an Object instead of resolving to its "
        "Event node")
    assert len(live["events"]) == len(cases), live["events"]

    expected_quotes = sorted(
        (content, quote)
        for case in cases
        for content, quote in case["quotes"]
    )
    actual_quotes = sorted((content, quote)
                           for _pid, content, quote, _kind in live["points"])
    assert actual_quotes == expected_quotes
    assert all(kind == "statement"
               for _pid, _content, _quote, kind in live["points"])

    # Positive cases keep a clean relation warning channel; negative cases
    # retain their existing sourced warnings/quotes and write NO attendance.
    for case in cases:
        cw = warnings_by_case[case["id"]]
        if case["edge"] is not None:
            assert not any("does not resolve" in w for w in cw), (case["id"], cw)
            assert not any("connections_incomplete" in w for w in cw), (
                case["id"], cw)
            assert not any("participatesIn endpoint" in w for w in cw), (
                case["id"], cw)
    assert any("LLM extraction produced no points" in w
               for w in warnings_by_case["ATT-2"])
    assert any("NAND refused by the cross-arm veto" in w
               for w in warnings_by_case["DIS-1"]), warnings_by_case["DIS-1"]

    # Fresh reader before replay.
    sdk2 = TortoiseSDK(db, namespace=namespace, event_log_path=journal)
    try:
        sdk2._test_guard()
        fresh_before = _snapshot(sdk2._get_proj())
        assert fresh_before == live
        sdk2._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        replayed = _snapshot(sdk2._get_proj())
        assert replayed == live
    finally:
        sdk2.close()

    # Fresh reader after replay.
    sdk3 = TortoiseSDK(db, namespace=namespace, event_log_path=journal)
    try:
        sdk3._test_guard()
        assert _snapshot(sdk3._get_proj()) == live
    finally:
        sdk3.close()


@pytest.mark.parametrize("mode", ["session", "document"])
@pytest.mark.parametrize("duplicate_entity", [False, True])
def test_ambiguous_meeting_endpoints_are_refused_not_guessed(
        tmp_path, mode, duplicate_entity):
    """Two emitted meetings whose names fold to the same reference are ambiguous.

    ``Straße Review`` and ``STRASSE Review`` are distinct under the extractor's
    ``_norm`` (lower + whitespace) so both events survive, but they share a
    casefold match for ``straße review``.  The relation is dropped with an
    ambiguity warning and no edge/object/point is minted.
    """
    db = str(tmp_path / f"ambiguous-{mode}.db")
    journal = str(tmp_path / f"ambiguous-{mode}.jsonl")
    namespace = f"test_4432_ambiguous_{mode}"
    s2 = {
        "entities": [_person("Priya")],
        "events": [
            {"content": "Straße Review", "eventKind": "core:meeting",
             "about_entities": ["Priya"], "startedAt": "2026-12-10"},
            {"content": "STRASSE Review", "eventKind": "core:meeting",
             "about_entities": ["Priya"], "startedAt": "2026-12-11"},
        ],
        "points": [],
        "relations": [{"src": "Priya", "dst": "straße review",
                       "predicate": "participatesIn"}],
        "operators": [], "chain_notes": [], "link_before_create": [],
    }
    text = "Priya attended one of the reviews."
    if duplicate_entity:
        s2["entities"].append({
            "name": "strasse review", "kind": "core:meeting", "lifecycle": "created",
            "supersedes": None, "note": None,
        })
        text += " The calendar also calls it strasse review."
    case = {"id": "AMB-1", "text": text, "s2": s2}
    sdk = TortoiseSDK(db, namespace=namespace, event_log_path=journal)
    try:
        sdk._test_guard()
        _extracted, meta = _extract(sdk, case, mode)
        snap = _snapshot(sdk._get_proj())
        assert meta["errors"] == []
        assert snap["participatesIn"] == []
        assert snap["performs"] == 0
        assert snap["objects"] == 0
        assert snap["points"] == []
        assert sorted(e[3] for e in snap["events"]) == [
            "STRASSE Review", "Straße Review"]
        assert any(
            "participatesIn endpoint" in w and "ambiguous" in w
            and "NOT guessed" in w
            for w in meta.get("warnings") or []), meta.get("warnings")
        if duplicate_entity:
            assert any("not duplicated as an Object" in w
                       for w in meta["warnings"]), meta["warnings"]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _snapshot(sdk._get_proj()) == snap
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
@pytest.mark.parametrize("meeting, spelling", [
    ("Launch Review A1", "Launch Review A1"),
    ("Launch Review A1", "launch   review a1"),
    ("Straße Review", "STRASSE REVIEW"),
])
def test_duplicate_meeting_entity_collapses_to_the_emitted_event(
        tmp_path, mode, meeting, spelling):
    """A model that also puts the meeting in entities[] must not duplicate it."""
    db = str(tmp_path / f"dup-meeting-{mode}.db")
    journal = str(tmp_path / f"dup-meeting-{mode}.jsonl")
    namespace = f"test_4432_dup_meeting_{mode}"
    text = ATT1.replace("Launch Review A1", meeting)
    s2 = _confirmed_s2("Priya", meeting, text, duplicate_point=True)
    s2["entities"].append({
        "name": spelling, "kind": "core:meeting",
        "lifecycle": "created", "supersedes": None, "note": None,
    })
    case = {"id": "ATT-1-DUP", "text": text, "s2": s2}
    sdk = TortoiseSDK(db, namespace=namespace, event_log_path=journal)
    try:
        sdk._test_guard()
        _extracted, meta = _extract(sdk, case, mode)
        snap = _snapshot(sdk._get_proj())
        assert meta["errors"] == []
        assert len(snap["events"]) == 1
        assert snap["objects"] == 0
        assert len(snap["participatesIn"]) == 1
        assert snap["participatesIn"][0][1] == "Priya"
        assert snap["participatesIn"][0][3].startswith("ev_")
        assert snap["participatesIn"][0][4] == meeting
        assert len(snap["points"]) == 1
        assert snap["points"][0][1] == f"Priya attended {meeting}"
        assert snap["points"][0][2] == text
        assert any("not duplicated as an Object" in w
                   for w in meta.get("warnings") or []), meta.get("warnings")
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _snapshot(sdk._get_proj()) == snap
    finally:
        sdk.close()


def test_event_source_relation_is_oriented_to_subject_to_event():
    """A relation stated Event -> Subject still lands Subject -> Event."""
    warnings: list[str] = []
    kept, dropped = _assemble_relations(
        {"relations": [{"src": "Launch Review",
                        "dst": "Priya",
                        "predicate": "participatesIn"}]},
        [{"name": "Priya", "kind": "core:naturalPerson"}],
        warnings,
        payload_events=[{
            "id": "ev-test", "content": "Launch Review",
            "eventKind": "core:meeting",
        }],
    )
    assert dropped == 0, warnings
    assert [(r["src"], r["predicate"], r["dst"]) for r in kept] == [
        ("Priya", "participatesIn", "Launch Review")]


def test_duplicate_event_entries_for_one_name_are_refused_as_ambiguous():
    warnings: list[str] = []
    kept, dropped = _assemble_relations(
        {"relations": [{"src": "Priya", "dst": "Launch Review",
                        "predicate": "participatesIn"}]},
        [{"name": "Priya", "kind": "core:naturalPerson"}],
        warnings,
        payload_events=[
            {"id": "ev-1", "content": "Launch Review",
             "eventKind": "core:meeting"},
            {"id": "ev-2", "content": "Launch Review",
             "eventKind": "core:meeting"},
        ],
    )
    assert kept == [] and dropped == 1
    assert any("ambiguous" in w for w in warnings), warnings


@pytest.mark.parametrize("mode", ["session", "document"])
def test_stored_entity_and_meeting_sharing_a_name_keep_distinct_ids(
        tmp_path, mode, monkeypatch):
    from tortoise import extractor_v2

    sdk = TortoiseSDK(str(tmp_path / "collision.db"),
                      namespace=f"test_4432_same_name_{mode}")
    try:
        name = "Launch Review A1"
        product = sdk._create_object(name, "product-strategy:product")["id"]
        # Store-only lookups must not displace the emitted feature of the same
        # name. Use a separate layer so both identities exist in the graph.
        team = sdk._create_subject("Checklists", "core:team")["id"]
        original = extractor_v2.extract_session_v2

        def with_stored_product(*args, **kwargs):
            payload = original(*args, **kwargs)
            # Supply the already resolved cross-document endpoint as #15701
            # would, leaving real relation planning and SDK writes in place.
            payload["resolved_store_entities"] = {
                name: {"name": name, "id": product, "kind": "product-strategy:product"},
                "Checklists": {"name": "Checklists", "id": team, "kind": "core:team"},
            }
            payload["relations"].append(
                {"src": name, "predicate": "hasPart", "dst": "Checklists"})
            return payload

        monkeypatch.setattr(extractor_v2, "extract_session_v2", with_stored_product)
        s2 = _confirmed_s2("Priya", name, ATT1, duplicate_point=False)
        s2["entities"].append({
            "name": "Checklists", "kind": "product-strategy:feature",
            "lifecycle": "created", "supersedes": None, "note": None,
        })
        _, receipt = _extract(sdk, {"id": "COLLISION", "text": ATT1 + " The Checklists feature was discussed.", "s2": s2}, mode)
        assert not receipt["errors"]
        g = sdk._get_proj().g
        participants = g.ro_query(
            "MATCH (s:Subject)-[:participatesIn]->(e:Event) RETURN s.name, e.content"
        ).result_set
        assert participants == [["Priya", name]], receipt["warnings"]
        features = g.ro_query(
            "MATCH (f:Object {name:'Checklists'}) RETURN f.id"
        ).result_set
        assert len(features) == 1 and features[0][0] != team
        parts = g.ro_query(
            "MATCH (p:Object)-[:hasPart]->(f) RETURN p.id, f.id"
        ).result_set
        assert parts == [[product, features[0][0]]], receipt["warnings"]
        assert receipt["entities_written"] == 2
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
@pytest.mark.parametrize("bad_end", ["attendee", "meeting"])
def test_wrong_endpoint_type_never_records_attendance(tmp_path, mode, bad_end):
    s2 = _confirmed_s2("Priya", "Launch Review A1", ATT1, duplicate_point=False)
    s2["entities"].append({**_person("Checklists"), "kind": "product-strategy:feature"})
    s2["relations"][0]["src" if bad_end == "attendee" else "dst"] = "Checklists"
    sdk = TortoiseSDK(str(tmp_path / "types.db"), namespace=f"test_4432_types_{mode}")
    try:
        _, meta = _extract(sdk, {"id": "TYPE", "text": ATT1 + " The Checklists feature was discussed.", "s2": s2}, mode)
        assert not meta["errors"]
        assert meta["entities_written"] == 2, meta["warnings"]
        assert any("participatesIn" in w and "Checklists" in w
                   for w in meta["warnings"]), meta["warnings"]
        assert sdk._get_proj().g.ro_query(
            "MATCH ()-[r:participatesIn]->() RETURN count(r)").result_set == [[0]]
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
def test_event_index_is_not_a_general_endpoint_fallback(tmp_path, mode, monkeypatch):
    from tortoise import extractor_v2

    original = extractor_v2.extract_session_v2
    name = "Launch Review A1"

    def with_unrelated_link(*args, **kwargs):
        payload = original(*args, **kwargs)
        # Bypass the assembly filter to test the writer's own predicate guard.
        payload["relations"].append({"src": "Priya", "predicate": "related", "dst": name})
        return payload

    monkeypatch.setattr(extractor_v2, "extract_session_v2", with_unrelated_link)
    sdk = TortoiseSDK(str(tmp_path / "scope.db"), namespace=f"test_4432_scope_{mode}")
    try:
        s2 = _confirmed_s2("Priya", name, ATT1, duplicate_point=False)
        _, meta = _extract(sdk, {"id": "SCOPE", "text": ATT1, "s2": s2}, mode)
        assert not meta["errors"]
        assert any(name in w and "names no entity" in w for w in meta["warnings"]), meta
        assert sdk._get_proj().g.ro_query(
            "MATCH ()-[r:related]->() RETURN count(r)").result_set == [[0]]
        assert len(_snapshot(sdk._get_proj())["participatesIn"]) == 1
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
def test_absent_meeting_cannot_mint_a_placeholder(tmp_path, mode):
    sdk = TortoiseSDK(str(tmp_path / "missing.db"), namespace=f"test_4432_missing_{mode}")
    try:
        s2 = _confirmed_s2("Priya", "Launch Review A1", ATT1, duplicate_point=False)
        s2["relations"][0]["dst"] = "Absent Review"
        _, meta = _extract(sdk, {"id": "MISSING", "text": ATT1, "s2": s2}, mode)
        assert not meta["errors"]
        assert any("Absent Review" in w for w in meta["warnings"]), meta["warnings"]
        snap = _snapshot(sdk._get_proj())
        assert [e[3] for e in snap["events"]] == ["Launch Review A1"]
        assert snap["objects"] == 0
        assert sdk._get_proj().g.ro_query(
            "MATCH ()-[r:participatesIn]->() RETURN count(r)").result_set == [[0]]
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["session", "document"])
def test_different_dates_same_meeting_name_cannot_imply_which_was_attended(tmp_path, mode):
    s2 = _confirmed_s2("Priya", "Launch Review A1", ATT1, duplicate_point=False)
    first = s2["events"][0]
    first["startedAt"] = "2026-12-10"
    s2["events"].append({**first, "startedAt": "2026-12-11"})
    sdk = TortoiseSDK(str(tmp_path / "dates.db"), namespace=f"test_4432_dates_{mode}")
    try:
        _, meta = _extract(sdk, {"id": "DATES", "text": ATT1, "s2": s2}, mode)
        assert not meta["errors"]
        assert _snapshot(sdk._get_proj())["participatesIn"] == []
        assert any("ambiguous" in w and "Launch Review A1" in w
                   for w in meta["warnings"]), meta["warnings"]
    finally:
        sdk.close()


@pytest.mark.parametrize("second_date, expected", [("2026-12-10", 1), ("2026-12-11", 0)])
def test_review_union_distinguishes_repeated_evidence_from_distinct_dates(second_date, expected):
    from tortoise.extractor_v2 import merge_embed_lists

    s2 = _confirmed_s2("Priya", "Launch Review A1", ATT1, duplicate_point=False)
    review = {"events": [{**s2["events"][0], "startedAt": second_date}]}
    merged = merge_embed_lists(s2, review)
    assert len(merged["events"]) == 1
    warnings = []
    kept, dropped = _assemble_relations(
        merged, merged["entities"], warnings, payload_events=merged["events"])
    assert len(kept) == expected and dropped == 1 - expected, warnings


def test_unknown_pack_cannot_claim_a_declared_subject_subtype():
    warnings = []
    kept, dropped = _assemble_relations(
        {"relations": [{"src": "Dana", "dst": "Review", "predicate": "participatesIn"}]},
        [{"name": "Dana", "kind": "unregistered:customer"}],
        warnings,
        payload_events=[{"content": "Review", "eventKind": "core:meeting"}],
    )
    assert kept == [] and dropped == 1
    assert any("participatesIn" in w for w in warnings)


@pytest.mark.parametrize("mode", ["session", "document"])
def test_emitted_feature_sharing_a_meeting_title_survives_replay(tmp_path, mode):
    title = "Launch Review A1"
    text = ATT1 + " The feature named Launch Review A1 was discussed."
    s2 = _confirmed_s2("Priya", title, text, duplicate_point=False)
    s2["entities"].append({
        "name": title, "kind": "product-strategy:feature",
        "lifecycle": "created", "supersedes": None, "note": None,
    })
    sdk = TortoiseSDK(str(tmp_path / "feature.db"), namespace=f"test_4432_feature_{mode}",
                      event_log_path=str(tmp_path / "feature.jsonl"))
    try:
        sdk._test_guard()
        _, meta = _extract(sdk, {"id": "FEATURE", "text": text, "s2": s2}, mode)
        assert not meta["errors"]
        query = (
            "MATCH (f:Object {name:'Launch Review A1'}), "
            "(s:Subject)-[:participatesIn]->(e:Event) "
            "RETURN f.id, f.objectKind, s.name, e.id, e.content"
        )
        rows = sdk._get_proj().g.ro_query(query).result_set
        assert len(rows) == 1, meta["warnings"]
        feature_id, kind, person, event_id, meeting = rows[0]
        assert feature_id != event_id
        assert (kind, person, meeting) == ("product-strategy:feature", "Priya", title)
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert sdk._get_proj().g.ro_query(query).result_set == rows
    finally:
        sdk.close()
