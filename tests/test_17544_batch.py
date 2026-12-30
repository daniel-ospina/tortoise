"""#17544 AD-6f — batch ingest gap closures (embedded lane).

Covers the five gaps closed in `TortoiseSDK.write_knowledge_batch` / `_ingest`:
  1. `choice_sets` section + bare `relation="hasMember"` refusal
  2. `relation="references"` routed through `_link_source_to_entity` (sourceVersion)
  3. `relation="wasDerivedFrom"` routed through `_create_derivation` (direction)
  4. `mitigation` canonical charge/magnitude/credibility ladder + 4-axis annotation
  5. remaining `_sanitize_props` checks in Phase 1, Event/Document idempotent
     dedup (`key`/`eventId`), and the `$ref -> id` receipt in `ids.refs`
"""
from __future__ import annotations

import pytest

from tortoise.exceptions import BundleValidationError
from tortoise.sdk import TortoiseSDK


@pytest.fixture()
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    client = TortoiseSDK(
        db_path=str(tmp_path / "batch.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield client
    finally:
        client.close()


def _rows(sdk, cypher, params=None):
    return sdk._get_proj().g.query(cypher, params=params or {}).result_set


def _count(sdk, cypher, params=None):
    rows = _rows(sdk, cypher, params)
    return int(rows[0][0]) if rows else 0


def _pair_bundle(connection: dict) -> dict:
    return {
        "points": [
            {"ref": "p1", "kind": "statement", "content": "A implies B."},
            {"ref": "p2", "kind": "statement", "content": "B."},
        ],
        "connections": [connection],
    }


# ── 1. choice_sets + bare hasMember refusal ───────────────────────────────

def test_choice_sets_bundle_writes_membership_and_receipt_ref(sdk):
    bundle = {
        "entities": [
            {"ref": "dec", "type": "event", "name": "Pick a store",
             "eventKind": "decision"},
            {"ref": "opt1", "type": "object", "name": "Postgres"},
            {"ref": "opt2", "type": "object", "name": "FalkorDB"},
        ],
        "choice_sets": [
            {"ref": "cs1", "operation": "add", "word": "mutuallyExclusive",
             "source": "dec", "members": ["opt1", "opt2"]},
        ],
    }
    res = sdk._ingest(bundle, granularity="granular")
    refs = res["ids"]["refs"]
    assert refs["cs1"].startswith("cs_"), refs
    assert _count(sdk, "MATCH ()-[:hasMember]->() RETURN count(*)") == 2
    # mutuallyExclusive over a decision source + 2 options prices
    # source↔member (2) + member↔member (1) = 3 NAND couplings.
    assert _count(sdk, "MATCH (o:Point {is_operator:true, op_type:'NAND'}) "
                       "RETURN count(*)") == 3
    cs_results = [r for r in res["results"] if r["section"] == "choice_sets"]
    assert len(cs_results) == 1 and cs_results[0]["result"]["ok"] is True
    assert cs_results[0]["result"]["set_id"] == refs["cs1"]


def test_bare_hasmember_connection_refused_phase1_zero_writes(sdk):
    bundle = _pair_bundle({"from": "p1", "to": "p2",
                           "relation": "hasMember"})
    viols = sdk._validate_bundle(bundle)
    assert any("hasMember" in v["message"] and "choice_sets" in v["message"]
               for v in viols), viols
    with pytest.raises(BundleValidationError) as exc:
        sdk._ingest(bundle)
    assert any("hasMember" in v["message"] for v in exc.value.violations)
    assert _count(sdk, "MATCH (n:Point) RETURN count(*)") == 0
    assert _count(sdk, "MATCH ()-[:hasMember]->() RETURN count(*)") == 0


@pytest.mark.parametrize("bad_item,needle", [
    ({"operation": "add", "word": "notAWord",
      "source": "dec", "members": ["opt1"]}, "word"),
    ({"operation": "add", "word": "mutuallyExclusive",
      "source": "dec", "members": []}, "non-empty"),
    ({"operation": "add", "word": "mutuallyExclusive",
      "source": "dec", "members": ["opt1"], "set": "cs_1"},
     "additive"),
    ({"operation": "add", "word": "mutuallyExclusive",
      "source": "dec", "members": ["opt1"], "extra": 1},
     "additive"),
])
def test_choice_sets_phase1_rejects_bad_payloads_zero_writes(sdk, bad_item, needle):
    bundle = {
        "entities": [
            {"ref": "dec", "type": "event", "name": "Decide",
             "eventKind": "decision"},
            {"ref": "opt1", "type": "object", "name": "Opt1"},
        ],
        "choice_sets": [bad_item],
    }
    viols = sdk._validate_bundle(bundle)
    assert any(needle.lower() in v["message"].lower() for v in viols), viols
    with pytest.raises(BundleValidationError):
        sdk._ingest(bundle)
    assert _count(sdk, "MATCH (n) WHERE n:Event OR n:Object RETURN count(n)") == 0


# ── 2. references through the provenance writer ──────────────────────────

def test_references_from_source_stamps_source_version(sdk):
    bundle = {
        "sources": [
            {"ref": "src", "url": "https://example.com/report",
             "sourceKind": "report", "contentHash": "hash-v1"},
        ],
        "entities": [
            {"ref": "evt", "type": "event", "name": "Report read",
             "eventKind": "occurrence"},
        ],
        "connections": [
            {"ref": "cref", "from": "src", "to": "evt",
             "relation": "references"},
        ],
    }
    res = sdk._ingest(bundle)
    src_id = res["ids"]["refs"]["src"]
    evt_id = res["ids"]["refs"]["evt"]
    rows = _rows(
        sdk,
        "MATCH (s:Source)-[r:references]->(e:Event) "
        "WHERE s.id = $sid AND e.id = $eid "
        "RETURN r.sourceVersion",
        {"sid": src_id, "eid": evt_id},
    )
    assert rows == [["hash-v1"]], rows
    assert res["created"]["connections"] == 1
    assert res["ids"]["refs"]["cref"]["relation"] == "references"

    # re-ingest the connection against resolved ids deduplicates the edge
    res2 = sdk._ingest({"connections": [
        {"ref": "cref", "from": src_id, "to": evt_id,
         "relation": "references"},
    ]})
    assert res2["created"]["connections"] == 0
    assert res2["deduped"]["connections"] == 1
    assert _count(sdk, "MATCH ()-[r:references]->() RETURN count(r)") == 1


def test_references_point_to_point_keeps_legacy_plain_edge(sdk):
    bundle = _pair_bundle({"from": "p1", "to": "p2",
                           "relation": "references"})
    res = sdk._ingest(bundle, granularity="granular")
    p1, p2 = res["ids"]["points"]
    assert _count(
        sdk,
        "MATCH (:Point {id:$a})-[:references]->(:Point {id:$b}) RETURN count(*)",
        {"a": p1, "b": p2},
    ) == 1
    conn_result = next(r["result"] for r in res["results"]
                       if r["section"] == "connections")
    assert set(conn_result) == {"relation", "from", "to", "deduped"}


# ── 3. wasDerivedFrom direction matches _create_derivation ───────────────

def test_wasderivedfrom_routes_through_derivation_writer(sdk):
    bundle = {
        "entities": [
            {"ref": "o1", "type": "object", "name": "Raw data"},
            {"ref": "o2", "type": "object", "name": "Derived report"},
        ],
        "connections": [
            {"ref": "cder", "from": "o1", "to": "o2",
             "relation": "wasDerivedFrom"},
        ],
    }
    res = sdk._ingest(bundle)
    o1 = res["ids"]["refs"]["o1"]
    o2 = res["ids"]["refs"]["o2"]
    # _create_derivation(src, dst) stores (dst)-[:wasDerivedFrom]->(src);
    # link_entities and ingest now agree on that ontology orientation.
    rows = _rows(
        sdk,
        "MATCH (a)-[r:wasDerivedFrom]->(b) RETURN a.id, b.id",
    )
    assert rows == [[o2, o1]], rows
    assert res["created"]["connections"] == 1

    res2 = sdk._ingest(bundle)
    assert res2["created"]["connections"] == 0
    assert res2["deduped"]["connections"] == 1
    assert _count(sdk, "MATCH ()-[r:wasDerivedFrom]->() RETURN count(r)") == 1


# ── 4. mitigation canonical ladder + 4-axis annotation ───────────────────

def test_mitigation_canonical_ladder_credibility_and_annotation(sdk):
    bundle = _pair_bundle({
        "ref": "cmit", "from": "p1", "to": "p2", "operator": "IMPL",
        "reify": True,
        "mitigation": {
            "reason": "weak evidence",
            "charge": "increase",
            "magnitude": "strong",
            "credibility": "high",
            "annotation": {"bias": 0.1, "precision": 0.9,
                           "consistency": 0.8, "directness": 0.7},
        },
    })
    res = sdk._ingest(bundle)
    op_id = res["ids"]["connections"][0]
    assert res["ids"]["refs"]["cmit"] == op_id
    mit_rows = _rows(
        sdk,
        "MATCH (o:Point {id:$o})-[:mitigated_by]->(m:Point) "
        "RETURN m.content, m.mitigation_charge, m.mitigation_magnitude, "
        "m.mitigation_strength, m.credibility",
        {"o": op_id},
    )
    assert len(mit_rows) == 1
    content, charge, magnitude, strength, credibility = mit_rows[0]
    assert content == "[MITIGATION] weak evidence"
    assert (charge, magnitude) == ("increase", "strong")
    assert strength == pytest.approx(0.1)
    assert credibility == "T1"
    ann = _rows(
        sdk,
        "MATCH (o:Point {id:$o}) RETURN o.annotator_bias, "
        "o.annotator_precision, o.annotator_consistency, "
        "o.annotator_directness",
        {"o": op_id},
    )
    assert ann == [[0.1, 0.9, 0.8, 0.7]]

    # identical resubmission updates in place and stays silent
    res2 = sdk._ingest(bundle)
    assert res2["warnings"] == [], res2["warnings"]
    assert _count(sdk, "MATCH (m:Point) WHERE m.content STARTS WITH "
                       "'[MITIGATION]' RETURN count(m)") == 1
    assert _count(sdk, "MATCH ()-[:mitigated_by]->() RETURN count(*)") == 1


@pytest.mark.parametrize("mitigation,needle", [
    ({"reason": "r"}, "requires"),
    ({"reason": "r", "charge": "sideways", "magnitude": "strong"}, "charge"),
    ({"reason": "r", "charge": "decrease", "magnitude": "huge"}, "magnitude"),
    ({"reason": "r", "charge": "increase", "magnitude": "decisive"}, "no valid cell"),
    ({"reason": "r", "strength": 0.2, "credibility": "banana"}, "credibility"),
    ({"reason": "r", "strength": 0.2,
      "annotation": {"bias": 0.5, "precision": 0.5}}, "missing dimension"),
    ({"reason": "r", "strength": 0.2,
      "annotation": {"bias": 0.5, "precision": 0.5,
                     "consistency": 0.5, "directness": 2}}, "[0, 1]"),
])
def test_mitigation_schema_phase1_rejects_bad_declarations(sdk, mitigation, needle):
    bundle = _pair_bundle({
        "from": "p1", "to": "p2", "operator": "IMPL",
        "mitigation": mitigation,
    })
    viols = sdk._validate_bundle(bundle)
    assert any(needle.lower() in v["message"].lower() for v in viols), viols
    with pytest.raises(BundleValidationError):
        sdk._ingest(bundle)
    assert _count(sdk, "MATCH (n:Point) RETURN count(*)") == 0


# ── 5. Phase-1 sanitizer, idempotent Event/Document, ref receipt ─────────

@pytest.mark.parametrize("section,item,needle", [
    ("entities", {"type": "object", "name": "West", "ref": ["not-a-label"]}, "ref"),
    ("entities", {"type": "document", "name": "Doc", "documentKind": "report",
                  "_server_id": "forged"}, "server-managed"),
    ("entities", {"type": "subject", "name": "Acme", "id": "forged"},
     "server-managed"),
    ("entities", {"type": "subject", "name": "Acme", "credibility": "gold"},
     "credibility"),
    ("points", {"kind": "statement", "content": "claim", "ep_alpha": 9.0},
     "baseline fields"),
])
def test_sanitize_props_checks_run_at_phase1_zero_writes(
        sdk, section, item, needle):
    bundle = {
        "points": [{"ref": "p1", "kind": "statement", "content": "first"}],
        "entities": [{"type": "subject", "name": "Holder"}],
    }
    bundle[section] = [item]
    viols = sdk._validate_bundle(bundle)
    assert any(needle.lower() in v["message"].lower() for v in viols), viols
    with pytest.raises(BundleValidationError):
        sdk._ingest(bundle)
    assert _count(sdk, "MATCH (p:Point) RETURN count(p)") == 0
    assert _count(sdk, "MATCH (s:Subject) RETURN count(s)") == 0


def test_event_and_document_keyed_dedup_is_idempotent(sdk):
    bundle = {
        "entities": [
            {"ref": "evt", "type": "event", "name": "Idempotent event",
             "eventKind": "occurrence", "eventId": "evt-fixed-1"},
            {"ref": "doc", "type": "document", "name": "Idempotent document",
             "documentKind": "report", "key": "doc-fixed-1"},
        ],
    }
    first = sdk._ingest(bundle)
    assert first["created"]["entities"] == 2
    assert first["deduped"]["entities"] == 0
    second = sdk._ingest(bundle)
    assert second["created"]["entities"] == 0
    assert second["deduped"]["entities"] == 2
    assert second["ids"]["refs"] == first["ids"]["refs"]
    assert _count(sdk, "MATCH (e:Event) RETURN count(e)") == 1
    assert _count(sdk, "MATCH (s:Source) RETURN count(s)") == 1

    conflict = {
        "entities": [
            {"type": "event", "name": "Bad", "eventKind": "occurrence",
             "eventId": "a", "key": "b"},
        ],
    }
    viols = sdk._validate_bundle(conflict)
    assert any("different values" in v["message"] for v in viols), viols


def test_compact_ref_receipt_covers_every_bundle_ref(sdk):
    bundle = {
        "sources": [
            {"ref": "src", "url": "https://example.com/src",
             "sourceKind": "report", "contentHash": "h0"},
        ],
        "entities": [
            {"ref": "dec", "type": "event", "name": "Decide",
             "eventKind": "decision", "eventId": "dec-evt-1"},
            {"ref": "optA", "type": "object", "name": "Option A"},
            {"ref": "optB", "type": "object", "name": "Option B"},
        ],
        "points": [
            {"ref": "ev1", "kind": "statement", "content": "Evidence one"},
        ],
        "connections": [
            {"ref": "c_impl", "from": "ev1", "to": "optA",
             "operator": "IMPL", "reify": True},
            {"ref": "c_refs", "from": "src", "to": "optB",
             "relation": "references"},
        ],
        "choice_sets": [
            {"ref": "cs1", "operation": "add", "word": "mutuallyExclusive",
             "source": "dec", "members": ["optA", "optB"]},
        ],
    }
    res = sdk._ingest(bundle)
    refs = res["ids"]["refs"]
    for key in ("src", "dec", "optA", "optB", "ev1", "c_impl", "c_refs",
                "cs1"):
        assert key in refs, (key, sorted(refs))
    assert refs["c_impl"] == res["ids"]["connections"][0]
    assert refs["cs1"].startswith("cs_")
    assert refs["dec"] == "dec-evt-1"


def test_choice_conflict_precedes_any_bundle_writes(sdk):
    a, b = [sdk.create_entity("object", name)["node"]["id"] for name in ("East", "West")]
    conn = {"from": a, "to": b, "operator": "IMPL", "reify": True}
    bundle = {
        "points": [{"content": "Must remain absent."}],
        "connections": [conn],
        "choice_sets": [{"source": a, "word": "mutuallyExclusive", "members": [b]}],
    }
    for existing in (False, True):
        if existing:
            sdk._create_operator("IMPL", a, [b])
            bundle.pop("connections")
        with pytest.raises(BundleValidationError):
            sdk.write_knowledge_batch(bundle)
        assert not _rows(sdk, "MATCH (p:Point {content:'Must remain absent.'}) RETURN p")


@pytest.mark.parametrize("kind,props", [
    ("object", {}), ("subject", {}),
    ("event", {"eventKind": "decision", "key": "east"}),
    ("document", {"documentKind": "report", "key": "east"}),
    ("point", {"content": "East is open.", "kind": "statement"}),
])
def test_choice_aliases_rejected_before_writing(sdk, kind, props):
    points = kind == "point"
    fields = {} if points else {"type": kind, "name": "East"}
    bundle = {
        "points" if points else "entities": [
            {"ref": ref, **fields, **props} for ref in ("a", "b")],
        "choice_sets": [{"source": "a", "word": "mutuallyExclusive", "members": ["b"]}],
    }
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle, promotion_policy="auto")
    assert not _rows(sdk, "MATCH (n) WHERE n.name='East' OR n.content='East is open.' RETURN n")


def test_provenance_label_and_writer_noop(sdk, monkeypatch):
    from tortoise.exceptions import Phase2Error

    conn = {"from": "src", "to": "obj", "relation": "references", "entity_label": "Event"}
    bundle = {"sources": [{"url": "https://example.org/raw", "sourceKind": "report", "ref": "src"}],
              "entities": [{"name": "East", "type": "object", "ref": "obj"}],
              "connections": [conn]}
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle)
    assert not _rows(sdk, "MATCH (n) WHERE n:Object OR n:Source RETURN n")
    conn["entity_label"] = "Object"
    monkeypatch.setattr(sdk, "_link_source_to_entity", lambda *a, **kw: None)
    with pytest.raises(Phase2Error):
        sdk.write_knowledge_batch(bundle)


@pytest.mark.parametrize("change,expected", [
    ({"magnitude": "strong"}, ["strong", "T1"]),
    ({"credibility": "medium"}, ["slight", "T2"]),
])
def test_changed_withdrawn_modifier_is_new_evidence(sdk, change, expected):
    mod = {"reason": "Route timing", "charge": "increase", "magnitude": "slight",
           "credibility": "high"}
    bundle = _pair_bundle({"from": "p1", "to": "p2", "operator": "IMPL", "mitigation": mod})
    sdk.write_knowledge_batch(bundle)
    _rows(sdk, "MATCH ()-[:mitigated_by]->(m) SET m.status='deprecated'")
    sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH ()-[:mitigated_by]->(m) RETURN count(m)") == 1
    mod.update(change)
    result = sdk.write_knowledge_batch(bundle)
    assert result["warnings"]
    assert _rows(sdk, "MATCH ()-[:mitigated_by]->(m) WHERE m.status='live' "
                      "RETURN m.mitigation_magnitude, m.credibility") == [expected]


def test_derivation_fanout_counts_and_replays_all_targets(sdk):
    bundle = {"entities": [{"type": "object", "ref": r, "name": r} for r in ("Raw", "B", "C")],
              "connections": [{"from": "Raw", "to": ["B", "C"], "relation": "wasDerivedFrom"}]}
    assert sdk.write_knowledge_batch(bundle)["created"]["connections"] == 2
    assert sdk.write_knowledge_batch(bundle)["deduped"]["connections"] == 2
    assert sorted(_rows(sdk, "MATCH (a)-[:wasDerivedFrom]->(b) RETURN a.name,b.name")) == [
        ["B", "Raw"], ["C", "Raw"]]


@pytest.mark.parametrize("first,second,word", [
    ({"type": "event", "name": "Pick A", "eventKind": "decision", "key": "same"},
     {"type": "event", "name": "Pick B", "eventKind": "occurrence", "key": "same"}, "hasPart"),
    ({"type": "object", "name": "East", "objectKind": "market"},
     {"type": "object", "name": "East"}, "mutuallyExclusive"),
])
@pytest.mark.parametrize("first_ref", [{}, {"ref": "a"}])
def test_choice_uses_first_landing_properties(sdk, first, second, word, first_ref):
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [dict(first, **first_ref), dict(second, ref="b"),
                         {"ref": "c", "type": "object", "name": "Oak"}],
            "choice_sets": [{"source": "b", "word": word, "members": ["c"]}],
        })
    assert not _rows(sdk, "MATCH (n) WHERE n:Object OR n:Event RETURN n")


def test_documents_shadow_existing_choice_names(sdk):
    names = ["Oak", "Pine"]
    sdk.write_knowledge_batch({"entities": [{"type": "object", "name": n} for n in names]})
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [{"ref": n, "type": "document", "name": n, "documentKind": "report",
                          "key": "keydoc"} for n in names],
            "choice_sets": [{"source": "Oak", "word": "mutuallyExclusive", "members": ["Pine"]}],
        })
    assert not _rows(sdk, "MATCH (s:Source) RETURN s")


def test_provenance_uses_landing_kind_and_existing_source(sdk):
    source = {"ref": "s", "url": "https://example.org/original", "sourceKind": "report"}
    link = {"from": "s", "to": "x", "relation": "references", "entity_label": "Object"}
    bundle = {"sources": [source], "connections": [link], "entities": [
        {"type": "object", "ref": "x", "name": "East", "objectKind": "core:team"}]}
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle)
    assert not _rows(sdk, "MATCH (s:Source) RETURN s")
    link["entity_label"] = "Subject"
    sdk.write_knowledge_batch(bundle)
    assert _rows(sdk, "MATCH (:Source)-[:references]->(n:Subject) RETURN n.name") == [["East"]]
    bundle["entities"] = [{"type": "document", "ref": "x", "key": source["url"],
                           "name": "Other", "documentKind": "report"}]
    bundle["sources"] = [dict(source, url="https://example.org/other")]
    link["entity_label"] = "Document"
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH (s:Source) RETURN count(s)") == 1


def test_occurrence_key_cannot_alias_two_labels(sdk):
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [{"ref": "a", "type": "event", "name": "Pick", "eventKind": "decision", "key": "same"},
                         {"ref": "b", "type": "document", "name": "Brief", "documentKind": "report", "key": "same"},
                         {"ref": "c", "type": "object", "name": "Oak"}],
            "connections": [{"from": "c", "to": ["a", "b"], "relation": "wasDerivedFrom"}],
        })
    assert not _rows(sdk, "MATCH (n) WHERE n:Event OR n:Source OR n:Object RETURN n")


@pytest.mark.parametrize("kind", ["event", "document"])
def test_unreferenced_source_reserves_its_address(sdk, kind):
    url = "https://example.org/resource"
    occurrence = ({"eventKind": "decision"} if kind == "event" else {"documentKind": "report"})
    link = ({"from": "oak", "to": "d", "relation": "wasDerivedFrom"} if kind == "event"
            else {"from": "t", "to": "d", "relation": "references", "entity_label": "Document"})
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "sources": [{"url": url, "sourceKind": "report"},
                        {"ref": "t", "url": "https://example.org/other", "sourceKind": "report"}],
            "entities": [{"ref": "d", "type": kind, "name": "Brief", "key": url, **occurrence},
                         {"ref": "oak", "type": "object", "name": "Oak"}],
            "connections": [link],
        })
    assert not _rows(sdk, "MATCH (n) WHERE n:Event OR n:Source OR n:Object RETURN n")


@pytest.mark.parametrize("holder", ["object", "subject", "point"])
@pytest.mark.parametrize("kind", ["event", "document"])
def test_occurrence_key_cannot_shadow_graph_node(sdk, holder, kind):
    seed = ({"points": [{"ref": "existing", "content": "Original claim."}]} if holder == "point"
            else {"entities": [{"type": holder, "ref": "existing", "name": "Original"}]})
    key = sdk.write_knowledge_batch(seed)["ids"]["refs"]["existing"]
    occurrence = ({"eventKind": "decision"} if kind == "event" else {"documentKind": "report"})
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [{"ref": "d", "type": kind, "name": "Brief", "key": key, **occurrence},
                         {"ref": "oak", "type": "object", "name": "Oak"}],
            "connections": [{"from": "oak", "to": "d", "relation": "wasDerivedFrom"}],
        })
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before
    assert not _rows(sdk, "MATCH ()-[r:wasDerivedFrom]->() RETURN r")


def test_unreferenced_point_reserves_its_id(sdk):
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "points": [{"id": "shared", "content": "Unreferenced claim."}],
            "entities": [{"type": "document", "name": "Brief", "key": "shared",
                          "documentKind": "report"}],
        })
    assert not _rows(sdk, "MATCH (n) WHERE n:Point OR n:Source RETURN n")


@pytest.mark.parametrize("origin", ["document_first", "document_last", "point", "entity", "edge"])
def test_implicit_source_addresses_cannot_alias_event(sdk, origin):
    url = "https://example.org/brief"
    event = {"type": "event", "ref": "e", "name": "Pick", "eventKind": "decision", "key": url}
    obj = {"type": "object", "ref": "o", "name": "Oak"}
    bundle = {"entities": [event, obj],
              "connections": [{"from": "o", "to": "e", "relation": "wasDerivedFrom"}]}
    if origin.startswith("document"):
        bundle["entities"].insert(0 if origin == "document_first" else 2, {
            "type": "document", "name": "Doc", "documentKind": "report", "url": url})
    elif origin == "entity":
        obj["extractedFrom"] = [url]
    else:
        point = {"ref": "p", "content": "A sourced claim."}
        bundle["points"] = [point]
        if origin == "point":
            point["extractedFrom"] = [url]
        else:
            bundle["connections"].append({"from": "p", "to": url, "relation": "extractedFrom"})
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before


@pytest.mark.parametrize("prior", ["local", "persisted", "deprecated"])
def test_selection_checks_landed_event_before_creating_option(sdk, prior):
    first = {"type": "event", "name": "First", "eventKind": "occurrence", "key": "same"}
    entities = []
    if prior == "local":
        entities.append(first)
    else:
        if prior == "deprecated":
            first["eventKind"] = "decision"
        sdk.write_knowledge_batch({"entities": [first]})
        if prior == "deprecated":
            _rows(sdk, "MATCH (e:Event) SET e.status='deprecated'")
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    entities.extend([dict(first, ref="e", name="Pick", eventKind="decision"),
                     {"ref": "o", "type": "object", "name": "Oak"}])
    with pytest.raises(BundleValidationError, match="selectedIn"):
        sdk.write_knowledge_batch({"entities": entities, "connections": [
            {"from": "o", "to": "e", "relation": "selectedIn"}]})
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before


def test_direct_edge_checks_status_of_reused_event(sdk):
    event = {"type": "event", "name": "First", "eventKind": "occurrence", "key": "same"}
    sdk.write_knowledge_batch({"entities": [event]})
    _rows(sdk, "MATCH (e:Event) SET e.status='deprecated'")
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [dict(event, ref="e"), {"ref": "o", "type": "object", "name": "Oak"}],
            "connections": [{"from": "o", "to": "e", "operator": "IMPL"}],
        })
    assert not _rows(sdk, "MATCH (n:Object) RETURN n")


def test_selection_accepts_alias_of_existing_decision(sdk):
    first = {"type": "event", "name": "Pick", "eventKind": "decision", "key": "same"}
    sdk.write_knowledge_batch({"entities": [first]})
    sdk.write_knowledge_batch({
        "entities": [dict(first, ref="e", eventKind="occurrence"),
                     {"ref": "o", "type": "object", "name": "Oak"}],
        "connections": [{"from": "o", "to": "e", "relation": "selectedIn"}],
    })
    assert _rows(sdk, "MATCH (:Object)-[:selectedIn]->(e:Event) RETURN e.eventKind") == [["decision"]]


def test_document_address_cannot_name_two_distinct_derivation_targets(sdk):
    url = "https://example.org/brief"
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch({
            "entities": [{"ref": "d", "type": "document", "name": "First",
                          "documentKind": "report", "key": url},
                         {"type": "document", "name": "Second", "documentKind": "report", "url": url},
                         {"ref": "o", "type": "object", "name": "Oak"}],
            "connections": [{"from": "o", "to": "d", "relation": "wasDerivedFrom"}],
        })
    assert not _rows(sdk, "MATCH (n) WHERE n:Source OR n:Object RETURN n")


@pytest.mark.parametrize("origin", ["document", "point", "source", "entity", "edge"])
def test_persisted_event_reserves_external_source_address(sdk, origin):
    url = "https://example.org/brief"
    sdk.write_knowledge_batch({"entities": [
        {"type": "event", "key": url, "name": "Pick", "eventKind": "decision"}]})
    obj = {"ref": "o", "type": "object", "name": "Oak"}
    bundle = {"entities": [obj], "connections": [
        {"from": "o", "to": url, "relation": "wasDerivedFrom"}]}
    if origin == "document":
        bundle["entities"].append({"type": "document", "name": "Doc", "documentKind": "report", "url": url})
    elif origin == "source":
        bundle["sources"] = [{"url": url, "sourceKind": "report"}]
    elif origin == "entity":
        obj["extractedFrom"] = url
    else:
        point = {"ref": "p", "content": "A sourced claim."}
        bundle["points"] = [point]
        if origin == "point":
            point["extractedFrom"] = [url]
        else:
            bundle["connections"].append({"from": "p", "to": url, "relation": "extractedFrom"})
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before
    assert not _rows(sdk, "MATCH ()-[r:wasDerivedFrom]->() RETURN r")


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("case", ["self", "confidence", "direction", "mechanism"])
def test_event_aliases_share_connection_identity(sdk, external, case):
    event = {"type": "event", "key": "same", "eventKind": "occurrence", "name": "Visit"}
    entities = [dict(event, ref="e"), {"ref": "o", "type": "object", "name": "Oak"}]
    if external:
        sdk.write_knowledge_batch({"entities": [event]})
        alias = "same"
    else:
        entities.append(dict(event, ref="e2"))
        alias = "e2"
    a = {"from": "o", "to": "e", "operator": "IMPL"}
    b = dict(a, to=alias)
    if case == "confidence":
        a["confidence"], b["confidence"] = 0.2, 0.8
    elif case == "direction":
        a["direction"], b["direction"] = "unidirectional", "bidirectional"
    elif case == "mechanism":
        b["operator"] = "NAND"
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    for conns in ([[dict(b, **{"from": "e"})]] if case == "self" else [[a, b], [b, a]]):
        with pytest.raises(BundleValidationError):
            sdk.write_knowledge_batch({"entities": entities, "connections": conns})
        assert _count(sdk, "MATCH (n) RETURN count(n)") == before


def test_equivalent_event_aliases_are_one_direct_target(sdk):
    event = {"type": "event", "key": "same", "eventKind": "occurrence", "name": "Visit"}
    sdk.write_knowledge_batch({"entities": [event]})
    sdk.write_knowledge_batch({
        "entities": [dict(event, ref="e"), {"ref": "o", "type": "object", "name": "Oak"}],
        "connections": [{"from": "o", "to": ["e", "same"], "operator": "IMPL"}],
    })
    assert _count(sdk, "MATCH (:Object)-[r:IMPL]-(:Event) RETURN count(r)") == 1


@pytest.mark.parametrize("collision", [
    "new_document", "stored_documents", "point_event", "point_document", "point_extraction",
])
def test_physical_address_collision_aborts_before_derivation(sdk, collision):
    url = "https://example.org/brief"
    doc = {"type": "document", "name": "Second", "documentKind": "report", "url": url}
    bundle = {"entities": [{"ref": "o", "type": "object", "name": "Oak"}],
              "connections": [{"from": "o", "to": url, "relation": "wasDerivedFrom"}]}
    if collision in ("new_document", "stored_documents"):
        sdk.write_knowledge_batch({"entities": [dict(doc, name="First", key=url,
                                                      url="https://example.org/other")]})
        if collision == "stored_documents":
            sdk._create_document("Second", "report", url=url)
        else:
            bundle["entities"].append(doc)
    else:
        bundle["points"] = [{"id": url, "content": "Explicit claim."}]
        if collision == "point_event":
            sdk.write_knowledge_batch({"entities": [
                {"type": "event", "name": "Pick", "eventKind": "decision", "key": url}]})
        elif collision == "point_document":
            bundle["entities"].append(doc)
        else:
            bundle["points"].append({"content": "Another claim.", "extractedFrom": [url]})
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError, match="ambiguous"):
        sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before
    assert not _rows(sdk, "MATCH ()-[r:wasDerivedFrom]->() RETURN r")


def test_direct_edge_binds_same_id_to_distinct_labels(sdk):
    for label in ("Subject", "Object"):
        _rows(sdk, f"CREATE (:{label} {{id:'Gamma', name:'Gamma', status:'live'}})")
    bundle = {"entities": [{"ref": "s", "type": "subject", "name": "Gamma"},
                           {"ref": "o", "type": "object", "name": "Gamma"},
                           {"type": "object", "name": "Maple"}],
              "connections": [{"from": "s", "to": "o", "operator": "IMPL", "confidence": 0.7}]}
    assert sdk.write_knowledge_batch(bundle)["created"]["connections"] == 1
    assert sdk.write_knowledge_batch(bundle)["deduped"]["connections"] == 1
    assert _rows(sdk, "MATCH (a)-[r:IMPL]->(b) RETURN labels(a), labels(b), r.confidence") == [
        [["Subject"], ["Object"], 0.7]]
    assert _count(sdk, "MATCH (:Object {name:'Maple'}) RETURN count(*)") == 1


def test_one_document_can_hold_both_addresses_on_replay(sdk):
    url = "https://example.org/brief"
    bundle = {
        "entities": [{"ref": "d", "type": "document", "name": "Brief",
                      "documentKind": "report", "key": url, "url": url},
                     {"ref": "o", "type": "object", "name": "Oak"}],
        "connections": [{"from": "o", "to": "d", "relation": "wasDerivedFrom"}],
    }
    assert sdk.write_knowledge_batch(bundle)["created"]["connections"] == 1
    assert sdk.write_knowledge_batch(bundle)["deduped"]["connections"] == 1
    assert _count(sdk, "MATCH (:Source)-[r:wasDerivedFrom]->(:Object) RETURN count(r)") == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_typed_gamma_with_distinct_neighbor(sdk, reverse):
    for label in ("Subject", "Object"):
        _rows(sdk, f"CREATE (:{label} {{id:'Gamma', name:'Gamma', status:'live'}})")
    src, dst = ("m", "g") if reverse else ("g", "m")
    bundle = {"entities": [{"ref": "g", "type": "object", "name": "Gamma"},
                           {"ref": "m", "type": "object", "name": "Maple"}],
              "connections": [{"from": src, "to": dst, "operator": "IMPL"}]}
    assert sdk.write_knowledge_batch(bundle)["created"]["connections"] == 1
    assert sdk.write_knowledge_batch(bundle)["deduped"]["connections"] == 1
    assert _rows(sdk, "MATCH (a)-[:IMPL]->(b) RETURN labels(a), a.name, labels(b), b.name") == [
        [["Object"], "Maple" if reverse else "Gamma", ["Object"], "Gamma" if reverse else "Maple"]]


def test_url_only_stub_is_distinct_from_document_with_matching_id(sdk):
    url = "https://example.org/brief"
    sdk.write_knowledge_batch({"entities": [{"type": "document", "name": "Brief",
        "documentKind": "report", "key": url, "url": "https://example.org/other"}]})
    _rows(sdk, "CREATE (:Source {url:$url})", {"url": url})
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError, match="ambiguous"):
        sdk.write_knowledge_batch({
            "entities": [{"ref": "o", "type": "object", "name": "Oak"}],
            "connections": [{"from": "o", "to": url, "relation": "wasDerivedFrom"}]})
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before
    assert not _rows(sdk, "MATCH ()-[r:wasDerivedFrom]->() RETURN r")


@pytest.mark.parametrize("attrs", [
    {"annotation": {"bias": 0.1, "precision": 0.9, "consistency": 0.8, "directness": 0.7}},
    {"mitigation": {"reason": "Small sample", "strength": 0.5}},
    {"reify": True},
])
@pytest.mark.parametrize("reverse", [False, True])
def test_operator_rejects_ambiguous_local_identity_before_writes(sdk, attrs, reverse):
    for label in ("Subject", "Object"):
        _rows(sdk, f"CREATE (:{label} {{id:'Gamma', name:'Gamma', status:'live'}})")
    src, dst = ("m", "g") if reverse else ("g", "m")
    bundle = {"entities": [{"ref": "g", "type": "object", "name": "Gamma"},
                           {"ref": "m", "type": "object", "name": "Maple"}],
              "connections": [{"from": src, "to": dst, "operator": "IMPL", **attrs}]}
    before = _count(sdk, "MATCH (n) RETURN count(n)")
    with pytest.raises(BundleValidationError, match="ambiguous"):
        sdk.write_knowledge_batch(bundle)
    assert _count(sdk, "MATCH (n) RETURN count(n)") == before
    assert not _rows(sdk, "MATCH ()-[r]->() RETURN r")


def test_ambiguous_point_cannot_promote_typed_direct_edge_to_bare_operator(sdk):
    _rows(sdk, "CREATE (:Point {id:'Gamma', status:'live'}), "
               "(:Object {id:'Gamma', name:'Gamma', status:'live'})")
    with pytest.raises(BundleValidationError, match="ambiguous"):
        sdk.write_knowledge_batch({
            "entities": [{"ref": "g", "type": "object", "name": "Gamma"},
                         {"ref": "m", "type": "object", "name": "Maple"}],
            "connections": [{"from": "g", "to": "m", "operator": "IMPL"}]})
    assert not _rows(sdk, "MATCH (:Object {name:'Maple'}) RETURN 1")


@pytest.mark.parametrize("token", ["g", "Gamma", "Unique name"])
def test_choice_source_rejects_shared_id_even_through_a_unique_name(sdk, token):
    _rows(sdk, "CREATE (:Subject {id:'Gamma', name:'Other name', status:'live'}), "
               "(:Object {id:'Gamma', name:'Unique name', status:'live'})")
    entities = [{"ref": "m", "type": "object", "name": "Maple"}]
    if token == "g":
        entities.append({"ref": "g", "type": "object", "name": "Unique name"})
    with pytest.raises(BundleValidationError, match="ambiguous"):
        sdk.write_knowledge_batch({
            "entities": entities,
            "choice_sets": [{"source": token, "word": "mutuallyExclusive", "members": ["m"]}]})
    assert not _rows(sdk, "MATCH (:Object {name:'Maple'}) RETURN 1")
