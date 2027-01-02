"""#18001 — Point supersede transfers its declared structural edges, robustly.

The reported defect: a Point superseded on the hosted graph came back
`status='superseded'` / `superseded_by=<new>` while its `aboutObject` edge was
gone from BOTH the retired point and the replacement. Two independent causes
are pinned here:

1. **The transfer set was a hand-picked subset.** `SUPERSEDE_STRUCTURAL_RELS`
   listed only the `about*` family + `extractedFrom` + `wasDerivedFrom`;
   `references`, `consideredIn`, `selectedIn`, `dependsOn`, `hasPart`, … were
   left behind on the retired point. The set is now derived from the declared
   structural vocabulary (`STRUCTURAL_WRITE_PREDICATES`) minus the three
   documented non-transferable contracts (`related` #5025, `tests` #17200,
   `hasMember` CHOICE-SETS) — one source of truth for writer, preview and
   replay.

2. **A cold/evicted endpoint silently destroyed the live edge.** On a
   record-armed deployment the hot cache is partial. The transfer enumerated
   the retired point's edges from the graph (so a cold old point / cold far
   endpoint produced NO `DirectEdgeRepoint` and the record row stayed
   stranded), and the graph MERGE ran independently from the old-edge DELETE
   (so a cold successor made the MERGE match nothing while the DELETE still
   removed the edge). The writer now repairs the cache from the record before
   reading (rehydrating the retired point's closure + the successor seed) and
   each edge move is ONE atomic MATCH(edge)+MATCH(successor) -> MERGE ->
   DELETE, so an absent successor leaves the old edge untouched.

Offline tests use an embedded FalkorDB + JSONL journal. The armed Postgres
record leg lives in `tests/test_17507_cold_structural_edges.py` (already in
the record-postgres CI job list; no workflow edit is needed).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tortoise import cache_rehydrate, usage_signal
from tortoise.projection.edges import (
    DERIVABLE_STRUCTURAL_RELS,
    ID_ADDRESSED_STRUCTURAL_RELS,
    NON_TRANSFERABLE_STRUCTURAL_RELS,
    STRUCTURAL_WRITE_PREDICATES,
    SUPERSEDE_STRUCTURAL_RELS,
    SUPERSEDE_TRANSFERRED_RELS,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture()
def sdk_env(tmp_path):
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        yield sdk, journal, tmp_path
    finally:
        sdk.close()


def _records(journal: Path) -> list[dict]:
    return [json.loads(line) for line in journal.read_text().splitlines()
            if line.strip()]


def _outgoing(proj, pid: str) -> set[tuple[str, str]]:
    rows = proj.g.query(
        "MATCH (p:Point {id:$p})-[r]->(t) "
        "RETURN type(r), t.id, t.url",
        params={"p": pid},
    ).result_set
    out = set()
    for rtype, tid, url in rows:
        if rtype in ("HAS_KIND", "CORRECTS"):
            continue
        out.add((rtype, tid or url))
    return out


def _target_nodes(sdk):
    return {
        "aboutSubject": sdk._create_subject("S")["id"],
        "aboutObject": sdk._create_object("O")["id"],
        "aboutEvent": sdk._create_event("E", eventKind="meeting")["id"],
        "aboutPoint": sdk._create_point("statement", "p2")["id"],
        "aboutDocument": sdk._create_document("Doc", "page")["id"],
        "aboutSource": sdk.register_source("https://18001.test/source", "web")["id"],
        "aboutAction": sdk._create_point("statement", "p3")["id"],
        "references": sdk._create_object("O2")["id"],
        "consideredIn": sdk._create_event("D", eventKind="decision")["id"],
        "selectedIn": sdk._create_event("D2", eventKind="decision")["id"],
        "dependsOn": sdk._create_point("statement", "p4")["id"],
        "hasPart": sdk._create_point("statement", "p5")["id"],
        "ownedBy": sdk._create_subject("S3")["id"],
        "managedBy": sdk._create_subject("S4")["id"],
        "authoredBy": sdk._create_subject("S5")["id"],
        "access": sdk._create_object("O3")["id"],
        "realises": sdk._create_object("O4")["id"],
        "serves": sdk._create_object("O5")["id"],
        "performs": sdk._create_subject("S6")["id"],
        "produces": sdk._create_point("statement", "p6")["id"],
        "memberOf": sdk._create_subject("S7")["id"],
        "participatesIn": sdk._create_event("E2", eventKind="meeting")["id"],
        "holdsRole": sdk._create_point("statement", "p7")["id"],
        "reportsTo": sdk._create_subject("S8")["id"],
        "wasDerivedFrom": sdk._create_point("statement", "p8")["id"],
    }


def test_supersede_transfers_aboutObject_and_removes_it_from_old(sdk_env):
    """The issue's exact reproduction: old -[:aboutObject]-> WorkItem."""
    sdk, journal, tmp_path = sdk_env
    old = sdk._create_point("statement", "old claim", status="live")["id"]
    new = sdk._create_point("statement", "new claim", status="live")["id"]
    work = sdk._create_object("work item")["id"]
    assert sdk._create_edge("aboutObject", old, work)["created"] is True

    out = sdk.supersede_knowledge(old, new)
    assert out["invalidated"] is True
    assert out["corrected_by"] == new
    proj = sdk._get_proj()
    assert ("aboutObject", work) not in _outgoing(proj, old)
    assert ("aboutObject", work) in _outgoing(proj, new)

    # Record-store replay parity: the journal carries the move descriptor and
    # a rebuild from it lands the edge at the replacement, not the retired point.
    points = [e for e in _records(journal)
              if e.get("type") == "DirectEdgeRepoint"
              and e.get("edge_type") == "aboutObject"]
    assert len(points) == 1, points
    proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert ("aboutObject", work) in _outgoing(proj, new)
    assert ("aboutObject", work) not in _outgoing(proj, old)


def test_transfer_set_is_the_whole_declared_structural_vocabulary():
    """One source of truth: declared structural predicates minus the three
    documented non-transferable contracts. A new structural predicate widens
    the transfer automatically instead of silently staying on the old point."""
    assert tuple(sorted(SUPERSEDE_TRANSFERRED_RELS)) == SUPERSEDE_STRUCTURAL_RELS
    assert frozenset(
        STRUCTURAL_WRITE_PREDICATES - NON_TRANSFERABLE_STRUCTURAL_RELS
    ) == SUPERSEDE_TRANSFERRED_RELS
    assert {"related", "tests", "hasMember"} == NON_TRANSFERABLE_STRUCTURAL_RELS
    # Explicitly named in the issue / its contract.
    for rel in ("aboutObject", "references", "consideredIn", "selectedIn",
                "dependsOn", "hasPart", "aboutSource"):
        assert rel in SUPERSEDE_TRANSFERRED_RELS, rel
    assert not (ID_ADDRESSED_STRUCTURAL_RELS & DERIVABLE_STRUCTURAL_RELS)
    assert (ID_ADDRESSED_STRUCTURAL_RELS | DERIVABLE_STRUCTURAL_RELS
            == SUPERSEDE_TRANSFERRED_RELS)


def test_supersede_moves_every_declared_structural_predicate_and_replays(
        sdk_env):
    """Every transferable structural predicate moves old -> new, journals its
    move descriptor, survives `rebuild_all`, and a second rebuild is idempotent."""
    sdk, journal, tmp_path = sdk_env
    old = sdk._create_point(
        "statement", "old claim", status="live",
        extractedFrom="https://example.test/18001")["id"]
    new = sdk._create_point("statement", "new claim", status="live")["id"]
    proj = sdk._get_proj()

    # extractedFrom is created by the point's provenance writer; resolve its
    # Source target id from the live edge.
    src_rows = proj.g.query(
        "MATCH (:Point {id:$p})-[:extractedFrom]->(s:Source) RETURN s.id, s.url",
        params={"p": old},
    ).result_set
    assert len(src_rows) == 1, src_rows
    targets = _target_nodes(sdk)
    targets["extractedFrom"] = src_rows[0][0] or src_rows[0][1]
    assert set(targets) == set(SUPERSEDE_TRANSFERRED_RELS), (
        sorted(set(SUPERSEDE_TRANSFERRED_RELS) - set(targets)))

    for rel, tgt in targets.items():
        if rel == "extractedFrom":
            continue
        if rel in ("aboutSubject", "aboutObject", "aboutEvent", "aboutPoint",
                   "aboutDocument"):
            assert proj.create_about_edge(old, tgt, rel) is True, rel
        else:
            created = sdk._create_edge(rel, old, tgt)
            assert created.get("created") is True, (rel, created)

    expected = {(rel, tgt) for rel, tgt in targets.items()}
    assert _outgoing(proj, old) == expected
    # aboutSource is exercised against a real :Source target (not a Subject).
    assert proj.g.query(
        "MATCH (:Point {id:$p})-[:aboutSource]->(s:Source) RETURN s.id",
        params={"p": old},
    ).result_set == [[targets["aboutSource"]]]

    out = sdk._supersede_point(old, new, _bypass_probabilistic_gate=True)
    assert out["invalidated"] is True
    assert out["edges_transferred"] == len(expected)
    assert _outgoing(proj, old) == set()
    assert _outgoing(proj, new) == expected

    reps = [e for e in _records(journal)
            if e.get("type") == "DirectEdgeRepoint"]
    assert {e["edge_type"] for e in reps} == set(SUPERSEDE_STRUCTURAL_RELS)

    proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert _outgoing(proj, new) == expected
    assert _outgoing(proj, old) == set()
    # Idempotent second replay/rebuild.
    proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert _outgoing(proj, new) == expected
    assert _outgoing(proj, old) == set()

    # Restart: a reopened embedded store still holds the moved edges.
    sdk.close()
    reopened = TortoiseSDK(str(tmp_path / "graph.db"),
                           event_log_path=str(journal))
    try:
        reopened_proj = reopened._get_proj()
        assert _outgoing(reopened_proj, new) == expected
        assert _outgoing(reopened_proj, old) == set()
    finally:
        reopened.close()


def test_incoming_structural_edges_stay_on_old_and_are_not_lost(sdk_env):
    """Outgoing structural edges move; INCOMING edges remain on the retired
    point (provenance to the old claim) and survive replay."""
    sdk, _journal, tmp_path = sdk_env
    old = sdk._create_point("statement", "old claim", status="live")["id"]
    new = sdk._create_point("statement", "new claim", status="live")["id"]
    other = sdk._create_point("statement", "dependent claim", status="live")["id"]
    target = sdk._create_point("statement", "target", status="live")["id"]
    proj = sdk._get_proj()
    assert sdk._create_edge("dependsOn", other, old)["created"] is True   # incoming
    assert sdk._create_edge("dependsOn", old, target)["created"] is True  # outgoing

    sdk.supersede_knowledge(old, new)
    assert ("dependsOn", old) in _outgoing(proj, other)
    assert ("dependsOn", target) in _outgoing(proj, new)
    assert ("dependsOn", old) not in _outgoing(proj, new)

    proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert ("dependsOn", old) in _outgoing(proj, other)
    assert ("dependsOn", target) in _outgoing(proj, new)


def test_related_remains_a_documented_non_transferable_edge(sdk_env):
    """#5025: the neutral `related` association stays at the old point on both
    routes — the exclusion list is real behaviour, not just a constant."""
    sdk, journal, tmp_path = sdk_env
    old = sdk._create_point("statement", "old", status="live")["id"]
    new = sdk._create_point("statement", "new", status="live")["id"]
    other = sdk._create_point("statement", "other", status="live")["id"]
    proj = sdk._get_proj()
    assert sdk._create_edge("related", old, other)["created"] is True

    sdk.supersede_knowledge(old, new)
    assert ("related", other) in _outgoing(proj, old)
    assert ("related", other) not in _outgoing(proj, new)
    assert [e for e in _records(journal)
            if e.get("type") == "DirectEdgeRepoint"
            and e.get("edge_type") == "related"] == []
    proj.rebuild_all(str(tmp_path), confirm_destructive=True)
    assert ("related", other) in _outgoing(proj, old)


def _fake_record_helpers():
    from tests.test_16698_cache_rehydrate import (
        _FakeRecord,
        _install_record,
        _object_row,
        _point_row,
        _relation,
    )

    return _FakeRecord, _install_record, _object_row, _point_row, _relation


def test_supersede_hydrates_cold_record_edge_before_transfer(
        tmp_path, monkeypatch):
    """DB-free regression for root cause 2 (#18001).

    The hot cache can hold old/new while the far endpoint and its edge are only
    in the record. `_supersede_point` must hydrate them before transfer so the
    structural edge moves and journals its `DirectEdgeRepoint`, and the repair
    must not record serve usage.
    """
    (FakeRecord, install_record, object_row, point_row,
     relation) = _fake_record_helpers()
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        obj = sdk._create_object("cold object")["id"]
        assert sdk._create_edge("aboutObject", old, obj)["created"] is True
        proj = sdk._get_proj()
        proj.g.query("MATCH (n:Object {id:$id}) DETACH DELETE n",
                     params={"id": obj})
        assert _outgoing(proj, old) == set()

        record = FakeRecord(
            rows={
                ("Point", old): point_row(old, "old"),
                ("Point", new): point_row(new, "new"),
                ("Object", obj): object_row(obj, "cold object"),
            },
            relations=[
                relation("Point", old, "Object", obj, rel_type="aboutObject"),
            ],
        )
        install_record(monkeypatch, record)
        serves: list = []
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH", str(tmp_path / "usage.jsonl"))
        monkeypatch.setattr(usage_signal, "record_serves",
                            lambda *a, **k: serves.append((a, k)))

        real_hydrate = sdk._hydrate_supersede_cache
        calls: list = []

        def _hydrate_with_record_scope(*args, **kwargs):
            calls.append((args, kwargs))
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                real_hydrate(*args, **kwargs)

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache",
                            _hydrate_with_record_scope)
        out = sdk._supersede_point(
            old, new, _bypass_probabilistic_gate=True)
        assert calls, "_supersede_point must repair the cache before transfer"
        assert out["invalidated"] is True
        assert ("aboutObject", obj) in _outgoing(proj, new)
        assert ("aboutObject", obj) not in _outgoing(proj, old)
        reps = [
            e for e in _records(journal)
            if e.get("type") == "DirectEdgeRepoint"
            and e.get("edge_type") == "aboutObject"
        ]
        assert len(reps) == 1, reps
        assert serves == [], "supersede cache repair must not record serve usage"
    finally:
        sdk.close()


def test_hydrate_supersede_cache_rehydrates_cold_old_and_new_seeds(
        tmp_path, monkeypatch):
    """Both the retired point closure and a cold successor seed rehydrate,
    and neither hydration call records serve usage (record_usage=False)."""
    (FakeRecord, install_record, object_row, point_row,
     relation) = _fake_record_helpers()
    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        obj = sdk._create_object("obj")["id"]
        dep = sdk._create_point("statement", "dep", status="live")["id"]
        proj = sdk._get_proj()
        proj.g.query("MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                     params={"ids": [old, new, obj, dep]})

        record = FakeRecord(
            rows={
                ("Point", old): point_row(old, "old"),
                ("Point", new): point_row(new, "new"),
                ("Point", dep): point_row(dep, "dep"),
                ("Object", obj): object_row(obj, "obj"),
            },
            relations=[
                relation("Point", old, "Object", obj, rel_type="aboutObject"),
                relation("Point", old, "Point", dep, rel_type="dependsOn"),
            ],
        )
        install_record(monkeypatch, record)
        serves: list = []
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
        monkeypatch.setenv("TORTOISE_USAGE_SIGNAL_PATH", str(tmp_path / "usage.jsonl"))
        monkeypatch.setattr(usage_signal, "record_serves",
                            lambda *a, **k: serves.append((a, k)))
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))

        sdk._hydrate_supersede_cache(proj, old, new)

        for pid in (old, new):
            assert proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN count(n)",
                params={"id": pid},
            ).result_set[0][0] == 1, pid
        assert ("aboutObject", obj) in _outgoing(proj, old)
        assert ("dependsOn", dep) in _outgoing(proj, old)
        assert serves == [], serves
    finally:
        sdk.close()


@pytest.mark.parametrize("reason", ["timeout", "error"])
def test_resident_old_hydration_failure_refuses_supersede_before_mutation(
        reason, tmp_path, monkeypatch):
    """A timeout/error repairing a RESIDENT old point must refuse too: its cold
    far-endpoint edges may live only in the record (#18017 review)."""
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        proj = sdk._get_proj()
        monkeypatch.setattr(
            cache_rehydrate, "hydrate_node_closure",
            lambda *a, **k: cache_rehydrate.RehydrateResult(False, reason=reason),
        )
        real_hydrate = sdk._hydrate_supersede_cache

        def _hydrate_with_scope(*args, **kwargs):
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                real_hydrate(*args, **kwargs)

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache", _hydrate_with_scope)
        with pytest.raises(ValueError, match=reason):
            sdk._supersede_point(
                old, new, _bypass_probabilistic_gate=True)
        assert proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN n.status",
            params={"id": old},
        ).result_set[0][0] == "live"
        assert [
            e for e in _records(journal)
            if e.get("type") == "PointSuperseded"
        ] == []
    finally:
        sdk.close()


def test_cache_repair_does_not_duplicate_bare_live_edges_or_collapse_idx_slots(
        tmp_path, monkeypatch):
    """Endpoint-only merge is the DEFAULT (CONTAINS, direct IMPL, mitigated_by
    are all bare live edges), while real operator-slot edges still key on idx."""
    (FakeRecord, install_record, _object_row, point_row,
     relation) = _fake_record_helpers()
    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        session_id = "session-18001"
        p = "point-18001-p"
        q = "point-18001-q"
        op = "point-18001-op"
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (s:Session {id:$s}) "
            "CREATE (p:Point {id:$p, content:'p'}) "
            "CREATE (q:Point {id:$q, content:'q'}) "
            "CREATE (op:Point {id:$op, content:'op', is_operator:true, "
            "op_type:'IMPL'}) "
            "CREATE (s)-[:CONTAINS]->(p) "
            "CREATE (p)-[:IMPL]->(q) "
            "CREATE (op)-[:mitigated_by]->(p)",
            params={"s": session_id, "p": p, "q": q, "op": op},
        )
        rels = [
            relation("Session", session_id, "Point", p, rel_type="CONTAINS"),
            relation("Point", p, "Point", q, rel_type="IMPL"),
            relation("Point", op, "Point", p, rel_type="mitigated_by"),
            relation("Point", op, "Point", p, rel_type="IMPL"),
        ]
        slot1 = relation("Point", op, "Point", p, rel_type="IMPL")
        slot1["idx"] = 1
        rels.append(slot1)
        record = FakeRecord(
            rows={
                ("Session", session_id): {"id": session_id, "props": {}},
                ("Point", p): point_row(p, "p"),
                ("Point", q): point_row(q, "q"),
                ("Point", op): point_row(
                    op, "op", props={"is_operator": True, "op_type": "IMPL"}),
            },
            relations=rels,
        )
        install_record(monkeypatch, record)

        res = cache_rehydrate.hydrate_node_closure(
            proj, org_id="org1", graph_id="g1", label="Point", key=p,
            timeout_s=10.0, enforce_budget=False, record_usage=False,
            merge_relations_by_endpoints=True,
        )
        assert res.hydrated is True and res.truncated is False, res

        def _count(cypher: str, **params) -> int:
            return proj.g.query(cypher, params=params).result_set[0][0]

        assert _count(
            "MATCH (:Session {id:$s})-[r:CONTAINS]->(:Point {id:$p}) RETURN count(r)",
            s=session_id, p=p) == 1
        assert _count(
            "MATCH (:Point {id:$p})-[r:IMPL]->(:Point {id:$q}) RETURN count(r)",
            p=p, q=q) == 1
        assert _count(
            "MATCH (:Point {id:$op})-[r:mitigated_by]->(:Point {id:$p}) RETURN count(r)",
            op=op, p=p) == 1
        slots = proj.g.query(
            "MATCH (:Point {id:$op})-[r:IMPL]->(:Point {id:$p}) "
            "RETURN collect(r.idx)",
            params={"op": op, "p": p},
        ).result_set[0][0]
        assert sorted(slots) == [0, 1], slots
    finally:
        sdk.close()


def test_supersede_missing_successor_preserves_old_edges_atomically(
        tmp_path, monkeypatch):
    """If the successor disappears after the guard, the atomic MATCH+MATCH
    move leaves every old edge intact instead of deleting it after a no-op MERGE."""
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        obj = sdk._create_object("obj")["id"]
        dep = sdk._create_point("statement", "dep", status="live")["id"]
        other = sdk._create_point("statement", "other", status="live")["id"]
        assert sdk._create_edge("aboutObject", old, obj)["created"] is True
        assert sdk._create_edge("dependsOn", old, dep)["created"] is True
        assert sdk._create_direct_edge(
            "IMPL", old, other, label="kept")["created"] is True
        op_out = sdk._create_operator("IMPL", other, [old])
        op_id = op_out.get("operator_id") or op_out["id"]
        proj = sdk._get_proj()

        def _evict_successor(proj_arg, old_id, new_id):
            proj_arg.g.query(
                "MATCH (n:Point {id:$id}) DETACH DELETE n",
                params={"id": new_id},
            )

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache", _evict_successor)
        out = sdk._supersede_point(
            old, new, _bypass_probabilistic_gate=True)
        assert out["invalidated"] is True
        assert out["edges_transferred"] == 0, out
        assert ("aboutObject", obj) in _outgoing(proj, old)
        assert ("dependsOn", dep) in _outgoing(proj, old)
        assert ("IMPL", other) in _outgoing(proj, old)
        assert ("INPUT", op_id) in _outgoing(proj, old)
        assert proj.g.query(
            "MATCH (:Point {id:$op})-[r:IMPL]->(:Point {id:$old}) RETURN count(r)",
            params={"op": op_id, "old": old},
        ).result_set[0][0] == 1
        assert proj.g.query(
            "MATCH (n:Point {id:$new}) RETURN count(n)",
            params={"new": new},
        ).result_set[0][0] == 0
        # A preserved edge must not emit a stale move descriptor.
        assert [
            e for e in _records(journal)
            if e.get("type") == "DirectEdgeRepoint"
        ] == []
    finally:
        sdk.close()


def test_unresolvable_far_endpoint_preserves_edge_and_skips_repoint_descriptor(
        tmp_path):
    """A direct IMPL to a non-epistemic far endpoint stays on old and is NOT
    journalled as a move (previously journaled before the guard, diverging
    live from rebuild)."""
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(journal))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        proj = sdk._get_proj()
        proj.g.query(
            "MATCH (o:Point {id:$o}) "
            "CREATE (raw:RawFragment {id:'raw-18001'}) "
            "CREATE (o)-[:IMPL]->(raw)",
            params={"o": old},
        )
        out = sdk._supersede_point(
            old, new, _bypass_probabilistic_gate=True)
        assert out["invalidated"] is True
        assert out["edges_transferred"] == 0, out
        assert proj.g.query(
            "MATCH (:Point {id:$old})-[:IMPL]->(r:RawFragment {id:'raw-18001'}) "
            "RETURN count(r)",
            params={"old": old},
        ).result_set[0][0] == 1
        assert proj.g.query(
            "MATCH (:Point {id:$new})-[:IMPL]->(r:RawFragment {id:'raw-18001'}) "
            "RETURN count(r)",
            params={"new": new},
        ).result_set[0][0] == 0
        reps = [
            e for e in _records(journal)
            if e.get("type") == "DirectEdgeRepoint"
            and e.get("edge_type") == "IMPL"
        ]
        assert reps == [], reps
    finally:
        sdk.close()


def test_cache_repair_omits_malformed_tests_edges(tmp_path, monkeypatch):
    from tortoise.mcp_server import _preview_supersede
    (FakeRecord, install_record, _object_row, point_row,
     relation) = _fake_record_helpers()
    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        p, q = "point-tests-src", "point-tests-tgt"
        new = sdk._create_point("statement", "successor", status="live")["id"]
        sdk._create_point("statement", "old", id=p, status="live")
        proj = sdk._get_proj()
        record = FakeRecord(
            rows={
                ("Point", p): point_row(p, "p"),
                ("Point", q): point_row(q, "q"),
            },
            relations=[relation("Point", p, "Point", q, rel_type="tests")],
        )
        install_record(monkeypatch, record)
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            preview = _preview_supersede(sdk, p, new)
        assert preview["edges_remaining_at_old"] == 0, preview
        res = cache_rehydrate.hydrate_node_closure(
            proj, org_id="org1", graph_id="g1", label="Point", key=p,
            timeout_s=10.0, enforce_budget=False, record_usage=False,
            merge_relations_by_endpoints=True,
        )
        assert res.hydrated is True, res
        assert proj.g.query(
            "MATCH (:Point {id:$p})-[r:tests]->(:Point {id:$q}) RETURN count(r)",
            params={"p": p, "q": q},
        ).result_set[0][0] == 0
    finally:
        sdk.close()


@pytest.mark.parametrize("cold_side", ["old", "far"])
def test_preview_supersede_matches_writer_with_cold_record_edges(
        cold_side, tmp_path, monkeypatch):
    """Dry-run preview repairs/refuses like the writer on a record-armed
    deployment: cold old point and cold far endpoint count the moved edge the
    same way, without mutating the cache (#18017 review P2)."""
    (FakeRecord, install_record, object_row, point_row,
     relation) = _fake_record_helpers()
    from tortoise.mcp_server import _preview_supersede

    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        obj = sdk._create_object("obj")["id"]
        assert sdk._create_edge("aboutObject", old, obj)["created"] is True
        proj = sdk._get_proj()
        victim = old if cold_side == "old" else obj
        proj.g.query("MATCH (n) WHERE n.id = $id DETACH DELETE n",
                     params={"id": victim})
        fake_rows = {
            old: {"id": old, "content": "old", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
            new: {"id": new, "content": "new", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
        }
        record = FakeRecord(
            rows={
                ("Point", old): point_row(old, "old"),
                ("Point", new): point_row(new, "new"),
                ("Object", obj): object_row(obj, "obj"),
            },
            relations=[
                relation("Point", old, "Object", obj, rel_type="aboutObject"),
            ],
        )
        install_record(monkeypatch, record)
        if cold_side == "old":
            monkeypatch.setattr(
                sdk, "_lookup_nodes_in_record",
                lambda ids, labels=None: {
                    pid: ("Point", fake_rows[pid])
                    for pid in ids if pid in fake_rows and "Point" in (labels or ())
                },
            )
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            preview = _preview_supersede(sdk, old, new)
        assert preview["edges_transferred_from_old"] == 1, preview
        assert preview["edges_created_at_new"] == 1, preview
        assert preview["edges_remaining_at_old"] == 0, preview
        assert preview["edges"] == [
            {"type": "aboutObject", "from": new, "to": obj}
        ], preview
        assert preview["nodes_affected"] == 1, preview
        # Dry-run must not mutate the cache (the edge stays cold until write).
        assert ("aboutObject", obj) not in _outgoing(proj, new)

        # Run the real writer under the same fake record and compare its count.
        real_hydrate = sdk._hydrate_supersede_cache

        def _hydrate_with_scope(*args, **kwargs):
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                real_hydrate(*args, **kwargs)

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache",
                            _hydrate_with_scope)
        if cold_side == "old":
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                out = sdk._supersede_point(
                    old, new, _bypass_probabilistic_gate=True)
        else:
            out = sdk._supersede_point(
                old, new, _bypass_probabilistic_gate=True)
        assert out["edges_transferred"] == preview["edges_transferred_from_old"]
        assert ("aboutObject", obj) in _outgoing(proj, new)
    finally:
        sdk.close()


def test_preview_supersede_cold_record_edges_already_present_at_successor(
        tmp_path, monkeypatch):
    """A cold record edge whose MERGE destination already exists at the
    successor must count as already-present, not net-new (#18017 P2)."""
    (FakeRecord, install_record, object_row, point_row,
     relation) = _fake_record_helpers()
    from tortoise.mcp_server import _preview_supersede

    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        proj = sdk._get_proj()
        # Reuse the first slot in this test's disposable embedded graph.
        proj.g.query(
            "MATCH (n) WHERE ID(n) = 0 DETACH DELETE n", confirm_destructive=True,
        )
        obj = "object-at-zero"
        proj.g.query("CREATE (:Object {id:$id, name:'obj'})", params={"id": obj})
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        far = sdk._create_point("statement", "far", status="live")["id"]
        assert proj.g.query(
            "MATCH (n:Object {id:$id}) RETURN ID(n)", params={"id": obj},
        ).result_set == [[0]]
        # Make old cold and pre-wire the successor with both target edges.
        proj.g.query("MATCH (n:Point {id:$id}) DETACH DELETE n",
                     params={"id": old})
        assert sdk._create_edge("aboutObject", new, obj)["created"] is True
        assert sdk._create_direct_edge(
            "IMPL", new, far, label="kept")["created"] is True
        fake_rows = {
            old: {"id": old, "content": "old", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
            new: {"id": new, "content": "new", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
        }
        record = FakeRecord(
            rows={
                ("Point", old): point_row(old, "old"),
                ("Point", new): point_row(new, "new"),
                ("Point", far): point_row(far, "far"),
                ("Object", obj): object_row(obj, "obj"),
            },
            relations=[
                relation("Point", old, "Object", obj, rel_type="aboutObject"),
                relation("Point", old, "Point", far, rel_type="IMPL"),
            ],
        )
        install_record(monkeypatch, record)
        monkeypatch.setattr(
            sdk, "_lookup_nodes_in_record",
            lambda ids, labels=None: {
                pid: ("Point", fake_rows[pid])
                for pid in ids if pid in fake_rows and "Point" in (labels or ())
            },
        )
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            preview = _preview_supersede(sdk, old, new)
        assert preview["edges_transferred_from_old"] == 2, preview
        assert preview["edges_created_at_new"] == 0, preview
        assert preview["edges_already_present_at_new"] == 2, preview
        assert preview["edges_remaining_at_old"] == 0, preview

        real_hydrate = sdk._hydrate_supersede_cache

        def _hydrate_with_scope(*args, **kwargs):
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                real_hydrate(*args, **kwargs)

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache",
                            _hydrate_with_scope)
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            out = sdk._supersede_point(
                old, new, _bypass_probabilistic_gate=True)
        assert out["edges_transferred"] == preview["edges_transferred_from_old"]
        assert proj.g.query(
            "MATCH (:Point {id:$new})-[r:aboutObject]->(:Object {id:$obj}) "
            "RETURN count(r)",
            params={"new": new, "obj": obj},
        ).result_set[0][0] == 1
        assert proj.g.query(
            "MATCH (:Point {id:$new})-[r:IMPL]->(:Point {id:$far}) "
            "RETURN count(r)",
            params={"new": new, "far": far},
        ).result_set[0][0] == 1
    finally:
        sdk.close()


@pytest.mark.parametrize("cold_side", ["old", "new"])
def test_preview_supersede_refuses_inverted_cold_window(cold_side, tmp_path, monkeypatch):
    from tortoise.mcp_server import _preview_supersede

    FakeRecord, install_record, _, point_row, _ = _fake_record_helpers()
    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        old_start, new_start = "2026-03-01", "2026-02-01"
        old = sdk._create_point(
            "statement", "old", status="live", validFrom=old_start,
        )["id"]
        new = sdk._create_point(
            "statement", "new", status="live", validFrom=new_start,
        )["id"]
        rows = {
            ("Point", old): point_row(old, "old", status="live", valid_from=old_start),
            ("Point", new): point_row(new, "new", status="live", valid_from=new_start),
        }
        install_record(monkeypatch, FakeRecord(rows=rows, relations=[]))
        monkeypatch.setattr(
            sdk, "_lookup_nodes_in_record",
            lambda ids, labels=None: {
                pid: ("Point", rows["Point", pid]) for pid in ids
                if ("Point", pid) in rows and "Point" in (labels or ())
            },
        )
        proj = sdk._get_proj()
        victim = old if cold_side == "old" else new
        proj.g.query("MATCH (n:Point {id:$id}) DETACH DELETE n", params={"id": victim})
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))

        with pytest.raises(ValueError, match="inverted window") as preview:
            _preview_supersede(sdk, old, new)
        assert proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN n.id", params={"id": victim},
        ).result_set == []
        with pytest.raises(ValueError, match="inverted window") as writer:
            sdk._supersede_point(old, new, _bypass_probabilistic_gate=True)
        assert str(preview.value) == str(writer.value)
    finally:
        sdk.close()


@pytest.mark.parametrize("reason", ["timeout", "error"])
def test_preview_supersede_refuses_like_writer_on_repair_failure(
        reason, tmp_path, monkeypatch):
    """A record-armed hydration failure rejects dry-run with the same reason
    the writer refuses (#18017 review P2)."""
    from tortoise.mcp_server import _preview_supersede

    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        monkeypatch.setattr(
            cache_rehydrate, "read_node_closure",
            lambda *a, **k: cache_rehydrate.ClosureRead(False, reason=reason),
        )
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            with pytest.raises(ValueError, match=reason):
                _preview_supersede(sdk, old, new)
    finally:
        sdk.close()


def test_depends_on_repoints_only_replayable_targets(sdk_env):
    from tortoise.mcp_server import _preview_supersede

    sdk, journal, root = sdk_env
    old, new = [sdk._create_point("statement", text, claim_class="derived")["id"]
                for text in ("old claim", "new claim")]
    # Legacy graph IDs can be numeric even though the journal uses string keys.
    sdk._create_point("statement", "dependency", id="0")
    assert sdk._create_edge("dependsOn", old, "0")["created"]
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (o:Point {id:$old})-[:dependsOn]->(t:Point {id:'0'}) "
        "SET t.id = 0 CREATE (o)-[:dependsOn]->(:Point), "
        "(o)-[:dependsOn]->(:Point {id:'', name:'no fallback'})",
        params={"old": old},
    )
    preview = _preview_supersede(sdk, old, new)
    result = sdk._supersede_point(old, new)
    query = "MATCH (o:Point)-[:dependsOn]->(t:Point) RETURN o.id, t.id"
    assert result["edges_transferred"] == 1
    assert {tuple(row) for row in proj.g.query(query).result_set} == {
        (old, None), (old, ""), (new, 0)}
    assert [(e["src"], e["target_label"], e["tgt"], e["edge_type"])
            for e in _records(journal) if e["type"] == "DirectEdgeRepoint"] == [
        (old, "Point", "0", "dependsOn")]
    assert preview["edges_transferred_from_old"] == preview["edges_created_at_new"] == 1
    assert preview["edges_remaining_at_old"] == 2
    assert preview["edges"] == [{"type": "dependsOn", "from": new, "to": "0"}]
    assert {e["to"] for e in preview["edges_kept_attached"]} == {None, ""}

    # Rebuild into a clean graph. The snapshot guard rejects raw integer Point IDs.
    replay = TortoiseSDK(str(root / "replay.db"), event_log_path=str(journal))
    try:
        rebuilt = replay._get_proj()
        rebuilt.rebuild_all(str(root), confirm_destructive=True)
        assert rebuilt.g.query(query).result_set == [[new, "0"]]
    finally:
        replay.close()


def test_preview_supersede_depends_on_overlay_not_shadowed_by_missing_id_name(
        tmp_path, monkeypatch):
    """Missing-ID graph Points must not shadow record dependsOn edges by name."""
    FakeRecord, install_record, _, point_row, relation = _fake_record_helpers()
    from tortoise.mcp_server import _preview_supersede

    sdk = TortoiseSDK(str(tmp_path / "graph.db"))
    try:
        old = sdk._create_point("statement", "old", status="live")["id"]
        new = sdk._create_point("statement", "new", status="live")["id"]
        sdk._create_point("statement", "hot dep", id="hot", status="live")
        sdk._create_point("statement", "zero dep", id="0", status="live")
        assert sdk._create_edge("dependsOn", old, "0")["created"] is True
        assert sdk._create_edge("dependsOn", old, "hot")["created"] is True

        proj = sdk._get_proj()
        proj.g.query(
            "MATCH (o:Point {id:$old})-[:dependsOn]->(z:Point {id:'0'}) "
            "SET z.id = 0 "
            "CREATE (o)-[:dependsOn]->(:Point {name:'cold'}), "
            "(o)-[:dependsOn]->(:Point {id:'', name:'empty'}), "
            "(:Point {name:'cold-in'})-[:dependsOn]->(o)",
            params={"old": old},
        )
        fake_rows = {
            old: {"id": old, "content": "old", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
            new: {"id": new, "content": "new", "point_kind": "statement",
                  "cache_tier": "graph", "status": "live", "props": {}},
            "hot": {"id": "hot", "content": "hot dep", "point_kind": "statement",
                    "cache_tier": "graph", "status": "live", "props": {}},
            "cold": {"id": "cold", "content": "cold dep", "point_kind": "statement",
                     "cache_tier": "graph", "status": "live", "props": {}},
            "cold-in": {"id": "cold-in", "content": "cold incoming",
                        "point_kind": "statement", "cache_tier": "graph",
                        "status": "live", "props": {}},
        }
        record = FakeRecord(
            rows={
                ("Point", old): point_row(old, "old"),
                ("Point", new): point_row(new, "new"),
                ("Point", "hot"): point_row("hot", "hot dep"),
                ("Point", "cold"): point_row("cold", "cold dep"),
                ("Point", "cold-in"): point_row("cold-in", "cold incoming"),
            },
            relations=[
                relation("Point", old, "Point", "hot", rel_type="dependsOn"),
                relation("Point", old, "Point", "cold", rel_type="dependsOn"),
                relation("Point", "cold-in", "Point", old, rel_type="dependsOn"),
            ],
        )
        install_record(monkeypatch, record)
        monkeypatch.setattr(
            sdk, "_lookup_nodes_in_record",
            lambda ids, labels=None: {
                pid: ("Point", fake_rows[pid])
                for pid in ids if pid in fake_rows and "Point" in (labels or ())
            },
        )
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            preview = _preview_supersede(sdk, old, new)
        assert preview["edges_transferred_from_old"] == 3, preview
        assert preview["edges_created_at_new"] == 3, preview
        assert preview["edges_remaining_at_old"] == 4, preview
        assert {
            (e["type"], e["from"], e["to"]) for e in preview["edges"]
        } == {
            ("dependsOn", new, "0"),
            ("dependsOn", new, "hot"),
            ("dependsOn", new, "cold"),
        }
        assert {e["to"] for e in preview["edges_kept_attached"]} == {None, ""}

        real_hydrate = sdk._hydrate_supersede_cache

        def _hydrate_with_scope(*args, **kwargs):
            with monkeypatch.context() as m:
                m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
                real_hydrate(*args, **kwargs)

        monkeypatch.setattr(sdk, "_hydrate_supersede_cache", _hydrate_with_scope)
        with monkeypatch.context() as m:
            m.setattr(sdk, "_pg_record_scope", lambda: ("org1", "g1"))
            out = sdk._supersede_point(old, new, _bypass_probabilistic_gate=True)
        assert out["edges_transferred"] == preview["edges_transferred_from_old"] == 3
        assert {
            row[0] for row in proj.g.query(
                "MATCH (:Point {id:$new})-[:dependsOn]->(t:Point) RETURN t.id",
                params={"new": new},
            ).result_set
        } == {0, "hot", "cold"}
        assert proj.g.query(
            "MATCH (o:Point {id:$old})-[r:dependsOn]-() RETURN count(r)",
            params={"old": old},
        ).result_set[0][0] == preview["edges_remaining_at_old"] == 4
    finally:
        sdk.close()
